# EgressPulse Runbook

On-call guide for the EgressPulse monitoring stack. Every alert annotation
links to a section below.

## Quick reference

| What | Where |
| --- | --- |
| Agent metrics | `http://<agent>:9100/metrics`, health `:9100/healthz`, readiness `:9100/readyz` |
| Control plane | `http://<api>:8080`, health `/healthz`, status `/api/v1/status`, docs `/docs` |
| Prometheus | `:9090` (compose) or `svc/egresspulse-prometheus:9090` in-cluster |
| Alertmanager | `:9093` (compose) or `svc/egresspulse-alertmanager:9093` |
| Grafana | `:3000` — dashboard **EgressPulse Overview** in folder **EgressPulse** |
| Loki | `:3100` (compose) or `svc/egresspulse-loki:3100` |
| Namespace | `egress-pulse` |

```bash
# Kubernetes
kubectl -n egress-pulse get pods,svc,pvc -o wide
kubectl -n egress-pulse logs daemonset/egresspulse-agent --tail=100
kubectl -n egress-pulse logs deployment/egresspulse-api --tail=100
kubectl -n egress-pulse port-forward svc/egresspulse-prometheus 9090:9090
kubectl -n egress-pulse port-forward svc/egresspulse-grafana 3000:3000

# Docker Compose
docker compose ps
docker compose logs -f --tail=100 agent api
curl -s http://localhost:9100/metrics | grep egresspulse_
curl -s http://localhost:8080/api/v1/status
```

Useful PromQL:

```promql
# Last success per profile
egresspulse_probe_success

# Failure ratio over 5 minutes
100 * sum by (profile) (increase(egresspulse_probes_total{result="failure"}[5m]))
  / clamp_min(sum by (profile) (increase(egresspulse_probes_total[5m])), 1)

# Fallbacks in the last 15 minutes
sum by (profile) (increase(egresspulse_h2_h3_fallback_total[15m]))

# Is Prometheus scraping the agents?
up{job="egresspulse-agent"}
```

## Alert response

### Probe failure rate

**Alert:** `EgressPulseProbeFailureRate` — more than 20 % of probes for a
profile failed over 5 minutes.

**Meaning:** the synthetic path for that profile is broken or heavily
degraded. Because failed HTTP/3 attempts are recorded even when the HTTP/2
fallback succeeds, this alert also fires when HTTP/3 is unusable.

1. **Confirm scope** in Grafana or PromQL: is it one profile, one node, one
   target, or everything?
   ```promql
   egresspulse_probe_success
   egresspulse_probes_total{result="failure"}
   ```
2. **Check the agent logs** for `probe_failed`, `transport_unavailable`,
   `transport_fallback` and `api_report_failed` events:
   ```bash
   kubectl -n egress-pulse logs daemonset/egresspulse-agent --tail=200 | grep -E 'probe|transport'
   ```
3. **Check mode**: a log line `running direct baseline probes (lab/CI mode)`
   means the engine binary is missing. In that mode only the target and the
   node network are being tested. Fix the binary path (`AETHER_BINARY`,
   `--aether`) or accept direct mode for lab clusters.
4. **Test from the node** (inside the agent pod or host) whether the target is
   reachable directly and whether the loopback SOCKS endpoint opens:
   ```bash
   kubectl -n egress-pulse exec ds/egresspulse-agent -- \
     python -m egresspulse probe --direct --target https://www.cloudflare.com/cdn-cgi/trace
   ```
5. **Check NetworkPolicy / DNS** if all profiles fail on one node: DNS
   resolution (`egresspulse-allow-dns`), public egress allowed
   (`egresspulse-agent-egress`), and that the node's CNI enforces policies as
   expected.
6. **Check the target**: the default target is `www.cloudflare.com`; a
   provider outage affects all profiles. Point `EGRESSPULSE_TARGETS` at a
   second target if the outage is external.
7. **Inspect the failure reason** in the result or log line (`error` field):
   timeout, SOCKS connect failure, TLS error, HTTP status, region mismatch.

Escalate if more than one node loses all egress; the issue is then upstream of
the pods.

### Throughput degradation

**Alert:** `EgressPulseUploadMbps` — upload throughput below 1 Mbit/s for 5
minutes while probes still succeed.

