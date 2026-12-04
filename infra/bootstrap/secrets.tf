# Holds the Tailscale OAuth client secret for the cluster's subnet router. Terraform
# creates the secret but never its value, so the value stays out of state and Git: set it
# once with `aws secretsmanager put-secret-value` (see README).
resource "aws_secretsmanager_secret" "tailscale" {
  #checkov:skip=CKV_AWS_149:The AWS managed key is enough for one secret with one reader.
  #checkov:skip=CKV2_AWS_57:Rotated in the Tailscale console, which Secrets Manager can't drive.
  name        = "llm-inference/tailscale-oauth"
  description = "Tailscale OAuth client secret (auth_keys scope) for the cluster's subnet router."
}

# Holds the GitHub App that Argo CD reads this repo with, as JSON:
# {"appID": "...", "installationID": "...", "privateKey": "-----BEGIN ..."}.
# scripts/bootstrap.sh reads it and hands it to Argo CD. Same rule as above: Terraform
# creates the secret, never its value.
resource "aws_secretsmanager_secret" "argocd_github_app" {
  #checkov:skip=CKV_AWS_149:The AWS managed key is enough for one secret read only by the human's bootstrap.
  #checkov:skip=CKV2_AWS_57:The key is rotated in GitHub's App settings, which Secrets Manager can't drive.
  name        = "llm-inference/argocd-github-app"
  description = "GitHub App (ID, installation ID, private key) that Argo CD reads the repo with."
}

# The API key vLLM requires on every request (--api-key), as a plain string. ESO copies it
# into the serving namespace; benchmark clients read it from here.
resource "aws_secretsmanager_secret" "vllm_api_key" {
  #checkov:skip=CKV_AWS_149:The AWS managed key is enough for one secret with one in-cluster reader.
  #checkov:skip=CKV2_AWS_57:Rotated by hand: put a new value and ESO picks it up.
  name        = "llm-inference/vllm-api-key"
  description = "API key the vLLM server requires (--api-key)."
}
