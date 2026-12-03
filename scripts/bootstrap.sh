#!/usr/bin/env bash
# Brings a freshly applied cluster under Git. Installs the two things that must exist
# before Argo CD can read this private repo, then hands everything else to Argo CD:
#   1. External Secrets Operator, which turns the GitHub App in Secrets Manager into
#      Argo CD's repository credential (platform/secrets/)
#   2. Argo CD, then the root app, which syncs platform/apps/
#
# Run from the repo root after `terraform apply` of infra/cluster, with kubectl pointed
# at the cluster. Safe to rerun. Needs: helm, kubectl.
# Optional: REVISION, the branch or commit to track (default main).
set -euo pipefail

revision="${REVISION:-main}"
repo_url="https://github.com/svetomir/llm-inference-eks"
eso_chart_version="2.15.0"
argocd_chart_version="10.20.4"
root="$(cd "$(dirname "$0")/.." && pwd)"

# Retry a step that can race a webhook that has just started.
retry() {
  for attempt in 1 2 3 4 5 6 7 8 9 10; do
    "$@" && return 0
    echo "attempt $attempt/10 failed, retrying in 6s" >&2
    sleep 6
  done
  return 1
}

echo "Installing External Secrets Operator (chart ${eso_chart_version})..."
helm upgrade --install external-secrets external-secrets \
  --repo https://charts.external-secrets.io \
  --version "$eso_chart_version" \
  --namespace external-secrets --create-namespace \
  --values "$root/platform/external-secrets/values.yaml" \
  --wait

echo "Installing Argo CD (chart ${argocd_chart_version})..."
helm upgrade --install argocd argo-cd \
  --repo https://argoproj.github.io/argo-helm \
  --version "$argocd_chart_version" \
  --namespace argocd --create-namespace \
  --values "$root/platform/argocd/values.yaml" \
  --wait

echo "Syncing Argo CD's repository credential from Secrets Manager..."
retry kubectl apply -f "$root/platform/secrets/"
kubectl -n argocd wait externalsecret/repo-llm-inference-eks \
  --for=condition=Ready --timeout=2m

echo "Creating the root app (tracking ${revision})..."
kubectl apply -f - <<EOF
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: root
  namespace: argocd
spec:
  project: default
  source:
    repoURL: ${repo_url}
    targetRevision: ${revision}
    path: platform/apps
    helm:
      valuesObject:
        repoURL: ${repo_url}
        revision: ${revision}
  destination:
    server: https://kubernetes.default.svc
    namespace: argocd
  syncPolicy:
    automated:
      prune: true
      selfHeal: true
EOF

echo "Done. Watch the apps sync with:"
echo "  kubectl -n argocd get applications -w"
