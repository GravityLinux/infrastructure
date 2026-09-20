terraform {
  required_version = ">= 1.9.0, < 2.0.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = var.aws_region
  default_tags {
    tags = { Project = "GravityLinux", ManagedBy = "OpenTofu" }
  }
}

# CloudFront requires ACM certificates in this region, regardless of S3 region.
provider "aws" {
  alias  = "certificate"
  region = "us-east-1"
  default_tags {
    tags = { Project = "GravityLinux", ManagedBy = "OpenTofu" }
  }
}
