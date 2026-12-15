data "aws_ssm_parameter" "ubuntu" {
  name = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
}

resource "aws_instance" "node" {
  ami                    = data.aws_ssm_parameter.ubuntu.value
  instance_type          = var.instance_type
  subnet_id              = aws_subnet.public.id
  vpc_security_group_ids = [aws_security_group.node.id]

  # Session Manager replaces SSH, so no key pair is needed.
  iam_instance_profile = aws_iam_instance_profile.node.name

  # Require IMDSv2 and allow pods to reach the instance role through the container network.
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 2
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_volume_gb
    encrypted             = true
    delete_on_termination = true
  }

  # The first boot needs internet access to download k3s.
  depends_on = [
    aws_route_table_association.public,
    aws_vpc_security_group_egress_rule.node,
  ]

  user_data = <<-EOF
    #!/bin/bash
    set -euo pipefail
    curl -sfL https://get.k3s.io | INSTALL_K3S_CHANNEL=${var.k3s_channel} sh -s - --write-kubeconfig-mode 644
  EOF

  user_data_replace_on_change = true

  lifecycle {
    # A new Ubuntu release must not replace a running node.
    ignore_changes = [ami]
  }

  tags = { Name = "${local.name}-node" }
}
