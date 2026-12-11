locals {
  # One query host per data domain, and one host for memory and the agent tools.
  hosts = merge(
    { for d in var.domains : lower(d) => { modules = "query", tool = d, paths = ["/${d}"] } },
    { core = { modules = "memory,agent", tool = "", paths = ["/memory", "/agent", "/"] } },
  )

  # Longer prefixes first: the load balancer matches rules in this order.
  routes = concat(
    [for d in var.domains : { path = "/${d}", host = lower(d) }],
    [for name in sort(keys(var.addons)) : { path = "/${name}", host = name }],
    [{ path = "/memory", host = "core" }, { path = "/agent", host = "core" }, { path = "/", host = "core" }],
  )

  service_names = merge(
    { for key, service in kubernetes_service_v1.host : key => service.metadata[0].name },
    { for key, service in kubernetes_service_v1.addon : key => service.metadata[0].name },
  )

  internal_url = "http://${kubernetes_ingress_v1.internal.status[0].load_balancer[0].ingress[0].hostname}"

  # An addon pod gets only these and its own env. The fixed values win, so an entry cannot turn token checks off.
  addon_env = {
    for name, addon in var.addons : name => merge(
      addon.env,
      {
        MCP_MODULES      = coalesce(addon.modules, name)
        MCP_AUTH_URL     = "${local.internal_url}/auth/verify"
        AWS_REGION       = var.region
        LOG_LEVEL        = local.settings.LOG_LEVEL
        MCP_AUTH_ENABLED = "true"
      },
    )
  }

  settings = merge(
    {
      AWS_REGION       = var.region
      MCP_AUTH_ENABLED = "true"
      IS_LOCAL         = "false"
      LOG_LEVEL        = "WARNING"
    },
    var.env,
    # Hosts reach each other's tools through the internal load balancer.
    { MONGO_MCP_ROOT = local.internal_url },
    # Modules served by other pods, so sub-agents are offered their tools.
    length(var.addons) == 0 ? {} : { MCP_REMOTE_MODULES = join(",", sort(keys(var.addons))) },
  )

  https = var.certificate_arn != null

  secret_keys = ["MONGO_USERNAME", "MONGO_PASSWORD", "VOYAGE_API_KEY", "LLM_PROVIDER_API_KEY"]
  env_lines   = fileexists(var.secrets_file) ? split("\n", replace(file(var.secrets_file), "\r", "")) : []
  env_pairs = [
    for line in local.env_lines : regex("^\\s*([A-Za-z_][A-Za-z0-9_]*)\\s*=\\s*(.*?)\\s*$", line)
    if can(regex("^\\s*[A-Za-z_][A-Za-z0-9_]*\\s*=", line))
  ]
  # The last line wins, as in .env; empty values and template placeholders are skipped.
  secret_values = { for pair in local.env_pairs : pair[0] => trim(pair[1], "\"'")... if contains(local.secret_keys, pair[0]) }
  secrets = sensitive({
    for key, values in local.secret_values : key => values[length(values) - 1]
    if values[length(values) - 1] != "" && !startswith(values[length(values) - 1], "your-")
  })
  # Only this number reaches state; it changes when a secret does, which updates the secret and restarts the pods.
  secrets_revision = nonsensitive(parseint(substr(sha256(jsonencode(local.secrets)), 0, 7), 16))
}

resource "kubernetes_namespace_v1" "app" {
  metadata {
    name = var.namespace
  }
}

resource "kubernetes_service_account_v1" "app" {
  metadata {
    name      = var.service_account
    namespace = kubernetes_namespace_v1.app.metadata[0].name
  }
}

resource "kubernetes_config_map_v1" "settings" {
  metadata {
    name      = "dynamic-mcp"
    namespace = kubernetes_namespace_v1.app.metadata[0].name
  }
  data = local.settings
}

resource "kubernetes_secret_v1" "secrets" {
  metadata {
    name      = var.secret_name
    namespace = kubernetes_namespace_v1.app.metadata[0].name
  }
  data_wo          = local.secrets
  data_wo_revision = local.secrets_revision
}

