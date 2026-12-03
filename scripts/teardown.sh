#!/usr/bin/env bash
# Removes the nodes Karpenter launched, so `terraform destroy` of infra/cluster can
# delete the VPC. Terraform doesn't know about Karpenter's instances, and their network
# interfaces would block the VPC's deletion.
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

echo "Karpenter's nodes are gone. Next:"
echo "  terraform -chdir=infra/cluster destroy"
