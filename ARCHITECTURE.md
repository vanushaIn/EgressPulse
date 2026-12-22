# EgressPulse Architecture

## 1. Goals and non-goals

**Goals**

* Continuously measure synthetic reachability, latency and throughput of an
  egress path for three transport presets (`http2-probe`, `http3-probe`,
  `nat64-transition`).
* Detect transport degradation and exercise automatic HTTP/3 → HTTP/2 fallback
  while counting every fallback in Prometheus.
* Run unchanged on a laptop (`make demo`, Docker Compose), on a single VPS
  (k3s, Ansible, Terraform) and on managed Kubernetes.
* Be observable by default: metrics, dashboards, alert rules, structured logs
  and a runbook for each alert.

**Non-goals**

* Relaying, forwarding or anonymising user traffic. The upstream transport
  engine is treated as an opaque child process behind a loopback SOCKS5
  endpoint.
* Multi-tenant billing, long-term metric storage or a general-purpose synthetic
  monitoring SaaS.
* Bundling the upstream transport engine binary in the repository or image.

## 2. System context

```mermaid
flowchart LR
    subgraph Egress node
        AG[egresspulse-agent<br/>probe runner + /metrics]
        TR[Transport session<br/>loopback SOCKS5]
        AG -- manages --> TR
    end

    subgraph Control plane
        API[egresspulse-api<br/>FastAPI + JSON store]
    end

    subgraph Observability
        PROM[Prometheus]
        AM[Alertmanager]
        GRAF[Grafana]
        LOKI[Loki]
        PT[Promtail / docker log driver]
    end

    TR -->|synthetic probes| NET[(Internet / probe targets)]
    AG -->|POST /api/v1/results| API
    PROM -->|GET :9100/metrics| AG
    PROM --> AM
    PROM --> GRAF
    LOKI --> GRAF
    AG -->|JSON logs| PT --> LOKI
    API -->|JSON logs| PT
```

## 3. Components

| Component | Module(s) | Responsibility |
| --- | --- | --- |
| CLI dispatcher | `egresspulse/__main__.py` | `agent`, `api`, `probe`, `profiles`, `version` subcommands |
| Agent CLI | `egresspulse/agent.py` | Argument/env parsing, lifecycle, signal handling, one-shot probe, profile listing |
| Configuration | `egresspulse/config.py`, `constants.py` | `AgentConfig`/`ApiConfig`, defaults, validation, env overrides |
| Profiles | `egresspulse/profiles.py` | Presets, validation, custom profile files, overrides, fallback sequence |
| Transport manager | `egresspulse/transport.py` | Spawns and supervises the engine process, waits for the loopback endpoint, adapts flags to the binary, redacts secrets, tears sessions down |
| SOCKS5 client | `egresspulse/socks.py` | RFC 1928 no-auth connect, trace fetch through the tunnel, port-open check |
| Probe engine | `egresspulse/probe.py` | Trace/RTT/TLS/region probe, download and upload throughput over SOCKS5 or direct sockets |
| Runner | `egresspulse/runner.py` | Lazy transport sessions, fallback decision, metrics recording, API result reporting, `run_cycle`/`run_forever` |
| Metrics | `egresspulse/metrics.py` | Registry, Prometheus text exposition (stdlib), `EgressMetrics` contract, `MetricsServer` (`/metrics`, `/healthz`, `/readyz`) |
| Lab bridge (opt-in) | `egresspulse/lab_bridge.py` | HTTP proxy in front of the first profile's loopback SOCKS endpoint; disabled unless `--lab-bridge` |
| Logging | `egresspulse/logging_setup.py` | Text/JSON log format, rotating file handler, `redact`/`redact_args`, `TailBuffer` |
| Control plane | `egresspulse/api.py` | FastAPI app: profile CRUD, result ingestion, status endpoints |
| Store | `egresspulse/store.py` | Single-writer JSON profile store, seed file, in-memory result history |

## 4. Agent runtime

```
main() → AgentConfig (CLI + env) → run_agent()
  ├─ setup_logging(log_path, debug, json_logs)
  ├─ EgressMetrics() + MetricsServer(:9100)      # started before the first probe
  ├─ ProbeRunner(config, log, metrics)
  │    ├─ resolve profiles (built-in + profiles_file + overrides)
  │    ├─ resolve binary: --aether/EGRESSPULSE_AETHER (strict) → PATH → AETHER_BINARY hint → direct mode
  │    └─ run_forever(stop) / run_cycle() when --once
  └─ finally: runner.close() (stops transport sessions, closes lab bridge), server.stop()
```

