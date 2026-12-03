# Holds the Tailscale OAuth client secret for the cluster's subnet router. Terraform
# creates the secret but never its value, so the value stays out of state and Git: set it
# once with `aws secretsmanager put-secret-value` (see README).
resource "aws_secretsmanager_secret" "tailscale" {
  #checkov:skip=CKV_AWS_149:The AWS managed key is enough for one secret with one reader.
  #checkov:skip=CKV2_AWS_57:Rotated in the Tailscale console, which Secrets Manager can't drive.
  name        = "llm-inference/tailscale-oauth"
  description = "Tailscale OAuth client secret (auth_keys scope) for the cluster's subnet router."
}
