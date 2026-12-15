output "start_command" {
  description = "Start the k3s node."
  value       = "aws ec2 start-instances --instance-ids ${aws_instance.node.id}"
}

output "stop_command" {
  description = "Stop the k3s node."
  value       = "aws ec2 stop-instances --instance-ids ${aws_instance.node.id}"
}

output "instance_id" {
  description = "EC2 instance ID of the k3s node."
  value       = aws_instance.node.id
}

output "ssm_shell_command" {
  description = "Open a Session Manager shell on the k3s node."
  value       = "aws ssm start-session --target ${aws_instance.node.id}"
}

output "ssm_k8s_tunnel_command" {
  description = "Forward local port 6443 to the Kubernetes API through Session Manager."
  value       = "aws ssm start-session --target ${aws_instance.node.id} --document-name AWS-StartPortForwardingSession --parameters '{\"portNumber\":[\"6443\"],\"localPortNumber\":[\"6443\"]}'"
}

output "instance_profile_name" {
  description = "Name of the IAM instance profile for the k3s node."
  value       = aws_iam_instance_profile.node.name
}

output "bucket_name" {
  description = "Name of the bucket for model files and job results."
  value       = aws_s3_bucket.artifacts.bucket
}

output "bucket_arn" {
  description = "ARN of the bucket for model files and job results."
  value       = aws_s3_bucket.artifacts.arn
}

output "jobs_queue_url" {
  description = "URL of the jobs queue."
  value       = aws_sqs_queue.jobs.url
}

output "jobs_queue_arn" {
  description = "ARN of the jobs queue."
  value       = aws_sqs_queue.jobs.arn
}

output "jobs_dlq_url" {
  description = "URL of the dead-letter queue for failed jobs."
  value       = aws_sqs_queue.jobs_dlq.url
}

output "node_security_group_id" {
  description = "Security group ID for the k3s node."
  value       = aws_security_group.node.id
}

output "vpc_id" {
  value = aws_vpc.main.id
}

output "public_subnet_id" {
  value = aws_subnet.public.id
}

output "availability_zone" {
  value = local.availability_zone
}
