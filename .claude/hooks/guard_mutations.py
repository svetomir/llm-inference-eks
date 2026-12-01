#!/usr/bin/env python3
"""PreToolUse hook: stop Claude Code from running commands that change infrastructure.

The agent proposes, CI plans and checks, the human applies. This hook denies Bash
commands that would apply, destroy or mutate infrastructure, so the human runs them.
It is a seatbelt, not a sandbox: it parses common shell shapes, not every possible one.
"""

import json
import os
import re
import shlex
import sys

WRAPPERS = {"sudo", "env", "time", "command", "exec", "nohup", "xargs", "nice", "timeout"}
SHELLS = {"bash", "sh", "zsh"}

TERRAFORM_VERBS = {"apply", "destroy", "import", "taint", "untaint", "force-unlock"}
TERRAFORM_STATE_VERBS = {"rm", "mv", "push", "replace-provider"}

KUBECTL_VERBS = {
    "apply", "create", "delete", "edit", "patch", "replace", "scale", "autoscale",
    "label", "annotate", "taint", "drain", "cordon", "uncordon", "set", "expose",
    "run", "debug",
}
KUBECTL_ROLLOUT_VERBS = {"restart", "undo", "pause", "resume"}
KUBECTL_VALUE_FLAGS = {
    "-n", "--namespace", "--context", "--kubeconfig", "--cluster", "--user",
    "-s", "--server", "-l", "--selector", "-c", "--container", "-f", "--filename",
    "-o", "--output",
}

HELM_VERBS = {"install", "upgrade", "uninstall", "un", "delete", "del", "rollback"}
HELM_VALUE_FLAGS = {"-n", "--namespace", "--kube-context", "--kubeconfig"}

ARGOCD_VERBS = {
    "sync", "delete", "create", "set", "unset", "rollback", "terminate-op",
    "patch", "edit", "add", "rm", "run",
}

AWS_VALUE_FLAGS = {
    "--profile", "--region", "--output", "--query", "--endpoint-url", "--color",
    "--ca-bundle", "--cli-read-timeout", "--cli-connect-timeout", "--cli-binary-format",
}
AWS_MUTATING_PREFIXES = (
    "create-", "delete-", "put-", "update-", "terminate-", "run-", "modify-",
    "attach-", "detach-", "start-", "stop-", "request-", "associate-",
    "disassociate-", "authorize-", "revoke-", "register-", "deregister-",
    "reboot-", "release-", "allocate-", "cancel-", "enable-", "disable-", "set-",
    "tag-", "untag-", "import-", "restore-", "copy-", "reset-", "replace-",
    "send-", "publish-", "execute-", "purchase-", "accept-", "reject-",
)
AWS_MUTATING_OPS = {"deploy", "invoke"}
AWS_ALLOWED_OPS = {"update-kubeconfig"}  # writes the local kubeconfig only
AWS_S3_MUTATING = {"cp", "mv", "rm", "sync", "mb", "rb"}

SEPARATORS = re.compile(r"\|\||&&|[;|&\n()`]|\$\(")


def tokens_of(segment):
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def positionals(args, value_flags):
    """Non-flag arguments, skipping the values of flags that take one."""
    out, skip = [], False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg.startswith("-"):
            if "=" not in arg and arg in value_flags:
                skip = True
            continue
        out.append(arg)
    return out


def check_tool(tool, args):
    """Return a reason string if this invocation mutates infrastructure."""
    if tool in ("terraform", "tofu"):
        pos = positionals(args, set())
        if pos and pos[0] in TERRAFORM_VERBS:
            return f"terraform {pos[0]}"
        if len(pos) > 1 and pos[0] == "state" and pos[1] in TERRAFORM_STATE_VERBS:
            return f"terraform state {pos[1]}"
    elif tool == "kubectl":
        pos = positionals(args, KUBECTL_VALUE_FLAGS)
        if pos and pos[0] in KUBECTL_VERBS:
            return f"kubectl {pos[0]}"
        if len(pos) > 1 and pos[0] == "rollout" and pos[1] in KUBECTL_ROLLOUT_VERBS:
            return f"kubectl rollout {pos[1]}"
    elif tool == "helm":
        pos = positionals(args, HELM_VALUE_FLAGS)
        if pos and pos[0] in HELM_VERBS:
            return f"helm {pos[0]}"
    elif tool == "argocd":
        pos = positionals(args, set())
        hit = next((p for p in pos[:3] if p in ARGOCD_VERBS), None)
        if hit:
            return f"argocd {hit}"
    elif tool == "aws":
        pos = positionals(args, AWS_VALUE_FLAGS)
        if len(pos) > 1:
            service, op = pos[0], pos[1]
            if service == "s3" and op in AWS_S3_MUTATING:
                return f"aws s3 {op}"
            if op in AWS_ALLOWED_OPS:
                return None
            if op in AWS_MUTATING_OPS or op.startswith(AWS_MUTATING_PREFIXES):
                return f"aws {service} {op}"
    return None


def check_command(command, depth=0):
    if depth > 3:
        return None
    for segment in SEPARATORS.split(command):
        toks = tokens_of(segment.strip())
        while toks and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0]) or toks[0] in WRAPPERS):
            toks = toks[1:]
        if not toks:
            continue
        tool = os.path.basename(toks[0])
        if tool in SHELLS and "-c" in toks[1:-1]:
            reason = check_command(toks[toks.index("-c") + 1], depth + 1)
        elif tool == "eval":
            reason = check_command(" ".join(toks[1:]), depth + 1)
        else:
            reason = check_tool(tool, toks[1:])
        if reason:
            return reason
    return None


def main():
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return 0
    command = (payload.get("tool_input") or {}).get("command") or ""
    reason = check_command(command)
    if reason:
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    f"Blocked `{reason}`: in this repo the human applies infrastructure "
                    "changes. Give them the exact command to run and what to expect instead."
                ),
            }
        }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
