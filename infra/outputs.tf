output "raw_bucket" {
  value = aws_s3_bucket.this["raw"].id
}

output "curated_bucket" {
  value = aws_s3_bucket.this["curated"].id
}

output "quarantine_bucket" {
  value = aws_s3_bucket.this["quarantine"].id
}

output "idempotency_table" {
  value = aws_dynamodb_table.idempotency.name
}

output "ingest_function" {
  value = aws_lambda_function.ingest.function_name
}

output "summary_function" {
  value = aws_lambda_function.summary.function_name
}

output "alerts_topic_arn" {
  value = aws_sns_topic.alerts.arn
}
