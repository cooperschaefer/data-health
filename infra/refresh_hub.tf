# Data Refresh (api/refresh_hub.py): refresh other TEG dashboards from this one.
#
#   page --POST /api/refresh-hub/run--> API Lambda --async invoke--> runner Lambda
#   runner: per dashboard, run its refresh Lambda (optional), then invalidate
#           "/*" on its CloudFront distribution; progress in
#           s3://teg-data-health/refresh-hub/state.json, which the page polls
#           through GET /api/refresh-hub
#
# The runner has its own role, so the reach into other dashboards (invoking
# their refresh Lambdas, invalidating their distributions) isn't given to this
# dashboard's API or its own refresh Lambda.

locals {
  refresh_hub_function = "${local.name_prefix}-refresh-hub"
  account_id           = data.aws_caller_identity.current.account_id
}

variable "refresh_hub_admins" {
  description = "Emails allowed to start a Data Refresh run (everyone signed in can see the page)"
  type        = list(string)
  default     = ["cooper.schaefer@theescapegame.com"]
}

resource "aws_iam_role" "refresh_hub" {
  name = "${local.name_prefix}-refresh-hub"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "refresh_hub_logs" {
  role       = aws_iam_role.refresh_hub.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "refresh_hub" {
  name = "${local.name_prefix}-refresh-hub"
  role = aws_iam_role.refresh_hub.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "RunState"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "${aws_s3_bucket.dashboard.arn}/refresh-hub/*"
      },
      {
        # So a missing state file reads as NoSuchKey, not AccessDenied
        Sid      = "RunStateMissingIsNoSuchKey"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.dashboard.arn
      },
      {
        # Every dashboard's refresh Lambda follows tf-<slug>-refresh (the GBGS
        # one is tf-gbgs-launch-tracker-cache-refresh, which this also matches).
        Sid      = "RunDashboardRefreshLambdas"
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = "arn:aws:lambda:${var.aws_region}:${local.account_id}:function:tf-*-refresh"
      },
      {
        Sid      = "FindDistributionsByComment"
        Effect   = "Allow"
        Action   = ["cloudfront:ListDistributions"]
        Resource = "*"
      },
      {
        Sid      = "ClearDashboardCaches"
        Effect   = "Allow"
        Action   = ["cloudfront:CreateInvalidation", "cloudfront:GetInvalidation"]
        Resource = "arn:aws:cloudfront::${local.account_id}:distribution/*"
      },
    ]
  })
}

resource "aws_lambda_function" "refresh_hub" {
  function_name = local.refresh_hub_function
  role          = aws_iam_role.refresh_hub.arn

  filename         = local.lambda_zip
  source_code_hash = filebase64sha256(local.lambda_zip)
  runtime          = "python3.12"
  handler          = "api.refresh_hub.runner_handler"

  # Lambda's max. Several dashboards' refresh Lambdas take minutes (the
  # slowest have 15-minute timeouts themselves); the runner stops waiting a
  # minute before this and records what didn't finish.
  timeout     = 900
  memory_size = 256

  environment {
    variables = {
      AWS_REGION_NAME = var.aws_region
      SITE_BUCKET     = local.bucket_name
    }
  }
}

# Never retry a run: a retry would re-run every refresh Lambda in it.
resource "aws_lambda_function_event_invoke_config" "refresh_hub" {
  function_name                = aws_lambda_function.refresh_hub.function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 300
}

# The API (shared role) starts the runner and reads/writes the run state.
resource "aws_iam_role_policy" "lambda_refresh_hub" {
  name = "${local.name_prefix}-lambda-refresh-hub"
  role = aws_iam_role.lambda.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = aws_lambda_function.refresh_hub.arn
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "${aws_s3_bucket.dashboard.arn}/refresh-hub/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.dashboard.arn
      },
    ]
  })
}
