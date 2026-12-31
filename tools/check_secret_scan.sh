#!/usr/bin/env bash
# Prove that the secret scan of CI finds a token in an old commit: a scan that looks
# at nothing also passes. Makes a repository of its own in a temporary folder.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
folder="$(mktemp -d)"
trap 'rm -rf "$folder"' EXIT
cd "$folder"
git init -q
git config user.name check
git config user.email someone@users.noreply.github.com
cp "$root/.pre-commit-config.yaml" .
# Put together here, so that this file itself holds nothing that looks like a token.
printf 'token = "%s_%s"\n' ghp "$(printf 'kQ7vZ2mX9tB4wR6yN1cL%s' 8sD3fG5hJ0pA2eU4)" > planted.txt
git add . && git commit -q --no-verify -m "a token"
git rm -q planted.txt && git commit -q --no-verify -m "removed again"
if output="$(pre-commit run gitleaks-history --hook-stage manual --all-files 2>&1)"; then
    echo "The secret scan passed although the history holds a planted token:" >&2
    echo "$output" >&2
    exit 1
fi
if ! grep -q "leaks found" <<<"$output"; then
    echo "The secret scan failed for another reason than the planted token:" >&2
    echo "$output" >&2
    exit 1
fi
echo "The secret scan finds a planted token."
