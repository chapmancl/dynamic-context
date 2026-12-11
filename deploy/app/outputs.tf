output "public_url" {
  description = "Base URL for clients and for dynamic-mcp check --host."
  value       = "${local.https ? "https" : "http"}://${kubernetes_ingress_v1.public.status[0].load_balancer[0].ingress[0].hostname}"
}

output "internal_url" {
  description = "VPC-only base URL; the pods use it as MONGO_MCP_ROOT."
  value       = local.internal_url
}

output "hosts" {
  description = "Each deployment and the modules it serves."
  value = merge(
    { for k, v in local.hosts : "mcp-${k}" => v.tool == "" ? v.modules : "${v.modules} (${v.tool})" },
    { for k, v in local.addon_env : "mcp-${k}" => "${v.MCP_MODULES} (addon)" },
  )
}