resource "kubernetes_deployment_v1" "host" {
  for_each = local.hosts

  metadata {
    name      = "mcp-${each.key}"
    namespace = kubernetes_namespace_v1.app.metadata[0].name
    labels    = { app = "mcp-${each.key}" }
  }

  spec {
    replicas = var.replicas

    selector {
      match_labels = { app = "mcp-${each.key}" }
    }

    template {
      metadata {
        labels = { app = "mcp-${each.key}" }
        annotations = {
          # Restart the pods when the shared settings or the secrets change.
          "dynamic-context/settings-sha"     = sha256(jsonencode(local.settings))
          "dynamic-context/secrets-revision" = tostring(local.secrets_revision)
        }
      }

      spec {
        service_account_name = kubernetes_service_account_v1.app.metadata[0].name
        node_selector        = { "kubernetes.io/arch" = "amd64" }

        container {
          name  = "mcp-host"
          image = var.image

          env_from {
            config_map_ref {
              name = kubernetes_config_map_v1.settings.metadata[0].name
            }
          }

          env_from {
            secret_ref {
              name = kubernetes_secret_v1.secrets.metadata[0].name
            }
          }

          env {
            name  = "MCP_MODULES"
            value = each.value.modules
          }

          dynamic "env" {
            for_each = each.value.tool == "" ? [] : [each.value.tool]
            content {
              name  = "MCP_TOOL_NAME"
              value = env.value
            }
          }

          port {
            container_port = 8000
          }

          readiness_probe {
            http_get {
              path = "/health"
              port = 8000
            }
            initial_delay_seconds = 10
            period_seconds        = 10
            timeout_seconds       = 5
          }

          liveness_probe {
            http_get {
              path = "/health"
              port = 8000
            }
            initial_delay_seconds = 30
            period_seconds        = 15
            timeout_seconds       = 5
          }

          resources {
            requests = {
              cpu    = var.cpu_request
              memory = var.memory_request
            }
            limits = {
              memory = var.memory_limit
            }
          }

          security_context {
            allow_privilege_escalation = false
            capabilities {
              drop = ["ALL"]
            }
          }
        }
      }
    }
  }
}

resource "kubernetes_service_v1" "host" {
  for_each = local.hosts

  metadata {
    name      = "mcp-${each.key}"
    namespace = kubernetes_namespace_v1.app.metadata[0].name
  }

  spec {
    selector = { app = "mcp-${each.key}" }
    port {
      port        = 8000
      target_port = 8000
    }
  }
}

# ── Addons: one deployment, service and service account each ────────────────
# The service account name is what the cluster stack's addon_roles and
# files_addon bind a role to. Addon pods read no shared ConfigMap or secret.

resource "kubernetes_service_account_v1" "addon" {
  for_each = var.addons

  metadata {
    name      = "dynamic-mcp-${each.key}"
    namespace = kubernetes_namespace_v1.app.metadata[0].name
  }
}

resource "kubernetes_deployment_v1" "addon" {
  for_each = var.addons

  metadata {
    name      = "mcp-${each.key}"
    namespace = kubernetes_namespace_v1.app.metadata[0].name
    labels    = { app = "mcp-${each.key}" }
  }

  spec {
    replicas = each.value.replicas

    selector {
      match_labels = { app = "mcp-${each.key}" }
    }

    template {
      metadata {
        labels = { app = "mcp-${each.key}" }
      }

      spec {
        service_account_name = kubernetes_service_account_v1.addon[each.key].metadata[0].name
        node_selector        = { "kubernetes.io/arch" = "amd64" }

        container {
          name  = "mcp-addon"
          image = each.value.image

          dynamic "env" {
            for_each = local.addon_env[each.key]
            content {
              name  = env.key
              value = env.value
            }
          }

          port {
            container_port = 8000
          }

          readiness_probe {
            http_get {
              path = "/health"
              port = 8000
            }
            initial_delay_seconds = 10
            period_seconds        = 10
            timeout_seconds       = 5
          }

          liveness_probe {
            http_get {
              path = "/health"
              port = 8000
            }
            initial_delay_seconds = 30
            period_seconds        = 15
            timeout_seconds       = 5
          }

          resources {
            requests = {
              cpu    = coalesce(each.value.cpu_request, var.cpu_request)
              memory = coalesce(each.value.memory_request, var.memory_request)
            }
            limits = {
              memory = coalesce(each.value.memory_limit, var.memory_limit)
            }
          }

          security_context {
            allow_privilege_escalation = false
            capabilities {
              drop = ["ALL"]
            }
          }
        }
      }
    }
  }
}

