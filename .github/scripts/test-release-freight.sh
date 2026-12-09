#!/usr/bin/env bash
set -euo pipefail

scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
scratch=$(mktemp -d)
trap 'find "$scratch" -depth -delete' EXIT
cd "$scratch"

git init -q -b main
git config user.name release-freight-test
git config user.email release-freight-test
git config commit.gpgsign false

export PAIR_REPO_URL=https://github.com/thunderbird/thunderbird-accounts.git
export KARGO_VERIFIED_IN=tb-stage

commit() {
  git commit -q --allow-empty -m "$1"
  git rev-parse HEAD
}

m1=$(commit m1)
m2=$(commit m2)
m3=$(commit m3)

git switch -q --orphan kargo/accounts-pairs
record() {
  cat > pair.yaml <<EOF
revision: "$1"
version: "1.0.0"
run: 1
accounts:
  image: ghcr.io/thunderbird/thunderbird-accounts
  digest: sha256:$(printf '%064d' 1)
  revision: "$2"
keycloak:
  image: ghcr.io/thunderbird/thunderbird-accounts-keycloak
  digest: sha256:$(printf '%064d' 2)
  revision: "$3"
EOF
  git add pair.yaml
  commit "record $1"
}
r1=$(record "$m1" "$m1" "$m1")
r2=$(record "$m2" "$m2" "$m1")
r3=$(record "$m3" "$m3" "$m3")
r4=$(record "$m3" "$m3" "$m3")
git switch -q main

legacy() {
  jq -nc --arg name "$1" --arg accounts "$2" --arg keycloak "$3" '
    {metadata: {name: $name}, images: [
      {repoURL: "ghcr.io/thunderbird/thunderbird-accounts", annotations: {"org.opencontainers.image.revision": $accounts}},
      {repoURL: "ghcr.io/thunderbird/thunderbird-accounts-keycloak", annotations: {"org.opencontainers.image.revision": $keycloak}}]}'
}
committed() {
  jq -nc --arg name "$1" --arg id "$2" --arg repo "$PAIR_REPO_URL" \
    '{metadata: {name: $name}, commits: [{repoURL: $repo, id: $id}]}'
}
jq -n --argjson items "[$(legacy legacy "$m1" "$m1"),$(legacy ahead "$m3" "$m1"),$(legacy bare "" "$m1"),
  $(committed f2 "$r2"),$(committed f3 "$r3")]" '{groups: {"": {items: $items}}}' > freight.json

normalized='[{"name":"f2","alias":"","at":"-","commits":["'$r2'"],"verifiedIn":["tb-dev","tb-stage"]},
  {"name":"f3","alias":"","at":"-","commits":["'$r3'"],"verifiedIn":["tb-dev"]},
  {"name":"legacy","alias":"","at":"-","commits":[],"verifiedIn":["tb-stage"]}]'

expect_match() {
  local commit=$1 expected=$2 freights=${3:-$normalized} actual
  actual=$(bash "$scripts/match-release-freight.sh" "$commit" <<< "$freights")
  if [[ "$actual" != "$expected" ]]; then
    printf 'Match %s: expected %s, got %s\n' "$commit" "$expected" "$actual" >&2
    exit 1
  fi
}

expect_match "$r2" 'verified f2 -'
expect_match "$r3" 'unverified f3 -'
expect_match "$r1" "superseded f2 $r2"
expect_match "$r4" 'missing - -'
expect_match "$r2" 'duplicate 2 -' "$(jq -c '. + [.[0] | .name = "copy"]' <<< "$normalized")"

expect_order() {
  local current=$1 candidate=$2 message=${3-} actual
  if actual=$(bash "$scripts/check-release-order.sh" freight.json "$current" "$candidate" 2>&1); then
    if [[ -n "$message" ]]; then
      printf 'Order %s -> %s: expected failure %s\n' "$current" "$candidate" "$message" >&2
      exit 1
    fi
  elif [[ -z "$message" || "$actual" != *"$message"* ]]; then
    printf 'Order %s -> %s: expected %s, got %s\n' "$current" "$candidate" "${message:-success}" "$actual" >&2
    exit 1
  fi
}

expect_order legacy "$r2"
expect_order f2 "$r3"
expect_order f3 "$r2" "record $r2 does not follow current record $r3"
expect_order ahead "$r2" "the accounts image would move from $m3 to $m2"
expect_order bare "$r2" 'current Freight bare has no accounts source revision'
expect_order missing "$r2" 'current Freight missing is not in the Freight list'

printf '%s\n' 'Release Freight checks passed.'
