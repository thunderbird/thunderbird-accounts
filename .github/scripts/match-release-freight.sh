#!/usr/bin/env bash
set -euo pipefail

pair_commit=$1
freights=$(cat)

read -r count freight freight_at verified < <(jq -r --arg commit "$pair_commit" --arg stage "$KARGO_VERIFIED_IN" '
  map(select(.commits | index($commit) != null)) |
  "\(length) \(.[0].name // "-") \(.[0].at // "-") \(.[0].verifiedIn // [] | index($stage) != null)"' <<< "$freights")

if (( count > 1 )); then
  echo "duplicate $count -"
elif (( count == 1 )) && [[ "$verified" == true ]]; then
  echo "verified $freight $freight_at"
elif (( count == 1 )); then
  echo "unverified $freight $freight_at"
else
  while read -r name commit; do
    if [[ "$commit" != "$pair_commit" ]] && git merge-base --is-ancestor "$pair_commit" "$commit" 2> /dev/null; then
      echo "superseded $name $commit"
      exit 0
    fi
  done < <(jq -r '.[] | .name as $name | .commits[] | "\($name) \(.)"' <<< "$freights")
  echo "missing - -"
fi
