# EgressPulse developer entry points.
#
#   make demo            # offline probe cycle + /metrics scrape, no network needed
#   make check           # lint + typecheck + terminology + tests
#   make render          # render Kubernetes overlays into dist/
#   make sync-observability  # copy canonical observability configs into k8s ConfigMap inputs

SHELL := /bin/sh
PYTHON ?= python
KUBECTL ?= kubectl
COMPOSE ?= docker compose
IMAGE ?= egress-pulse:local
KUBECONFORM ?= ghcr.io/yannh/kubeconform:v0.6.7
PROMETHEUS_IMAGE ?= prom/prometheus:v2.54.1

.DEFAULT_GOAL := help
.PHONY: help install test lint typecheck terminology check demo api profiles render kubeconform promtool sync-observability compose-up compose-down compose-logs docker-build terraform-fmt terraform-validate clean

help: ## Show this help
	@grep -E '^[a-zA-Z0-9_.-]+:.*?## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2}'

install: ## Install runtime and development dependencies
	$(PYTHON) -m pip install -r requirements-dev.txt

test: ## Run the test suite
	PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8 $(PYTHON) -m pytest

lint: ## Run ruff
	$(PYTHON) -m ruff check .

typecheck: ## Run mypy over the package
	$(PYTHON) -m mypy egresspulse

terminology: ## Verify legacy terminology is absent from the repository
	$(PYTHON) scripts/check_terminology.py

check: lint typecheck terminology test ## Run every local quality gate

demo: ## Offline probe cycle + /metrics scrape against a loopback origin
	PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8 $(PYTHON) scripts/demo.py

api: ## Run the control plane locally
	$(PYTHON) -m egresspulse api --host 127.0.0.1 --port 8080 --profiles-path data/profiles.json

profiles: ## List the built-in probe presets
	$(PYTHON) -m egresspulse profiles

render: ## Render Kubernetes overlays into dist/
	mkdir -p dist
	$(KUBECTL) kustomize deploy/k8s/base > dist/base.yaml
	$(KUBECTL) kustomize deploy/k8s/overlays/dev > dist/dev.yaml
	$(KUBECTL) kustomize deploy/k8s/overlays/prod > dist/prod.yaml

kubeconform: render ## Validate rendered manifests with kubeconform (Docker)
	for manifest in dist/base.yaml dist/dev.yaml dist/prod.yaml; do \
		docker run --rm -i $(KUBECONFORM) -strict -summary -kubernetes-version 1.32.0 - < $$manifest || exit 1; \
	done

promtool: ## Validate Prometheus configs and alert rules (Docker)
	docker run --rm -v "$(CURDIR)/observability/prometheus:/etc/prometheus:ro" \
		--entrypoint promtool $(PROMETHEUS_IMAGE) check rules /etc/prometheus/alerts.yml
	docker run --rm -v "$(CURDIR)/observability/prometheus:/etc/prometheus:ro" \
		--entrypoint promtool $(PROMETHEUS_IMAGE) check config /etc/prometheus/prometheus.yml
	docker run --rm -v "$(CURDIR)/observability/prometheus:/etc/prometheus:ro" \
		--entrypoint promtool $(PROMETHEUS_IMAGE) check config /etc/prometheus/prometheus-k8s.yml

sync-observability: ## Copy canonical observability configs into deploy/k8s ConfigMap inputs
	cp observability/prometheus/prometheus-k8s.yml deploy/k8s/base/monitoring/config/prometheus.yml
	cp observability/prometheus/alerts.yml deploy/k8s/base/monitoring/config/alerts.yml
	cp observability/alertmanager/alertmanager.yml deploy/k8s/base/monitoring/config/alertmanager.yml
	cp observability/grafana/provisioning/datasources/datasources-k8s.yml deploy/k8s/base/monitoring/config/grafana-datasources.yml
	cp observability/grafana/provisioning/dashboards/dashboards.yml deploy/k8s/base/monitoring/config/grafana-dashboards.yml
	cp observability/grafana/dashboards/egresspulse-overview.json deploy/k8s/base/monitoring/config/grafana-dashboard.json
	cp observability/loki/loki-config-k8s.yml deploy/k8s/base/monitoring/config/loki-config.yml
	cp observability/loki/promtail-config-k8s.yml deploy/k8s/base/monitoring/config/promtail-config.yml

compose-up: ## Build and start the local stack (API, agent, monitoring)
	$(COMPOSE) up -d --build

compose-down: ## Stop the local stack and remove its volumes
	$(COMPOSE) down -v

compose-logs: ## Follow logs from the local stack
	$(COMPOSE) logs -f --tail=100

docker-build: ## Build the container image
	docker build -t $(IMAGE) --build-arg VERSION=1.0.0 .

terraform-fmt: ## Check Terraform formatting
	terraform fmt -check -recursive infra/terraform

terraform-validate: ## Validate Terraform (no backend, no providers needed for fmt)
	cd infra/terraform && terraform init -backend=false -input=false && terraform validate -no-color

clean: ## Remove build, cache and rendered artifacts
	rm -rf dist build .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