* **Metrics first.** `MetricsServer` binds before any probe runs, so
  Kubernetes readiness/`/metrics` respond while the first cycle is still in
  flight.
* **Signals.** `SIGINT`/`SIGTERM` set a stop event; the current cycle finishes
  and the transport sessions are torn down.
* **Modes.** `managed` when an engine binary is available and `--direct` is
  not set; `direct` otherwise. Direct mode publishes `transport="direct"` and
  never exercises transport fallback — it is the documented lab/CI baseline.

## 5. Probe lifecycle (one profile, one cycle)

```mermaid
sequenceDiagram
    participant R as ProbeRunner
    participant T as TransportSession
    participant S as SOCKS5 endpoint
    participant P as probe.run_probe
    participant M as Metrics
    participant A as Control plane API

    R->>R: select next transport from profile sequence (e.g. h3 → h2)
    alt session missing, dead or wrong transport
        R->>T: start()
        T->>S: spawn engine, wait until loopback port is open and confirmed
        alt start error / timeout
            R->>M: record_fallback(profile, target, transport)
            R->>R: advance transport index and retry
        end
    end
    R->>P: probe through SOCKS5 (trace, download, upload)
    P-->>R: ProbeResult(success, rtt_ms, tls_ms, mbps, region, error)
    alt success or no fallback left
        R->>M: record_probe(result)
        R->>A: POST /api/v1/results (if api_url set)
    else failure and profile declares fallback
        R->>M: record_probe(failed attempt) + record_fallback(...)
        R->>R: teardown session, advance transport index, retry
    end
```

Probe details (`probe.py`):

* **Trace**: `GET <target>` over SOCKS5 or direct socket; measures time to
  first byte (`rtt_ms`) and TLS handshake (`tls_ms`, `0` for plain HTTP);
  parses `key=value` lines and reads `loc` as the observed region.
* **Download**: `GET <speed_target>/__down?bytes=N`; throughput in Mbit/s.
* **Upload**: `POST <speed_target>/__up` with N bytes; throughput in Mbit/s.
* Throughput can be disabled per run with `--speed-target none` or
  `EGRESSPULSE_SPEED_TARGET=none`.

## 6. Transport session and fallback state machine

Profiles declare a transport (`h3` or `h2`) and an optional fallback
(`h2`). `transport_sequence()` turns this into an ordered list, e.g.
`["h3", "h2"]` or `["h2"]`.

```mermaid
stateDiagram-v2
    [*] --> NoSession
    NoSession --> Starting: first probe cycle
    Starting --> Active: port open and confirmed
    Starting --> Fallback: early error / timeout
    Active --> Probing
    Probing --> Active: probe ok (session reused)
    Probing --> Fallback: probe failed and fallback exists
    Probing --> Failed: probe failed, no fallback left
    Fallback --> Starting: next transport (e.g. h2)
    Fallback --> Failed: no further transport
    Active --> NoSession: teardown / agent stop / session died
    Failed --> NoSession: next cycle may retry
```

Key properties:

1. **Lazy start** — a session starts on the first cycle that needs it and is
   reused while alive and on the same transport.
2. **Sticky fallback** — once the runner advances to HTTP/2 it does not
   return to HTTP/3 until the session is recreated (restart or teardown), so a
   marginal HTTP/3 path does not cause per-cycle flapping.
3. **Counted fallbacks** — every advance records
   `egresspulse_h2_h3_fallback_total{profile,target,transport}` where
   `transport` is the transport that failed (e.g. `h3`), and logs a
   `transport_fallback` event.
4. **Failed attempts are real results** — metrics for the failed attempt are
   published before switching transports, so failure-rate alerts see the
   degradation even when the fallback succeeds.
5. **Launch plans adapt to the binary** — `build_launch_plan` probes
   `<binary> --help` once (cached by path, size, mtime) and adapts flags:
   inner MTU is exported as `AETHER_MASQUE_MTU`, HTTP/2 pinning as
   `AETHER_MASQUE_HTTP2`, and unsupported flags such as `--nat64` are dropped
   with a log line. Managed flags passed through extra args are rejected.

## 7. Metrics pipeline