resource "kubernetes_service_v1" "addon" {
  for_each = var.addons

  metadata {
    name      = "mcp-${each.key}"
    namespace = kubernetes_namespace_v1.app.metadata[0].name
  }

  spec {
    selector = { app = "mcp-${each.key}" }
    port {
      port        = 8000
      target_port = 8000
    }
  }
}

# ── Load balancer classes (EKS Auto Mode) ────────────────────────────────────

resource "kubernetes_manifest" "public_params" {
  manifest = {
    apiVersion = "eks.amazonaws.com/v1"
    kind       = "IngressClassParams"
    metadata   = { name = "${var.namespace}-public" }
    spec = merge(
      { scheme = "internet-facing", inboundCIDRs = var.allowed_cidrs },
      local.https ? { certificateARNs = [var.certificate_arn] } : {},
    )
  }
}

resource "kubernetes_manifest" "internal_params" {
  manifest = {
    apiVersion = "eks.amazonaws.com/v1"
    kind       = "IngressClassParams"
    metadata   = { name = "${var.namespace}-internal" }
    spec       = { scheme = "internal" }
  }
}

resource "kubernetes_ingress_class_v1" "public" {
  metadata {
    name = "${var.namespace}-public"
  }
  spec {
    controller = "eks.amazonaws.com/alb"
    parameters {
      api_group = "eks.amazonaws.com"
      kind      = "IngressClassParams"
      name      = kubernetes_manifest.public_params.manifest.metadata.name
    }
  }
}

resource "kubernetes_ingress_class_v1" "internal" {
  metadata {
    name = "${var.namespace}-internal"
  }
  spec {
    controller = "eks.amazonaws.com/alb"
    parameters {
      api_group = "eks.amazonaws.com"
      kind      = "IngressClassParams"
      name      = kubernetes_manifest.internal_params.manifest.metadata.name
    }
  }
}

# ── Path routing: /<Domain> to its query pod, everything else to core ────────

resource "kubernetes_ingress_v1" "public" {
  wait_for_load_balancer = true

  metadata {
    name      = "dynamic-mcp-public"
    namespace = kubernetes_namespace_v1.app.metadata[0].name
    annotations = merge(
      {
        "alb.ingress.kubernetes.io/healthcheck-path" = "/health"
        "alb.ingress.kubernetes.io/listen-ports"     = local.https ? "[{\"HTTP\": 80}, {\"HTTPS\": 443}]" : "[{\"HTTP\": 80}]"
        # Long agent runs answer within the idle timeout or return 202.
        "alb.ingress.kubernetes.io/load-balancer-attributes" = "idle_timeout.timeout_seconds=300"
      },
      local.https ? {
        "alb.ingress.kubernetes.io/ssl-redirect" = "443"
        "alb.ingress.kubernetes.io/ssl-policy"   = "ELBSecurityPolicy-TLS13-1-2-2021-06"
      } : {},
    )
  }

  spec {
    ingress_class_name = kubernetes_ingress_class_v1.public.metadata[0].name
    rule {
      http {
        dynamic "path" {
          for_each = local.routes
          content {
            path      = path.value.path
            path_type = "Prefix"
            backend {
              service {
                name = local.service_names[path.value.host]
                port {
                  number = 8000
                }
              }
            }
          }
        }
      }
    }
  }
}

resource "kubernetes_ingress_v1" "internal" {
  wait_for_load_balancer = true

  metadata {
    name      = "dynamic-mcp-internal"
    namespace = kubernetes_namespace_v1.app.metadata[0].name
    annotations = {
      "alb.ingress.kubernetes.io/healthcheck-path"         = "/health"
      "alb.ingress.kubernetes.io/listen-ports"             = "[{\"HTTP\": 80}]"
      "alb.ingress.kubernetes.io/load-balancer-attributes" = "idle_timeout.timeout_seconds=300"
    }
  }

  spec {
    ingress_class_name = kubernetes_ingress_class_v1.internal.metadata[0].name
    rule {
      http {
        dynamic "path" {
          for_each = local.routes
          content {
            path      = path.value.path
            path_type = "Prefix"
            backend {
              service {
                name = local.service_names[path.value.host]
                port {
                  number = 8000
                }
              }
            }
          }
        }
      }
    }
  }
}
