output "network_id" {
  description = "VPC network ID."
  value       = yandex_vpc_network.this.id
}

output "subnet_id" {
  description = "Subnet ID."
  value       = yandex_vpc_subnet.this.id
}

output "security_group_id" {
  description = "Security group ID."
  value       = yandex_vpc_security_group.this.id
}

output "k8s_cluster_id" {
  description = "Managed Kubernetes cluster ID (null when VPS mode is used)."
  value       = var.enable_managed_k8s ? yandex_kubernetes_cluster.this[0].id : null
}

output "k8s_cluster_endpoint" {
  description = "Managed Kubernetes API endpoint (null when VPS mode is used)."
  value       = var.enable_managed_k8s ? yandex_kubernetes_cluster.this[0].master[0].external_v4_address : null
}

output "kubeconfig_command" {
  description = "Command that writes a kubeconfig for the cluster."
  value       = var.enable_managed_k8s ? "yc managed-kubernetes cluster get-credentials --id ${yandex_kubernetes_cluster.this[0].id} --external --force" : "ssh egress@${local.k3s_public_ip} 'sudo cat /etc/rancher/k3s/k3s.yaml' | sed 's#127.0.0.1#${local.k3s_public_ip}#' > kubeconfig"
}

output "vps_public_ips" {
  description = "Public IP addresses of the VPS nodes."
  value       = [for instance in yandex_compute_instance.vps : instance.network_interface[0].nat_ip_address]
}

output "vps_private_ips" {
  description = "Private IP addresses of the VPS nodes."
  value       = [for instance in yandex_compute_instance.vps : instance.network_interface[0].ip_address]
}

output "bucket_name" {
  description = "Artifact bucket name (null when create_bucket is false)."
  value       = var.create_bucket ? yandex_storage_bucket.artifacts[0].bucket : null
}

output "bucket_access_key" {
  description = "Static access key for the artifact bucket."
  value       = var.create_bucket ? yandex_iam_service_account_static_access_key.s3[0].access_key : null
  sensitive   = true
}

output "bucket_secret_key" {
  description = "Static secret key for the artifact bucket."
  value       = var.create_bucket ? yandex_iam_service_account_static_access_key.s3[0].secret_key : null
  sensitive   = true
}
