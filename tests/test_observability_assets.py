"""Consistency checks for observability assets, Kubernetes manifests and compose."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from egresspulse import constants

REPO_ROOT = Path(__file__).resolve().parent.parent

# Canonical observability file -> copy embedded into the Kubernetes ConfigMaps.
CONFIG_COPIES = {
    "observability/prometheus/prometheus-k8s.yml": "deploy/k8s/base/monitoring/config/prometheus.yml",
    "observability/prometheus/alerts.yml": "deploy/k8s/base/monitoring/config/alerts.yml",
    "observability/alertmanager/alertmanager.yml": "deploy/k8s/base/monitoring/config/alertmanager.yml",
    "observability/grafana/provisioning/datasources/datasources-k8s.yml": "deploy/k8s/base/monitoring/config/grafana-datasources.yml",
    "observability/grafana/provisioning/dashboards/dashboards.yml": "deploy/k8s/base/monitoring/config/grafana-dashboards.yml",
    "observability/grafana/dashboards/egresspulse-overview.json": "deploy/k8s/base/monitoring/config/grafana-dashboard.json",
    "observability/loki/loki-config-k8s.yml": "deploy/k8s/base/monitoring/config/loki-config.yml",
    "observability/loki/promtail-config-k8s.yml": "deploy/k8s/base/monitoring/config/promtail-config.yml",
}

EXPECTED_METRICS = {
    constants.METRIC_BUILD,
    constants.METRIC_DOWNLOAD,
    constants.METRIC_DURATION,
    constants.METRIC_FALLBACK,
    constants.METRIC_GEO,
    constants.METRIC_PROBES,
    constants.METRIC_RTT,
    constants.METRIC_SUCCESS,
    constants.METRIC_TLS,
    constants.METRIC_UPLOAD,
}

REQUIRED_METRICS = {
    constants.METRIC_RTT,
    constants.METRIC_TLS,
    constants.METRIC_UPLOAD,
    constants.METRIC_DOWNLOAD,
    constants.METRIC_SUCCESS,
    constants.METRIC_FALLBACK,
}


def _load(path: str) -> Any:
    return yaml.safe_load((REPO_ROOT / path).read_text(encoding="utf-8"))


def _load_all(path: str) -> list[dict[str, Any]]:
    docs = yaml.safe_load_all((REPO_ROOT / path).read_text(encoding="utf-8"))
    return [doc for doc in docs if isinstance(doc, dict)]


def _find_kind(docs: list[dict[str, Any]], kind: str, name: str | None = None) -> list[dict[str, Any]]:
    found = [doc for doc in docs if doc.get("kind") == kind]
    if name is not None:
        found = [doc for doc in found if doc.get("metadata", {}).get("name") == name]
    return found


def _k8s_yaml_files() -> list[str]:
    return sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "deploy" / "k8s").rglob("*.yaml")
    )


# ---------------------------------------------------------------------------
# Parsing and canonical copies
# ---------------------------------------------------------------------------


def test_observability_yaml_and_json_parse() -> None:
    yaml_files = sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "observability").rglob("*.yml")
    ) + sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "observability").rglob("*.yaml")
    )
    assert yaml_files
    for relative in yaml_files:
        docs = _load_all(relative)
        assert docs, f"{relative} has no YAML documents"
        for doc in docs:
            assert isinstance(doc, dict)

    dashboards = sorted((REPO_ROOT / "observability" / "grafana" / "dashboards").glob("*.json"))
    assert dashboards
    for path in dashboards:
        data = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        assert data["panels"]


def test_kubernetes_yaml_parses_with_api_version_and_kind() -> None:
    files = _k8s_yaml_files()
    assert files
    for relative in files:
        if relative.endswith("kustomization.yaml"):
            data = _load(relative)
            assert data["apiVersion"] == "kustomize.config.k8s.io/v1beta1"
            assert data["kind"] == "Kustomization"
            continue
        docs = _load_all(relative)
        assert docs, f"{relative} is empty"
        for doc in docs:
            assert doc.get("apiVersion"), f"{relative} document without apiVersion"
            assert doc.get("kind"), f"{relative} document without kind"
            if doc["kind"] == "Kustomization":
                continue
            assert doc.get("metadata", {}).get("name"), f"{relative} document without metadata.name"


def test_deploy_config_copies_match_canonical_sources() -> None:
    for canonical, copy in CONFIG_COPIES.items():
        canonical_bytes = (REPO_ROOT / canonical).read_bytes()
        copy_bytes = (REPO_ROOT / copy).read_bytes()
        assert canonical_bytes == copy_bytes, (
            f"{copy} is out of sync with {canonical}; run `make sync-observability`"
        )


def test_every_config_copy_is_referenced_by_kustomization() -> None:
    kustomization = _load("deploy/k8s/base/kustomization.yaml")
    generated_files: set[str] = set()
    generator_names: set[str] = set()
    for generator in kustomization["configMapGenerator"]:
        generator_names.add(generator["name"])
        for entry in generator["files"]:
            generated_files.add(entry if isinstance(entry, str) else entry["path"])

    config_dir = REPO_ROOT / "deploy" / "k8s" / "base" / "monitoring" / "config"
    on_disk = {
        path.relative_to(REPO_ROOT / "deploy" / "k8s" / "base").as_posix()
        for path in config_dir.iterdir()
        if path.is_file()
    }
    assert generated_files == on_disk
    assert set(CONFIG_COPIES.values()) == {
        f"deploy/k8s/base/{relative}" for relative in generated_files
    }
    assert generator_names == {
        "egresspulse-prometheus-config",
        "egresspulse-alertmanager-config",
        "egresspulse-grafana-provisioning",
        "egresspulse-loki-config",
        "egresspulse-promtail-config",
    }


# ---------------------------------------------------------------------------
# Prometheus, Alertmanager, Grafana, Loki
# ---------------------------------------------------------------------------


def test_prometheus_compose_config_scrapes_agent_and_loads_alerts() -> None:
    config = _load("observability/prometheus/prometheus.yml")
    assert config["rule_files"] == ["/etc/prometheus/alerts.yml"]
    jobs = {job["job_name"]: job for job in config["scrape_configs"]}
    agent = jobs["egresspulse-agent"]
    assert agent["metrics_path"] == "/metrics"
    assert agent["static_configs"][0]["targets"] == ["agent:9100"]
    targets = config["alerting"]["alertmanagers"][0]["static_configs"][0]["targets"]
    assert targets == ["alertmanager:9093"]


def test_prometheus_kubernetes_config_discovers_annotated_pods() -> None:
    config = _load("observability/prometheus/prometheus-k8s.yml")
    jobs = {job["job_name"]: job for job in config["scrape_configs"]}
    agent = jobs["egresspulse-agent"]
    sd = agent["kubernetes_sd_configs"][0]
    assert sd["role"] == "pod"
    assert "egress-pulse" in sd["namespaces"]["names"]
    relabel = yaml.safe_dump(agent["relabel_configs"])
    assert "__meta_kubernetes_pod_annotation_prometheus_io_scrape" in relabel
    assert "__meta_kubernetes_pod_annotation_prometheus_io_port" in relabel
    targets = config["alerting"]["alertmanagers"][0]["static_configs"][0]["targets"]
    assert targets == ["egresspulse-alertmanager:9093"]


def test_alert_rules_encode_slo_thresholds() -> None:
    rules: dict[str, dict[str, Any]] = {}
    for group in _load("observability/prometheus/alerts.yml")["groups"]:
        for rule in group["rules"]:
            rules[rule["alert"]] = rule

    assert set(rules) == {
        "EgressPulseProbeFailureRate",
        "EgressPulseUploadMbps",
        "EgressPulseFallbackSpike",
    }

    failure = rules["EgressPulseProbeFailureRate"]
    assert "egresspulse_probes_total" in failure["expr"]
    assert re.search(r">\s*20\b", failure["expr"])
    assert failure["for"] == "5m"

    upload = rules["EgressPulseUploadMbps"]
    assert "egresspulse_upload_mbps" in upload["expr"]
    assert "egresspulse_probe_success" in upload["expr"]
    assert re.search(r"<\s*1\b", upload["expr"])
    assert upload["for"] == "5m"

    fallback = rules["EgressPulseFallbackSpike"]
    assert "egresspulse_h2_h3_fallback_total" in fallback["expr"]
    assert re.search(r">=\s*3\b", fallback["expr"])

    for rule in rules.values():
        assert rule["labels"]["severity"] in {"info", "warning", "critical"}
        assert rule["labels"]["component"] == "egresspulse"
        assert rule["annotations"]["runbook"].startswith("docs/RUNBOOK.md#")


def test_alertmanager_config_has_valid_route_and_inhibit_rules() -> None:
    config = _load("observability/alertmanager/alertmanager.yml")
    receivers = {receiver["name"] for receiver in config["receivers"]}
    assert config["route"]["receiver"] == "default"
    assert config["route"]["receiver"] in receivers
    assert config["route"]["group_by"] == ["alertname", "profile"]
    assert config["route"]["repeat_interval"]
    inhibit = config["inhibit_rules"]
    assert any(
        any("EgressPulseProbeFailureRate" in matcher for matcher in rule["source_matchers"])
        and any("EgressPulseUploadMbps" in matcher for matcher in rule["target_matchers"])
        for rule in inhibit
    )
    # No real notification integration ships by default; the config must say so.
    raw = (REPO_ROOT / "observability/alertmanager/alertmanager.yml").read_text(encoding="utf-8")
    assert "Add a webhook" in raw
    for receiver in config["receivers"]:
        for key in ("webhook_configs", "email_configs", "slack_configs", "pagerduty_configs"):
            assert key not in receiver, f"unexpected active receiver integration {key}"


def test_grafana_dashboard_uses_defined_metrics_and_lists_required_panels() -> None:
    dashboard = json.loads(
        (REPO_ROOT / "observability/grafana/dashboards/egresspulse-overview.json").read_text(
            encoding="utf-8"
        )
    )
    assert dashboard["uid"] == "egresspulse-overview"
    assert dashboard["title"]
    assert dashboard["schemaVersion"] >= 38
    panels = dashboard["panels"]
    assert len(panels) >= 10

    exprs = [
        target["expr"]
        for panel in panels
        for target in panel.get("targets", [])
        if target.get("expr")
    ]
    assert exprs
    used_metrics = {match for expr in exprs for match in re.findall(r"egresspulse_[a-z0-9_]+", expr)}
    assert REQUIRED_METRICS <= used_metrics
    assert used_metrics <= EXPECTED_METRICS, f"dashboard references unknown metrics: {used_metrics - EXPECTED_METRICS}"

    datasource_types = {
        target.get("datasource", {}).get("type")
        for panel in panels
        for target in panel.get("targets", [])
    }
    assert "prometheus" in datasource_types
    assert "loki" in datasource_types

    variables = {item["name"] for item in dashboard.get("templating", {}).get("list", [])}
    assert "profile" in variables
    # Every dashboard target references a datasource by uid.
    for panel in panels:
        for target in panel.get("targets", []):
            if target.get("expr"):
                assert target["datasource"]["uid"] in {"prometheus", "loki"}


def test_grafana_provisioning_matches_datasource_uids() -> None:
    compose_ds = _load("observability/grafana/provisioning/datasources/datasources.yml")
    k8s_ds = _load("observability/grafana/provisioning/datasources/datasources-k8s.yml")

    compose_urls = {ds["name"]: ds["url"] for ds in compose_ds["datasources"]}
    k8s_urls = {ds["name"]: ds["url"] for ds in k8s_ds["datasources"]}
    assert compose_urls == {"Prometheus": "http://prometheus:9090", "Loki": "http://loki:3100"}
    assert k8s_urls == {
        "Prometheus": "http://egresspulse-prometheus:9090",
        "Loki": "http://egresspulse-loki:3100",
    }
    for config in (compose_ds, k8s_ds):
        assert {ds["uid"] for ds in config["datasources"]} == {"prometheus", "loki"}

    provisioning = _load("observability/grafana/provisioning/dashboards/dashboards.yml")
    provider = provisioning["providers"][0]
    assert provider["options"]["path"] == "/var/lib/grafana/dashboards"
    assert provider["allowUiUpdates"] is False


def test_loki_and_promtail_configs_are_wired_together() -> None:
    compose_loki = _load("observability/loki/loki-config.yml")
    k8s_loki = _load("observability/loki/loki-config-k8s.yml")
    for config in (compose_loki, k8s_loki):
        assert config["auth_enabled"] is False
        assert config["server"]["http_listen_port"] == 3100
        assert config["limits_config"]["retention_period"]
        assert config["schema_config"]["configs"][0]["store"] == "tsdb"

    compose_promtail = _load("observability/loki/promtail-config.yml")
    k8s_promtail = _load("observability/loki/promtail-config-k8s.yml")
    compose_client = compose_promtail["clients"][0]["url"]
    k8s_client = k8s_promtail["clients"][0]["url"]
    assert compose_client == "http://loki:3100/loki/api/v1/push"
    assert k8s_client == "http://egresspulse-loki:3100/loki/api/v1/push"

    # The Kubernetes config discovers pods in the application namespace and
    # parses the structured JSON log format into labels.
    scrape = k8s_promtail["scrape_configs"][0]
    sd = scrape["kubernetes_sd_configs"][0]
    assert sd["role"] == "pod"
    assert sd["namespaces"]["names"] == ["egress-pulse"]
    stages = yaml.safe_dump(scrape["pipeline_stages"])
    for field in ("level", "logger", "event", "profile", "transport"):
        assert field in stages
    assert "/var/log/pods" in yaml.safe_dump(scrape["relabel_configs"])


# ---------------------------------------------------------------------------
# Kubernetes manifests
# ---------------------------------------------------------------------------


def test_pod_annotations_match_prometheus_discovery() -> None:
    docs = _load_all("deploy/k8s/base/agent-daemonset.yaml")
    daemonset = _find_kind(docs, "DaemonSet", "egresspulse-agent")[0]
    pod_annotations = daemonset["spec"]["template"]["metadata"]["annotations"]
    assert pod_annotations["prometheus.io/scrape"] == "true"
    assert pod_annotations["prometheus.io/path"] == "/metrics"
    assert pod_annotations["prometheus.io/port"] == "9100"


def _policy_port_matrix(doc: dict[str, Any]) -> dict[tuple[str, str], set[int]]:
    """Return ``{(direction, peer_component): {ports}}`` for a NetworkPolicy.

    A peer component is a ``podSelector`` matchLabels component or any entry
    in a ``matchExpressions`` values list.
    """
    matrix: dict[tuple[str, str], set[int]] = {}
    for direction, peers_key in (("egress", "to"), ("ingress", "from")):
        for rule in doc.get("spec", {}).get(direction, []) or []:
            ports = {int(port["port"]) for port in rule.get("ports", []) if "port" in port}
            for peer in rule.get(peers_key, []) or []:
                selector = peer.get("podSelector", {})
                components: set[str] = set()
                match_labels = selector.get("matchLabels", {})
                for key in ("component", "app.kubernetes.io/component"):
                    if key in match_labels:
                        components.add(match_labels[key])
                for expression in selector.get("matchExpressions", []):
                    if expression.get("key") == "app.kubernetes.io/component":
                        components |= set(expression.get("values", []))
                for component in components:
                    matrix.setdefault((direction, component), set()).update(ports)
    return matrix


def test_networkpolicies_cover_monitoring_flows() -> None:
    docs = _load_all("deploy/k8s/base/networkpolicy.yaml")
    by_name = {doc["metadata"]["name"]: doc for doc in docs}
    assert "egresspulse-default-deny" in by_name
    deny = by_name["egresspulse-default-deny"]["spec"]
    assert deny["podSelector"] == {}
    assert set(deny["policyTypes"]) == {"Ingress", "Egress"}

    dns_spec = by_name["egresspulse-allow-dns"]["spec"]
    assert dns_spec["podSelector"] == {}
    assert dns_spec["policyTypes"] == ["Egress"]
    dns_rule = dns_spec["egress"][0]
    dns_peer = dns_rule["to"][0]
    assert dns_peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"] == "kube-system"
    assert dns_peer["podSelector"]["matchLabels"]["k8s-app"] == "kube-dns"
    assert {(port["protocol"], port["port"]) for port in dns_rule["ports"]} == {
        ("UDP", 53),
        ("TCP", 53),
    }

    agent_egress = _policy_port_matrix(by_name["egresspulse-agent-egress"])
    assert 8080 in agent_egress[("egress", "api")]
    raw_agent_policy = yaml.safe_dump(by_name["egresspulse-agent-egress"])
    assert "0.0.0.0/0" in raw_agent_policy and "169.254.0.0/16" in raw_agent_policy
    public_rule = by_name["egresspulse-agent-egress"]["spec"]["egress"][0]
    assert public_rule["to"][0]["ipBlock"]["cidr"] == "0.0.0.0/0"
    public_ports = {(port["protocol"], port.get("port")) for port in public_rule["ports"]}
    assert ("TCP", 80) in public_ports and ("TCP", 443) in public_ports
    assert ("UDP", None) in public_ports

    metrics_ingress = _policy_port_matrix(by_name["egresspulse-agent-metrics-ingress"])
    assert 9100 in metrics_ingress[("ingress", "prometheus")]
    assert "egresspulse.io/monitoring-access" in yaml.safe_dump(
        by_name["egresspulse-agent-metrics-ingress"]
    )

    api_ingress = _policy_port_matrix(by_name["egresspulse-api-ingress"])
    assert 8080 in api_ingress[("ingress", "agent")]
    assert "egresspulse.io/control-plane-access" in yaml.safe_dump(
        by_name["egresspulse-api-ingress"]
    )

    monitoring_egress = _policy_port_matrix(by_name["egresspulse-monitoring-egress"])
    assert 9100 in monitoring_egress[("egress", "agent")]
    assert {9090, 9093, 3000, 3100} <= monitoring_egress[("egress", "loki")]
    assert 3100 in monitoring_egress[("egress", "promtail")]

    monitoring_ingress = _policy_port_matrix(by_name["egresspulse-monitoring-ingress"])
    assert {9090, 9093, 3000, 3100} <= monitoring_ingress[("ingress", "loki")]


def test_monitoring_manifests_are_non_root_and_pinned() -> None:
    for relative in (
        "deploy/k8s/base/monitoring/prometheus.yaml",
        "deploy/k8s/base/monitoring/alertmanager.yaml",
        "deploy/k8s/base/monitoring/loki.yaml",
    ):
        docs = _load_all(relative)
        workload = [doc for doc in docs if doc["kind"] in {"Deployment", "StatefulSet"}][0]
        pod_spec = workload["spec"]["template"]["spec"]
        assert pod_spec["securityContext"]["runAsNonRoot"] is True
        for container in pod_spec["containers"]:
            assert container["image"].rsplit(":", 1)[-1] != "latest"
            assert container["resources"]["requests"]
            assert container["resources"]["limits"]
            container_security = container["securityContext"]
            assert container_security["allowPrivilegeEscalation"] is False
            assert "ALL" in container_security["capabilities"]["drop"]


def test_kustomize_renders_and_references_resolve() -> None:
    kubectl = shutil.which("kubectl")
    if kubectl is None:
        pytest.skip("kubectl is not installed")

    def render(overlay: str) -> list[dict[str, Any]]:
        result = subprocess.run(
            [kubectl, "kustomize", str(REPO_ROOT / "deploy" / "k8s" / overlay)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return [doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict)]

    for overlay in ("base", "overlays/dev", "overlays/prod"):
        docs = render(overlay)
        kinds = {doc["kind"] for doc in docs}
        assert {"Deployment", "DaemonSet", "Service", "ConfigMap", "NetworkPolicy"} <= kinds
        assert "Secret" not in kinds or overlay != "overlays/prod", (
            "prod must not ship the placeholder Secret"
        )

        configmaps = {
            doc["metadata"]["name"] for doc in docs if doc["kind"] == "ConfigMap"
        }
        service_accounts = {
            doc["metadata"]["name"] for doc in docs if doc["kind"] == "ServiceAccount"
        }
        for doc in docs:
            if doc["kind"] not in {"Deployment", "DaemonSet", "StatefulSet"}:
                continue
            pod_spec = doc["spec"]["template"]["spec"]
            service_account = pod_spec.get("serviceAccountName")
            if service_account is not None:
                assert service_account in service_accounts
            else:
                # Workloads without a dedicated ServiceAccount (Grafana,
                # Alertmanager) must not mount the default API token.
                assert pod_spec.get("automountServiceAccountToken") is False
            for container in pod_spec.get("containers", []) + pod_spec.get("initContainers", []):
                image = container["image"]
                assert not image.endswith(":latest"), f"{doc['metadata']['name']} uses :latest"
                for source in container.get("envFrom", []):
                    if "configMapRef" in source:
                        assert source["configMapRef"]["name"] in configmaps
                for env in container.get("env", []):
                    ref = env.get("valueFrom", {}).get("configMapKeyRef")
                    if ref:
                        assert ref["name"] in configmaps
                    secret_ref = env.get("valueFrom", {}).get("secretKeyRef")
                    if secret_ref:
                        assert secret_ref["name"] == "egresspulse-monitoring-secrets"
            for volume in pod_spec.get("volumes", []):
                if "configMap" in volume:
                    assert volume["configMap"]["name"] in configmaps

    prod_docs = render("overlays/prod")
    prod_names = {
        (doc["kind"], doc["metadata"]["name"])
        for doc in prod_docs
    }
    assert ("DaemonSet", "egresspulse-agent") in prod_names
    assert ("Deployment", "egresspulse-api") in prod_names
    assert ("Deployment", "egresspulse-loki") in prod_names
    assert ("DaemonSet", "egresspulse-promtail") in prod_names
    assert ("Secret", "egresspulse-monitoring-secrets") not in prod_names

    agent = _find_kind(prod_docs, "DaemonSet", "egresspulse-agent")[0]
    assert agent["spec"]["template"]["spec"].get("nodeSelector")


def test_prod_overlay_requires_explicit_secret_provisioning() -> None:
    override = _load("deploy/k8s/overlays/prod/patch-secret-delete.yaml")
    assert override["kind"] == "Secret"
    assert override["metadata"]["name"] == "egresspulse-monitoring-secrets"
    assert override["$patch"] == "delete"
    kustomization_text = (REPO_ROOT / "deploy/k8s/overlays/prod/kustomization.yaml").read_text(
        encoding="utf-8"
    )
    assert "docs/adr/0002-secrets-management.md" in kustomization_text
    assert "kubectl -n egress-pulse create secret generic egresspulse-monitoring-secrets" in (
        kustomization_text
    )

    dev_secret = _load("deploy/k8s/overlays/dev/patch-secret.yaml")
    assert dev_secret["kind"] == "Secret"
    assert dev_secret["metadata"]["name"] == "egresspulse-monitoring-secrets"
    assert dev_secret["stringData"]["grafana-admin-password"]
    base_secret = _load_all("deploy/k8s/base/secret.yaml")[0]
    assert base_secret["stringData"]["grafana-admin-password"] != dev_secret["stringData"][
        "grafana-admin-password"
    ]


# ---------------------------------------------------------------------------
# docker-compose stack
# ---------------------------------------------------------------------------


def test_compose_defines_full_stack_with_existing_bind_sources() -> None:
    compose = _load("docker-compose.yml")
    services = compose["services"]
    assert set(services) == {
        "api",
        "agent",
        "prometheus",
        "alertmanager",
        "grafana",
        "loki",
        "promtail",
    }
    assert services["api"]["build"]["context"] == "."
    assert services["agent"]["image"] == "egress-pulse:local"
    for name in ("api", "agent"):
        service = services[name]
        assert service["healthcheck"]["test"]
        assert service["read_only"] is True
        assert "ALL" in service["cap_drop"]
        assert "no-new-privileges:true" in service["security_opt"]

    # Bind-mount sources must exist in the repository; named volumes are
    # entries in the top-level volumes map.
    named_volumes = set(compose.get("volumes", {}))
    for service in services.values():
        for mount in service.get("volumes", []):
            source = mount.split(":", 1)[0]
            if source in named_volumes:
                continue
            if source.startswith("./"):
                assert (REPO_ROOT / source).exists(), f"missing bind mount source {source}"

    agent_command = " ".join(services["agent"]["command"])
    assert "--profiles ${EGRESSPULSE_PROFILES:-http2-probe,http3-probe,nat64-transition}" in (
        agent_command
    )
    assert services["agent"]["environment"]["EGRESSPULSE_LAB_BRIDGE"] == "${EGRESSPULSE_LAB_BRIDGE:-false}"
    ports = services["agent"]["ports"]
    assert ports == ["9100:9100"]
    assert services["api"]["ports"] == ["8080:8080"]
    assert services["prometheus"]["ports"] == ["9090:9090"]
    assert services["alertmanager"]["ports"] == ["9093:9093"]
    assert services["grafana"]["ports"] == ["3000:3000"]
    assert services["loki"]["ports"] == ["3100:3100"]

    # Compose must mount Grafana provisioning files individually: mounting the
    # whole directories would also load the Kubernetes datasource variant.
    grafana_mounts = services["grafana"]["volumes"]
    assert not any("/etc/grafana/provisioning:" in mount for mount in grafana_mounts)
    assert any(
        mount.startswith("./observability/grafana/provisioning/datasources/datasources.yml:")
        for mount in grafana_mounts
    )


def test_compose_promtail_reads_structured_logs_from_agent_and_api() -> None:
    promtail = _load("observability/loki/promtail-config.yml")
    stage = promtail["scrape_configs"][0]["pipeline_stages"][0]["match"]
    assert stage["selector"] == '{service=~"agent|api"}'
    json_stage = stage["stages"][0]["json"]["expressions"]
    for field in ("level", "logger", "message", "event", "profile", "transport", "timestamp"):
        assert field in json_stage
