# Tailscale subnet router: the way in to the private API endpoint.
# - Sits in a private subnet with no public IP and no inbound rules.
# - Joins your tailnet as an ephemeral node tagged var.tailscale_tag and advertises the
#   VPC CIDR. EKS resolves a private endpoint through public DNS to VPC IPs, so kubectl
#   reaches it with a standard kubeconfig.
# - Only relays traffic: kubectl still authenticates to EKS with your IAM role.

data "aws_secretsmanager_secret" "tailscale" {
  name = var.tailscale_secret_name
}

data "aws_ssm_parameter" "router_ami" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

data "aws_iam_policy_document" "router_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "router" {
  name               = "${var.cluster_name}-tailscale-router"
  assume_role_policy = data.aws_iam_policy_document.router_assume.json
}

# Break-glass shell through SSM Session Manager, for when Tailscale doesn't come up.
resource "aws_iam_role_policy_attachment" "router_ssm" {
  role       = aws_iam_role.router.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

data "aws_iam_policy_document" "router_secret" {
  statement {
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [data.aws_secretsmanager_secret.tailscale.arn]
  }
}

resource "aws_iam_role_policy" "router_secret" {
  name   = "tailscale-oauth-secret"
  role   = aws_iam_role.router.id
  policy = data.aws_iam_policy_document.router_secret.json
}

resource "aws_iam_instance_profile" "router" {
  name = "${var.cluster_name}-tailscale-router"
  role = aws_iam_role.router.name
}

resource "aws_security_group" "router" {
  name        = "${var.cluster_name}-tailscale-router"
  description = "Tailscale subnet router: no inbound"
  vpc_id      = module.vpc.vpc_id
}

resource "aws_vpc_security_group_egress_rule" "router_https" {
  security_group_id = aws_security_group.router.id
  description       = "Tailscale control plane and DERP relays, packages, Secrets Manager, EKS API"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_egress_rule" "router_udp" {
  security_group_id = aws_security_group.router.id
  description       = "WireGuard and STUN, for direct connections where the NAT allows them"
  ip_protocol       = "udp"
  from_port         = 0
  to_port           = 65535
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_ingress_rule" "api_from_router" {
  security_group_id            = module.eks.cluster_security_group_id
  description                  = "Kubernetes API from the Tailscale subnet router"
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
  referenced_security_group_id = aws_security_group.router.id
}

resource "aws_instance" "router" {
  #checkov:skip=CKV_AWS_126:Basic monitoring is enough for a router that lives one session.
  ami = data.aws_ssm_parameter.router_ami.insecure_value
  # Not t4g.nano: with 0.5 GiB, dnf runs out of memory loading Amazon Linux's package
  # metadata while installing Tailscale.
  instance_type               = "t4g.micro"
  subnet_id                   = module.vpc.private_subnets[0]
  vpc_security_group_ids      = [aws_security_group.router.id]
  iam_instance_profile        = aws_iam_instance_profile.router.name
  associate_public_ip_address = false
  ebs_optimized               = true

  user_data = templatefile("${path.module}/tailscale-router.sh.tftpl", {
    region     = var.region
    secret_arn = data.aws_secretsmanager_secret.tailscale.arn
    tag        = var.tailscale_tag
    vpc_cidr   = local.vpc_cidr
    hostname   = "${var.cluster_name}-router"
  })
  user_data_replace_on_change = true

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    encrypted = true
  }

  tags = {
    Name = "${var.cluster_name}-tailscale-router"
  }

  # The boot script needs the internet through the NAT gateway. Without this, the router
  # can boot as soon as its subnet exists, before the NAT gateway and its route do.
  depends_on = [module.vpc]

  lifecycle {
    # A newer AMI shouldn't replace the router mid-session; the next apply picks it up.
    ignore_changes = [ami]
  }
}
