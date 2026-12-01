terraform {
  required_version = ">= 1.10, < 2.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.74"
    }
  }

  # Bucket, region and locking come from ../backend.hcl (gitignored).
  backend "s3" {
    key = "llm-inference-eks/bootstrap/terraform.tfstate"
  }
}
