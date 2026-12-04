#!/usr/bin/env bash
# Removes what Karpenter created outside Terraform, so `terraform destroy` of
# infra/cluster succeeds:
# - its nodes, whose network interfaces would block deleting the VPC
# - the instance profiles it made for each EC2NodeClass, which would block deleting
#   the node IAM role
# - network interfaces the VPC CNI left behind on those nodes, which would block
#   deleting their subnet and the node security group
#
# Run from the repo root with kubectl pointed at the cluster and AWS credentials for
# the account, then destroy. Optional: CLUSTER_NAME (default llm-inference).
set -euo pipefail

cluster_name="${CLUSTER_NAME:-llm-inference}"

echo "Stopping Argo CD from recreating NodePools..."
# The root app first: it would otherwise put the child's sync policy back.
kubectl -n argocd patch application root --type merge \
  -p '{"spec":{"syncPolicy":{"automated":null}}}'
kubectl -n argocd patch application karpenter-nodepools --type merge \
  -p '{"spec":{"syncPolicy":{"automated":null}}}'

echo "Deleting NodePools; Karpenter drains and terminates their nodes..."
kubectl delete nodepools --all

if kubectl get nodeclaims -o name | grep -q .; then
  kubectl wait --for=delete nodeclaims --all --timeout=15m
fi

echo "Deleting EC2NodeClasses; Karpenter removes their instance profiles..."
kubectl delete ec2nodeclasses --all --timeout=5m

echo "Deleting network interfaces the VPC CNI left behind..."
# When a node terminates in the middle of the CNI's cleanup, a detached interface
# (described aws-K8S-<instance id>) can stay behind. On 2026-12-04 one held up
# destroy for 55 minutes. Only detached CNI interfaces in this cluster's VPC.
vpc_id="$(aws eks describe-cluster --name "$cluster_name" \
  --query cluster.resourcesVpcConfig.vpcId --output text)"
sleep 30 # detachments finish shortly after the instances terminate
leftovers="$(aws ec2 describe-network-interfaces \
  --filters "Name=vpc-id,Values=$vpc_id" Name=status,Values=available \
  "Name=description,Values=aws-K8S-*" \
  --query 'NetworkInterfaces[].NetworkInterfaceId' --output text)"
for eni in $leftovers; do
  echo "  $eni"
  aws ec2 delete-network-interface --network-interface-id "$eni"
done

echo "Karpenter's nodes, instance profiles and leftover interfaces are gone. Next:"
echo "  terraform -chdir=infra/cluster destroy"
