# ---------------------------------------------------------------- IAM (least privilege)
data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ingest" {
  name               = "${local.name}-ingest"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role" "summary" {
  name               = "${local.name}-summary"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "ingest" {
  statement {
    sid       = "ReadRaw"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.this["raw"].arn}/*"]
  }
  statement {
    sid     = "WriteOutputs"
    actions = ["s3:PutObject"]
    resources = [
      "${aws_s3_bucket.this["curated"].arn}/orders/*",
      "${aws_s3_bucket.this["quarantine"].arn}/orders/*",
    ]
  }
  statement {
    sid       = "Idempotency"
    actions   = ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:GetItem"]
    resources = [aws_dynamodb_table.idempotency.arn]
  }
  statement {
    sid       = "DeadLetter"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.ingest_dlq.arn]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.ingest.arn}:*"]
  }
}

data "aws_iam_policy_document" "summary" {
  statement {
    sid       = "DeadLetter"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.ingest_dlq.arn]
  }
  statement {
    sid       = "ListCurated"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.this["curated"].arn]
  }
  statement {
    sid       = "ReadOrdersWriteSummary"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.this["curated"].arn}/*"]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.summary.arn}:*"]
  }
}

resource "aws_iam_role_policy" "ingest" {
  role   = aws_iam_role.ingest.id
  policy = data.aws_iam_policy_document.ingest.json
}

resource "aws_iam_role_policy" "summary" {
  role   = aws_iam_role.summary.id
  policy = data.aws_iam_policy_document.summary.json
}

# ---------------------------------------------------------------- Lambda
resource "aws_cloudwatch_log_group" "ingest" {
  #checkov:skip=CKV_AWS_158:Log groups are encrypted by CloudWatch by default; no customer-managed key required
  #checkov:skip=CKV_AWS_338:Retention is a per-environment variable (90 days in prod) to control cost
  name              = "/aws/lambda/${local.name}-ingest"
  retention_in_days = var.log_retention_days
}

resource "aws_cloudwatch_log_group" "summary" {
  #checkov:skip=CKV_AWS_158:Log groups are encrypted by CloudWatch by default; no customer-managed key required
  #checkov:skip=CKV_AWS_338:Retention is a per-environment variable (90 days in prod) to control cost
  name              = "/aws/lambda/${local.name}-summary"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "ingest" {
  #checkov:skip=CKV_AWS_117:Uses only public AWS APIs (S3, DynamoDB); a VPC would add NAT cost for no isolation gain
  #checkov:skip=CKV_AWS_272:Code signing needs a signing profile; the package is built and deployed only by CI
  #checkov:skip=CKV_AWS_173:Environment variables hold resource names only, no secrets
  function_name                  = "${local.name}-ingest"
  reserved_concurrent_executions = 10 # protects downstream writes from bursts of uploads
  role                           = aws_iam_role.ingest.arn
  runtime                        = "python3.12"
  handler                        = "pipeline.handlers.ingest_handler"
  filename                       = var.lambda_zip
  source_code_hash               = filebase64sha256(var.lambda_zip)
  timeout                        = 60
  memory_size                    = 256

  environment {
    variables = {
      CURATED_BUCKET    = aws_s3_bucket.this["curated"].id
      QUARANTINE_BUCKET = aws_s3_bucket.this["quarantine"].id
      IDEMPOTENCY_TABLE = aws_dynamodb_table.idempotency.name
    }
  }

  dead_letter_config {
    target_arn = aws_sqs_queue.ingest_dlq.arn # after the async retries are used up
  }

  tracing_config {
    mode = "Active"
  }

  depends_on = [aws_cloudwatch_log_group.ingest, aws_iam_role_policy.ingest]
}

resource "aws_lambda_function" "summary" {
  #checkov:skip=CKV_AWS_117:Uses only public AWS APIs (S3, DynamoDB); a VPC would add NAT cost for no isolation gain
  #checkov:skip=CKV_AWS_272:Code signing needs a signing profile; the package is built and deployed only by CI
  #checkov:skip=CKV_AWS_173:Environment variables hold resource names only, no secrets
  function_name                  = "${local.name}-summary"
  reserved_concurrent_executions = 1 # one daily run at a time
  role                           = aws_iam_role.summary.arn
  runtime                        = "python3.12"
  handler                        = "pipeline.handlers.summary_handler"
  filename                       = var.lambda_zip
  source_code_hash               = filebase64sha256(var.lambda_zip)
  timeout                        = 300
  memory_size                    = 512

  environment {
    variables = {
      CURATED_BUCKET = aws_s3_bucket.this["curated"].id
    }
  }

  dead_letter_config {
    target_arn = aws_sqs_queue.ingest_dlq.arn
  }

  tracing_config {
    mode = "Active"
  }

  depends_on = [aws_cloudwatch_log_group.summary, aws_iam_role_policy.summary]
}

# ---------------------------------------------------------------- triggers
resource "aws_lambda_permission" "s3_invoke_ingest" {
  statement_id   = "AllowS3Invoke"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.ingest.function_name
  principal      = "s3.amazonaws.com"
  source_arn     = aws_s3_bucket.this["raw"].arn
  source_account = local.emulated ? null : data.aws_caller_identity.current[0].account_id
}

data "aws_caller_identity" "current" {
  count = local.emulated ? 0 : 1
}

resource "aws_s3_bucket_notification" "raw" {
  bucket = aws_s3_bucket.this["raw"].id
  lambda_function {
    lambda_function_arn = aws_lambda_function.ingest.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "incoming/"
    filter_suffix       = ".jsonl"
  }
  depends_on = [aws_lambda_permission.s3_invoke_ingest]
}

resource "aws_cloudwatch_event_rule" "daily_summary" {
  name                = "${local.name}-daily-summary"
  schedule_expression = var.summary_schedule
}

resource "aws_cloudwatch_event_target" "daily_summary" {
  rule = aws_cloudwatch_event_rule.daily_summary.name
  arn  = aws_lambda_function.summary.arn
}

resource "aws_lambda_permission" "events_invoke_summary" {
  statement_id  = "AllowEventBridgeInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.summary.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.daily_summary.arn
}
