#!/usr/bin/env bash
# Removes what Karpenter created outside Terraform, so `terraform destroy` of
# infra/cluster succeeds:
# - its nodes, whose network interfaces would block deleting the VPC
# - the instance profiles it made for each EC2NodeClass, which would block deleting
#   the node IAM role
#
# Run from the repo root with kubectl pointed at the cluster, then destroy.
set -euo pipefail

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

echo "Karpenter's nodes and instance profiles are gone. Next:"
echo "  terraform -chdir=infra/cluster destroy"
