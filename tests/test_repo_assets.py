"""Repository-level checks: docs, Makefile, CI/CD, Dockerfile, IaC, packaging."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

REQUIRED_DOCS = {
    "README.md",
    "ARCHITECTURE.md",
    "RUNBOOK.md",
    "docs/adr/0001-h2-vs-h3.md",
    "docs/adr/0002-secrets-management.md",
    "docs/adr/0003-egress-networkpolicy.md",
    "docs/INTERVIEW.md",
}


def _text(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def _yaml(relative: str) -> Any:
    return yaml.safe_load(_text(relative))


def _markdown_files() -> list[Path]:
    return sorted(REPO_ROOT.rglob("*.md"))


def _strip_code_fences(text: str) -> str:
    lines: list[str] = []
    fenced = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            lines.append(line)
    return "\n".join(lines)


def _slugify(heading: str) -> str:
    text = heading.strip().lower()
    text = re.sub(r"[^\w\s-]", "", text)
    return re.sub(r"\s+", "-", text.strip())


def _anchors(path: Path) -> set[str]:
    anchors: set[str] = set()
    for line in _strip_code_fences(path.read_text(encoding="utf-8")).splitlines():
        match = re.match(r"^(#{1,6})\s+(.*)$", line)
        if match:
            anchors.add(_slugify(match.group(2)))
    return anchors


# ---------------------------------------------------------------------------
# Documentation
# ---------------------------------------------------------------------------


def test_required_documents_exist_and_are_substantive() -> None:
    for relative in sorted(REQUIRED_DOCS):
        path = REPO_ROOT / relative
        assert path.is_file(), f"missing {relative}"
        content = path.read_text(encoding="utf-8")
        minimum = 3000 if relative == "README.md" else 1500
        assert len(content) >= minimum, f"{relative} looks too short ({len(content)} chars)"
        assert content.startswith("# "), f"{relative} should start with a title"


def test_markdown_local_links_and_anchors_resolve() -> None:
    link_pattern = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")
    for path in _markdown_files():
        text = _strip_code_fences(path.read_text(encoding="utf-8"))
        for target in link_pattern.findall(text):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            relative = path.relative_to(REPO_ROOT).as_posix()
            path_part, _, anchor = target.partition("#")
            destination = (path.parent / path_part).resolve() if path_part else path.resolve()
            assert destination.exists(), f"{relative}: broken link {target!r}"
            if anchor and destination.suffix == ".md":
                available = _anchors(destination)
                assert anchor in available, (
                    f"{relative}: anchor #{anchor} not found in {destination.name}"
                )


def test_every_alert_runbook_link_points_at_a_runbook_section() -> None:
    runbook_anchors = _anchors(REPO_ROOT / "RUNBOOK.md")
    alerts = _yaml("observability/prometheus/alerts.yml")
    for group in alerts["groups"]:
        for rule in group["rules"]:
            runbook = rule["annotations"]["runbook"]
            file_part, _, anchor = runbook.partition("#")
            assert file_part == "docs/RUNBOOK.md"
            assert anchor in runbook_anchors, f"{rule['alert']}: missing RUNBOOK section #{anchor}"

    assert {"probe-failure-rate", "throughput-degradation", "http3-fallback"} <= runbook_anchors


def test_readme_documents_presets_metrics_and_workflow() -> None:
    readme = _text("README.md")
    for token in (
        "http2-probe",
        "http3-probe",
        "nat64-transition",
        "--masque --h2",
        "--gool --nat64 GB",
        "egresspulse_probe_rtt_ms",
        "egresspulse_tls_handshake_ms",
        "egresspulse_upload_mbps",
        "egresspulse_download_mbps",
        "egresspulse_probe_success",
        "egresspulse_h2_h3_fallback_total",
        "make demo",
        "docker compose up",
        "docs/adr/0001-h2-vs-h3.md",
        "docs/adr/0002-secrets-management.md",
        "docs/adr/0003-egress-networkpolicy.md",
        "docs/INTERVIEW.md",
    ):
        assert token in readme, f"README is missing {token!r}"
    assert "make demo" in readme and "scripts/demo.py" in readme


def test_architecture_has_diagrams_and_security_section() -> None:
    architecture = _text("ARCHITECTURE.md")
    assert architecture.count("```mermaid") >= 3
    assert "sequenceDiagram" in architecture
    assert "stateDiagram-v2" in architecture
    assert "single-writer" in architecture.lower()
    assert "docs/adr/0003-egress-networkpolicy.md" in architecture


def test_adrs_follow_the_same_structure() -> None:
    for relative in sorted(REQUIRED_DOCS):
        if not relative.startswith("docs/adr/"):
            continue
        content = _text(relative)
        for heading in ("## Context", "## Decision", "## Consequences", "## Alternatives considered"):
            assert heading in content, f"{relative} is missing {heading}"
        assert "Status:" in content


def test_interview_matrix_covers_the_delivery_areas() -> None:
    interview = _text("docs/INTERVIEW.md")
    rows = [line for line in interview.splitlines() if line.startswith("| ") and "**" in line]
    assert len(rows) >= 12
    for topic in (
        "Python engineering",
        "Observability",
        "Kubernetes",
        "CI/CD",
        "Infrastructure as Code",
        "Security engineering",
        "Cost awareness",
    ):
        assert topic in interview, f"competency matrix is missing {topic!r}"


# ---------------------------------------------------------------------------
# Makefile and scripts
# ---------------------------------------------------------------------------


def _make_targets(makefile: str) -> dict[str, str]:
    """Return ``{target: recipe}`` for every explicit make target."""
    targets: dict[str, str] = {}
    current: str | None = None
    for line in makefile.splitlines():
        match = re.match(r"^([A-Za-z0-9_.-]+):(?:\s|$)", line)
        if match and not line.startswith("\t"):
            current = match.group(1)
            targets[current] = ""
        elif current is not None and line.startswith("\t"):
            targets[current] += line.strip() + "\n"
        elif not line.startswith("\t") and line.strip():
            current = None
    return targets


def test_makefile_exposes_documented_targets() -> None:
    makefile = _text("Makefile")
    targets = _make_targets(makefile)
    required = {
        "help",
        "install",
        "test",
        "lint",
        "typecheck",
        "terminology",
        "check",
        "demo",
        "api",
        "profiles",
        "render",
        "kubeconform",
        "promtool",
        "sync-observability",
        "compose-up",
        "compose-down",
        "docker-build",
        "terraform-fmt",
        "terraform-validate",
        "clean",
    }
    assert required <= set(targets), f"missing targets: {sorted(required - set(targets))}"
    assert targets["demo"].strip().endswith("scripts/demo.py")
    assert "pytest" in targets["test"]
    assert "ruff" in targets["lint"]
    assert "mypy" in targets["typecheck"]
    assert "check_terminology.py" in targets["terminology"]
    check_line = re.search(r"^check:\s*(.*)$", makefile, flags=re.MULTILINE)
    assert check_line is not None
    prerequisites = check_line.group(1).split("##", 1)[0].split()
    assert prerequisites == ["lint", "typecheck", "terminology", "test"]
    assert "kustomize deploy/k8s/overlays/prod" in targets["render"]
    for name in ("help", "test", "lint", "typecheck", "terminology", "demo", "render", "clean"):
        assert targets[name].strip(), f"target {name} has no recipe"
    phony = re.search(r"^\.PHONY:(.*)$", makefile, flags=re.MULTILINE)
    assert phony is not None
    assert {"demo", "check", "sync-observability"} <= set(phony.group(1).split())


def test_sync_observability_target_copies_every_generated_config() -> None:
    targets = _make_targets(_text("Makefile"))
    recipe = targets["sync-observability"]
    kustomization = _yaml("deploy/k8s/base/kustomization.yaml")
    generated: set[str] = set()
    for generator in kustomization["configMapGenerator"]:
        for entry in generator["files"]:
            generated.add(entry if isinstance(entry, str) else entry["path"])
    for relative in generated:
        assert f"deploy/k8s/base/{relative}" in recipe, f"sync-observability misses {relative}"
    canonical = {
        "observability/prometheus/prometheus-k8s.yml",
        "observability/prometheus/alerts.yml",
        "observability/alertmanager/alertmanager.yml",
        "observability/grafana/provisioning/datasources/datasources-k8s.yml",
        "observability/grafana/provisioning/dashboards/dashboards.yml",
        "observability/grafana/dashboards/egresspulse-overview.json",
        "observability/loki/loki-config-k8s.yml",
        "observability/loki/promtail-config-k8s.yml",
    }
    for source in canonical:
        assert f"cp {source} " in recipe, f"sync-observability misses {source}"


def test_demo_script_runs_offline_and_prints_valid_metrics() -> None:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "demo.py"), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    text = result.stdout
    assert text.endswith("\n")
    for metric in (
        "egresspulse_probe_rtt_ms",
        "egresspulse_tls_handshake_ms",
        "egresspulse_upload_mbps",
        "egresspulse_download_mbps",
        "egresspulse_probe_success",
        "egresspulse_h2_h3_fallback_total",
    ):
        assert f"# TYPE {metric} " in text
        assert f"# HELP {metric} " in text
    assert 'egresspulse_probe_success{profile="http3-probe",target="127.0.0.1",transport="direct"} 1' in text
    assert 'egresspulse_build_info{version="1.0.0"} 1' in text
    # Every sample line must be parseable: metric name, optional labels, value.
    for line in text.splitlines():
        if line.startswith("#"):
            assert line.split()[0] in {"#", "#HELP"} or line.startswith(("# HELP ", "# TYPE "))
            continue
        assert re.match(r"^egresspulse_[a-z0-9_]+(\{[^}]*\})? \S+$", line), line


# ---------------------------------------------------------------------------
# CI/CD and container build
# ---------------------------------------------------------------------------


def _workflow(relative: str) -> dict[str, Any]:
    data = _yaml(relative)
    assert isinstance(data, dict)
    return data


def _workflow_text(workflow: dict[str, Any]) -> str:
    return yaml.safe_dump(workflow, sort_keys=True)


def test_ci_workflow_runs_all_quality_gates() -> None:
    ci = _workflow(".github/workflows/ci.yml")
    triggers = ci.get("on", ci.get(True))
    assert "pull_request" in triggers
    assert "push" in triggers
    assert set(ci["jobs"]) == {"lint", "test", "manifests", "terraform", "docker"}
    assert ci["permissions"] == {"contents": "read"}

    text = _workflow_text(ci)
    for snippet in (
        "ruff check",
        "mypy egresspulse",
        "scripts/check_terminology.py",
        "pytest",
        "kubectl kustomize",
        "kubeconform",
        "promtool",
        "terraform fmt -check -recursive",
        "terraform validate",
        "aquasecurity/trivy-action",
        "ghcr.io",
    ):
        assert snippet in text, f"ci.yml does not mention {snippet!r}"

    matrix = ci["jobs"]["test"]["strategy"]["matrix"]["python-version"]
    assert matrix == ["3.11", "3.12", "3.13"]

    docker_job = ci["jobs"]["docker"]
    assert "lint" in docker_job["needs"]
    assert "test" in docker_job["needs"]
    assert "manifests" in docker_job["needs"]
    assert "terraform" in docker_job["needs"]
    push_steps = [
        step
        for step in docker_job["steps"]
        if "Push image to GHCR" in step.get("name", "")
    ]
    assert push_steps
    assert "refs/tags/v" in push_steps[0]["if"]


def test_cd_workflow_validates_and_dry_runs_before_applying() -> None:
    cd = _workflow(".github/workflows/cd.yml")
    assert set(cd["jobs"]) == {"validate", "dry-run"}
    assert cd["permissions"] == {"contents": "read"}
    text = _workflow_text(cd)
    assert "kubectl kustomize" in text
    assert "kubeconform" in text
    assert "dry-run=server" in text
    assert "kubectl apply --server-side -f" in text
    assert "dry_run == 'false'" in text


def test_dockerfile_is_multi_stage_and_non_root() -> None:
    dockerfile = _text("Dockerfile")
    from_lines = [line.strip() for line in dockerfile.splitlines() if line.strip().startswith("FROM ")]
    assert len(from_lines) >= 2
    assert any(" AS builder" in line for line in from_lines)
    assert any(" AS runtime" in line for line in from_lines)
    for line in from_lines:
        image = line.split()[1]
        assert not image.endswith(":latest"), f"unpinned base image {image}"

    runtime_stage = dockerfile.rsplit("FROM ", 1)[-1]
    assert "USER 10001:10001" in runtime_stage
    assert "USER root" not in dockerfile
    assert "COPY --from=builder /opt/venv /opt/venv" in runtime_stage
    assert "EXPOSE 9100 8080" in runtime_stage

    dockerignore = _text(".dockerignore")
    for pattern in ("tests", ".git", ".github", "infra", "data"):
        assert pattern in dockerignore


def test_gitignore_excludes_secrets_and_state_and_keeps_packaging_spec() -> None:
    gitignore = _text(".gitignore")
    for pattern in (
        ".env",
        "*.pem",
        "*.key",
        "kubeconfig",
        ".terraform/",
        "*.tfstate",
        "*.tfvars",
        "!*.tfvars.example",
        "infra/ansible/inventory.ini",
        "*.spec",
        "!packaging/*.spec",
    ):
        assert pattern in gitignore, f".gitignore is missing {pattern!r}"


# ---------------------------------------------------------------------------
# Infrastructure as code and packaging
# ---------------------------------------------------------------------------


def test_terraform_skeleton_declares_required_resources_and_outputs() -> None:
    main_tf = _text("infra/terraform/main.tf")
    for resource in (
        'resource "yandex_vpc_network"',
        'resource "yandex_vpc_subnet"',
        'resource "yandex_vpc_security_group"',
        'resource "yandex_kubernetes_cluster"',
        'resource "yandex_kubernetes_node_group"',
        'resource "yandex_compute_instance"',
        'resource "yandex_storage_bucket"',
        '"vpc.publicAdmin"',
        'network_policy_provider = "CALICO"',
    ):
        assert resource in main_tf, f"main.tf is missing {resource}"
    assert main_tf.count("{") == main_tf.count("}")

    versions_tf = _text("infra/terraform/versions.tf")
    assert 'required_version = ">= 1.6.0"' in versions_tf
    assert 'source  = "yandex-cloud/yandex"' in versions_tf
    assert 'backend "s3"' in versions_tf
    assert "storage.yandexcloud.net" in versions_tf

    variables_tf = _text("infra/terraform/variables.tf")
    for variable in ("cloud_id", "folder_id", "admin_cidrs", "enable_managed_k8s", "create_bucket"):
        assert f'variable "{variable}"' in variables_tf

    outputs_tf = _text("infra/terraform/outputs.tf")
    for output in (
        "network_id",
        "subnet_id",
        "security_group_id",
        "k8s_cluster_id",
        "kubeconfig_command",
        "vps_public_ips",
        "bucket_name",
    ):
        assert f'output "{output}"' in outputs_tf
    assert outputs_tf.count("{") == outputs_tf.count("}")

    cloud_init = _text("infra/terraform/cloud-init.yaml.tftpl")
    assert k3s_install_count(cloud_init) == 2
    assert "k3s_token" in cloud_init
    assert "k3s_role" in cloud_init

    tfvars_example = _text("infra/terraform/terraform.tfvars.example")
    assert "cloud_id" in tfvars_example and "admin_cidrs" in tfvars_example
    assert "enable_managed_k8s" in tfvars_example


def k3s_install_count(cloud_init: str) -> int:
    return cloud_init.count("https://get.k3s.io")


def test_terraform_readme_covers_remote_state_and_k3s() -> None:
    readme = _text("infra/terraform/README.md")
    assert "Remote state" in readme
    assert "init -migrate-state" in readme
    assert "VPS + k3s" in readme
    costs = _text("infra/COSTS.md")
    assert "₽" in costs and "GiB" in costs


def test_ansible_playbook_installs_k3s_and_applies_overlay() -> None:
    playbook = _yaml("infra/ansible/playbook.yml")
    assert isinstance(playbook, list) and len(playbook) == 1
    play = playbook[0]
    assert play["hosts"] == "egress"
    tasks = play["tasks"]
    assert len(tasks) >= 8
    blob = yaml.safe_dump(play, sort_keys=True)
    assert "get.k3s.io" in blob
    assert "kubectl apply -k" in blob
    assert "deploy/k8s/overlays/prod" in blob

    config = _text("infra/ansible/ansible.cfg")
    assert "inventory = inventory.ini" in config
    inventory = _text("infra/ansible/inventory.example.ini")
    assert "ansible_host" in inventory


def test_pyinstaller_spec_builds_the_agent_executable() -> None:
    spec = _text("packaging/egresspulse-agent.spec")
    assert 'name="EgressPulseAgent"' in spec
    assert "agent_entry.py" in spec
    assert '"fastapi"' in spec and '"uvicorn"' in spec
    assert "console=True" in spec

    entry = _text("packaging/agent_entry.py")
    assert "from egresspulse.agent import main" in entry
