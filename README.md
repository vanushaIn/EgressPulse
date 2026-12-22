# EgressPulse

[![CI](https://github.com/egresspulse/egress-pulse/actions/workflows/ci.yml/badge.svg)](https://github.com/egresspulse/egress-pulse/actions/workflows/ci.yml)
[![CD](https://github.com/egresspulse/egress-pulse/actions/workflows/cd.yml/badge.svg)](https://github.com/egresspulse/egress-pulse/actions/workflows/cd.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)

**EgressPulse** is a synthetic connectivity and network-resilience monitoring
platform. It continuously answers three questions for every monitored egress
path:

1. **Reachability and quality** — can the probe reach the internet, and what are
   the RTT, TLS handshake time, success rate and throughput?
2. **Transport in use** — is the path carried over HTTP/2, HTTP/3, or a chained
   transport used for NAT64 transition testing?
3. **Resilience** — when the preferred transport degrades, does the automatic
   fallback work, and how often does it happen?

> **Scope.** EgressPulse measures connectivity; it does not relay, forward or
> anonymise user traffic. Its only listeners are the Prometheus metrics endpoint
> (`:9100`), the control plane API (`:8080`), loopback-only transport endpoints
> and the opt-in lab bridge (off by default).

## Documentation

| Document | Contents |
| --- | --- |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Components, probe lifecycle, fallback state machine, deployment topology, trust boundaries |
| [RUNBOOK.md](RUNBOOK.md) | On-call guide for every alert and failure mode |
| [docs/adr/0001-h2-vs-h3.md](docs/adr/0001-h2-vs-h3.md) | Why HTTP/3 is preferred and HTTP/2 kept as a fallback |
| [docs/adr/0002-secrets-management.md](docs/adr/0002-secrets-management.md) | How secrets are kept out of the repository and Git history |
| [docs/adr/0003-egress-networkpolicy.md](docs/adr/0003-egress-networkpolicy.md) | Default-deny NetworkPolicies for probes and monitoring flows |
| [docs/INTERVIEW.md](docs/INTERVIEW.md) | Competency matrix and talking points for interviews |
| [infra/README.md](infra/README.md) | Terraform (Yandex Cloud) and Ansible provisioning |
| [infra/COSTS.md](infra/COSTS.md) | Monthly cost estimates and probe traffic math |

## Quick start

| Goal | Command |
| --- | --- |
| Offline demo: one probe cycle + `/metrics` scrape | `make demo` (or `python scripts/demo.py`) |
| Full local stack (API, agent, Prometheus, Alertmanager, Grafana, Loki, Promtail) | `docker compose up -d --build` |
| Run the control plane locally | `python -m pip install -r requirements-dev.txt && make api` |
| Run every quality gate | `make check` |

### Offline demo

`make demo` starts a loopback HTTP origin, runs one probe cycle for all three
presets in direct baseline mode, scrapes `http://127.0.0.1:<port>/metrics` and
prints the exposition. It needs neither external network access nor the
transport engine binary.

### Container stack

```bash
docker compose up -d --build
```

| Service | URL / port | Notes |
| --- | --- | --- |
| API | <http://localhost:8080> | `/healthz`, `/api/v1/profiles`, `/api/v1/results`, `/api/v1/status` |
| Agent metrics | <http://localhost:9100/metrics> | Prometheus exposition, `/healthz`, `/readyz` |
| Prometheus | <http://localhost:9090> | Scrapes `agent:9100`, evaluates `alerts.yml` |
| Alertmanager | <http://localhost:9093> | Routes to the `egresspulse-webhook` receiver |
| Grafana | <http://localhost:3000> | `admin` / `egresspulse-dev` by default; dashboard **EgressPulse Overview** is provisioned |
| Loki | <http://localhost:3100> | Log storage, 7-day retention |
| Promtail | — | Ships structured JSON logs from the `agent` and `api` containers |

The container image does not contain the transport engine binary. Place it at
`bin/aether` (Linux) before `docker compose up` to exercise the managed
transport presets; otherwise the agent logs a warning and runs direct baseline
probes (lab/CI mode). See [bin/README.md](bin/README.md).

## Probe presets

Presets are defined in `egresspulse/profiles.py` and listed with
`python -m egresspulse profiles`.

| Preset | Upstream transport | Command-line intent | Inner MTU | Fallback |
| --- | --- | --- | --- | --- |
| `http2-probe` | HTTP/2 | `--masque --h2` | 1280 | none (pinned to H2) |
| `http3-probe` | HTTP/3 | `--masque` | 1280 | HTTP/2 |
| `nat64-transition` | Chained transport (NAT64 test) | `--gool --nat64 GB` | 1280 | HTTP/2 |

Every preset probes `https://www.cloudflare.com/cdn-cgi/trace` for RTT/TLS/
region and `https://speed.cloudflare.com` (`/__down`, `/__up`) for throughput
by default. `--target`, `--speed-target` (use `none` to disable throughput) and
the matching `EGRESSPULSE_*` variables override them.

Compatibility with the engine binary: the agent probes `<binary> --help` once
and adapts the command line (it passes the inner MTU through
`AETHER_MASQUE_MTU` and pins `AETHER_MASQUE_HTTP2` because Aether 2.5.0 has no
`--inner-mtu` flag, and it drops unsupported flags such as `--nat64`). No
host-level proxy settings or registry keys are read or modified.

### Fallback semantics

* An HTTP/3-capable profile tries HTTP/3 first. If the transport cannot start,
  or a probe through it fails and the profile declares `fallback: "h2"`, the
  runner switches to HTTP/2, increments
  `egresspulse_h2_h3_fallback_total{profile,target,transport="h3"}` and
  publishes the failed HTTP/3 attempt before re-probing over HTTP/2.
* The profile **stays on HTTP/2 until the transport session is recreated**
  (next agent restart or session teardown), so a fallback does not flap back to
  a broken HTTP/3 path mid-session.
* `http2-probe` has no fallback and never increments the counter.

## Metrics contract

The agent serves Prometheus text exposition on `:9100/metrics` (configurable
with `--metrics-host` / `--metrics-port`). All probe metrics carry the labels
`profile`, `target` and `transport`; `egresspulse_probes_total` carries
`profile` and `result`.

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `egresspulse_probe_rtt_ms` | gauge | profile, target, transport | Time to first byte of the trace request, ms |
| `egresspulse_tls_handshake_ms` | gauge | profile, target, transport | TLS handshake duration, ms |
| `egresspulse_upload_mbps` | gauge | profile, target, transport | Measured upload throughput, Mbit/s |
| `egresspulse_download_mbps` | gauge | profile, target, transport | Measured download throughput, Mbit/s |
| `egresspulse_probe_success` | gauge | profile, target, transport | `1` if the last probe succeeded, else `0` |
| `egresspulse_h2_h3_fallback_total` | counter | profile, target, transport | Automatic HTTP/3 → HTTP/2 fallbacks (`transport` is the failed transport, e.g. `h3`) |
| `egresspulse_probes_total` | counter | profile, result | Probe executions by result (`success` / `failure`) |
| `egresspulse_probe_duration_seconds` | gauge | profile, target, transport | Duration of the last probe cycle, s |
| `egresspulse_geo_match` | gauge | profile, expected_region, observed_region | `1` when the observed region matches the expected region |
| `egresspulse_build_info` | gauge | version | Always `1`; carries the agent version |

Alert rules in `observability/prometheus/alerts.yml`:

| Alert | Condition | Severity |
| --- | --- | --- |
| `EgressPulseProbeFailureRate` | failure share of `egresspulse_probes_total` > 20 % per profile over 5 min, for 5 min | warning |
| `EgressPulseUploadMbps` | `min_over_time(egresspulse_upload_mbps[10m]) < 1` while `egresspulse_probe_success == 1`, for 5 min | warning |
| `EgressPulseFallbackSpike` | ≥ 3 fallbacks per profile in 15 min | info |

The Grafana dashboard `observability/grafana/dashboards/egresspulse-overview.json`
(11 panels: success, region match, fallbacks, lowest upload, RTT, TLS, download,
upload, probe rate, fallback breakdown, Loki logs) is provisioned automatically
in both compose and Kubernetes.

## Control plane API

`egresspulse-api` is a FastAPI service. State is a JSON profile store plus an
in-memory result history; the store is **single-writer**, so run exactly one
replica (the Kubernetes Deployment uses `Recreate` with a ReadWriteOnce volume).

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | Service name, version, endpoint index |
| `GET` | `/healthz`, `/readyz` | Liveness and readiness |
| `GET` | `/api/v1/profiles` | List profiles |
| `POST` | `/api/v1/profiles` | Create a profile (201) |
| `GET` | `/api/v1/profiles/{name}` | Fetch one profile |
| `PUT` | `/api/v1/profiles/{name}` | Replace a profile |
| `DELETE` | `/api/v1/profiles/{name}` | Delete a profile (204) |
| `POST` | `/api/v1/results` | Ingest an agent probe result (202) |
| `GET` | `/api/v1/results?limit=N` | Recent results (1–500) |
| `GET` | `/api/v1/results/latest` | Latest result per profile |
| `GET` | `/api/v1/status` | Profile/result counters and version |

## Deployment

### Kubernetes

Plain manifests with Kustomize; no Helm chart is required.

```bash
kubectl kustomize deploy/k8s/overlays/dev  > dist/dev.yaml    # render only
kubectl apply -k deploy/k8s/overlays/dev                      # dev cluster
kubectl apply -k deploy/k8s/overlays/prod                     # production cluster
```

* **Base (`deploy/k8s/base`)** — namespace, ServiceAccounts, least-privilege
  RBAC (Prometheus pod discovery, Promtail pod discovery), ConfigMaps
  (`egresspulse-agent-config`, `egresspulse-api-config`, `egresspulse-profiles`
  seed), API Deployment + Service, agent DaemonSet + Service, NetworkPolicies,
  and the monitoring stack (Prometheus, Alertmanager, Grafana, Loki, Promtail).
  Monitoring configuration is generated with `configMapGenerator` from files
  under `deploy/k8s/base/monitoring/config/`, which are byte-identical to the
  canonical files in `observability/` (checked by
  `tests/test_observability_assets.py`, refreshed with
  `make sync-observability`).
* **Dev overlay** — 15 s probe interval, debug logging, a dev-only Grafana
  password, and a convenience NetworkPolicy for direct access to the UIs.
* **Prod overlay** — `nodeSelector: egresspulse.io/egress-node=true` on the
  agent, larger resources and PVC sizes, 30-day Prometheus retention, and the
  placeholder monitoring Secret is **deleted**. Provision the real
  `egresspulse-monitoring-secrets` Secret out-of-band (External Secrets
  Operator, Sealed Secrets, or `kubectl create secret`) before applying; see
  [ADR 0002](docs/adr/0002-secrets-management.md).

The base runs the agent without the engine binary (direct baseline). To enable
managed transport sessions, build a derived image that copies the binary to
`/opt/egresspulse/bin/aether` and set `AETHER_BINARY` (already the default) or
pass `--aether`.

### Docker Compose

`docker-compose.yml` runs the full stack locally: `api`, `agent`, `prometheus`,
`alertmanager`, `grafana`, `loki`, `promtail`. All configuration is bind-mounted
from `observability/`, so the compose stack and Kubernetes consume the same
canonical files.

### Infrastructure as code

* **Terraform (`infra/terraform`)** — Yandex Cloud skeleton: VPC, subnet,
  security group, managed Kubernetes cluster with a worker node group (or VPS
  nodes with k3s via cloud-init), and an Object Storage bucket with versioning,
  encryption, lifecycle rule and static access key. Remote state is documented
  in `infra/terraform/README.md` and `versions.tf`.
* **Ansible (`infra/ansible`)** — installs k3s on existing Ubuntu/Debian hosts
  and applies the prod Kustomize overlay.
* **Costs** — indicative monthly costs and probe traffic math are in
  [infra/COSTS.md](infra/COSTS.md).

## Security model

* **No host proxy changes.** The agent never writes proxy settings or registry
  keys. Transport endpoints bind to loopback (`127.0.0.1`) by default.
* **SOCKS exposure is opt-in and loopback-only.** `--expose-socks
  127.0.0.1:1819` is the only way to move the transport endpoint; non-loopback
  addresses are rejected by review and should be restricted by NetworkPolicy.
* **Lab bridge is off by default.** `--lab-bridge` starts an opt-in HTTP proxy
  in front of the first selected profile's loopback SOCKS endpoint for local
  labs only. It is never enabled in the shipped manifests, and compose defaults
  `EGRESSPULSE_LAB_BRIDGE=false`.
* **Least privilege containers.** Multi-stage Dockerfile, non-root UID/GID
  10001, read-only root filesystem, dropped capabilities, `no-new-privileges`,
  no privilege escalation in pods, `automountServiceAccountToken: false` for
  the application ServiceAccount.
* **Default-deny networking.** The namespace starts from default-deny ingress
  and egress; only DNS, agent probes, agent → API, Prometheus scraping and
  monitoring flows are allowed. See
  [ADR 0003](docs/adr/0003-egress-networkpolicy.md).
* **No secrets in Git.** The base Secret is a clearly marked placeholder and
  the prod overlay removes it. `.gitignore` excludes `.env*`, `*.pem`, `*.key`,
  `terraform.tfstate*`, `*.tfvars` and kubeconfigs. See
  [ADR 0002](docs/adr/0002-secrets-management.md).
* **Structured logs with redaction.** Logs are JSON lines with a rotation file
  handler; `redact`/`redact_args` mask secrets in launch commands before they
  reach logs or error messages.

## Development

```bash
python -m pip install -r requirements-dev.txt
make check          # ruff + mypy + terminology guard + pytest
make test           # pytest
make lint           # ruff check .
make typecheck      # mypy egresspulse
make terminology    # scripts/check_terminology.py
make sync-observability
make render         # kubectl kustomize base + dev + prod into dist/
make demo           # offline cycle + /metrics scrape
```

The terminology guard (`scripts/check_terminology.py`) fails the build if
legacy terms from the upstream project appear anywhere in the repository. Its
forbidden fragments are assembled from pieces so the guard file itself never
contains the literal strings it searches for.

| Quality gate | Where |
| --- | --- |
| Ruff, mypy, pytest (3.11, 3.12, 3.13), terminology guard | `.github/workflows/ci.yml` |
| Kustomize render, kubeconform (strict), promtool checks | `.github/workflows/ci.yml` |
| Terraform fmt + validate | `.github/workflows/ci.yml` |
| Docker build, image smoke test, Trivy scan, GHCR push on tags | `.github/workflows/ci.yml` |
| Server-side dry-run, manual apply | `.github/workflows/cd.yml` |

## Repository layout

```text
egresspulse/            Python package: agent, runner, transport, probe, metrics, api, store, lab_bridge, socks
scripts/                check_terminology.py, demo.py
tests/                  pytest suite (unit, API via TestClient, manifest and docs asset checks)
observability/          Prometheus, Alertmanager, Grafana, Loki, Promtail canonical configs
deploy/k8s/             base manifests + dev/prod overlays (Kustomize)
infra/                  Terraform (Yandex Cloud), Ansible playbook, cost notes
packaging/              PyInstaller spec for EgressPulseAgent.exe
bin/                    staging directory for the upstream transport engine binary (git-ignored)
.github/workflows/      ci.yml, cd.yml
docs/                   ADRs and interview competency matrix
```

## Definition of Done evidence

| Requirement | Evidence |
| --- | --- |
| Repository contains no legacy terminology | `python scripts/check_terminology.py` → `terminology guard: clean`; enforced by `tests/test_terminology.py` and CI |
| Unit + API tests are green | `python -m pytest` → all tests pass (see CI) |
| `/metrics` returns valid exposition | `make demo` scrapes the live endpoint and validates the metric families; `tests/test_metrics.py` validates the exposition format |
| Multi-stage non-root image + compose stack | [Dockerfile](Dockerfile), [docker-compose.yml](docker-compose.yml), `tests/test_observability_assets.py` |
| Kubernetes Deployment/DaemonSet/Service/ConfigMap/Secret/NetworkPolicy/RBAC + overlays | `deploy/k8s/`, rendered and checked with `kubectl kustomize` |
| CI/CD, observability, IaC, docs, ADRs, interview matrix | `.github/workflows/`, `observability/`, `infra/`, this file, `docs/` |

## Limitations

* The upstream transport engine binary is not distributed with this
  repository. Without it the agent runs **direct baseline probes** (lab/CI
  mode) and reports `transport="direct"` on metrics; managed transport and
  HTTP/3 → HTTP/2 fallback require the binary.
* The Kubernetes base runs the monitoring stack as single-replica Deployments
  with local storage; for production, back Prometheus and Loki with persistent
  volumes or object storage and add remote-write as needed.
* `egresspulse-api` is a single-writer control plane: scale it vertically, not
  horizontally.
* The Terraform skeleton is a starting point; review CIDRs, IAM roles, state
  backend and instance sizing for your account before applying it.
