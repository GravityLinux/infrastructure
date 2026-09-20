output "cloudflare_ns_records" {
  description = "Add each nameserver as a separate NS record at Cloudflare; do not change the apex delegation."
  value = {
    for domain, zone in aws_route53_zone.site : trimsuffix(domain, ".gravitylinux.org") => zone.name_servers
  }
}

output "bucket_name" {
  value = aws_s3_bucket.artifacts.id
}

output "distribution_id" {
  value = try(aws_cloudfront_distribution.cdn[0].id, null)
}

output "cloudfront_domain" {
  value = try(aws_cloudfront_distribution.cdn[0].domain_name, null)
}

output "install_url" {
  value = var.enable_delivery ? "https://install.gravitylinux.org" : null
}

output "subscription_arn" {
  value = try(aws_cloudformation_stack.pro[0].outputs["SubscriptionArn"], null)
}

output "distribution_arn" {
  value = try(aws_cloudfront_distribution.cdn[0].arn, null)
}

output "waf_arn" {
  value = try(aws_wafv2_web_acl.cdn[0].arn, null)
}
