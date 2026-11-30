locals {
  emulated = var.aws_endpoint != ""
  name     = "${var.project}-${var.env}"
  tags = {
    project    = var.project
    env        = var.env
    managed_by = "opentofu"
  }
}

provider "aws" {
  region = var.region

  # Against an emulator: fake credentials and every service pointed at one endpoint.
  access_key                  = local.emulated ? "test" : null
  secret_key                  = local.emulated ? "test" : null
  skip_credentials_validation = local.emulated
  skip_requesting_account_id  = local.emulated
  skip_metadata_api_check     = local.emulated
  s3_use_path_style           = local.emulated

  dynamic "endpoints" {
    for_each = local.emulated ? [var.aws_endpoint] : []
    content {
      cloudwatch = endpoints.value
      dynamodb   = endpoints.value
      events     = endpoints.value
      iam        = endpoints.value
      lambda     = endpoints.value
      logs       = endpoints.value
      s3         = endpoints.value
      sns        = endpoints.value
      sqs        = endpoints.value
      sts        = endpoints.value
    }
  }

  # moto does not store default tags on S3 buckets and SQS queues, which would show up as
  # false drift in the emulator run; real AWS deployments always get them.
  default_tags {
    tags = local.emulated ? {} : local.tags
  }
}
