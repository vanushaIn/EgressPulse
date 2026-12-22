# EgressPulse Interview Competency Matrix

This matrix maps the work in this repository to competencies typically probed
in DevOps / SRE / platform-engineering interviews. Each row names the evidence
you can open during a walkthrough, the talking point to lead with, and a
likely follow-up question.

## How to present the project (90-second pitch)

> EgressPulse is a synthetic connectivity and network-resilience monitor. A
> Python agent runs three probe presets over an upstream transport engine
> behind a loopback SOCKS endpoint, publishes a Prometheus contract on
> `:9100`, and falls back from HTTP/3 to HTTP/2 while counting every fallback.
> A FastAPI control plane stores profiles and results. The repo ships the full
> delivery path: multi-stage non-root image, Compose stack, Kustomize
> base/dev/prod with default-deny NetworkPolicies, Prometheus/Alertmanager/
> Grafana/Loki, GitHub Actions CI/CD, Terraform + Ansible for Yandex Cloud,
> ADRs, a runbook and this matrix. Everything is testable offline with
> `make demo` and `make check`; the transport engine binary is an external,
> non-bundled dependency, so the code degrades to a documented direct-baseline
> mode.

## Competency matrix

| # | Competency | Evidence in this repo | Talking point |
| --- | --- | --- | --- |
| 1 | **Python engineering** — typed, tested, linted | `egresspulse/` (15 modules, `from __future__ import annotations`, dataclasses), `pyproject.toml` (ruff `E,F,W,I,B,UP`, mypy strict-ish), `mypy egresspulse` → clean | Explain why the metrics exposition is hand-rolled instead of pulling `prometheus_client`: small dependency surface, deterministic ordering, fully unit-testable. |
| 2 | **Network programming** — sockets, SOCKS5, TLS, HTTP | `egresspulse/socks.py` (RFC 1928 no-auth handshake, IPv4/IPv6/domain encoding, partial-read handling), `egresspulse/probe.py` (trace, chunked bodies, download/upload metering), `tests/test_probe.py`, `tests/test_metrics.py` | Walk through `_recv_exact`: TCP is a stream, so a single `recv()` is not enough; the same care is needed for SOCKS replies and HTTP headers. |
| 3 | **Observability** — metrics, dashboards, alerts, logs | `egresspulse/metrics.py`, `observability/prometheus/{prometheus.yml,alerts.yml}`, Grafana JSON (11 panels), Loki + Promtail (JSON log parsing), `tests/test_metrics.py` | Lead with the alert thresholds and why the upload alert requires `egresspulse_probe_success == 1` (avoid paging on an already-failed path). The fallback counter label `transport` is the *failed* transport. |
| 4 | **Reliability engineering** — fallback, failure isolation | Sticky per-session fallback in `egresspulse/runner.py`, failed-attempt publishing, transport start timeout, agent keeps probing when the API is down | Explain the design choice: fail-open fallback for reachability telemetry, but failed HTTP/3 attempts are still published so failure-rate and fallback-spike alerts fire. |
| 5 | **Containers** — multi-stage, least privilege | `Dockerfile` (builder/runtime stages, UID/GID 10001, read-only rootfs in compose, `no-new-privileges`, `cap_drop: ALL`), `.dockerignore`, `trivy.yaml`, CI smoke test | Why no engine binary in the image: licensing/supply chain and portability; how a derived image or bind mount injects it. |
| 6 | **Kubernetes** — workloads, config, RBAC, policy | `deploy/k8s/base` (Deployment `Recreate` + RWO PVC, DaemonSet, Services, ConfigMaps, placeholder Secret, NetworkPolicies, RBAC), dev/prod overlays, `configMapGenerator` with hash rollouts | Explain the single-writer API store → why `Recreate` and not `RollingUpdate`, and why the prod overlay deletes the placeholder Secret. |
| 7 | **Kubernetes networking** | `deploy/k8s/base/networkpolicy.yaml`, ADR 0003, dev convenience policy | Default-deny, additive allows, label-based namespace selectors, the agent's broad UDP egress trade-off, CNI enforcement caveat. |
| 8 | **Kustomize / GitOps** | `kustomization.yaml` base + overlays, prod secret `$patch: delete`, `images:` tag pinning, CD `validate` + `dry-run` jobs | Why Kustomize rather than Helm here: no release lifecycle, plain manifests, easy review; config drift is caught by Python tests and `make sync-observability`. |
| 9 | **CI/CD** | `.github/workflows/ci.yml` (lint, mypy, pytest 3.11–3.13 + terminology guard, kustomize + kubeconform strict + promtool, terraform fmt/validate, Docker build + smoke + Trivy + GHCR on tags), `cd.yml` (render, validate, server-side dry-run, manual apply) | Explain the fail-closed quality gates and least-privilege `permissions:`; why GHCR push only on semver tags. |
| 10 | **Infrastructure as Code** | `infra/terraform` (VPC/subnet/SG, managed K8s with Calico, VPS + k3s via cloud-init, Object Storage bucket with versioning/encryption/lifecycle, outputs, remote-state notes), `infra/ansible` playbook, `infra/COSTS.md` | Discuss state as a secret (remote state, ignored locally), `for_each`/`count` gating for the two cluster modes, and why the managed master dominates fixed cost. |
| 11 | **Security engineering** | Loopback-only SOCKS, opt-in `--lab-bridge`, `redact`/`redact_args`, non-root, RBAC least privilege, no secrets in Git, ADR 0002, prod secret deletion | Emphasise "fail loudly": a missing prod secret stops Grafana from starting rather than falling back to a default password. |
| 12 | **SRE / operations** | `RUNBOOK.md` (one section per alert, exact commands), alert annotations link to anchors, rollback procedures, secret rotation, escalation | Walk through the `Probe failure rate` section; mention that alert annotations point at runbook anchors and a docs test enforces the anchors exist. |
| 13 | **Testing strategy** | `tests/` (unit, integration over loopback servers, FastAPI `TestClient`, static asset/manifest/docs tests, terminology guard, optional `kubectl kustomize` render test) | Explain the loopback origin/SOCKS relay helpers: deterministic tests with no external network, no flaky cloud calls. |
| 14 | **Documentation & decision records** | `README.md`, `ARCHITECTURE.md` (Mermaid diagrams), three ADRs, this matrix | ADR structure: context, decision, consequences (including negative ones), alternatives considered. |
| 15 | **Cost awareness** | `infra/COSTS.md` — hardware estimate table, reference configurations, probe traffic math (~13 GiB/day at defaults), cost controls | Propose a 5-minute interval and 1 MiB/0.5 MiB payload for the first deployment (~80 % traffic reduction). |
| 16 | **Supply chain & scanning** | `trivy.yaml`, Trivy image scan in CI (fails on HIGH/CRITICAL, ignores unfixed, scans OS packages and libraries) plus a config scan of Dockerfile/manifests, pinned base images (`python:3.12-slim`, `prom/prometheus:v2.54.1`, etc.), no `:latest` (tested) | Note the test that asserts no rendered workload uses `:latest`; explain why the config scan is report-only (`exit-code: 0`) while the image scan is gating. |
| 17 | **Code quality hygiene** | `scripts/check_terminology.py` (forbidden fragments assembled from pieces so the guard does not match itself), ruff/mypy clean, no legacy comments left from the upstream codebase | The guard itself is a nice story: a naive grep in the guard file would trip its own check, so fragments are concatenated at runtime. |

