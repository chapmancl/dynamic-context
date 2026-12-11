variable "region" {
  description = "AWS region for the cluster, the image repository and Bedrock calls."
  type        = string
}

variable "name" {
  description = "Name for the cluster, the image repository and the IAM roles."
  type        = string
  default     = "dynamic-context"
}

variable "kubernetes_version" {
  description = "EKS Kubernetes version. null uses the EKS default."
  type        = string
  default     = null
}

variable "vpc_id" {
  description = "An existing VPC. null creates a new VPC with public and private subnets and one NAT gateway."
  type        = string
  default     = null
}

variable "public_subnet_ids" {
  description = "With vpc_id: subnets for the internet-facing load balancer. They are tagged kubernetes.io/role/elb."
  type        = list(string)
  default     = []
}

variable "private_subnet_ids" {
  description = "With vpc_id: subnets for nodes and the internal load balancer, with outbound internet through NAT. They are tagged kubernetes.io/role/internal-elb."
  type        = list(string)
  default     = []
}

variable "vpc_cidr" {
  description = "Address range of the new VPC when vpc_id is null."
  type        = string
  default     = "10.40.0.0/16"
}

variable "admin_principal_arns" {
  description = "IAM roles or users given cluster-admin, besides the principal that runs terraform apply."
  type        = list(string)
  default     = []
}

variable "namespace" {
  description = "Kubernetes namespace the app stack deploys into."
  type        = string
  default     = "dynamic-context"
}

variable "service_account" {
  description = "Kubernetes service account the host pods run as; it receives the pod IAM role."
  type        = string
  default     = "dynamic-mcp"
}

variable "secret_arns" {
  description = "AWS Secrets Manager secrets the pods may read, for MONGO_CREDS."
  type        = list(string)
  default     = []
}

variable "bedrock_model_arns" {
  description = "Bedrock models and inference profiles the pods may call. Global inference profiles route across regions, hence the * default."
  type        = list(string)
  default     = ["*"]
}

variable "addon_roles" {
  description = "AWS access for addon pods, by addon name. The pods run as the service account dynamic-mcp-<addon>, which the app stack creates. Give policy_json to create a role with that inline policy, or role_arn to bind an existing role; one of the two, not both. An addon with no entry has no AWS access."
  type = map(object({
    policy_json = optional(string)
    role_arn    = optional(string)
  }))
  default = {}

  validation {
    condition     = alltrue([for name in keys(var.addon_roles) : can(regex("^[a-z][a-z0-9]*$", name)) && !contains(["pod", "node", "cluster"], name)])
    error_message = "Addon names are lowercase letters and digits starting with a letter, and not pod, node or cluster."
  }

  validation {
    condition     = alltrue([for role in values(var.addon_roles) : (role.policy_json != null) != (role.role_arn != null)])
    error_message = "Each addon_roles entry needs exactly one of policy_json (create a role) or role_arn (bind an existing role)."
  }
}

variable "files_addon" {
  description = "S3 access for the files addon, added to addon_roles as the 'files' role bound to the service account dynamic-mcp-files. Set bucket to use an existing bucket, whose lifecycle is never managed, or create_bucket = true to create a private bucket whose objects under prefix expire after expire_days. null adds nothing."
  type = object({
    bucket        = optional(string)
    create_bucket = optional(bool, false)
    prefix        = optional(string, "dynamic-context/")
    expire_days   = optional(number, 30)
  })
  default = null

  validation {
    condition     = var.files_addon == null ? true : (var.files_addon.bucket != null) != var.files_addon.create_bucket
    error_message = "Set either bucket (an existing bucket) or create_bucket = true, not both and not neither."
  }

  validation {
    condition     = var.files_addon == null ? true : var.files_addon.expire_days >= 1
    error_message = "expire_days must be at least 1."
  }
}

variable "ecr_force_delete" {
  description = "Let terraform destroy delete the image repository while it still holds images."
  type        = bool
  default     = false
}

variable "tags" {
  description = "Tags applied to every AWS resource this stack creates."
  type        = map(string)
  default     = {}
}
