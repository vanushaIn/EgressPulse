variable "project_name" {
  description = "Resource name prefix."
  type        = string
  default     = "egress-pulse"
}

variable "environment" {
  description = "Environment suffix (dev, staging, prod)."
  type        = string
  default     = "dev"
}

variable "yc_token" {
  description = "Yandex Cloud OAuth or IAM token. Prefer the YC_TOKEN environment variable in CI."
  type        = string
  sensitive   = true
  default     = null
}

variable "cloud_id" {
  description = "Yandex Cloud ID."
  type        = string
}

variable "folder_id" {
  description = "Yandex Cloud folder ID."
  type        = string
}

variable "zone" {
  description = "Availability zone for the subnet and compute resources."
  type        = string
  default     = "ru-central1-a"
}

variable "network_cidr" {
  description = "CIDR of the VPC network (informational; subnets carry the CIDRs)."
  type        = string
  default     = "10.10.0.0/16"
}

variable "subnet_cidr" {
  description = "CIDR of the EgressPulse subnet."
  type        = string
  default     = "10.10.1.0/24"
}

variable "admin_cidrs" {
  description = "CIDRs allowed to reach SSH, the Kubernetes API and monitoring NodePorts."
  type        = list(string)
  default     = ["203.0.113.0/24"]
}

variable "enable_managed_k8s" {
  description = "Create a managed Kubernetes cluster. Set to false to create VPS nodes with k3s via cloud-init."
  type        = bool
  default     = true
}

variable "k8s_version" {
  description = "Kubernetes version for the managed cluster and node group."
  type        = string
  default     = "1.31"
}

variable "node_count" {
  description = "Number of managed worker nodes."
  type        = number
  default     = 2
}

variable "node_cores" {
  description = "vCPU count per managed worker node."
  type        = number
  default     = 2
}

variable "node_memory_gb" {
  description = "Memory in GB per managed worker node."
  type        = number
  default     = 4
}

variable "node_disk_gb" {
  description = "Boot disk size in GB per managed worker node."
  type        = number
  default     = 50
}

variable "vps_count" {
  description = "Number of VPS nodes when enable_managed_k8s is false."
  type        = number
  default     = 1
}

variable "vps_cores" {
  description = "vCPU count per VPS node."
  type        = number
  default     = 2
}

variable "vps_memory_gb" {
  description = "Memory in GB per VPS node."
  type        = number
  default     = 4
}

variable "vps_disk_gb" {
  description = "Boot disk size in GB per VPS node."
  type        = number
  default     = 40
}

variable "vps_image_family" {
  description = "Yandex Cloud image family used for VPS nodes."
  type        = string
  default     = "ubuntu-2204-lts"
}

variable "k3s_channel" {
  description = "k3s release channel installed by cloud-init (stable, latest or a pinned version)."
  type        = string
  default     = "stable"
}

variable "ssh_public_key" {
  description = "SSH public key injected into VPS nodes."
  type        = string
  default     = ""
}

variable "bucket_prefix" {
  description = "Prefix for the S3/MinIO-compatible artifact bucket. A random suffix is appended."
  type        = string
  default     = "egress-pulse-artifacts"
}

variable "create_bucket" {
  description = "Create the Yandex Object Storage bucket and static access key."
  type        = bool
  default     = true
}
