variable "project" {
  description = "Name prefix for every resource"
  type        = string
  default     = "orders-pipeline"
}

variable "env" {
  description = "Deployment environment"
  type        = string
  validation {
    condition     = contains(["dev", "staging", "prod"], var.env)
    error_message = "env must be dev, staging or prod."
  }
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "aws_endpoint" {
  description = "Set to an emulator URL (moto / LocalStack) to deploy without a real AWS account"
  type        = string
  default     = ""
}

variable "lambda_zip" {
  description = "Path to the Lambda package built by scripts/build_lambda.py"
  type        = string
  default     = "../build/lambda.zip"
}

variable "log_retention_days" {
  type    = number
  default = 14
}

variable "raw_expiry_days" {
  description = "Raw files are kept this long (they can be replayed from here)"
  type        = number
  default     = 30
}

variable "summary_schedule" {
  description = "When the daily summary runs (EventBridge cron, UTC)"
  type        = string
  default     = "cron(15 1 * * ? *)"
}

variable "alert_email" {
  description = "Optional e-mail subscribed to the alerts topic"
  type        = string
  default     = ""
}

variable "create_alarms" {
  description = "CloudWatch alarms. Disabled only for the moto emulator, whose CloudWatch API does not speak the protocol AWS provider 6.x uses."
  type        = bool
  default     = true
}
