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
    -e 's#Bearer [A-Za-z0-9._~+/=-]+#Bearer [redacted]#g' \
    -e 's#AUTHORIZATION: basic [A-Za-z0-9+/=]+#AUTHORIZATION: basic [redacted]#g'
}

if [ ! -d .git ] && [ ! -f .git ]; then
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

# GitHub Actions tokens auth as basic x-access-token, not bearer. Prefer the
# extraheader already installed by actions/checkout on this worktree; add one
# only if GITHUB_TOKEN is present (written to a temp git config, not printed).
cfg=(git)
if [ -n "${GITHUB_TOKEN:-}" ]; then
  b64="$(printf 'x-access-token:%s' "$GITHUB_TOKEN" | openssl base64 -A)"
  cfg=(git -c "http.https://github.com/.extraheader=AUTHORIZATION: basic ${b64}")
fi
if ! "${cfg[@]}" push --force origin HEAD:watch-state >/tmp/persist-out 2>/tmp/persist-err; then
  redact < /tmp/persist-err >&2
  exit 1
fi
echo "persist_state: pushed watch-state"