**Meaning:** the path works but is slow (congestion, shaping, MTU/fragmentation,
overloaded node). Download may be affected too.

1. Compare upload and download on the dashboard per profile and transport.
2. Check whether the profile is on its fallback transport:
   ```promql
   sum by (profile, transport) (egresspulse_upload_mbps)
   ```
3. Check the node: CPU throttling, interface errors, bandwidth saturation of
   other workloads on the same node (`kubectl top node`, node metrics).
4. For the chained NAT64 profile verify `EGRESSPULSE_INNER_MTU=1280` is still
   in effect; a larger inner MTU causes fragmentation and poor throughput.
5. Reduce probe cost temporarily if the probe volume itself is the cause
   (`download_bytes` / `upload_bytes`, or `--speed-target none` to disable
   throughput while investigating).
6. If throughput is low only over one transport, note the transport in the
   incident and rely on the fallback transport until the path recovers.

### HTTP/3 fallback

**Alert:** `EgressPulseFallbackSpike` — at least 3 automatic HTTP/3 → HTTP/2
fallbacks per profile in 15 minutes (severity `info`).

**Meaning:** HTTP/3 transports are failing to start or failing probes and the
agent is switching to HTTP/2. The fallback is working as designed; the
informational alert tells you the preferred transport is unhealthy or flapping
because sessions are being recreated.

1. Inspect `egresspulse_h2_h3_fallback_total`:
   ```promql
   sum by (profile, target, transport) (increase(egresspulse_h2_h3_fallback_total[1h]))
   ```
   `transport="h3"` is the transport that failed.
2. Find the reason in the logs: `transport_unavailable` (start failure, with
   `reason`), `transport_fallback`, or a failed probe followed by
   `Falling back to H2`.
3. Check UDP reachability to the engine endpoint. HTTP/3 needs UDP; a
   firewall or NetworkPolicy that only allows TCP 443 causes repeated
   fallbacks. The base policy allows UDP for this reason — confirm your overlay
   did not narrow it.
4. If fallbacks repeat every cycle, the agent process or pods are restarting
   (crash loop, OOM kill, node pressure). Check `kubectl -n egress-pulse
   describe pod` and restart counts.
5. Remember the intended behaviour: after a fallback the profile stays on
   HTTP/2 until the transport session is recreated. A steady fallback count
   with stable HTTP/2 probes is **not** an outage; no action is required
   beyond tracking the underlying HTTP/3 issue.

## Operational procedures

### Agent pods not ready or metrics missing

Symptoms: `up{job="egresspulse-agent"} == 0`, readiness failing, or
`curl :9100/metrics` timing out.

```bash
kubectl -n egress-pulse get pods -l app.kubernetes.io/component=agent
kubectl -n egress-pulse describe pod -l app.kubernetes.io/component=agent
kubectl -n egress-pulse logs -l app.kubernetes.io/component=agent --tail=100
```

* **Port conflict / bind error** — only one agent pod per node is scheduled
  by the DaemonSet; check for hostNetwork or stray processes.
* **Prometheus cannot scrape** — verify pod annotations
  (`prometheus.io/scrape=true`, port `9100`), that the pod runs in namespace
  `egress-pulse`, and that the `egresspulse-agent-metrics-ingress` policy
  allows Prometheus. Do not open `:9100` to the internet; for a manual check
  use `kubectl port-forward`.
* **Readiness fails right after start** — the server binds before the first
  probe, so a persistent failure points to a crash loop or configuration
  error (`kubectl logs` shows `configuration error`).

### Transport session fails to start

Look for `transport_unavailable` with `reason` and `event` fields in the JSON
logs (also searchable in Grafana → Explore → Loki with
`{component="agent"} |= "transport_unavailable"`).

Common causes: engine binary missing or not executable, unsupported flag in a
custom profile (`build_launch_plan` drops unsupported flags and logs them),
loopback port already in use, or slow startup (`startup_timeout`). The agent
automatically falls back to HTTP/2 when the profile declares it.

### Control plane recovery and profile store

* `egresspulse-api` is **single-writer**. Do not scale it above one replica and
  do not use a `RollingUpdate` strategy with a `ReadWriteOnce` volume.
