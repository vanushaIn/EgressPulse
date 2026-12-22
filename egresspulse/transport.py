"""Upstream transport lifecycle: command building, readiness and shutdown.

The agent uses the Aether engine as an upstream transport for synthetic
probes. This module owns the child process:

* builds the engine argv for a probe profile (``--inner-mtu``, ``--nat64``,
  transport selection) and adapts flags to the capabilities of the binary;
* waits until the local SOCKS5 endpoint serves real traffic;
* runs a light background liveness check;
* stops the process politely (CTRL_BREAK on Windows, SIGTERM elsewhere) with
  terminate/kill as a fallback.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .constants import (
    DEFAULT_HEALTH_TIMEOUT,
    INNER_MTU_MAX,
    INNER_MTU_MIN,
    IP_FLAGS,
    NAT64_CHOICES,
    SCAN_FLAGS,
    STATUS_CONTROL_C_EXIT,
)
from .logging_setup import TailBuffer, redact, redact_args
from .socks import (
    ProbeError,
    TraceResult,
    format_address,
    is_port_open,
    trace_via_socks,
)

if TYPE_CHECKING:  # pragma: no cover
    from .profiles import ProbeProfile


class TransportStatus(StrEnum):
    STOPPED = "stopped"
    STARTING = "starting"
    WAITING = "waiting"
    ACTIVE = "active"
    ERROR = "error"
    STOPPING = "stopping"


@dataclass
class TransportSnapshot:
    status: TransportStatus
    pid: int | None
    port_open: bool
    trace: TraceResult | None
    last_error: str | None
    started_at: float | None
    tail: list[str] = field(default_factory=list)
    health_paused: bool = False


class StartError(RuntimeError):
    def __init__(self, message: str, tail: list[str] | None = None) -> None:
        super().__init__(message)
        self.tail = tail or []


def format_exit_code(code: int | None) -> str:
    if code is None:
        return "unknown"
    if code == STATUS_CONTROL_C_EXIT:
        return "interrupted by signal (0xC000013A)"
    if code < 0:
        return f"signal {-code}"
    if code >= 0xC0000000:
        return f"{code} (0x{code:08X})"
    return str(code)


_TRANSPORT_FLAGS = ("--h2", "--http2", "--h3", "--quic")


def build_aether_command(
    binary: Path,
    profile_args: tuple[str, ...] | list[str],
    host: str,
    port: int,
    scan_mode: str = "balanced",
    ip_version: str = "v4",
    extra_args: list[str] | None = None,
    *,
    inner_mtu: int | None = None,
    nat64: str | None = None,
    transport: str | None = None,
) -> list[str]:
    """Build the full engine argv for a probe profile.

    ``inner_mtu`` (1200..1380), ``nat64`` (GB/NL/FI/US) and ``transport``
    (``h3`` strips HTTP/2 flags, ``h2`` forces ``--h2``) are optional.
    """
    protocol_args = list(profile_args)
    if transport is not None:
        normalized_transport = str(transport).strip().lower()
        if normalized_transport not in ("h2", "h3"):
            raise ValueError(f"unknown transport: {transport!r}")
        protocol_args = [arg for arg in protocol_args if arg not in _TRANSPORT_FLAGS]
        if normalized_transport == "h2":
            protocol_args.append("--h2")

    mtu: int | None = None
    if inner_mtu is not None:
        if isinstance(inner_mtu, bool):
            raise ValueError("inner_mtu must be an integer in 1200..1380")
        try:
            mtu = int(inner_mtu)
        except (TypeError, ValueError) as exc:
            raise ValueError("inner_mtu must be an integer in 1200..1380") from exc
        if not INNER_MTU_MIN <= mtu <= INNER_MTU_MAX:
            raise ValueError(
                f"inner_mtu {mtu} is outside {INNER_MTU_MIN}..{INNER_MTU_MAX}"
            )

    nat64_value: str | None = None
    if nat64 is not None:
        nat64_value = str(nat64).strip().upper()
        if nat64_value not in NAT64_CHOICES:
            raise ValueError(
                f"unknown NAT64 {nat64!r}; expected one of {', '.join(NAT64_CHOICES)}"
            )

    command = [str(binary), *protocol_args]
    if mtu is not None:
        command.extend(["--inner-mtu", str(mtu)])
    if nat64_value is not None:
        command.extend(["--nat64", nat64_value])
    command.extend(["--bind", format_address(host, port)])
    command.append(SCAN_FLAGS.get(scan_mode, "--balanced"))
    command.append(IP_FLAGS.get(ip_version, "-4"))
    command.extend(extra_args or [])
    return command


# ---------------------------------------------------------------------------
# Binary capability probe (bundled engine builds may lack --inner-mtu)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BinaryCapabilities:
    """Flags the agent can rely on for a specific engine binary."""

    supports_inner_mtu: bool = False
    supports_nat64: bool = True
    probed: bool = True


_CAPABILITIES_CACHE: dict[tuple[str, int, int], BinaryCapabilities] = {}
_CAPABILITIES_LOCK = threading.Lock()


def probe_binary_capabilities(binary: Path, timeout: float = 6.0) -> BinaryCapabilities:
    """Probe ``<binary> --help`` once per file (cached by size/mtime)."""
    try:
        stat = binary.stat()
        key = (str(binary.resolve()), stat.st_size, stat.st_mtime_ns)
    except OSError:
        return BinaryCapabilities(supports_inner_mtu=False, supports_nat64=False, probed=False)
    with _CAPABILITIES_LOCK:
        cached = _CAPABILITIES_CACHE.get(key)
    if cached is not None:
        return cached

    help_text = ""
    probed = False
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "input": "",
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run([str(binary), "--help"], **kwargs)
        help_text = (result.stdout or "") + "\n" + (result.stderr or "")
        probed = True
    except (OSError, subprocess.SubprocessError):
        probed = False
    lowered = help_text.lower()
    supports_mtu = "--inner-mtu" in lowered
    supports_nat64 = "--nat64" in lowered or not probed
    caps = BinaryCapabilities(
        supports_inner_mtu=supports_mtu,
        supports_nat64=supports_nat64,
        probed=probed,
    )
    with _CAPABILITIES_LOCK:
        _CAPABILITIES_CACHE[key] = caps
    return caps


def adapt_mtu_command(
    command: list[str],
    capabilities: BinaryCapabilities,
    transport: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Adapt ``--inner-mtu`` for binaries that do not know the flag.

    The bundled engine 2.5.0 rejects unknown options, so for it the flag pair
    is removed and the same MTU is passed through ``AETHER_MASQUE_MTU``. Newer
    builds that advertise ``--inner-mtu`` receive the flag untouched. The
    child environment also pins ``AETHER_MASQUE_HTTP2`` so an inherited
    variable cannot flip the selected transport.
    """
    argv = list(command)
    env: dict[str, str] = {}
    if transport in ("h3", "h2"):
        env["AETHER_MASQUE_HTTP2"] = "1" if transport == "h2" else "0"
    try:
        index = argv.index("--inner-mtu")
    except ValueError:
        return argv, env
    if index + 1 >= len(argv):
        return argv, env
    value = argv[index + 1]
    if capabilities.supports_inner_mtu:
        return argv, env
    del argv[index : index + 2]
    if value.strip().isdigit():
        env["AETHER_MASQUE_MTU"] = value.strip()
    return argv, env


