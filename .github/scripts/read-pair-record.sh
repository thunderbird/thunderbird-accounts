#!/usr/bin/env bash
set -euo pipefail

commit=$1
schema="$(cd "$(dirname "$0")" && pwd)/pair-record-schema.jq"

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

[[ "$(git ls-tree --name-only "$commit" 2> /dev/null)" == pair.yaml ]] || fail "record $commit must contain only pair.yaml"
(( $(git cat-file -s "$commit:pair.yaml") <= 4096 )) || fail "pair.yaml at $commit is larger than 4096 bytes"
record=$(git show "$commit:pair.yaml" | yq -o=json -I=0 '.' 2> /dev/null |
  jq -cs 'if length == 1 then .[0] else empty end' 2> /dev/null) || record=
if [[ -z "$record" ]] || ! jq -e -f "$schema" <<< "$record" > /dev/null 2>&1; then
  fail "pair.yaml at $commit does not match the record schema"
fi
printf '%s\n' "$record"