* The profile store is `/var/lib/egresspulse/profiles.json` on PVC
  `egresspulse-api-data`.
  ```bash
  kubectl -n egress-pulse exec deployment/egresspulse-api -- \
    cat /var/lib/egresspulse/profiles.json | head -40
  ```
* If the store is corrupted, scale to zero, restore the file from backup (or
  remove it so the seed ConfigMap `egresspulse-profiles-seed` is loaded again
  on the next start), then scale back to one.
* Result history is in memory only and is lost on restart — that is expected;
  Prometheus is the durable metrics source.

### Secret rotation and provisioning

`egresspulse-monitoring-secrets` is a placeholder in the base and **deleted**
in the prod overlay. Provision it before applying prod:

```bash
kubectl -n egress-pulse create secret generic egresspulse-monitoring-secrets \
  --from-literal=grafana-admin-password="$(openssl rand -base64 24)"
```

With External Secrets Operator or Sealed Secrets, create the corresponding
external secret / sealed secret instead. After rotating the password, restart
the Grafana deployment. See
[docs/adr/0002-secrets-management.md](docs/adr/0002-secrets-management.md).

### Rollback and redeploy

```bash
# Render and inspect locally
make render
kubectl apply --dry-run=server -f dist/prod.yaml

# Roll back a Deployment or DaemonSet to the previous revision
kubectl -n egress-pulse rollout undo deployment/egresspulse-api
kubectl -n egress-pulse rollout undo daemonset/egresspulse-agent
kubectl -n egress-pulse rollout status deployment/egresspulse-api --timeout=180s
kubectl -n egress-pulse rollout status daemonset/egresspulse-agent --timeout=180s

# Or re-apply the previous image tag
kubectl -n egress-pulse set image daemonset/egresspulse-agent agent=ghcr.io/egresspulse/egress-pulse:1.0.0
```

For Compose: change the image tag or check out the previous commit and run
`docker compose up -d --build`.

### Monitoring stack unhealthy

* **Prometheus** — `/-/healthy`, `/-/ready`; config errors appear in logs and
  fail `promtool check config` in CI. The config is mounted from ConfigMap
  `egresspulse-prometheus-config` (hash-suffixed in-cluster); re-apply with
  kustomize after editing `observability/`.
* **Alertmanager** — `/-/ready`; check the loaded config and the receiver
  webhook URL in `observability/alertmanager/alertmanager.yml`.
* **Grafana** — `CreateContainerConfigError` almost always means the
  monitoring Secret is missing (see above). Dashboards are provisioned
  read-only from ConfigMap `egresspulse-grafana-provisioning`.
* **Loki / Promtail** — Loki storage in the base is an `emptyDir`, so logs are
  lost on restart (expected in dev). Promtail needs its ClusterRole to list
  pods; check `kubectl -n egress-pulse logs ds/egresspulse-promtail` for RBAC
  or `/var/log/pods` mount errors.

### CI and terminology guard failures

* `python scripts/check_terminology.py` fails: remove the legacy term from the
  offending file (the output lists `path:line`). Use neutral wording such as
  "avoid", "work around" or "skip" instead of legacy terms.
* `tests/test_observability_assets.py` reports config drift: run
  `make sync-observability` and commit the copies under
  `deploy/k8s/base/monitoring/config/`.
* `kubeconform` or `promtool` failures in CI: reproduce locally with
  `make kubeconform` / `make promtool` (Docker required) and fix the manifest or
  rule before merging.

### Restoring probing after an incident

1. `egresspulse_probe_success == 1` for all profiles for at least 5 minutes.
2. Failure-rate, throughput and fallback alerts resolved in Alertmanager.
3. Agent pods Ready on every node; `up{job="egresspulse-agent"} == 1` for each.
4. Record the incident: profile, transport, timeline, fallback counts, root
   cause.

## Escalation

* **Node-level or cluster-wide egress loss** — escalate to the network/platform
  owner; check the cloud provider status page and the security group / NAT
  gateway state (`infra/terraform`).
* **Probe target outage** — switch `EGRESSPULSE_TARGETS` to an alternate
  target, record the provider incident.
* **Transport engine defect** — pin the affected profile to
  `transport: h2` (or remove its fallback chain) so monitoring stays green
  while the engine is investigated.
