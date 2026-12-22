"""Agent entry point and command-line interface.

Subcommands are dispatched from :mod:`egresspulse.__main__`:

* ``egresspulse agent`` - long-running probe agent with ``/metrics`` on :9100;
* ``egresspulse probe`` - one-shot probe over SOCKS5 or direct;
* ``egresspulse profiles`` - list the shipped probe profiles;
* ``egresspulse api`` - FastAPI control plane (see :mod:`egresspulse.api`).
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from .config import AgentConfig, ConfigError, parse_host_port
from .constants import (
    AGENT_NAME,
    DEFAULT_DOWNLOAD_BYTES,
    DEFAULT_TIMEOUT,
    DEFAULT_UPLOAD_BYTES,
    NAT64_CHOICES,
    TRANSPORT_MODES,
    VERSION,
)
from .logging_setup import setup_logging
from .metrics import EgressMetrics, MetricsServer
from .probe import ProbeResult, format_result_line, run_probe
from .profiles import (
    DEFAULT_PROFILE_NAMES,
    PROFILE_PRESETS,
    ProbeProfile,
    ProfileError,
    dump_profiles,
)
from .runner import ProbeRunner

# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------


def _agent_parser() -> argparse.ArgumentParser:
    defaults = AgentConfig.from_env()
    parser = argparse.ArgumentParser(
        prog="egresspulse agent",
        description="EgressPulse probe agent: runs synthetic probes and exposes Prometheus metrics.",
    )
    parser.add_argument(
        "--profiles",
        default=",".join(defaults.profiles),
        help="Comma-separated probe profiles (default: http2-probe,http3-probe,nat64-transition).",
    )
    parser.add_argument("--profiles-file", default=defaults.profiles_file)
    parser.add_argument(
        "--target",
        action="append",
        default=None,
        help="Probe target URL; repeat to override the profile targets.",
    )
    parser.add_argument(
        "--speed-target",
        default=None,
        help="Speed-test base URL; use 'none' to disable throughput probes.",
    )
    parser.add_argument("--metrics-host", default=defaults.metrics_host)
    parser.add_argument("--metrics-port", type=int, default=defaults.metrics_port)
    parser.add_argument(
        "--expose-socks",
        default=defaults.expose_socks,
        metavar="HOST:PORT",
        help="Expose the first profile's SOCKS5 endpoint on HOST:PORT (loopback recommended).",
    )
    parser.add_argument(
        "--lab-bridge",
        action="store_true",
        default=defaults.lab_bridge,
        help="Opt-in lab component: start the loopback HTTP bridge in front of SOCKS5.",
    )
    parser.add_argument("--lab-bridge-port", type=int, default=defaults.lab_bridge_port)
    parser.add_argument("--interval", type=float, default=defaults.interval)
    parser.add_argument("--timeout", type=float, default=defaults.timeout)
    parser.add_argument("--download-bytes", type=int, default=defaults.download_bytes)
    parser.add_argument("--upload-bytes", type=int, default=defaults.upload_bytes)
    parser.add_argument("--aether", default=defaults.aether_path, help="Path to the transport engine binary.")
    parser.add_argument(
        "--transport",
        choices=list(TRANSPORT_MODES),
        default=defaults.transport,
        help="Transport override: auto (profile default with fallback), h3 or h2.",
    )
    parser.add_argument(
        "--nat64",
        type=str.upper,
        choices=list(NAT64_CHOICES),
        default=defaults.nat64,
    )
    parser.add_argument("--inner-mtu", type=int, default=defaults.inner_mtu)
    parser.add_argument("--scan-mode", default=defaults.scan_mode)
    parser.add_argument("--expected-region", default=defaults.expected_region)
    parser.add_argument(
        "--direct",
        action="store_true",
        default=defaults.direct,
        help="Run direct baseline probes without an upstream transport (lab/CI mode).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single probe cycle and exit (exit code 1 if any probe failed).",
    )
    parser.add_argument("--data-dir", default=defaults.data_dir)
    parser.add_argument("--api-url", default=defaults.api_url)
    parser.add_argument("--debug", action="store_true", default=defaults.debug)
    parser.add_argument(
        "--log-format",
        choices=("text", "json"),
        default=None,
        help="Log format; defaults to EGRESSPULSE_LOG_FORMAT or text.",
    )
    return parser


def _agent_config_from_args(args: argparse.Namespace) -> AgentConfig:
    base = AgentConfig.from_env()
    profiles = tuple(part.strip() for part in str(args.profiles).split(",") if part.strip())
    targets = tuple(args.target) if args.target else base.targets
    # An explicit --speed-target (including "none") overrides the environment;
    # AgentConfig normalises "none" to "" which disables throughput probes.
    speed_target = args.speed_target if args.speed_target is not None else base.speed_target
    return AgentConfig(
        profiles=profiles or DEFAULT_PROFILE_NAMES,
        targets=targets,
        speed_target=speed_target,
        metrics_host=args.metrics_host,
        metrics_port=args.metrics_port,
        interval=args.interval,
        timeout=args.timeout,
        download_bytes=args.download_bytes,
        upload_bytes=args.upload_bytes,
        aether_path=args.aether,
        bind_host=base.bind_host,
        bind_port=base.bind_port,
        scan_mode=args.scan_mode,
        ip_version=base.ip_version,
        inner_mtu=args.inner_mtu,
        nat64=args.nat64,
        transport=args.transport,
        fallback_timeout=base.fallback_timeout,
        startup_timeout=base.startup_timeout,
        transport_timeout=base.transport_timeout,
        health_timeout=base.health_timeout,
        lab_bridge=bool(args.lab_bridge),
        lab_bridge_port=int(args.lab_bridge_port),
        expose_socks=args.expose_socks,
        direct=bool(args.direct),
        once=bool(args.once),
        debug=bool(args.debug),
        data_dir=args.data_dir,
        api_url=args.api_url,
        profiles_file=args.profiles_file,
        expected_region=args.expected_region,
    )


def run_agent(
    config: AgentConfig,
    *,
    stop_event: threading.Event | None = None,
    log_format: str | None = None,
) -> int:
    """Run the probe agent until interrupted (or once when ``config.once``)."""
    json_logs = None if log_format is None else (log_format == "json")
    log = setup_logging(Path(config.log_path), config.debug, json_logs=json_logs)
    log.info("%s Agent %s starting", "EgressPulse", VERSION)

    metrics = EgressMetrics()
    server = MetricsServer(metrics.registry, config.metrics_host, config.metrics_port, log)
    runner: ProbeRunner | None = None
    previous_handlers: dict[int, Any] = {}
    try:
        runner = ProbeRunner(config, log, metrics)
        port = server.start()
        config.metrics_port = port
        summary = runner.describe()
        log.info(
            "Agent ready: mode=%s profiles=%s metrics=http://%s/metrics",
            summary["mode"],
            ",".join(summary["profiles"]),
            server.address,
            extra={"event": "agent_ready"},
        )

        own_event = stop_event is None
        stop = stop_event or threading.Event()
        if own_event and threading.current_thread() is threading.main_thread():
            def _handle(signum: int, _frame: Any) -> None:
                log.info("Received signal %s; shutting down", signum)
                stop.set()

            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    previous_handlers[sig] = signal.signal(sig, _handle)
                except (ValueError, OSError):  # pragma: no cover - platform specific
                    pass

        if config.once:
            results = runner.run_cycle()
            failed = [item for item in results if not item.success]
            log.info(
                "Single cycle finished: %d probe(s), %d failed",
                len(results),
                len(failed),
                extra={"event": "cycle_complete"},
            )
            return 1 if failed else 0

        log.info("Probe interval: %.0f s", config.interval)
        runner.run_forever(stop)
        log.info("Agent stopped", extra={"event": "agent_stopped"})
        return 0
    finally:
        for handler_sig, handler in previous_handlers.items():
            try:
                signal.signal(handler_sig, handler)
            except (ValueError, OSError):  # pragma: no cover
                pass
        if runner is not None:
            runner.close()
        server.stop()


def main(argv: list[str] | None = None) -> int:
    """Console entry point for ``egresspulse-agent``."""
    parser = _agent_parser()
    args = parser.parse_args(argv)
    try:
        config = _agent_config_from_args(args)
    except (ConfigError, ProfileError, ValueError) as exc:
        print(f"egresspulse agent: configuration error: {exc}", file=sys.stderr)
        return 2
    try:
        return run_agent(config, log_format=args.log_format)
    except ConfigError as exc:
        print(f"egresspulse agent: configuration error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:  # pragma: no cover - interactive
        return 130


# ---------------------------------------------------------------------------
# One-shot probe
# ---------------------------------------------------------------------------


def _probe_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="egresspulse probe",
        description="Run a single synthetic probe and print the result.",
    )
    parser.add_argument(
        "--profile",
        default="http3-probe",
        help="Preset profile name (http2-probe, http3-probe, nat64-transition).",
    )
    parser.add_argument("--profiles-file", default="", help="JSON file with custom profiles.")
    parser.add_argument("--target", default=None, help="Override the primary probe target URL.")
    parser.add_argument("--speed-target", default=None, help="Override the speed-test URL ('none' disables).")
    parser.add_argument(
        "--socks",
        default="",
        metavar="HOST:PORT",
        help="SOCKS5 endpoint of a running transport; omitted means a direct baseline probe.",
    )
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--download-bytes", type=int, default=DEFAULT_DOWNLOAD_BYTES)
    parser.add_argument("--upload-bytes", type=int, default=DEFAULT_UPLOAD_BYTES)
    parser.add_argument("--json", action="store_true", help="Print the full result as JSON.")
    return parser


def _load_one_profile(name: str, profiles_file: str) -> ProbeProfile:
    if profiles_file:
        from .profiles import load_profiles

        for profile in load_profiles(Path(profiles_file)):
            if profile.name == name:
                return profile
        raise ProfileError(f"profile {name!r} not found in {profiles_file}")
    try:
        return PROFILE_PRESETS[name]
    except KeyError as exc:
        raise ProfileError(
            f"unknown profile {name!r}; expected one of {', '.join(PROFILE_PRESETS)}"
        ) from exc


def probe_main(argv: list[str] | None = None) -> int:
    parser = _probe_parser()
    args = parser.parse_args(argv)
    try:
        profile = _load_one_profile(args.profile, args.profiles_file)
        overrides: dict[str, Any] = {}
        if args.target:
            overrides["targets"] = (args.target,)
        if args.speed_target is not None:
            text = str(args.speed_target).strip()
            overrides["speed_target"] = None if text.lower() in ("", "none", "null") else text
        if overrides:
            profile = profile.with_overrides(**overrides)
    except (ConfigError, ProfileError, OSError, ValueError) as exc:
        print(f"egresspulse probe: {exc}", file=sys.stderr)
        return 2

    socks_host: str | None = None
    socks_port: int | None = None
    if args.socks:
        try:
            socks_host, socks_port = parse_host_port(
                args.socks, default_host="127.0.0.1", default_port=1819
            )
        except ConfigError as exc:
            print(f"egresspulse probe: {exc}", file=sys.stderr)
            return 2

    direct = socks_port is None
    result: ProbeResult = run_probe(
        profile,
        socks_host=socks_host or "127.0.0.1",
        socks_port=socks_port,
        timeout=args.timeout,
        download_bytes=args.download_bytes,
        upload_bytes=args.upload_bytes,
        direct=direct,
        transport="direct" if direct else profile.transport,
    )
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_result_line(result))
    return 0 if result.success else 1


# ---------------------------------------------------------------------------
# Profiles listing
# ---------------------------------------------------------------------------


def profiles_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="egresspulse profiles",
        description="List the shipped probe profiles.",
    )
    parser.add_argument("--json", action="store_true", help="Print profiles as JSON.")
    args = parser.parse_args(argv)
    profiles = [PROFILE_PRESETS[name] for name in DEFAULT_PROFILE_NAMES]
    if args.json:
        print(dump_profiles(profiles))
        return 0
    for profile in profiles:
        args_text = " ".join(profile.aether_args)
        fallback = profile.fallback or "-"
        nat64 = profile.nat64 or "-"
        print(
            f"{profile.name:<18} transport={profile.transport:<2} fallback={fallback:<2} "
            f"mtu={profile.inner_mtu} nat64={nat64:<2} args=[{args_text}]"
        )
        print(f"  {profile.description}")
    return 0


def version_main(argv: list[str] | None = None) -> int:
    print(f"{AGENT_NAME} {VERSION}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
