output "cluster_name" {
  value = aws_eks_cluster.main.name
}

output "region" {
  value = var.region
}

output "ecr_repository_url" {
  description = "Push the mcp-host image here, tagged with the release version."
  value       = aws_ecr_repository.host.repository_url
}

output "pod_role_arn" {
  description = "With MONGO_AUTH=aws, map this role to a database user in Atlas."
  value       = aws_iam_role.pod.arn
}

output "addon_role_arns" {
  description = "Roles created for addons, by addon name. Roles bound with role_arn are not listed."
  value       = { for name, role in aws_iam_role.addon : name => role.arn }
}

output "files_root" {
  description = "FILES_ROOT for the files addon pod: set it in the addons entry's env. null without files_addon."
  value       = var.files_addon == null ? null : "s3://${local.files_bucket}/${local.files_prefix}"
}

output "nat_public_ips" {
  description = "Outbound addresses of a new VPC; add them to the Atlas IP access list."
  value       = aws_eip.nat[*].public_ip
}

output "namespace" {
  value = var.namespace
}

output "service_account" {
  value = var.service_account
}

output "kubeconfig_command" {
  value = "aws eks update-kubeconfig --region ${var.region} --name ${aws_eks_cluster.main.name}"
}
