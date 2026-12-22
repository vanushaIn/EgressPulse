# ADR 0003: Egress NetworkPolicy for probes and monitoring

* **Status:** Accepted
* **Date:** 2026-12-22
* **Deciders:** EgressPulse maintainers

## Context

The `egress-pulse` namespace runs three kinds of network participants:

* **Agents** — they must reach public probe targets (HTTPS `443`, HTTP `80`)
  and the transport engine endpoint (which may negotiate UDP on a high port),
  and they must reach the API on `8080` to report results. They listen on
  `9100` for Prometheus scrapes.
* **Control plane API** — it only serves agents and authorized operator
  namespaces on `8080`; it never initiates outbound connections.
* **Monitoring** — Prometheus scrapes agent pods on `9100` and discovers them
  through the Kubernetes API; Alertmanager delivers webhooks over HTTPS;
  Grafana queries Prometheus (`9090`) and Loki (`3100`); Loki listens on
  `3100`; Promtail discovers pods through the Kubernetes API and pushes logs to
  Loki on `3100`.

The default Kubernetes posture has **no** network isolation: every pod can reach
every other pod and the whole internet. For a monitoring platform whose agent
necessarily has broad egress, that is too much implicit trust: a compromised
API, Grafana or Loki pod should not be able to reach arbitrary internal
addresses or the internet.

Requirements:

* default-deny ingress and egress for the namespace;
* allow only the flows listed above, with the agent's public egress being as
  narrow as is practical;
* keep the manifests portable across CNIs that implement `networking.k8s.io/v1`
  NetworkPolicy (Calico in the Terraform-managed cluster, k3s default network
  policy controller, kind's default CNI do **not** all enforce the same
  features — see consequences);
* document that cluster-specific values (API server address, ingress
  controller namespaces) belong in overlays.

## Decision

Create a set of additive NetworkPolicies in
`deploy/k8s/base/networkpolicy.yaml`:

1. **`egresspulse-default-deny`** — selects every pod in the namespace and
   denies all ingress and egress that is not explicitly allowed below.

2. **`egresspulse-allow-dns`** — allows egress from every pod in the namespace
   to kube-dns pods in `kube-system` on UDP/TCP `53`.

3. **`egresspulse-agent-egress`** — allows the agent to reach:
   * public IPv4 addresses (`0.0.0.0/0` minus `10.0.0.0/8`, `172.16.0.0/12`,
     `192.168.0.0/16`, `169.254.0.0/16`, `127.0.0.0/8`) on TCP `80`, TCP `443`
     and UDP (all ports, because the transport engine may negotiate a high
     UDP port);
   * the API pods on TCP `8080`.

4. **`egresspulse-agent-metrics-ingress`** — allows ingress to agent pods on
   TCP `9100` only from Prometheus pods in the namespace and from namespaces
   labelled `egresspulse.io/monitoring-access: "true"`.

5. **`egresspulse-api-ingress`** — allows ingress to the API pods on TCP
   `8080` only from agent pods and from namespaces labelled
   `egresspulse.io/control-plane-access: "true"`.

6. **`egresspulse-monitoring-egress`** and **`egresspulse-monitoring-ingress`**
   — select the monitoring components (`prometheus`, `alertmanager`, `grafana`,
   `loki`, `promtail`) and allow:
   * Prometheus → agents on `9100`;
   * monitoring pods → monitoring pods on `9090` (Prometheus), `9093`
     (Alertmanager), `3000` (Grafana) and `3100` (Loki), which covers
     Prometheus ↔ Alertmanager, Grafana → Prometheus/Loki, Promtail → Loki and
     Prometheus scraping itself;
   * monitoring pods → `443`/`6443` for Kubernetes API discovery and HTTPS
     webhook delivery (Alertmanager);
   * ingress to `9090`, `9093`, `3000`, `3100` only from other monitoring pods
     and from namespaces labelled `egresspulse.io/monitoring-access: "true"`.

