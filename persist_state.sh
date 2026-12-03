#!/usr/bin/env bash
# Commit + force-push state.json and heartbeat.json on the watch-state branch.
# Never prints remotes or tokens.
set -euo pipefail
DIR="${STATE_GIT_DIR:-${STATE_DIR:-.}}"
cd "$DIR"

redact() {
  sed -E \
    -e 's#x-access-token:[^@[:space:]]*@#x-access-token:[redacted]@#g' \
    -e 's#gho_[A-Za-z0-9_]+#[redacted]#g' \
    -e 's#github_pat_[A-Za-z0-9_]+#[redacted]#g' \
    -e 's#Bearer [A-Za-z0-9._~+/=-]+#Bearer [redacted]#g'
}

if [ ! -d .git ]; then
  echo "persist_state: no git dir in $DIR"
  exit 1
fi

git add -A -- state.json heartbeat.json
if git diff --cached --quiet; then
  echo "persist_state: no changes"
  exit 0
fi

export GIT_AUTHOR_NAME="museum-calendar-poller"
export GIT_AUTHOR_EMAIL="41898282+github-actions[bot]@users.noreply.github.com"
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME"
export GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"

if git rev-parse --verify HEAD >/dev/null 2>&1; then
  git commit --amend --reset-author -m "watch-state $(date -u +%Y-%m-%dT%H:%M:%SZ)" >/tmp/persist-out 2>/tmp/persist-err || {
    redact < /tmp/persist-err >&2
    exit 1
  }
else
  git commit -m "watch-state $(date -u +%Y-%m-%dT%H:%M:%SZ)" >/tmp/persist-out 2>/tmp/persist-err || {
    redact < /tmp/persist-err >&2
    exit 1
  }
fi

# Prefer a token-free remote URL; authenticate with an extra header when GITHUB_TOKEN is set.
if [ -n "${GITHUB_REPOSITORY:-}" ]; then
  git remote set-url origin "https://github.com/${GITHUB_REPOSITORY}.git" 2>/dev/null || \
    git remote add origin "https://github.com/${GITHUB_REPOSITORY}.git"
fi

push_cmd=(git)
if [ -n "${GITHUB_TOKEN:-}" ]; then
  push_cmd=(git -c "http.extraheader=AUTHORIZATION: bearer ${GITHUB_TOKEN}")
fi
if ! "${push_cmd[@]}" push --force origin HEAD:watch-state >/tmp/persist-out 2>/tmp/persist-err; then
  redact < /tmp/persist-err >&2
  exit 1
fi
echo "persist_state: pushed watch-state"
