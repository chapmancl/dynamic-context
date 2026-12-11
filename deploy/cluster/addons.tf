# ── Addon roles: one IAM role and Pod Identity binding per addon ─────────────
# Each addon pod runs as the service account dynamic-mcp-<addon>, which the
# app stack creates. An addon without an entry here has no AWS access.

locals {
  files_prefix = var.files_addon == null ? "" : (trim(var.files_addon.prefix, "/") == "" ? "" : "${trim(var.files_addon.prefix, "/")}/")
  files_bucket = var.files_addon == null ? null : (var.files_addon.create_bucket ? aws_s3_bucket.files[0].id : var.files_addon.bucket)

  files_role = {
    for name in(var.files_addon == null ? [] : ["files"]) : name => {
      policy_json = templatefile("${path.module}/../../addons/files/iam-policy.json.tftpl", {
        bucket = local.files_bucket
        prefix = local.files_prefix
      })
      role_arn = tostring(null)
    }
  }

  addon_roles = merge(var.addon_roles, local.files_role)
}

# Checks that depend on more than one variable; Terraform 1.6 cannot validate those on the variables.
resource "terraform_data" "addon_inputs" {
  lifecycle {
    precondition {
      condition     = var.files_addon == null || !contains(keys(var.addon_roles), "files")
      error_message = "Define the files role in files_addon or in addon_roles, not both."
    }
  }
}

resource "aws_iam_role" "addon" {
  for_each = { for name, role in local.addon_roles : name => role if role.policy_json != null }

  name = "${var.name}-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "pods.eks.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession"]
    }]
  })

  depends_on = [terraform_data.addon_inputs]
}

resource "aws_iam_role_policy" "addon" {
  for_each = aws_iam_role.addon

  name   = "dynamic-mcp-${each.key}"
  role   = each.value.id
  policy = local.addon_roles[each.key].policy_json
}

resource "aws_eks_pod_identity_association" "addon" {
  for_each = local.addon_roles

  cluster_name    = aws_eks_cluster.main.name
  namespace       = var.namespace
  service_account = "dynamic-mcp-${each.key}"
  role_arn        = each.value.role_arn != null ? each.value.role_arn : aws_iam_role.addon[each.key].arn

  depends_on = [terraform_data.addon_inputs]
}

# ── Files addon bucket, created only with files_addon.create_bucket ──────────

resource "aws_s3_bucket" "files" {
  count = var.files_addon != null && var.files_addon.create_bucket ? 1 : 0

  bucket_prefix = "${lower(var.name)}-files-"
}

resource "aws_s3_bucket_public_access_block" "files" {
  count = length(aws_s3_bucket.files)

  bucket                  = aws_s3_bucket.files[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "files" {
  count = length(aws_s3_bucket.files)

  bucket = aws_s3_bucket.files[0].id

  rule {
    id     = "expire-files"
    status = "Enabled"

    filter {
      prefix = local.files_prefix
    }

    expiration {
      days = var.files_addon.expire_days
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}
