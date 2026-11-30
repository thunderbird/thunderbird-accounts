#!/usr/bin/env bash
set -euo pipefail

read_pair_record="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/read-pair-record.sh"
pair_record_branch=kargo/accounts-pairs

release_sha=$1
ref="refs/remotes/origin/$pair_record_branch"

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

git show-ref --verify --quiet "$ref" || fail "branch $pair_record_branch was not found"
commits=$(git rev-list --first-parent "$ref") || fail "could not read the history of $pair_record_branch"

matches=()
while read -r commit; do
  record=$(bash "$read_pair_record" "$commit" 2>&1) || fail "$record on $pair_record_branch"
  if [[ "$(jq -r '.revision' <<< "$record")" == "$release_sha" ]]; then
    matches+=("$commit")
    match=$record
  fi
done <<< "$commits"

case "${#matches[@]}" in
  0) fail "no pair.yaml on $pair_record_branch has revision $release_sha" ;;
  1) jq -r --arg commit "${matches[0]}" '[$commit, .accounts.digest, .keycloak.digest] | @tsv' <<< "$match" ;;
  *) fail "records ${matches[*]} on $pair_record_branch all have revision $release_sha; publish a new commit to release it" ;;
esac