## Likely interview questions and answer outlines

**Q: Why is the API Deployment using `Recreate`?**
A: The profile store is a single JSON file written by one process and mounted
from a `ReadWriteOnce` volume. Two pods would either fail to mount the volume
or race on writes. `Recreate` stops the old pod before starting the new one, so
there is a brief API gap that the agent tolerates (best-effort reporting, no
impact on probing).

**Q: What happens when HTTP/3 breaks?**
A: On session start failure or a failed probe with a declared fallback, the
runner records the failed attempt (metrics/log/API), increments
`egresspulse_h2_h3_fallback_total{profile,target,transport="h3"}`, tears the
session down and starts HTTP/2. It stays on HTTP/2 for the rest of that
session. `EgressPulseFallbackSpike` fires at 3 fallbacks in 15 minutes as
`info`.

**Q: How do you test Kubernetes manifests without a cluster?**
A: `kubectl kustomize` renders base/dev/prod; `kubeconform -strict` validates
against Kubernetes 1.32 schemas; Python tests parse the YAML, assert
ConfigMap/service-account references resolve in the rendered output, assert
prod has no Secret, assert alert thresholds, and assert the monitoring config
copies are byte-identical to the canonical files. The render test skips only
when `kubectl` is missing.

**Q: How are secrets handled?**
A: Nothing real is in Git. The base has an explicit placeholder Secret; dev
patches it with a dev value; prod deletes it so applying prod without
provisioning the real Secret (External Secrets Operator, Sealed Secrets, or a
manual `kubectl create secret`) fails visibly. Terraform state is treated as a
secret and remote state is documented; tfvars/state files are git-ignored.
Details in ADR 0002.

**Q: Why does the NetworkPolicy allow UDP to all public ports for the agent?**
A: The upstream transport engine may negotiate a high UDP port; pinning it would
require coupling to the engine's port allocator. The policy excludes RFC1918,
link-local and loopback, so the agent cannot reach the cluster, private
networks or the cloud metadata address. Overlays can tighten it once the
engine's port is pinned. ADR 0003 records this trade-off.

**Q: How do you avoid flaky tests?**
A: All network tests bind `127.0.0.1` on port 0 (helpers in
`tests/helpers.py`: a SOCKS5 relay and an HTTP origin). Timing assertions are
avoided or use generous windows. External-network behaviour is never tested;
the demo script uses the same loopback-origin pattern. Tests do not depend on
execution order or on the machine having `kubectl` or Docker.

**Q: What would you do next?**
A: (1) Add auth/mTLS to the control plane API; (2) timed HTTP/3 probe-back
after a fallback instead of only on session recreation; (3) move profile state
to PostgreSQL or add a leader lock to permit more than one API replica; (4)
persist Prometheus/Loki storage with remote-write/object storage in the prod
overlay; (5) publish a derived image containing the engine binary through the
same CI pipeline.

## Red flags to avoid in the interview

* Presenting the project as a traffic-forwarding or anonymisation tool — it is
  a measurement platform only, and the documentation is deliberately neutral.
* Claiming the engine binary is bundled — it is not; direct baseline mode is a
  documented fallback.
* Saying the API scales horizontally — it is explicitly single-writer.
* Forgetting the caveats: NetworkPolicy needs a CNI that enforces it; the k3s
  token lives in Terraform state; agent UDP egress is broad by design.
