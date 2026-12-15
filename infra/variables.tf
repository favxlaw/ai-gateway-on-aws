variable "region" {
  description = "AWS region for every resource."
  type        = string
  default     = "us-east-1"
}

variable "project_name" {
  description = "Prefix for resource names and the Project tag."
  type        = string
  default     = "ai-gateway"
}

variable "vpc_cidr" {
  description = "IPv4 range for the VPC."
  type        = string
  default     = "10.0.0.0/16"
}

variable "instance_type" {
  description = "EC2 type for the k3s node. The subnet is placed in an AZ that offers it."
  type        = string
  default     = "m7i-flex.large"
}

variable "gateway_ingress_cidrs" {
  description = "CIDRs allowed to reach the gateway on 443. Empty means no inbound at all; use the SSM tunnel."
  type        = list(string)
  default     = []
}

variable "root_volume_gb" {
  description = "Root volume size in GiB. The 30 GB EBS Free Tier allowance depends on account eligibility."
  type        = number
  default     = 30
}

variable "k3s_channel" {
  description = "Release channel for the k3s installer."
  type        = string
  default     = "stable"
}

variable "auto_stop_cron" {
  description = "EventBridge Scheduler cron expression for stopping the k3s node."
  type        = string
  default     = "cron(0 22 * * ? *)"
}

variable "auto_stop_timezone" {
  description = "IANA time zone, for example Africa/Lagos"
  type        = string
  default     = "UTC"
}