```
ProbeResult ──► EgressMetrics.record_probe() ──► Registry ──► /metrics (text/plain; version=0.0.4)
TransportSession outcome ──► record_fallback() ──┘
                                                     ▲
Prometheus ── scrape (15 s) ─────────────────────────┘
   └─ recording/alert rules (alerts.yml) ──► Alertmanager ──► webhook receiver
   └─ Grafana dashboard (provisioned JSON) ◄── PromQL queries
```

* The exposition is rendered by a stdlib registry (`Registry.render`) with
  deterministic ordering and Prometheus escaping; there is no dependency on
  `prometheus_client`.
* Metric families are always present (`# HELP`/`# TYPE`) even before the first
  sample, so dashboards and alerts do not break on a cold start.
* See the metric table and alert thresholds in [README.md](README.md#metrics-contract).

## 8. Control plane and storage

* `egresspulse-api` is a FastAPI application created by `create_app()`. It owns
  a `ProfileStore` (JSON file at `EGRESSPULSE_PROFILES_PATH`, seeded from
  `EGRESSPULSE_PROFILES_SEED` when empty) and an in-memory result history
  (`POST /api/v1/results` keeps the latest results per profile).
* The store serialises writes in-process. It is **single-writer**: run one
  replica. The Kubernetes Deployment therefore uses `strategy: Recreate`, a
  `ReadWriteOnce` volume, and the shipped overlay never scales the API above
  one replica. Horizontal scaling would require a shared database or a
  single-writer leader; that is out of scope.
* The agent posts results best-effort (`EGRESSPULSE_API_URL`); a control plane
  outage never blocks probing or `/metrics`.

## 9. Lab bridge (opt-in)

`LabBridge` (module `lab_bridge.py`) is a small HTTP proxy that forwards
plain HTTP requests through the first selected profile's loopback SOCKS5
endpoint. It exists only for local labs where a tool cannot speak SOCKS5.
It is disabled unless `--lab-bridge` is passed; `--lab-bridge-port 0` picks an
ephemeral port. No shipped manifest enables it.

## 10. Deployment topology

| Environment | API | Agent | Monitoring | Notes |
| --- | --- | --- | --- | --- |
| Offline demo (`make demo`) | — | in-process, direct mode | scrapes in-process `/metrics` | loopback origin, no external network |
| Compose | `api:8080` + named volume | `agent:9100`, `./bin` mounted read-only | Prometheus, Alertmanager, Grafana, Loki, Promtail | bind mounts canonical configs from `observability/` |
| Kubernetes base/dev | Deployment (1 replica, Recreate, RWO PVC) | DaemonSet (all nodes; prod overlay pins `egresspulse.io/egress-node=true`) | in-cluster Prometheus (pod SD via annotations), Alertmanager, Grafana, Loki, Promtail | default-deny NetworkPolicies, prod deletes the placeholder Secret |
| Terraform + k3s | via kustomize | via kustomize | via kustomize | VPS mode installs k3s with cloud-init; managed mode uses a zonal master + worker group |
| Ansible | via kustomize | via kustomize | via kustomize | existing Ubuntu/Debian hosts; first host is the k3s server |

Kustomize renders monitoring configs from files with `configMapGenerator`, so
changing a dashboard, rule or Prometheus config produces a new ConfigMap hash
and rolls the consuming pod. The canonical files live in `observability/`; the
copies in `deploy/k8s/base/monitoring/config/` are kept byte-identical by
`make sync-observability` and enforced by a test.

## 11. Security model and trust boundaries

```mermaid
flowchart TB
    subgraph Pod["Agent pod (non-root, read-only rootfs)"]
        AGENT[egresspulse-agent]
        LOOP[Transport endpoint 127.0.0.1:1819]
        MET[":9100 /metrics"]
        AGENT --> LOOP
        AGENT --- MET
    end
    subgraph NS["egress-pulse namespace (default-deny)"]
        APIP[egresspulse-api :8080]
        MON[Prometheus / Alertmanager / Grafana / Loki / Promtail]
    end
    NET[Public probe targets]
    AGENT -- "egress TCP 80/443, UDP" --> NET
    AGENT -- "egress TCP 8080" --> APIP
    MON -- "ingress TCP 9100" --> MET
```

* **Trust boundaries**: the public internet (untrusted), the cluster network
  (default-deny), the pod (non-root, no Kubernetes API token), and the control
  plane API (reachable only from agents and namespaces labelled
  `egresspulse.io/control-plane-access=true`).
* **NetworkPolicy** allows only DNS, agent egress to public addresses, agent →
  API, Prometheus → agent `:9100`, and monitoring component flows (including
  Promtail → Loki `:3100`). See [ADR 0003](docs/adr/0003-egress-networkpolicy.md).
* **Secrets**: placeholder only in the base, deleted in prod, provisioned
  out-of-band; engine launch commands are redacted before logging. See
  [ADR 0002](docs/adr/0002-secrets-management.md).
* **RBAC**: application ServiceAccount has no permissions and no mounted
  token; Prometheus can only `get/list/watch` pods, services, endpoints and
  endpointslices; Promtail can only `get/list/watch` pods.

## 12. Failure modes

| Failure | Detection | Behaviour |
| --- | --- | --- |
| Probe target unreachable | `egresspulse_probe_success == 0`, `EgressPulseProbeFailureRate` | Failed attempt recorded; fallback attempted if declared; alert after 5 min |
| HTTP/3 transport cannot start | `transport_unavailable` log, fallback counter | Switch to HTTP/2, count fallback, stay on H2 for the session |
| Throughput degradation | `EgressPulseUploadMbps` (while probes succeed) | Warning alert; RUNBOOK throughput section |
| Engine binary missing | startup warning | Direct baseline mode, `transport="direct"` |
| Metrics endpoint unavailable | Prometheus `up == 0` for `egresspulse-agent` | Readiness fails; Kubernetes restarts the pod; check port/NetworkPolicy |
| Control plane down | Agent logs `api_report_failed` warnings | Probing and metrics continue; results are retried next cycle |
| Prometheus config or rule error | `promtool check` in CI, Prometheus reload logs | CI fails before merge |
| Monitoring config drift | `tests/test_observability_assets.py` | CI fails; run `make sync-observability` |
| Secret missing in prod | Grafana pod `CreateContainerConfigError` | Provision `egresspulse-monitoring-secrets` per ADR 0002 |
| API pod rescheduled | brief 5xx from API | `Recreate` + RWO PVC avoids two writers; agent keeps probing |

## 13. Design decisions

| Decision | Rationale | Record |
| --- | --- | --- |
| HTTP/3 first for `http3-probe`, HTTP/2 fallback, sticky per session, H2 pinned for `http2-probe` | Measure the preferred path without flapping; keep a working path during degradation | [ADR 0001](docs/adr/0001-h2-vs-h3.md) |
| No secrets in Git; placeholder base Secret deleted in prod; out-of-band provisioning | Avoid secret sprawl and accidental disclosure; support External Secrets / Sealed Secrets | [ADR 0002](docs/adr/0002-secrets-management.md) |
| Default-deny NetworkPolicies with scoped egress | Probes need broad egress, everything else should be narrow; limit blast radius | [ADR 0003](docs/adr/0003-egress-networkpolicy.md) |
| Stdlib Prometheus exposition instead of `prometheus_client` | Small dependency surface, deterministic output, simple tests | `egresspulse/metrics.py` |
| Stdlib `http.server` metrics endpoint | No ASGI server needed on the agent; single static dependency set shared with the API image | `egresspulse/metrics.py` |
| Single-writer JSON store for profiles | Simple, inspectable state for a single control plane replica; RWO volume + `Recreate` | `egresspulse/store.py`, `deploy/k8s/base/api-deployment.yaml` |
| Soft binary hint (`AETHER_BINARY`) vs strict `--aether` | Containers start without the engine for labs/CI, while production can fail fast | `egresspulse/runner.py`, `tests/test_runner.py` |

## 14. Capacity and performance notes

* Default probe cycle: 2 MiB download + 1 MiB upload per profile, every 60 s,
  three profiles per agent. One agent per node (DaemonSet). See
  [infra/COSTS.md](infra/COSTS.md) for the traffic math.
* Prometheus keeps 15 days locally in compose/base and 30 days in the prod
  overlay; Loki keeps 7 days in compose and 72 hours in the base (ephemeral
  storage).
* Probe cycles are sequential per profile in a single agent process; the
  download/upload probes dominate wall time and are bounded by `timeout`.
* The metrics registry holds one sample set per `(profile, target, transport)`
  or `(profile, result)` label combination — bounded by the number of
  configured profiles and targets.
