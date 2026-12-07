output "manifest_url" {
  description = "Address the app checks for updates. Put this in DEFAULT_MANIFEST_URL in updater.py."
  value       = "https://${aws_cloudfront_distribution.releases.domain_name}/latest.json"
}

output "cloudfront_domain" {
  value = aws_cloudfront_distribution.releases.domain_name
}

output "cloudfront_distribution_id" {
  description = "GitHub Actions variable CF_DIST_ID"
  value       = aws_cloudfront_distribution.releases.id
}

output "bucket_name" {
  description = "GitHub Actions variable RELEASE_BUCKET"
  value       = aws_s3_bucket.releases.id
}

output "publisher_role_arn" {
  description = "GitHub Actions variable AWS_ROLE_ARN"
  value       = aws_iam_role.publisher.arn
}

output "aws_region" {
  description = "GitHub Actions variable AWS_REGION"
  value       = var.aws_region
}