def clear_capabilities_cache() -> None:
    with _CAPABILITIES_LOCK:
        _CAPABILITIES_CACHE.clear()


def transport_sequence(
    profile: ProbeProfile, transport: str | None = None
) -> list[str]:
    """Return the transport attempts for a probe profile."""
    mode = (transport or "auto").strip().lower()
    if mode == "h3":
        return ["h3"]
    if mode == "h2":
        return ["h2"]
    if profile.transport == "h3":
        if profile.fallback == "h2":
            return ["h3", "h2"]
        return ["h3"]
    return ["h2"]


@dataclass
class LaunchPlan:
    """One transport launch attempt: argv, extra environment and diagnostics."""

    command: list[str]
    env: dict[str, str]
    transport: str | None
    mtu: int | None
    nat64: str | None
    notes: list[str] = field(default_factory=list)

    @property
    def transport_label(self) -> str:
        if self.transport == "h3":
            return "HTTP/3 (QUIC)"
        if self.transport == "h2":
            return "HTTP/2 (TCP)"
        return "profile default"

    def describe(self) -> str:
        mtu = str(self.mtu) if self.mtu is not None else "engine default"
        nat64 = self.nat64 or "not set"
        return (
            f"transport={self.transport_label}, MTU={mtu}, NAT64={nat64}, "
            "gateway is selected by the engine (see gateway lines in the log)"
        )


