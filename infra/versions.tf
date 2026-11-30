terraform {
  required_version = ">= 1.8.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "= 6.30.0"
    }
  }

  # Production state lives in S3 with locking. Kept commented so that the
  # emulator run in CI uses local state.
  # backend "s3" {
  #   bucket       = "my-tofu-state"
  #   key          = "orders-pipeline/terraform.tfstate"
  #   region       = "us-east-1"
  #   use_lockfile = true
  #   encrypt      = true
  # }
}
