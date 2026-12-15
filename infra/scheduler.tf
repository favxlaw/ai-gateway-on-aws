data "aws_iam_policy_document" "scheduler_trust" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name               = "${local.name}-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_trust.json
}

data "aws_iam_policy_document" "stop_node" {
  statement {
    actions   = ["ec2:StopInstances"]
    resources = [aws_instance.node.arn]
  }
}

resource "aws_iam_role_policy" "stop_node" {
  name   = "${local.name}-stop-node"
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.stop_node.json
}

resource "aws_scheduler_schedule" "nightly_stop" {
  name                         = "${local.name}-nightly-stop"
  schedule_expression          = var.auto_stop_cron
  schedule_expression_timezone = var.auto_stop_timezone

  flexible_time_window {
    mode = "OFF"
  }

  # Stop, never terminate, so the disk and k3s survive until you run aws ec2 start-instances.
  target {
    arn      = "arn:aws:scheduler:::aws-sdk:ec2:stopInstances"
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode({ InstanceIds = [aws_instance.node.id] })
  }

  depends_on = [aws_iam_role_policy.stop_node]
}