def _strip_flag_with_value(argv: list[str], flag: str) -> tuple[list[str], str | None]:
    try:
        index = argv.index(flag)
    except ValueError:
        return argv, None
    if index + 1 >= len(argv):
        del argv[index:]
        return argv, None
    value = argv[index + 1]
    del argv[index : index + 2]
    return argv, value


def build_launch_plan(
    binary: Path,
    profile: ProbeProfile,
    host: str,
    port: int,
    scan_mode: str = "balanced",
    ip_version: str = "v4",
    extra_args: list[str] | None = None,
    *,
    transport: str | None = None,
    inner_mtu: int | None = None,
    nat64: str | None = None,
    capabilities: BinaryCapabilities | None = None,
) -> LaunchPlan:
    """Build argv + env for one attempt and adapt flags to the binary build."""
    mtu = profile.inner_mtu if inner_mtu is None else inner_mtu
    region = profile.nat64 if nat64 is None else nat64
    command = build_aether_command(
        binary,
        profile.aether_args,
        host,
        port,
        scan_mode,
        ip_version,
        list(extra_args or []),
        inner_mtu=mtu,
        nat64=region,
        transport=transport,
    )
    caps = capabilities if capabilities is not None else probe_binary_capabilities(Path(binary))
    if transport in ("h2", "h3"):
        effective_transport: str | None = transport
    elif transport is None:
        effective_transport = "h2" if ("--h2" in command or "--http2" in command) else "h3"
    else:
        effective_transport = transport
    argv, env = adapt_mtu_command(command, caps, transport=effective_transport)
    notes: list[str] = []
    if mtu is not None and not caps.supports_inner_mtu and caps.probed:
        if "AETHER_MASQUE_MTU" in env:
            notes.append(
                f"--inner-mtu is not supported by this engine binary; MTU {mtu} "
                "was passed through AETHER_MASQUE_MTU"
            )
    if region is not None and caps.probed and not caps.supports_nat64:
        argv, stripped = _strip_flag_with_value(argv, "--nat64")
        if stripped is not None:
            notes.append(
                f"--nat64 is not supported by this engine binary; parameter {stripped} was dropped"
            )
    return LaunchPlan(
        command=argv,
        env=env,
        transport=effective_transport,
        mtu=int(mtu) if mtu is not None else None,
        nat64=str(region).strip().upper() if region is not None else None,
        notes=notes,
    )


def log_launch_plan(logger: Any, plan: LaunchPlan, prefix: str = "Launch plan") -> None:
    logger.info("%s: %s", prefix, plan.describe())
    for note in plan.notes:
        logger.warning("%s", note)


# ---------------------------------------------------------------------------
# Windows job object: kills the engine if the agent dies abruptly
# ---------------------------------------------------------------------------


