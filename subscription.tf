# The locked AWS provider has no PricingPlanManager resource. Manage the native
# AWS subscription through a CloudFormation stack instead of an untracked CLI create.
resource "aws_wafv2_web_acl" "cdn" {
  count    = var.enable_delivery ? 1 : 0
  provider = aws.certificate
  name     = "gravity-cdn"
  scope    = "CLOUDFRONT"
  default_action {
    allow {}
  }
  # Downloads require no CAPTCHA/challenge. Add reviewed rules separately.
  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = "gravity-cdn"
    sampled_requests_enabled   = false
  }
}

resource "aws_cloudformation_stack" "pro" {
  count    = var.enable_delivery ? 1 : 0
  provider = aws.certificate
  name     = "gravity-cloudfront-pro"
  template_body = jsonencode({
    AWSTemplateFormatVersion = "2010-09-09"
    Resources = {
      Subscription = {
        Type = "AWS::PricingPlanManager::Subscription"
        Properties = {
          PlanFamily = "CloudFront"
          PlanTier   = "PRO"
          UsageLevel = "DEFAULT"
          ResourceArns = [
            aws_cloudfront_distribution.cdn[0].arn,
            aws_wafv2_web_acl.cdn[0].arn,
            aws_route53_zone.site["cdn.gravitylinux.org"].arn,
          ]
        }
      }
    }
    Outputs = { SubscriptionArn = { Value = { Ref = "Subscription" } } }
  })
  lifecycle {
    # Cancellation is delayed to the end of the billing cycle, so teardown must
    # be deliberate rather than deleting a distribution under an active plan.
    prevent_destroy = true
    precondition {
      condition     = var.approve_pro_subscription
      error_message = "Delivery requires approve_pro_subscription = true: apply will activate the paid CloudFront Pro plan ($15/month at current pricing)."
    }
  }
}

# CloudFormation creates paid plans as PENDING_APPROVAL. Applying this module
# explicitly approves PRO ($15/month), then waits for ACTIVE before publication.
# Recheck on each changed artifact manifest as well as initial activation.
resource "terraform_data" "activate_pro" {
  count = var.enable_delivery ? 1 : 0
  triggers_replace = [
    aws_cloudformation_stack.pro[0].outputs["SubscriptionArn"],
    aws_cloudformation_stack.pro[0].template_body,
    filesha256("${path.module}/activate-pro.py"),
    var.artifact_manifest == null ? "" : filesha256(var.artifact_manifest),
  ]
  provisioner "local-exec" {
    command = "python3 \"$ACTIVATION_SCRIPT\""
    environment = {
      ACTIVATION_SCRIPT = abspath("${path.module}/activate-pro.py")
      SUBSCRIPTION_ARN  = aws_cloudformation_stack.pro[0].outputs["SubscriptionArn"]
      DISTRIBUTION_ARN  = aws_cloudfront_distribution.cdn[0].arn
      WAF_ARN           = aws_wafv2_web_acl.cdn[0].arn
    }
  }
}