7. **Dev overlay convenience** — `deploy/k8s/overlays/dev/networkpolicy-dev.yaml`
   adds ingress from `0.0.0.0/0` to `8080`, `9100`, `9090`, `9093`, `3000`,
   `3100` for easy `port-forward`-free access on a development cluster. Rules
   are additive, so default-deny and the scoped rules remain in force.
   Production relies on namespace labels plus an ingress controller or
   `kubectl port-forward`; no overlay opens the UIs to the internet.

## Consequences

**Positive**

* A compromised API, Grafana, Loki or Promtail pod cannot initiate arbitrary
  outbound connections or reach other namespaces.
* The agent has the only broad egress rule, which matches its purpose; every
  other workload is tightly scoped.
* Prometheus and Promtail discovery still works through the allowed
  Kubernetes API flow.
* Monitoring components can be moved to another namespace by labelling it
  `egresspulse.io/monitoring-access=true`, without editing policies.

**Negative / trade-offs / caveats**

* **Agent UDP egress is open to all public ports.** The transport engine may
  choose a high UDP port; pinning it requires knowing the engine's port
  allocation and is left as an overlay hardening step. The rule excludes
  private and link-local ranges, so the agent cannot reach cluster or cloud
  metadata addresses (`169.254.169.254` is excluded) — if a future engine needs
  a metadata service, that requires an explicit, reviewed exception.
* **Kubernetes API address is broad.** The monitoring egress rule allows
  `443`/`6443` to `0.0.0.0/0` because the API server address is
  cluster-specific. In overlays, replace it with the control-plane CIDR or the
  `kubernetes` Service ClusterIP. Without that, a compromised monitoring pod
  can reach internal HTTPS endpoints on those ports.
* **CNI support matters.** NetworkPolicy is enforced by the CNI (Calico in the
  managed cluster). The Terraform cluster enables Calico
  (`network_policy_provider = "CALICO"`). k3s ships with a policy controller;
  clusters that use a CNI without NetworkPolicy enforcement (for example kind's
  default setup) will silently ignore these policies. Verify enforcement in
  each environment.
* **Label-based namespace selectors require namespace labels.** Apply
  `kubectl label namespace <ops> egresspulse.io/monitoring-access=true` (or
  `control-plane-access=true`) before expecting operator access; otherwise use
  `kubectl port-forward` (which tunnels through the API server and is not
  subject to pod NetworkPolicy).
* **No egress rule for image pulls or package updates.** Those flows happen
  on the node (kubelet/container runtime), not inside pods, and are outside
  pod NetworkPolicy scope.
* NetworkPolicy is not a substitute for authentication: the API has no auth
  layer in this scope and relies on network isolation plus operator labels.
  Adding authentication/mTLS is a recommended follow-up.

## Alternatives considered

* **No NetworkPolicy.** Rejected: leaves every pod with open ingress/egress,
  which is a poor default for a monitoring platform with a broad-egress agent.
* **Deny-all egress for the agent and allow only the default target host.**
  Rejected: the engine endpoint and CDN targets use dynamic addresses; pinning
  them would break probes and the chained transport. The private-range
  exclusion limits the exposure.
* **Namespace-wide allow-all egress for monitoring.** Rejected: Grafana and
  Alertmanager do not need general egress; scoping them to monitoring ports
  plus HTTPS for webhooks/API is sufficient.
* **Cilium-specific `CiliumNetworkPolicy` / FQDN rules.** Rejected for
  portability: the manifests must work on Calico and k3s, which implement the
  standard `networking.k8s.io/v1` policy.

## References

* `deploy/k8s/base/networkpolicy.yaml`
* `deploy/k8s/overlays/dev/networkpolicy-dev.yaml`
* `infra/terraform/main.tf` — `network_policy_provider = "CALICO"`
* `tests/test_observability_assets.py` — policy coverage tests
* [ARCHITECTURE.md](../../ARCHITECTURE.md#11-security-model-and-trust-boundaries)
