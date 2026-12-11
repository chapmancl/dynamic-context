variable "region" {
  description = "AWS region of the cluster (the cluster stack's region output)."
  type        = string
}

variable "cluster_name" {
  description = "The cluster stack's cluster_name output."
  type        = string
}

variable "image" {
  description = "The mcp-host image: ghcr.io/chapmancl/dynamic-context:<version>, or <ecr_repository_url>:<version> for a build from source."
  type        = string
}

variable "namespace" {
  description = "Must match the cluster stack's namespace, which holds the pod role association."
  type        = string
  default     = "dynamic-context"
}

variable "service_account" {
  description = "Must match the cluster stack's service_account."
  type        = string
  default     = "dynamic-mcp"
}

variable "domains" {
  description = "Data domains, one query pod each. Names match the Name of a tool config in mcp_config.mcp_tools."
  type        = list(string)
  default     = ["AirbnbSearch"]

  validation {
    condition     = alltrue([for d in var.domains : can(regex("^[A-Za-z][A-Za-z0-9]*$", d))])
    error_message = "Domain names are letters and digits only; the tool router splits on the first underscore."
  }
}

variable "replicas" {
  description = "Pods per host."
  type        = number
  default     = 1
}

variable "env" {
  description = "Settings shared by every pod, as in .env, for example MONGO_URL, MONGO_AUTH, MONGO_CREDS, LLM_PROVIDER, LLM_MODEL_ID. Secret values come from secrets_file instead."
  type        = map(string)

  validation {
    condition     = length([for k in keys(var.env) : k if can(regex("(PASSWORD|API_KEY|SECRET|TOKEN)", upper(k)))]) == 0
    error_message = "Keys that look secret (PASSWORD, API_KEY, SECRET, TOKEN) go in secrets_file, not in Terraform state."
  }
}

variable "secret_name" {
  description = "Kubernetes secret this stack creates from the secret settings in secrets_file."
  type        = string
  default     = "dynamic-mcp"
}

variable "secrets_file" {
  description = "The .env file holding MONGO_USERNAME, MONGO_PASSWORD, VOYAGE_API_KEY and LLM_PROVIDER_API_KEY. Only those keys are read, and they are written to the cluster without entering Terraform state."
  type        = string
  default     = "../../.env"
}

variable "allowed_cidrs" {
  description = "Addresses allowed to reach the public load balancer."
  type        = list(string)

  validation {
    condition     = length(var.allowed_cidrs) > 0
    error_message = "Name at least one CIDR; use 0.0.0.0/0 only on purpose."
  }
}

variable "certificate_arn" {
  description = "ACM certificate for HTTPS on the public load balancer. null serves HTTP only."
  type        = string
  default     = null
}

variable "cpu_request" {
  type    = string
  default = "250m"
}

variable "memory_request" {
  type    = string
  default = "512Mi"
}

variable "memory_limit" {
  type    = string
  default = "1Gi"
}
