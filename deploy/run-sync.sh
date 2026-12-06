#!/usr/bin/env bash
# Commit and push whatever has accumulated. Kept separate from the watcher
# so a continuous poller is not making a git commit every forty seconds.
set -uo pipefail
cd /opt/board
git add -A data/ docs/ 2>/dev/null || true
if git diff --staged --quiet; then
  echo "nothing to push"
  exit 0
fi
git commit -q -m "board $(date -u '+%Y-%m-%d %H:%M UTC')"
for i in 1 2 3; do
  git fetch --depth=20 origin main -q || true
  git rebase origin/main -q 2>/dev/null || {
    git checkout --theirs -- data/ docs/ 2>/dev/null || true
    git add -A data/ docs/ 2>/dev/null || true
    GIT_EDITOR=true git rebase --continue >/dev/null 2>&1 || git rebase --abort || true
  }
  if git push origin HEAD:main -q 2>/dev/null; then echo "pushed"; exit 0; fi
  sleep 4
done
echo "push failed after 3 tries"
