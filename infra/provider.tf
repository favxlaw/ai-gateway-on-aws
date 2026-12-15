provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project   = "ai-gateway-on-aws"
      ManagedBy = "opentofu"
    }
  }
}

locals {
  name = var.project_name
}