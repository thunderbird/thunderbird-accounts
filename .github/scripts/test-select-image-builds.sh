#!/usr/bin/env bash
set -euo pipefail

selector="$(cd "$(dirname "$0")" && pwd)/select-image-builds.sh"
scratch=$(mktemp -d)
trap 'find "$scratch" -depth -delete' EXIT

git init --bare --quiet "$scratch/remote"
git init --initial-branch=main --quiet "$scratch/work"
cd "$scratch/work"
git remote add origin "$scratch/remote"
git config user.name Test
git config user.email test
git config commit.gpgsign false

change() {
  local path
  for path in "$@"; do
    mkdir -p "$(dirname "$path")"
    printf '%s\n' "$RANDOM" >> "$path"
  done
  git add -A
  git commit --quiet -m "change $*"
  git rev-parse HEAD
}

record_ref=refs/heads/kargo/accounts-pairs
record() {
  local revision=$1 accounts=$2 keycloak=$3 blob tree parent=()
  blob=$(git hash-object -w --stdin <<EOF
revision: "$revision"
version: "1.0.0"
run: 1
accounts:
  image: ghcr.io/thunderbird/thunderbird-accounts
  digest: sha256:$(printf '%064d' 1)
  revision: "$accounts"
keycloak:
  image: ghcr.io/thunderbird/thunderbird-accounts-keycloak
  digest: sha256:$(printf '%064d' 2)
  revision: "$keycloak"
${4-}
EOF
)
  tree=$(printf '100644 blob %s\tpair.yaml\n' "$blob" | git mktree)
  if git --git-dir="$scratch/remote" rev-parse --verify --quiet "$record_ref" > /dev/null; then
    parent=(-p "$(git --git-dir="$scratch/remote" rev-parse "$record_ref")")
  fi
  git push --quiet origin "$(git commit-tree "$tree" "${parent[@]}" -m record):$record_ref"
}

expect() {
  local sha=$1 event=$2 accounts=$3 keycloak=$4 actual
  actual=$(GITHUB_SHA=$sha GITHUB_EVENT_NAME=$event GITHUB_OUTPUT='' bash "$selector" | grep -v '^::warning::')
  local recorded
  recorded=$(git --git-dir="$scratch/remote" rev-parse --verify --quiet "$record_ref" || true)
  local expected
  expected=$(printf '%s\n' "record=$recorded" "accounts-changed=$accounts" "keycloak-changed=$keycloak")
  if [[ "$actual" != "$expected" ]]; then
    printf 'At %s (%s) expected\n%s\ngot\n%s\n' "$sha" "$event" "$expected" "$actual" >&2
    exit 1
  fi
}

base=$(change src/app.py keycloak/realm.json)
git push --quiet origin main
expect "$base" push false false
expect "$base" workflow_dispatch true true

record "$base" "$base" "$base"
expect "$base" push false false
expect "$base" workflow_dispatch true true

keycloak_change=$(change keycloak/realm.json)
expect "$keycloak_change" push false true

accounts_change=$(change src/app.py)
expect "$accounts_change" push true true

record "$accounts_change" "$accounts_change" "$accounts_change"
docs=$(change docs/notes.md)
expect "$docs" push false false
theme=$(change keycloak/themes/tbpro/assets/theme.css)
expect "$theme" push true true
record "$theme" "$theme" "$theme"
version=$(change pyproject.toml)
expect "$version" push true false
record "$version" "$version" "$theme"
lockfile=$(change package.json package-lock.json)
expect "$lockfile" push true true
record "$lockfile" "$lockfile" "$lockfile"
hidden=$(change keycloak/.hidden)
expect "$hidden" push false true

unrelated=$(git commit-tree "$(git mktree < /dev/null)" -m unrelated)
record "$hidden" "$hidden" "$unrelated"
expect "$hidden" push false true

record "$hidden" "$hidden" "$hidden" 'note: extra'
if GITHUB_SHA=$hidden GITHUB_EVENT_NAME=push bash "$selector" > "$scratch/result" 2>&1; then
  echo 'Expected an invalid record to stop selection' >&2
  exit 1
fi
grep -Fq 'cannot be used as a build baseline' "$scratch/result"

echo 'Image build selection tests passed.'
