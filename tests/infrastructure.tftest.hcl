mock_provider "aws" {
  mock_resource "aws_cloudfront_function" {
    defaults = {
      arn = "arn:aws:cloudfront::123456789012:function/gravity-install-redirect"
    }
  }
}

mock_provider "aws" {
  alias = "certificate"
  mock_resource "aws_wafv2_web_acl" {
    defaults = {
      arn = "arn:aws:wafv2:us-east-1:123456789012:global/webacl/gravity-cdn/11111111-1111-1111-1111-111111111111"
    }
  }
  mock_resource "aws_cloudformation_stack" {
    defaults = {
      outputs = { SubscriptionArn = "arn:aws:pricingplanmanager::123456789012:subscription:sub_test" }
    }
  }
  mock_resource "aws_acm_certificate" {
    defaults = {
      arn = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
      domain_validation_options = [
        {
          domain_name           = "cdn.gravitylinux.org"
          resource_record_name  = "_token.cdn.gravitylinux.org"
          resource_record_type  = "CNAME"
          resource_record_value = "_cdn.acm-validations.aws."
        },
        {
          domain_name           = "install.gravitylinux.org"
          resource_record_name  = "_token.install.gravitylinux.org"
          resource_record_type  = "CNAME"
          resource_record_value = "_install.acm-validations.aws."
        }
      ]
    }
  }
}

variables {
  bucket_name = "gravity-infrastructure-offline-test"
}

run "dns_bootstrap" {
  command = plan
  assert {
    condition     = length(aws_route53_zone.site) == 2 && length(aws_cloudfront_distribution.cdn) == 0
    error_message = "Initial apply must create two child zones without waiting for TLS."
  }
  assert {
    condition     = aws_s3_bucket_public_access_block.artifacts.block_public_policy && aws_s3_bucket_public_access_block.artifacts.restrict_public_buckets
    error_message = "Artifact bucket must remain private."
  }
  assert {
    condition     = length(aws_cloudformation_stack.pro) == 0 && length(terraform_data.activate_pro) == 0 && length(aws_wafv2_web_acl.cdn) == 0
    error_message = "DNS bootstrap must not subscribe to a paid plan or create WAF."
  }
}

run "delivery" {
  command = plan
  variables {
    enable_delivery          = true
    approve_pro_subscription = true
  }
  assert {
    condition     = aws_cloudfront_distribution.cdn[0].aliases == toset(["install.gravitylinux.org", "cdn.gravitylinux.org"])
    error_message = "Both requested hostnames must use CloudFront."
  }
  assert {
    condition     = length(aws_route53_record.ipv4) == 2 && length(aws_route53_record.ipv6) == 2
    error_message = "Both domains need IPv4 and IPv6 aliases."
  }
  assert {
    condition     = aws_cloudfront_origin_access_control.artifacts[0].signing_behavior == "always"
    error_message = "S3 origin requests must be signed."
  }
  assert {
    condition     = aws_cloudfront_distribution.cdn[0].default_cache_behavior[0].cache_policy_id == "658327ea-f89d-4fab-a63d-7e88639e58f6" && length(aws_cloudformation_stack.pro) == 1 && length(terraform_data.activate_pro) == 1 && aws_wafv2_web_acl.cdn[0].scope == "CLOUDFRONT"
    error_message = "Delivery requires the managed cache policy, global WAF, subscription and activation gate."
  }
}

run "billing_consent_required" {
  command = plan
  variables {
    enable_delivery = true
  }
  expect_failures = [aws_cloudformation_stack.pro[0]]
}

run "uploads" {
  command = plan
  variables {
    enable_delivery          = true
    approve_pro_subscription = true
    artifact_manifest        = "tests/fixtures/manifest.json"
  }
  assert {
    condition     = length(aws_s3_object.payload) == 1 && length(aws_s3_object.installer_data) == 1 && length(aws_s3_object.latest) == 1 && length(aws_s3_object.bootstrap) == 1
    error_message = "Payload and each control object must be planned separately."
  }
  assert {
    condition     = aws_s3_object.payload["os/fixture.zip"].cache_control == "public, max-age=31536000, immutable" && aws_s3_object.latest["installer/latest"].cache_control == "public, max-age=60"
    error_message = "Immutable payload and mutable pointer caching must differ."
  }
}
