locals {
  # Advertised over Tailscale, so it must not overlap the LAN of whoever connects.
  # Many home routers use 10.0.x.x; 10.42.x.x is rarely taken.
  vpc_cidr = "10.42.0.0/16"

  # Zone IDs, which the VPC module accepts in place of names.
  azs = var.availability_zone_ids
}

module "vpc" {
  # v6.9.0, pinned to its commit (see "Module pins" in README.md).
  source = "git::https://github.com/terraform-aws-modules/terraform-aws-vpc.git?ref=de96717ffa9ef9315ea14687055c0d53f85db5c6"

  name = var.cluster_name
  cidr = local.vpc_cidr
  azs  = local.azs

  # Private: a /19 per zone for nodes and pods, since the VPC CNI gives every pod a VPC IP.
  # Public: a /24 per zone for the NAT gateway and internet-facing load balancers.
  private_subnets = [for i in range(length(local.azs)) : cidrsubnet(local.vpc_cidr, 3, i)]
  public_subnets  = [for i in range(length(local.azs)) : cidrsubnet(local.vpc_cidr, 8, 96 + i)]

  # One NAT gateway for the whole VPC. A zone outage would cut egress for the other
  # zones, which is acceptable for a cluster that lives for one session.
  enable_nat_gateway   = true
  single_nat_gateway   = true
  enable_dns_hostnames = true

  public_subnet_tags = {
    "kubernetes.io/role/elb" = 1
  }

  private_subnet_tags = {
    "kubernetes.io/role/internal-elb" = 1
    "karpenter.sh/discovery"          = var.cluster_name
  }
}

# Model weights come from S3. The NAT gateway charges per GB processed; this gateway
# endpoint routes S3 traffic around it at no charge.
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = module.vpc.vpc_id
  service_name      = "com.amazonaws.${var.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = module.vpc.private_route_table_ids

  tags = {
    Name = "${var.cluster_name}-s3"
  }
}
