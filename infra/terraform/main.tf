# EgressPulse Yandex Cloud skeleton: VPC, subnet, security group, managed
# Kubernetes (or VPS + k3s), and an Object Storage bucket for artifacts and
# Terraform state.
#
# Everything is optional via variables; `terraform plan` with the example
# tfvars produces a working dev environment.

locals {
  name_prefix = "${var.project_name}-${var.environment}"
  vps_count   = var.enable_managed_k8s ? 0 : var.vps_count

  # Deterministic private addresses for the k3s cluster. The first node is the
  # server; agents join https://<server-private-ip>:6443.
  vps_private_ips = [for index in range(local.vps_count) : cidrhost(var.subnet_cidr, 10 + index)]
  k3s_server_ip   = cidrhost(var.subnet_cidr, 10)
  k3s_public_ip   = local.vps_count > 0 ? yandex_vpc_address.k3s[0].external_ipv4_address[0].address : ""
}

# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

resource "yandex_vpc_network" "this" {
  name        = local.name_prefix
  description = "EgressPulse network: synthetic probes and monitoring."
}

resource "yandex_vpc_subnet" "this" {
  name           = "${local.name_prefix}-${var.zone}"
  zone           = var.zone
  network_id     = yandex_vpc_network.this.id
  v4_cidr_blocks = [var.subnet_cidr]
}

