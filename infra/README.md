# Infrastructure

Two provisioning paths are provided; both are skeletons meant to be reviewed
and adapted to the target account and network:

* **Terraform (`infra/terraform`)** — Yandex Cloud VPC, subnet, security group,
  managed Kubernetes cluster with a worker node group (or VPS nodes with k3s
  via cloud-init), and an Object Storage bucket with a static access key.
  See `infra/terraform/README.md`.
* **Ansible (`infra/ansible`)** — installs a single-node k3s cluster on an
  existing Ubuntu/Debian host and applies the kustomize overlay.

Cost estimates and traffic math live in `infra/COSTS.md`.

The Kubernetes workloads themselves are defined once in `deploy/k8s` and are
applied with kustomize (`kubectl apply -k deploy/k8s/overlays/prod`).
