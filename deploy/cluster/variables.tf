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
