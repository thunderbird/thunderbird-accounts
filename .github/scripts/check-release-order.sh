#!/usr/bin/env bash
set -euo pipefail

read_pair_record="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/read-pair-record.sh"
pair_record_branch=kargo/accounts-pairs

freight_file=$1
current=$2
candidate=$3

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

current_freight=$(jq -ce --arg name "$current" 'first(.groups[]?.items[]? | select(.metadata.name == $name))' "$freight_file") ||
  fail "current Freight $current is not in the Freight list"
candidate_record=$(bash "$read_pair_record" "$candidate" 2>&1) || fail "$candidate_record"
current_commit=$(jq -r --arg repo "$PAIR_REPO_URL" '[.commits[]? | select(.repoURL == $repo) | .id][0] // ""' <<< "$current_freight")

if [[ -n "$current_commit" ]]; then
  git merge-base --is-ancestor "$current_commit" "$candidate" 2> /dev/null ||
    fail "record $candidate does not follow current record $current_commit on $pair_record_branch"
  current_record=$(bash "$read_pair_record" "$current_commit" 2>&1) || fail "$current_record"
fi

declare -A image_repos=(
  [accounts]=ghcr.io/thunderbird/thunderbird-accounts
  [keycloak]=ghcr.io/thunderbird/thunderbird-accounts-keycloak
)
for image in accounts keycloak; do
  if [[ -n "$current_commit" ]]; then
    from=$(jq -r --arg image "$image" '.[$image].revision' <<< "$current_record")
  else
    from=$(jq -r --arg repo "${image_repos[$image]}" '
      [.images[]? | select(.repoURL == $repo) | .annotations["org.opencontainers.image.revision"] // ""][0] // ""' \
      <<< "$current_freight")
  fi
  to=$(jq -r --arg image "$image" '.[$image].revision' <<< "$candidate_record")
  [[ "$from" =~ ^[0-9a-f]{40}$ ]] || fail "current Freight $current has no $image source revision"
  git merge-base --is-ancestor "$from" "$to" 2> /dev/null ||
    fail "the $image image would move from $from to $to, which does not descend from it"
done