resource "yandex_vpc_security_group" "this" {
  name        = "${local.name_prefix}-sg"
  description = "Admin access for SSH, Kubernetes API and monitoring; unrestricted egress for probes."
  network_id  = yandex_vpc_network.this.id

  ingress {
    description = "SSH from admin networks"
    protocol    = "TCP"
    port        = 22
    cidr_blocks = var.admin_cidrs
  }

  ingress {
    description = "Kubernetes API (k3s) from admin networks"
    protocol    = "TCP"
    port        = 6443
    cidr_blocks = var.admin_cidrs
  }

  ingress {
    description = "NodePort range for API, Grafana, Prometheus and Alertmanager"
    protocol    = "TCP"
    from_port   = 30000
    to_port     = 32767
    cidr_blocks = var.admin_cidrs
  }

  ingress {
    description = "Intra-subnet traffic between Kubernetes components"
    protocol    = "ANY"
    cidr_blocks = [var.subnet_cidr]
  }

  ingress {
    description = "Yandex Cloud load balancer health checks"
    protocol    = "TCP"
    from_port   = 30000
    to_port     = 32767
    cidr_blocks = ["198.18.235.0/24", "198.18.248.0/24"]
  }

  ingress {
    description = "Agent metrics endpoint for direct scrapes"
    protocol    = "TCP"
    port        = 9100
    cidr_blocks = var.admin_cidrs
  }

  egress {
    description = "Probes, transport sessions, image pulls and package updates"
    protocol    = "ANY"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

# ---------------------------------------------------------------------------
# Managed Kubernetes
# ---------------------------------------------------------------------------

resource "yandex_iam_service_account" "k8s" {
  count = var.enable_managed_k8s ? 1 : 0
  name  = "${local.name_prefix}-k8s"
}

resource "yandex_iam_service_account" "k8s_nodes" {
  count = var.enable_managed_k8s ? 1 : 0
  name  = "${local.name_prefix}-k8s-nodes"
}

resource "yandex_resourcemanager_folder_iam_member" "k8s_agent" {
  count     = var.enable_managed_k8s ? 1 : 0
  folder_id = var.folder_id
  role      = "k8s.clusters.agent"
  member    = "serviceAccount:${yandex_iam_service_account.k8s[0].id}"
}

resource "yandex_resourcemanager_folder_iam_member" "k8s_vpc" {
  count     = var.enable_managed_k8s ? 1 : 0
  folder_id = var.folder_id
  role      = "vpc.publicAdmin"
  member    = "serviceAccount:${yandex_iam_service_account.k8s[0].id}"
}

resource "yandex_resourcemanager_folder_iam_member" "k8s_lb" {
  count     = var.enable_managed_k8s ? 1 : 0
  folder_id = var.folder_id
  role      = "load-balancer.admin"
  member    = "serviceAccount:${yandex_iam_service_account.k8s[0].id}"
}

resource "yandex_resourcemanager_folder_iam_member" "k8s_nodes_puller" {
  count     = var.enable_managed_k8s ? 1 : 0
  folder_id = var.folder_id
  role      = "container-registry.images.puller"
  member    = "serviceAccount:${yandex_iam_service_account.k8s_nodes[0].id}"
}

resource "yandex_resourcemanager_folder_iam_member" "k8s_nodes_logging" {
  count     = var.enable_managed_k8s ? 1 : 0
  folder_id = var.folder_id
  role      = "logging.writer"
  member    = "serviceAccount:${yandex_iam_service_account.k8s_nodes[0].id}"
}

resource "yandex_kubernetes_cluster" "this" {
  count = var.enable_managed_k8s ? 1 : 0

  name        = local.name_prefix
  description = "EgressPulse managed Kubernetes cluster"
  network_id  = yandex_vpc_network.this.id

  release_channel         = "STABLE"
  network_policy_provider = "CALICO"

  master {
    zonal {
      zone      = var.zone
      subnet_id = yandex_vpc_subnet.this.id
    }
    public_ip          = true
    security_group_ids = [yandex_vpc_security_group.this.id]
  }

  service_account_id      = yandex_iam_service_account.k8s[0].id
  node_service_account_id = yandex_iam_service_account.k8s_nodes[0].id

  depends_on = [
    yandex_resourcemanager_folder_iam_member.k8s_agent,
    yandex_resourcemanager_folder_iam_member.k8s_vpc,
    yandex_resourcemanager_folder_iam_member.k8s_lb,
    yandex_resourcemanager_folder_iam_member.k8s_nodes_puller,
  ]
}

resource "yandex_kubernetes_node_group" "workers" {
  count = var.enable_managed_k8s ? 1 : 0

  cluster_id = yandex_kubernetes_cluster.this[0].id
  name       = "${local.name_prefix}-workers"
  version    = var.k8s_version

  instance_template {
    platform_id = "standard-v3"

    resources {
      cores         = var.node_cores
      memory        = var.node_memory_gb
      core_fraction = 50
    }

    boot_disk {
      type_id = "network-ssd"
      size    = var.node_disk_gb
    }

    network_interface {
      subnet_ids         = [yandex_vpc_subnet.this.id]
      nat                = true
      security_group_ids = [yandex_vpc_security_group.this.id]
    }

    container_runtime {
      type = "containerd"
    }

    scheduling_policy {
      preemptible = false
    }

    metadata = {
      ssh-keys = var.ssh_public_key == "" ? "" : "egress:${var.ssh_public_key}"
    }
  }

  scale_policy {
    fixed_scale {
      size = var.node_count
    }
  }

  allocation_policy {
    location {
      zone = var.zone
    }
  }
}

# ---------------------------------------------------------------------------
# VPS + k3s alternative (used when enable_managed_k8s = false)
# ---------------------------------------------------------------------------

resource "random_password" "k3s" {
  count   = local.vps_count > 0 ? 1 : 0
  length  = 40
  special = false
}

# Reserved static public IP for the k3s server: a stable address for the API
# endpoint (and a stable probe egress address, useful for allowlisting).
resource "yandex_vpc_address" "k3s" {
  count = local.vps_count > 0 ? 1 : 0
  name  = "${local.name_prefix}-k3s"

  external_ipv4_address {
    zone_id = var.zone
  }
}

data "yandex_compute_image" "ubuntu" {
  count  = local.vps_count > 0 ? 1 : 0
  family = var.vps_image_family
}

resource "yandex_compute_instance" "vps" {
  count = local.vps_count

  name        = format("%s-%02d", local.name_prefix, count.index + 1)
  platform_id = "standard-v3"
  zone        = var.zone

  resources {
    cores         = var.vps_cores
    memory        = var.vps_memory_gb
    core_fraction = 50
  }

  boot_disk {
    initialize_params {
      image_id = data.yandex_compute_image.ubuntu[0].id
      type     = "network-ssd"
      size     = var.vps_disk_gb
    }
  }

  network_interface {
    subnet_id          = yandex_vpc_subnet.this.id
    nat                = true
    nat_ip_address     = count.index == 0 ? yandex_vpc_address.k3s[0].external_ipv4_address[0].address : null
    ip_address         = local.vps_private_ips[count.index]
    security_group_ids = [yandex_vpc_security_group.this.id]
  }

  metadata = {
    ssh-keys = var.ssh_public_key == "" ? "" : "egress:${var.ssh_public_key}"
    user-data = templatefile("${path.module}/cloud-init.yaml.tftpl", {
      k3s_role    = count.index == 0 ? "server" : "agent"
      k3s_url     = count.index == 0 ? "" : "https://${local.k3s_server_ip}:6443"
      k3s_token   = random_password.k3s[0].result
      k3s_channel = var.k3s_channel
      k3s_tls_san = local.k3s_public_ip
    })
  }

  depends_on = [yandex_vpc_subnet.this]
}

# ---------------------------------------------------------------------------
# Object Storage (S3 compatible) for artifacts and Terraform state
# ---------------------------------------------------------------------------

resource "random_id" "bucket" {
  count       = var.create_bucket ? 1 : 0
  byte_length = 4
}

resource "yandex_iam_service_account" "s3" {
  count = var.create_bucket ? 1 : 0
  name  = "${local.name_prefix}-s3"
}

resource "yandex_resourcemanager_folder_iam_member" "s3_admin" {
  count     = var.create_bucket ? 1 : 0
  folder_id = var.folder_id
  role      = "storage.admin"
  member    = "serviceAccount:${yandex_iam_service_account.s3[0].id}"
}

resource "yandex_iam_service_account_static_access_key" "s3" {
  count              = var.create_bucket ? 1 : 0
  service_account_id = yandex_iam_service_account.s3[0].id
  description        = "EgressPulse artifact and Terraform state bucket"
}

resource "yandex_storage_bucket" "artifacts" {
  count      = var.create_bucket ? 1 : 0
  bucket     = "${var.bucket_prefix}-${random_id.bucket[0].hex}"
  folder_id  = var.folder_id
  access_key = yandex_iam_service_account_static_access_key.s3[0].access_key
  secret_key = yandex_iam_service_account_static_access_key.s3[0].secret_key

  versioning {
    enabled = true
  }

  server_side_encryption_configuration {
    rule {
      apply_server_side_encryption_by_default {
        sse_algorithm = "AES256"
      }
    }
  }

  lifecycle_rule {
    id      = "expire-old-artifacts"
    enabled = true
    expiration {
      days = 90
    }
  }

  depends_on = [yandex_resourcemanager_folder_iam_member.s3_admin]
}
