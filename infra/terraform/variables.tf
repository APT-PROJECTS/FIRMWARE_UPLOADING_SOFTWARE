variable "aws_account_id" {
  description = "AWS account to deploy into. Terraform refuses to run against any other account."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.aws_account_id))
    error_message = "aws_account_id must be the 12-digit AWS account ID."
  }
}

variable "aws_region" {
  description = "Region for the S3 bucket (CloudFront itself is global)."
  type        = string
  default     = "us-east-2"
}

variable "github_repo" {
  description = "GitHub repository allowed to publish releases, as OWNER/REPO."
  type        = string
  default     = "APT-PROJECTS/FIRMWARE_UPLOADING_SOFTWARE"

  validation {
    condition     = can(regex("^[^/]+/[^/]+$", var.github_repo))
    error_message = "github_repo must look like OWNER/REPO."
  }
}

variable "bucket_name_prefix" {
  description = "Prefix for the S3 bucket name; the account ID is appended to make it globally unique."
  type        = string
  default     = "firmware-uploader-releases"
}

variable "price_class" {
  description = "CloudFront price class. PriceClass_200 includes India, Europe, North America and more."
  type        = string
  default     = "PriceClass_200"

  validation {
    condition     = contains(["PriceClass_100", "PriceClass_200", "PriceClass_All"], var.price_class)
    error_message = "price_class must be PriceClass_100, PriceClass_200 or PriceClass_All."
  }
}

variable "create_github_oidc_provider" {
  description = "Create the GitHub Actions OIDC identity provider. Set to false if this AWS account already has one (an account can only have one)."
  type        = bool
  default     = true
}

variable "noncurrent_version_retention_days" {
  description = "How long old versions of overwritten files (for example previous latest.json) are kept, so a release can be rolled back."
  type        = number
  default     = 90
}
