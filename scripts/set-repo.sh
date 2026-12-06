#!/usr/bin/env bash
# Point every link/installer default at your GitHub repository.
#   bash scripts/set-repo.sh <github-user-or-org> [repo-name]
set -euo pipefail
cd "$(dirname "$0")/.."
OWNER="${1:?usage: scripts/set-repo.sh <owner> [repo]}"
REPO="${2:-xcoef}"
[[ "$OWNER/$REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || { echo "invalid owner/repo"; exit 1; }
files=$(grep -rl --exclude-dir=.git --exclude=set-repo.sh "YOUR_GITHUB_USER/xcoef" . || true)
[[ -n "$files" ]] || { echo "nothing to replace (already set?)"; exit 0; }
for f in $files; do
  sed -i "s#YOUR_GITHUB_USER/xcoef#$OWNER/$REPO#g" "$f"
  echo "updated $f"
done
echo "done -> https://github.com/$OWNER/$REPO"
