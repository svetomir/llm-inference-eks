# cluster

The per-session stack: applied at the start of a working session, destroyed at the end.

- **VPC `10.42.0.0/16`:** three zones, a private /19 per zone for nodes and pods, a public /24 per zone, one NAT gateway, and an S3 gateway endpoint so model weights skip the NAT gateway.
- **EKS 1.37, private:** the API endpoint is reachable only from inside the VPC. Access entries only, with cluster admin for the IAM Identity Center `AdministratorAccess` role. EKS Pod Identity for workload IAM. Kubernetes API data is encrypted with the default AWS-owned key. Control plane logs are kept 7 days.
- **Tailscale subnet router:** a `t4g.micro` in a private subnet with no public IP and no inbound rules. It joins your tailnet as an ephemeral node and advertises the VPC CIDR, so kubectl on your laptop reaches the private endpoint. Its auth secret comes from Secrets Manager at boot.
- **System node group:** 2 × `t4g.large` (Graviton, arm64) on demand, for CoreDNS, ArgoCD and the Karpenter controller.
- **Karpenter, AWS side:** controller role (Pod Identity), node role, and the interruption queue with its EventBridge rules.
- **External Secrets Operator, AWS side:** a Pod Identity role that can read only the Secrets Manager secrets listed in `external_secrets.tf`.
- **Serving, AWS side** (`serving.tf`): Pod Identity roles for vLLM (reads `models/` in the model bucket) and the model sync job (writes it).

Terraform here talks only to AWS APIs, never to Kubernetes. CI can plan the stack whether or not the cluster exists, and `destroy` never needs to reach the cluster. Everything inside the cluster (Karpenter itself, NodePools, add-ons) comes from `platform/` through ArgoCD.

## Module pins

The VPC and EKS modules are pinned to Git commits, not registry versions: a version resolves to a Git tag, and a tag can be moved to different code. Checkov enforces this (`CKV_TF_1`). To upgrade, look up the new tag's commit and replace the `ref`; if the output has a line ending in `^{}`, use that one.

```bash
git ls-remote --tags \
  https://github.com/terraform-aws-modules/terraform-aws-eks \
  'v21.31.0*'
```

| Module | Version | Commit |
| --- | --- | --- |
| terraform-aws-eks (root and `modules/karpenter`) | v21.30.2 | `25c846a3` |
| terraform-aws-vpc | v6.9.0 | `de96717f` |

## Cost

About $0.29 an hour while the cluster is up, before any GPU node, at us-east-1 on-demand list prices:

| Item | $/hour |
| --- | --- |
| EKS control plane | 0.10 |
| NAT gateway (plus $0.045 per GB through it) | 0.045 |
| 2 × t4g.large | 0.134 |
| t4g.micro Tailscale router | 0.008 |

## Once per tailnet

1. In the Tailscale admin console, **Access controls**, add the tag and let it approve its own route:

   ```json
   "tagOwners": {
     "tag:llm-inference-router": ["autogroup:admin"]
   },
   "autoApprovers": {
     "routes": {
       "10.42.0.0/16": ["tag:llm-inference-router"]
     }
   }
   ```

   Your access rules must also let your devices reach `10.42.0.0/16` on TCP 443. The default allow-all policy does, but it also lets the router reach your devices.

2. Under **Settings → Trust credentials**, create an OAuth client with the `auth_keys` scope (write) and the tag `tag:llm-inference-router`. Copy the client secret; it's shown once.

3. Store it in the secret `infra/bootstrap` created:

   ```bash
   read -rs TS_SECRET
   aws secretsmanager put-secret-value \
     --secret-id llm-inference/tailscale-oauth \
     --secret-string "$TS_SECRET"
   unset TS_SECRET
   ```

## Once per laptop and clone

Install the Tailscale app and sign in to your tailnet. macOS accepts subnet routes automatically. Then:

```bash
brew install kubectl
cp infra/cluster/terraform.tfvars.example \
  infra/cluster/terraform.tfvars
```

## Session

Up (the apply takes about 15 minutes):

```bash
terraform -chdir=infra/cluster init \
  -backend-config=../backend.hcl
terraform -chdir=infra/cluster plan -out=tfplan
terraform -chdir=infra/cluster apply tfplan
```

The router needs a minute or two after the apply to join the tailnet. `tailscale status` then lists `llm-inference-router`. Then:

```bash
aws eks update-kubeconfig --region us-east-1 \
  --name llm-inference --alias llm-inference
kubectl get nodes
```

Down:

```bash
terraform -chdir=infra/cluster destroy
```

The router's ephemeral node leaves the tailnet on its own soon after.

If `platform/` was bootstrapped, run `scripts/teardown.sh` before `destroy`. It has Karpenter remove what it created outside Terraform: its nodes, whose network interfaces would block deleting the VPC, and its instance profiles, which would block deleting the node role. It then deletes network interfaces the VPC CNI left behind.

If `destroy` still stalls on a private subnet or the node security group, and then fails with `DependencyViolation`, look for a detached interface the VPC CNI left behind, described `aws-K8S-<instance id>`. One can still appear during `destroy`, from the system nodes.

```bash
aws ec2 describe-network-interfaces \
  --filters Name=status,Values=available \
  'Name=description,Values=aws-K8S-*' \
  --query 'NetworkInterfaces[].[NetworkInterfaceId,SubnetId]' \
  --output table
```

Delete each one with `aws ec2 delete-network-interface --network-interface-id <id>`, then run `destroy` again.

Next in a session: `platform/README.md`.

If the router never joins, open a shell on it through SSM (`aws ssm start-session --target` plus the `tailscale_router_instance_id` output) and check `/var/log/cloud-init-output.log`.
