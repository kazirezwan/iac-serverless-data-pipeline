# ---------------------------------------------------------------- S3
locals {
  buckets = {
    raw        = "${local.name}-raw"
    curated    = "${local.name}-curated"
    quarantine = "${local.name}-quarantine"
  }
}

resource "aws_s3_bucket" "this" {
  #checkov:skip=CKV_AWS_18:Access logging needs a separate log bucket; CloudTrail data events are the chosen audit trail
  #checkov:skip=CKV_AWS_144:Cross-region replication is a cost/RPO decision; raw data can be re-sent by the source
  #checkov:skip=CKV_AWS_145:SSE-S3 (AES256) is used; a customer-managed KMS key adds cost without a stated need
  #checkov:skip=CKV2_AWS_62:Only the raw bucket needs event notifications (it triggers ingest)
  #checkov:skip=CKV2_AWS_61:Curated/quarantine are kept until explicitly expired; raw has a lifecycle rule
  #checkov:skip=CKV_AWS_21:Versioning is enabled on raw (the replayable source); outputs are re-derivable
  for_each      = local.buckets
  bucket        = each.value
  force_destroy = var.env != "prod"
}

resource "aws_s3_bucket_public_access_block" "this" {
  for_each                = aws_s3_bucket.this
  bucket                  = each.value.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "this" {
  for_each = aws_s3_bucket.this
  bucket   = each.value.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "raw" {
  bucket = aws_s3_bucket.this["raw"].id
  versioning_configuration {
    status = "Enabled" # an overwritten raw file can still be replayed
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "raw" {
  bucket = aws_s3_bucket.this["raw"].id
  rule {
    id     = "expire-raw"
    status = "Enabled"
    filter {
      prefix = "incoming/"
    }
    expiration {
      days = var.raw_expiry_days
    }
    noncurrent_version_expiration {
      noncurrent_days = 7
    }
  }
  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

# ---------------------------------------------------------------- DynamoDB
resource "aws_dynamodb_table" "idempotency" {
  #checkov:skip=CKV_AWS_119:AWS-owned key encryption is enabled; the table holds only object keys and counts
  name         = "${local.name}-processed-objects"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "object_id"

  attribute {
    name = "object_id"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = var.env == "prod"
  }

  server_side_encryption {
    enabled = true
  }
}

# ---------------------------------------------------------------- queues and topics
resource "aws_sqs_queue" "ingest_dlq" {
  name                      = "${local.name}-ingest-dlq"
  message_retention_seconds = 1209600 # 14 days to inspect and replay failed events
  sqs_managed_sse_enabled   = true
}

resource "aws_sns_topic" "alerts" {
  name              = "${local.name}-alerts"
  kms_master_key_id = "alias/aws/sns"
}

resource "aws_sns_topic_subscription" "email" {
  count     = var.alert_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}
