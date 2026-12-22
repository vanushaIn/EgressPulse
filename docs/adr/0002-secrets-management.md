# ADR 0002: Secrets management

* **Status:** Accepted
* **Date:** 2026-12-22
* **Deciders:** EgressPulse maintainers

## Context

EgressPulse ships Kubernetes manifests, a Docker Compose stack, Terraform and
Ansible. Several places need credentials or key material:

* the Grafana admin password in the Kubernetes monitoring stack;
* the image pull credentials for a private registry (GHCR) in production;
* the Yandex Cloud IAM/OAuth token and Object Storage static access keys for
  Terraform, including the credentials used by an S3-compatible remote state
  backend;
* the k3s join token generated for VPS + k3s deployments;
* optionally, an Alertmanager webhook URL that embeds a token.

The repository is public by design and reviewed by CI. A committed default
password is convenient for a local demo, but it must not become the production
credential, and a manifest must not silently deploy a known password to a real
cluster. At the same time the base manifests must remain renderable and
apply-able for dev clusters without requiring an external operator.

## Decision

1. **No real secrets in Git.** The repository contains only clearly labelled
   development placeholders, and `.gitignore` excludes the paths where real
   credentials would otherwise land:
   `.env`, `.env.*`, `secrets.env`, `*.pem`, `*.key`, `kubeconfig*`,
   `infra/ansible/inventory.ini`, `infra/ansible/hosts.ini`, `*.tfvars` (except
   `*.tfvars.example`), `*.tfstate*`, `*.tfplan` and `.terraform/`.

2. **Placeholder Secret in the base, removed in production.**
   `deploy/k8s/base/secret.yaml` defines `egresspulse-monitoring-secrets` with
   an obviously non-production value so the base and dev overlays render and
   start without external dependencies. The dev overlay patches it with a
   dev-only password and marks it as such.
   The **prod overlay deletes the Secret** with a `$patch: delete` entry in
   `deploy/k8s/overlays/prod/patch-secret-delete.yaml`. Applying prod without
   provisioning the real Secret first leaves Grafana in
   `CreateContainerConfigError` — a loud, safe failure instead of a silent
   default password. The prod `kustomization.yaml` documents the prerequisite
   and links to this ADR.

3. **Out-of-band provisioning for production.** Operators provision
   `egresspulse-monitoring-secrets` with one of:
   * **External Secrets Operator** — an `ExternalSecret` pointed at a Vault,
     Yandex Lockbox or cloud secret manager;
   * **Sealed Secrets** — a `SealedSecret` committed to Git (encrypted to the
     cluster's controller key);
   * a manual `kubectl -n egress-pulse create secret generic ...` executed by
     a privileged operator and recorded in the change log.

   The chart/manifest points at the Secret by name only; it never embeds the
   provisioning mechanism, so any of the three can be used without changing
   the application manifests.

4. **Workloads consume secrets via references only.** Grafana reads
   `GF_SECURITY_ADMIN_PASSWORD` from `secretKeyRef`; the application
   ServiceAccount has no mounted API token
   (`automountServiceAccountToken: false`) and no RBAC bindings. Pods run
   non-root with read-only root filesystems and dropped capabilities.

5. **Terraform state and credentials.**
   * `terraform.tfvars`, state files and plans are git-ignored.
   * The `yandex` provider takes its token from `YC_TOKEN` / the `yc` CLI
     profile; `yc_token` is a sensitive variable and should not be written to
     tfvars in shared environments.
   * Remote state on Yandex Object Storage is documented as a commented
     `backend "s3"` block in `versions.tf`. Enabling it requires a dedicated
     bucket, server-side encryption, versioning and a static key with access
     restricted to that bucket. Access/secret keys are read from
     `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` in the environment, never
     from the repository.
   * Bucket static keys are marked `sensitive = true` in `outputs.tf`.

6. **VPS + k3s bootstrap.** The k3s join token is generated with
   `random_password` and passed through instance `user-data`. This is
   acceptable for a skeleton because user-data is delivered over the instance
   metadata service, but it is documented as a limitation: the token is also
   present in Terraform state, so remote state must be encrypted and metadata
   access restricted. For stricter environments the token should be delivered
   by a configuration management system after boot.

7. **Log and diagnostics hygiene.** Transport launch commands are passed
   through `redact`/`redact_args` before logging or error reporting so
   credentials embedded in arguments or environment values are replaced with
   `***`. Structured logs ship to Loki with a short retention (7 days in
   compose, 72 hours in the base Kubernetes stack).

8. **Rotation.** Rotating the Grafana password means updating the external
   secret (or re-creating the Kubernetes Secret) and restarting Grafana.
   Object Storage keys and the k3s token are rotated by re-running Terraform
   with the affected resource tainted (`terraform apply -replace=...`). The
   runbook contains the exact commands.

## Consequences

**Positive**

* A fresh clone contains no usable production credential.
* Forgetting to provision the prod Secret fails visibly at pod start, and the
  prod overlay cannot accidentally ship the development password.
* The repository stays compatible with the two most common GitOps secret
  flows (External Secrets Operator, Sealed Secrets) without committing to
  either.
* Terraform state and variable files have less chance of being committed.

**Negative / trade-offs**

* Applying the prod overlay requires an extra step and a secret-management
  component (or a manual `kubectl create secret`). This is intentional.
* The base/dev placeholder is a known value; it must never be used outside
  local development, and the dev overlay password is not secret.
* The k3s join token in user-data and Terraform state is a residual risk that
  is mitigated by encrypted remote state and restricted metadata access rather
  than eliminated.
* There is no automatic rotation; rotation is a documented manual procedure.

## Alternatives considered

* **Commit an encrypted Secret (Sealed Secrets / SOPS) in the base.**
  Rejected: it would bind the repository to one controller and one cluster
  key, and dev clusters without the controller could not render the base.
* **Generate a random password at deploy time with Helm `randAlphaNum`.**
  Rejected: every render changes the password, and EgressPulse uses plain
  Kustomize without a Helm release lifecycle.
* **Keep the placeholder in prod and rely on process discipline.** Rejected:
  a known default admin password on a production monitoring UI is exactly the
  kind of finding that fails an audit.
* **Store Terraform state in Git.** Rejected: state contains the generated
  k3s token and storage keys.

## References

* `deploy/k8s/base/secret.yaml`, `deploy/k8s/overlays/dev/patch-secret.yaml`,
  `deploy/k8s/overlays/prod/patch-secret-delete.yaml`
* `deploy/k8s/overlays/prod/kustomization.yaml` — provisioning prerequisite
* `infra/terraform/versions.tf` — remote state backend notes
* `infra/terraform/README.md` — remote state setup steps
* `.gitignore` — secret and state exclusions
* [RUNBOOK.md](../../RUNBOOK.md#secret-rotation-and-provisioning)