class _JobGuard:
    """Windows job object: kills the engine if this agent dies abruptly."""

    def __init__(self) -> None:
        self._kernel32: Any = None
        self._handle: int | None = None
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            class _IoCounters(ctypes.Structure):
                _fields_ = [
                    (name, ctypes.c_ulonglong)
                    for name in (
                        "ReadOperationCount",
                        "WriteOperationCount",
                        "OtherOperationCount",
                        "ReadTransferCount",
                        "WriteTransferCount",
                        "OtherTransferCount",
                    )
                ]

            class _BasicLimits(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _ExtendedLimits(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BasicLimits),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            kernel32.SetInformationJobObject.restype = wintypes.BOOL
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            self._wintypes = wintypes

            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = _ExtendedLimits()
            info.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(
                handle,
                9,  # JobObjectExtendedLimitInformation
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                kernel32.CloseHandle(handle)
                return
            self._kernel32 = kernel32
            self._handle = int(handle)
        except Exception:
            self._kernel32 = None
            self._handle = None

    def assign(self, pid: int) -> bool:
        kernel32 = self._kernel32
        if kernel32 is None or self._handle is None:
            return False
        wintypes = self._wintypes
        process = kernel32.OpenProcess(0x0100 | 0x0001, False, pid)
        if not process:
            return False
        try:
            return bool(
                kernel32.AssignProcessToJobObject(wintypes.HANDLE(self._handle), process)
            )
        except Exception:
            return False
        finally:
            kernel32.CloseHandle(process)

    def close(self) -> None:
        handle, kernel32 = self._handle, self._kernel32
        self._handle = None
        self._kernel32 = None
        if handle is not None and kernel32 is not None:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Transport session
# ---------------------------------------------------------------------------


class TransportSession:
    """Runs one upstream engine process and tracks readiness in background."""

    def __init__(
        self,
        command: list[str],
        host: str,
        port: int,
        workdir: Path,
        logger: Any,
        startup_timeout: float = 30.0,
        transport_timeout: float = 90.0,
        hidden_console: bool = False,
        stop_signal: Callable[[int], bool] | None = None,
        extra_env: dict[str, str] | None = None,
        load_checker: Callable[[], bool] | None = None,
        health_check_under_load: bool = False,
        health_timeout: float = DEFAULT_HEALTH_TIMEOUT,
    ) -> None:
        self.command = list(command)
        self.host = host
        self.port = port
        self.workdir = workdir
        self.log = logger
        self.startup_timeout = float(startup_timeout)
        self.transport_timeout = float(transport_timeout)
        self.hidden_console = hidden_console
        self.stop_signal = stop_signal
        self.extra_env = dict(extra_env or {})
        self.load_checker = load_checker
        self.health_check_under_load = bool(health_check_under_load)
        self.health_timeout = max(1.0, float(health_timeout))
        self._health_paused = False
        self._monitor_poll = 1.5

        self._lock = threading.RLock()
        self._trace_lock = threading.Lock()
        self._tail = TailBuffer(160)
        self._proc: subprocess.Popen[str] | None = None
        self._job: _JobGuard | None = None
        self._reader_thread: threading.Thread | None = None
        self._monitor_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._status = TransportStatus.STOPPED
        self._port_open = False
        self._trace: TraceResult | None = None
        self._last_error: str | None = None
        self._started_at: float | None = None

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            if self._proc is not None:
                raise StartError("transport session is already running")
            self._status = TransportStatus.STARTING
            self._port_open = False
            self._trace = None
            self._last_error = None
            self._started_at = time.time()
            self._stop_event.clear()
            self._tail.clear()
            self._health_paused = False

        self.workdir.mkdir(parents=True, exist_ok=True)
        popen_kwargs: dict[str, Any] = {
            "cwd": str(self.workdir),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if self.extra_env:
            env = os.environ.copy()
            env.update(self.extra_env)
            popen_kwargs["env"] = env
        if os.name == "nt":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
            if self.hidden_console:
                creationflags |= subprocess.CREATE_NEW_CONSOLE
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = subprocess.SW_HIDE
                popen_kwargs["startupinfo"] = startupinfo
            popen_kwargs["creationflags"] = creationflags
        else:  # pragma: no cover - exercised on Linux
            popen_kwargs["start_new_session"] = True

        self.log.info("Starting transport: %s", " ".join(redact_args(self.command)))
        if self.extra_env:
            self.log.info(
                "Transport environment: %s",
                ", ".join(f"{key}={value}" for key, value in sorted(self.extra_env.items())),
            )
        self.log.info("Transport working directory: %s", self.workdir)
        try:
            proc = subprocess.Popen(self.command, **popen_kwargs)
        except FileNotFoundError as exc:
            self._set_error(f"could not start engine binary: file not found ({exc})")
            raise StartError(self._last_error or "engine binary not found") from exc
        except PermissionError as exc:
            self._set_error(f"no permission to start engine binary: {exc}")
            raise StartError(self._last_error or "no permission to start engine binary") from exc
        except OSError as exc:
            self._set_error(f"could not start engine binary: {exc}")
            raise StartError(self._last_error or "could not start engine binary") from exc

        with self._lock:
            self._proc = proc
        self.log.info("Transport process started, PID %s", proc.pid)

        job = _JobGuard()
        if job.assign(proc.pid):
            self._job = job
            self.log.debug("Engine process attached to a kill-on-close job object.")
        else:
            job.close()
            self.log.debug("Job object unavailable; engine process is not bound to agent.")

        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            args=(proc,),
            name="egresspulse-reader",
            daemon=True,
        )
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            args=(proc,),
            name="egresspulse-monitor",
            daemon=True,
        )
        self._reader_thread.start()
        self._monitor_thread.start()

    def stop(self, grace: float = 6.0) -> None:
        """Stop the engine politely (CTRL_BREAK), then terminate/kill."""
        with self._lock:
            proc = self._proc
            if proc is None:
                self._status = TransportStatus.STOPPED
                self._port_open = False
                return
            already_exited = proc.poll() is not None
            if not already_exited:
                self._status = TransportStatus.STOPPING

        self._stop_event.set()

        if already_exited:
            self.log.info("Transport process already exited, code %s", format_exit_code(proc.returncode))
        else:
            self.log.info("Stopping transport (PID %s): sending CTRL_BREAK...", proc.pid)
            signaled = False
            if os.name == "nt":
                try:
                    if self.stop_signal is not None:
                        signaled = bool(self.stop_signal(proc.pid))
                        if not signaled:
                            self.log.warning("Could not send CTRL_BREAK through the engine console.")
                    else:
                        proc.send_signal(signal.CTRL_BREAK_EVENT)
                        signaled = True
                except (OSError, ValueError) as exc:
                    self.log.warning("Could not send CTRL_BREAK: %s", exc)
            else:  # pragma: no cover - exercised on Linux
                try:
                    proc.terminate()
                    signaled = True
                except OSError as exc:
                    self.log.warning("Could not send SIGTERM: %s", exc)

            if signaled:
                try:
                    code = proc.wait(timeout=grace)
                    self.log.info("Transport exited after signal, code %s", format_exit_code(code))
                except subprocess.TimeoutExpired:
                    self.log.warning(
                        "Transport did not exit within %.1f s after signal; calling terminate().",
                        grace,
                    )

            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError as exc:
                    self.log.warning("terminate() failed: %s", exc)
                try:
                    code = proc.wait(timeout=3.0)
                    self.log.info("Transport stopped by terminate(), code %s", format_exit_code(code))
                except subprocess.TimeoutExpired:
                    self.log.warning("terminate() did not help; calling kill().")
                    try:
                        proc.kill()
                    except OSError as exc:
                        self.log.warning("kill() failed: %s", exc)
                    try:
                        code = proc.wait(timeout=3.0)
                        self.log.info("Transport stopped by kill(), code %s", format_exit_code(code))
                    except subprocess.TimeoutExpired:
                        self.log.error("Could not wait for transport process (PID %s).", proc.pid)

        current = threading.current_thread()
        for thread in (self._reader_thread, self._monitor_thread):
            if thread is not None and thread is not current and thread.is_alive():
                thread.join(timeout=3.0)

        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass

        job = self._job
        self._job = None
        if job is not None:
            job.close()

        with self._lock:
            self._proc = None
            self._status = TransportStatus.STOPPED
            self._port_open = False
            self._health_paused = False
        self._reader_thread = None
        self._monitor_thread = None

        if is_port_open(self.host, self.port, timeout=0.3):
            self.log.warning(
                "Port %s is still answering after the transport was stopped.",
                format_address(self.host, self.port),
            )

    # -- background threads --------------------------------------------------

    def _reader_loop(self, proc: subprocess.Popen[str]) -> None:
        stream = proc.stdout
        if stream is None:
            return
        try:
            for raw_line in stream:
                line = redact(raw_line.rstrip("\r\n"))
                self._tail.append(line)
                lowered = line.lower()
                key_line = any(
                    marker in lowered
                    for marker in (
                        "error",
                        "warn",
                        "socks5 server listening",
                        "validated",
                        "exit:",
                        "registered",
                        "selected masque gateway",
                        "best gateway",
                    )
                )
                if key_line:
                    self.log.info("engine: %s", line)
                else:
                    self.log.debug("engine: %s", line)
        except (OSError, ValueError) as exc:
            self.log.debug("Engine output reader stopped: %s", exc)
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def _is_under_load(self) -> bool:
        checker = self.load_checker
        if checker is None:
            return False
        try:
            return bool(checker())
        except Exception:
            return False

    @property
    def health_paused(self) -> bool:
        with self._lock:
            return self._health_paused

    def _monitor_loop(self, proc: subprocess.Popen[str]) -> None:
        next_trace_interval = 3.0
        last_trace_attempt = 0.0
        last_trace_log = 0.0
        was_active = False
        load_paused = False

        while not self._stop_event.is_set():
            code = proc.poll()
            if code is not None:
                with self._lock:
                    if self._status != TransportStatus.STOPPING:
                        self._status = TransportStatus.ERROR
                        self._port_open = False
                        self._last_error = (
                            f"transport process exited unexpectedly, code {format_exit_code(code)}"
                        )
                if self._status == TransportStatus.ERROR:
                    self.log.error(
                        "Transport exited, code %s. Last output lines:\n%s",
                        format_exit_code(code),
                        "\n".join(self._tail.snapshot()[-15:]),
                    )
                break

            port_open = is_port_open(self.host, self.port, timeout=0.5)
            now = time.monotonic()
            with self._lock:
                previous_port = self._port_open
                previous_status = self._status
                self._port_open = port_open
                if port_open and previous_status == TransportStatus.STARTING:
                    self._status = TransportStatus.WAITING
                elif not port_open and previous_status in (
                    TransportStatus.WAITING,
                    TransportStatus.ACTIVE,
                ):
                    self._status = TransportStatus.WAITING

            if port_open and not previous_port:
                self.log.info("SOCKS5 port %s is answering.", format_address(self.host, self.port))
            elif previous_port and not port_open:
                self.log.warning(
                    "SOCKS5 port %s stopped answering; waiting for recovery.",
                    format_address(self.host, self.port),
                )
                was_active = False

            under_load = port_open and self._is_under_load()

            # Under load the periodic liveness probe is paused by default so
            # it does not compete with the transfer.
            if under_load and not self.health_check_under_load:
                if not load_paused:
                    self.log.info("Liveness probe paused: data transfer is in progress.")
                    load_paused = True
                    with self._lock:
                        self._health_paused = True
                self._stop_event.wait(self._monitor_poll)
                continue
            if load_paused:
                self.log.info("Liveness probe resumed: load has dropped.")
                load_paused = False
                with self._lock:
                    self._health_paused = False
                last_trace_attempt = 0.0

            interval = next_trace_interval
            if under_load and self.health_check_under_load:
                interval = max(interval, 60.0)

            if port_open and now - last_trace_attempt >= interval:
                last_trace_attempt = now
                if not self._trace_lock.acquire(blocking=False):
                    self.log.debug("Scheduled liveness probe deferred: another probe is running.")
                    with self._lock:
                        active_now = self._status == TransportStatus.ACTIVE
                    next_trace_interval = 2.0 if active_now else 1.5
                    self._stop_event.wait(self._monitor_poll)
                    continue
                try:
                    try:
                        result = trace_via_socks(
                            self.host, self.port, timeout=self.health_timeout
                        )
                        error = None
                    except ProbeError as exc:
                        result = None
                        error = str(exc)
                    except Exception as exc:  # keep the monitor alive
                        result = None
                        error = str(exc)
                finally:
                    self._trace_lock.release()

                if result is not None:
                    with self._lock:
                        self._trace = result
                        self._last_error = None
                        self._status = TransportStatus.ACTIVE
                    if not was_active or now - last_trace_log >= 60.0:
                        self.log.info(
                            "Transport is active: IP %s, region %s, colo %s, %d ms (%s)",
                            result.ip,
                            result.country,
                            result.colo or "?",
                            result.elapsed_ms,
                            result.timing_text(),
                        )
                        last_trace_log = now
                    was_active = True
                    next_trace_interval = 30.0
                else:
                    with self._lock:
                        stopping = self._stop_event.is_set() or self._status in (
                            TransportStatus.STOPPING,
                            TransportStatus.STOPPED,
                        )
                        if not stopping and self._status != TransportStatus.ERROR:
                            self._last_error = error or "probe failed"
                        status_now = self._status
                    if stopping:
                        # In-flight probe was cut by our own stop()/fallback.
                        break
                    if now - last_trace_log >= 15.0:
                        if status_now == TransportStatus.ACTIVE:
                            self.log.warning("Scheduled probe of active transport failed: %s", error)
                        else:
                            self.log.info("Transport is not ready yet: %s", error)
                        last_trace_log = now
                    if status_now != TransportStatus.ACTIVE:
                        was_active = False
                    next_trace_interval = 6.0

            self._stop_event.wait(self._monitor_poll)

    # -- readiness and checks ------------------------------------------------

    def wait_status(
        self,
        progress: Callable[[str], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        early_timeout: float | None = None,
        abort_check: Callable[[TransportSnapshot], str | None] | None = None,
    ) -> tuple[str, str | None]:
        """Wait for transport readiness and return ``(outcome, reason)``.

        Outcomes: ``active``, ``cancelled``, ``early_timeout`` (``early_timeout``
        seconds elapsed or ``abort_check`` returned a reason) and ``unconfirmed``
        (port open but no confirmation within startup + transport timeout).
        Raises StartError when the engine exits or never opens the SOCKS5 port.
        """
        started = time.monotonic()
        deadline = started + float(early_timeout) if early_timeout else None
        announced_open = False
        while True:
            if should_cancel is not None and should_cancel():
                if progress:
                    progress("Wait cancelled.")
                return "cancelled", None
            snap = self.snapshot()
            if snap.status == TransportStatus.ERROR:
                time.sleep(0.25)
                snap = self.snapshot()
                raise StartError(
                    snap.last_error or "transport process exited with an error",
                    snap.tail[-30:],
                )
            now = time.monotonic()
            elapsed = now - started
            if snap.status == TransportStatus.ACTIVE:
                if progress:
                    progress("Transport is active.")
                return "active", None
            if deadline is not None and now >= deadline:
                if progress:
                    progress("Transport was not confirmed in the allotted time.")
                return "early_timeout", None
            if abort_check is not None:
                try:
                    reason = abort_check(snap)
                except Exception:
                    reason = None
                if reason:
                    if progress:
                        progress(reason)
                    return "early_timeout", str(reason)
            if snap.port_open and not announced_open:
                if progress:
                    progress(
                        f"Port {format_address(self.host, self.port)} is open, "
                        "waiting for transport confirmation..."
                    )
                announced_open = True
            if not snap.port_open and elapsed >= self.startup_timeout:
                raise StartError(
                    f"engine did not open port {format_address(self.host, self.port)} "
                    f"within {self.startup_timeout:.0f} s.",
                    snap.tail[-30:],
                )
            if snap.port_open and elapsed >= self.startup_timeout + self.transport_timeout:
                if progress:
                    progress("Port is open, but the transport is not confirmed yet.")
                return "unconfirmed", None
            time.sleep(0.3)

    def wait_ready(
        self,
        progress: Callable[[str], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> bool:
        outcome, _reason = self.wait_status(progress=progress, should_cancel=should_cancel)
        return outcome == "active"

    def trace_now(self, timeout: float = 15.0) -> TraceResult:
        timeout = max(1.0, float(timeout))
        deadline = time.monotonic() + timeout
        acquire_timeout = min(5.0, timeout)
        if not self._trace_lock.acquire(timeout=acquire_timeout):
            raise ProbeError("another transport probe is running; retry in a few seconds")
        try:
            remaining = max(1.0, deadline - time.monotonic())
            result = trace_via_socks(self.host, self.port, timeout=remaining)
        finally:
            self._trace_lock.release()
        with self._lock:
            self._trace = result
            self._last_error = None
            if self._proc is not None and self._proc.poll() is None:
                self._status = TransportStatus.ACTIVE
        self.log.info(
            "Manual transport probe: IP %s, region %s, colo %s, %d ms (%s)",
            result.ip,
            result.country,
            result.colo or "?",
            result.elapsed_ms,
            result.timing_text(),
        )
        return result

    # -- introspection -------------------------------------------------------

    def snapshot(self) -> TransportSnapshot:
        with self._lock:
            proc = self._proc
            return TransportSnapshot(
                status=self._status,
                pid=proc.pid if proc is not None else None,
                port_open=self._port_open,
                trace=self._trace,
                last_error=self._last_error,
                started_at=self._started_at,
                tail=self._tail.snapshot(),
                health_paused=self._health_paused,
            )

    def tail(self, count: int = 25) -> list[str]:
        return self._tail.snapshot()[-count:]

    def is_alive(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def _set_error(self, message: str) -> None:
        with self._lock:
            self._status = TransportStatus.ERROR
            self._last_error = message
