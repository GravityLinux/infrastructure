locals {
  domains = toset(["install.gravitylinux.org", "cdn.gravitylinux.org"])
}

# Delegate these child zones only. Cloudflare continues serving gravitylinux.org.
resource "aws_route53_zone" "site" {
  for_each = local.domains
  name     = each.key
}

resource "aws_s3_bucket" "artifacts" {
  bucket        = var.bucket_name
  force_destroy = false
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_public_access_block" "artifacts" {
  bucket                  = aws_s3_bucket.artifacts.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

resource "aws_acm_certificate" "cdn" {
  count                     = var.enable_delivery ? 1 : 0
  provider                  = aws.certificate
  domain_name               = "cdn.gravitylinux.org"
  subject_alternative_names = ["install.gravitylinux.org"]
  validation_method         = "DNS"
  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_route53_record" "validation" {
  # Domain keys are known before ACM produces its validation tokens.
  for_each = var.enable_delivery ? local.domains : toset([])
  zone_id  = aws_route53_zone.site[each.key].zone_id
  name = one([
    for d in aws_acm_certificate.cdn[0].domain_validation_options : d.resource_record_name
    if d.domain_name == each.key
  ])
  type = "CNAME"
  records = [one([
    for d in aws_acm_certificate.cdn[0].domain_validation_options : d.resource_record_value
    if d.domain_name == each.key
  ])]
  ttl = 60
}

resource "aws_acm_certificate_validation" "cdn" {
  count                   = var.enable_delivery ? 1 : 0
  provider                = aws.certificate
  certificate_arn         = aws_acm_certificate.cdn[0].arn
  validation_record_fqdns = [for r in aws_route53_record.validation : r.fqdn]
}

resource "aws_cloudfront_origin_access_control" "artifacts" {
  count                             = var.enable_delivery ? 1 : 0
  name                              = "${var.bucket_name}-oac"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

resource "aws_cloudfront_function" "install" {
  count   = var.enable_delivery ? 1 : 0
  name    = "gravity-install-redirect"
  runtime = "cloudfront-js-2.0"
  publish = true
  code    = file("${path.module}/install-redirect.js")
}

resource "aws_cloudfront_distribution" "cdn" {
  count               = var.enable_delivery ? 1 : 0
  enabled             = true
  is_ipv6_enabled     = true
  wait_for_deployment = true
  aliases             = sort(tolist(local.domains))
  default_root_object = "index.sh"
  price_class         = var.price_class
  web_acl_id          = aws_wafv2_web_acl.cdn[0].arn
  comment             = "Gravity Linux release artifacts"

  origin {
    origin_id                = "private-s3"
    domain_name              = aws_s3_bucket.artifacts.bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.artifacts[0].id
  }
  default_cache_behavior {
    target_origin_id       = "private-s3"
    viewer_protocol_policy = "redirect-to-https"
    allowed_methods        = ["GET", "HEAD"]
    cached_methods         = ["GET", "HEAD"]
    compress               = true
    # AWS-managed CachingOptimized: Pro does not support custom cache policies.
    # All uploaded objects carry explicit Cache-Control (60s or one year).
    # Its one-second minimum and one-day fallback apply to other origin objects.
    cache_policy_id = "658327ea-f89d-4fab-a63d-7e88639e58f6"
    function_association {
      event_type   = "viewer-request"
      function_arn = aws_cloudfront_function.install[0].arn
    }
  }
  viewer_certificate {
    acm_certificate_arn      = aws_acm_certificate_validation.cdn[0].certificate_arn
    ssl_support_method       = "sni-only"
    minimum_protocol_version = "TLSv1.2_2021"
  }
  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }
  # Avoid a long-lived cached 403/404 while a new release is being uploaded.
  dynamic "custom_error_response" {
    for_each = toset([403, 404])
    content {
      error_code            = custom_error_response.value
      error_caching_min_ttl = 0
    }
  }
}

resource "aws_s3_bucket_policy" "artifacts" {
  depends_on = [terraform_data.activate_pro]
  bucket     = aws_s3_bucket.artifacts.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid       = "DenyInsecureTransport", Effect = "Deny", Principal = "*",
        Action    = "s3:*",
        Resource  = [aws_s3_bucket.artifacts.arn, "${aws_s3_bucket.artifacts.arn}/*"],
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      }
      ], var.enable_delivery ? [{
        Sid       = "AllowCloudFrontRead", Effect = "Allow",
        Principal = { Service = "cloudfront.amazonaws.com" },
        Action    = "s3:GetObject", Resource = "${aws_s3_bucket.artifacts.arn}/*",
        Condition = { StringEquals = { "AWS:SourceArn" = aws_cloudfront_distribution.cdn[0].arn } }
    }] : [])
  })
}

resource "aws_route53_record" "ipv4" {
  depends_on = [terraform_data.activate_pro]
  for_each   = var.enable_delivery ? local.domains : toset([])
  zone_id    = aws_route53_zone.site[each.key].zone_id
  name       = each.key
  type       = "A"
  alias {
    name                   = aws_cloudfront_distribution.cdn[0].domain_name
    zone_id                = aws_cloudfront_distribution.cdn[0].hosted_zone_id
    evaluate_target_health = false
  }
}

resource "aws_route53_record" "ipv6" {
  depends_on = [terraform_data.activate_pro]
  for_each   = var.enable_delivery ? local.domains : toset([])
  zone_id    = aws_route53_zone.site[each.key].zone_id
  name       = each.key
  type       = "AAAA"
  alias {
    name                   = aws_cloudfront_distribution.cdn[0].domain_name
    zone_id                = aws_cloudfront_distribution.cdn[0].hosted_zone_id
    evaluate_target_health = false
  }
}
