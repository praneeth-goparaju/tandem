#!/bin/bash
# Nightly snapshot of the Obsidian vault into a separate git directory.
#
# Usage: vault_snapshot.sh <vault_path> <git_dir> [--allow-mass-deletion]
#
# The vault itself is never touched and gets no .git folder. All history lives
# in <git_dir>, which git is pointed at with --git-dir and --work-tree.
# Prints the new commit id, or "no changes" when nothing changed since the
# last snapshot. Any git failure stops the script with a non-zero exit code. So
# does a vault that would be recorded as deleted: a folder that could not be read,
# a vault without notes, or more than half of the files gone without
# --allow-mass-deletion.

set -euo pipefail

if [ "$#" -lt 2 ] || [ "$#" -gt 3 ] || { [ "$#" -eq 3 ] && [ "$3" != "--allow-mass-deletion" ]; }; then
    echo "usage: $0 <vault_path> <git_dir> [--allow-mass-deletion]" >&2
    exit 2
fi

VAULT_PATH="$1"
GIT_DIR="$2"

if [ ! -d "$VAULT_PATH" ]; then
    echo "vault path not found: $VAULT_PATH" >&2
    exit 1
fi

if [ -z "$(find "$VAULT_PATH" -mindepth 1 -name '.*' -prune -o -name '*.md' -print 2>/dev/null | head -n 1)" ]; then
    echo "no notes were found in $VAULT_PATH, so nothing was committed" >&2
    exit 1
fi

# Notes the snapshot should skip: Obsidian window layout files and the trash.
EXCLUDES=(
    ".obsidian/workspace*.json"
    ".trash/"
)

# Git runs with a fixed identity so it works where no git user is configured.
vault_git() {
    LC_ALL=C git -c user.name=vault-snapshot -c user.email=vault-snapshot@localhost \
        --git-dir="$GIT_DIR" --work-tree="$VAULT_PATH" "$@"
}

# First run: create the git directory.
if [ ! -d "$GIT_DIR" ]; then
    git init --bare --quiet "$GIT_DIR"
fi

# Add any missing exclusion line. Lines already in the file are kept as they are.
EXCLUDE_FILE="$GIT_DIR/info/exclude"
mkdir -p "$GIT_DIR/info"
touch "$EXCLUDE_FILE"
if [ -s "$EXCLUDE_FILE" ] && [ -n "$(tail -c 1 "$EXCLUDE_FILE")" ]; then
    echo >> "$EXCLUDE_FILE"
fi
for pattern in "${EXCLUDES[@]}"; do
    if ! grep -qxF -- "$pattern" "$EXCLUDE_FILE"; then
        echo "$pattern" >> "$EXCLUDE_FILE"
    fi
done

# git only warns about a folder it cannot open, and would commit its notes as deleted.
add_errors="$(vault_git add -A 2>&1 >/dev/null)" || {
    echo "$add_errors" >&2
    exit 1
}
if printf '%s\n' "$add_errors" | grep -qE 'could not open directory|Permission denied|Operation not permitted'; then
    echo "part of the vault could not be read, so nothing was committed: $add_errors" >&2
    exit 1
fi

if [ "${3:-}" != "--allow-mass-deletion" ] && vault_git rev-parse --quiet --verify HEAD >/dev/null; then
    total="$(vault_git ls-tree -r --name-only HEAD | wc -l | tr -d ' ')"
    lost="$(vault_git diff --cached -M -l0 --diff-filter=D --name-only | wc -l | tr -d ' ')"
    if [ "$lost" -gt 10 ] && [ $((lost * 2)) -gt "$total" ]; then
        echo "$lost of $total files are gone from the vault, so nothing was committed." \
            "If that is right, run this once with --allow-mass-deletion" >&2
        exit 1
    fi
fi

# Plain assignment, so set -e stops the script if git status fails.
changes="$(vault_git status --porcelain)"
if [ -z "$changes" ]; then
    echo "no changes"
    exit 0
fi

vault_git commit --quiet -m "vault snapshot $(date '+%Y-%m-%d %H:%M')"
vault_git rev-parse HEAD
