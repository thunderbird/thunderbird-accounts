#!/usr/bin/env bash
set -euo pipefail

scripts="$(cd "$(dirname "$0")" && pwd)"
pair_record_branch=kargo/accounts-pairs

fail() {
  echo "Cannot publish image pair: $*" >&2
  exit 1
}

sha_pattern='^[0-9a-f]{40}$'
digest_pattern='^sha256:[0-9a-f]{64}$'
record_ref="refs/heads/$pair_record_branch"
accounts_image=ghcr.io/thunderbird/thunderbird-accounts
keycloak_image=ghcr.io/thunderbird/thunderbird-accounts-keycloak

[[ "$GITHUB_SHA" =~ $sha_pattern ]] || fail "invalid source revision"
[[ "$VERSION" =~ ^[0-9][0-9a-zA-Z._-]*$ ]] || fail "invalid version"
[[ "$GITHUB_RUN_NUMBER" =~ ^[1-9][0-9]*$ ]] || fail "invalid run number"
[[ -z "$RECORD_BASELINE" || "$RECORD_BASELINE" =~ $sha_pattern ]] || fail "invalid record baseline"
case "$ACCOUNTS_RESULT:$KEYCLOAK_RESULT:$SEED_PAIR" in
  success:success:false|success:skipped:false|skipped:success:false|skipped:skipped:true) ;;
  *) fail "expected a successful build with no failed sibling, or a seed with both builds skipped" ;;
esac

parent=
previous=
if git ls-remote --exit-code --heads origin "$record_ref" > /dev/null; then
  git fetch --quiet --no-tags origin "$record_ref"
  parent=$(git rev-parse FETCH_HEAD)
  previous=$(bash "$scripts/read-pair-record.sh" "$parent") || fail "the current record is not valid"
  previous_revision=$(jq -r '.revision' <<< "$previous")
  git merge-base --is-ancestor "$previous_revision" "$GITHUB_SHA" ||
    fail "current record revision $previous_revision is not an ancestor of $GITHUB_SHA"
else
  [[ $? == 2 ]] || fail "could not check the remote record branch"
fi
[[ "$parent" == "$RECORD_BASELINE" ]] ||
  fail "the record branch is at ${parent:-nothing}, but builds were selected against ${RECORD_BASELINE:-no record}"
if [[ -z "$parent" && "$SEED_PAIR" != true && "$ACCOUNTS_RESULT:$KEYCLOAK_RESULT" != success:success ]]; then
  fail "the first record needs both images built in one run, or a seed"
fi

inspect_index() {
  local image=$1 digest=$2
  docker buildx imagetools inspect --format '{{json .Manifest}}' "$image@$digest" |
    jq -er --arg digest "$digest" '
      select(.mediaType == "application/vnd.oci.image.index.v1+json" and .digest == $digest) |
      select([.manifests[]?.platform | select(.os == "linux") | .architecture] | index("amd64") and index("arm64")) |
      .annotations["org.opencontainers.image.revision"] | select(test("^[0-9a-f]{40}$"))'
}

resolve_image() {
  local key=$1 image=$2 result=$3 digest=$4 seed_digest=$5 revision expected
  if [[ "$SEED_PAIR" == true ]]; then
    digest=$seed_digest
  elif [[ "$result" == skipped ]]; then
    digest=$(jq -r --arg key "$key" '.[$key].digest' <<< "$previous")
    expected=$(jq -r --arg key "$key" '.[$key].revision' <<< "$previous")
  else
    expected=$GITHUB_SHA
  fi
  [[ "$digest" =~ $digest_pattern ]] || fail "invalid index digest for $image"
  revision=$(inspect_index "$image" "$digest") ||
    fail "$image@$digest is not a linux/amd64 and linux/arm64 OCI index with a revision annotation"
  if [[ -n "${expected-}" && "$revision" != "$expected" ]]; then
    fail "$image@$digest was built from $revision, expected $expected"
  fi
  git merge-base --is-ancestor "$revision" "$GITHUB_SHA" 2> /dev/null ||
    fail "$image@$digest was built from $revision, which is not an ancestor of $GITHUB_SHA"
  printf '%s %s\n' "$digest" "$revision"
}

accounts=$(resolve_image accounts "$accounts_image" "$ACCOUNTS_RESULT" "${ACCOUNTS_DIGEST-}" "${SEED_ACCOUNTS_DIGEST-}")
keycloak=$(resolve_image keycloak "$keycloak_image" "$KEYCLOAK_RESULT" "${KEYCLOAK_DIGEST-}" "${SEED_KEYCLOAK_DIGEST-}")
read -r accounts_digest accounts_revision <<< "$accounts"
read -r keycloak_digest keycloak_revision <<< "$keycloak"

record=$(cat <<EOF
revision: "$GITHUB_SHA"
version: "$VERSION"
run: $GITHUB_RUN_NUMBER
accounts:
  image: $accounts_image
  digest: $accounts_digest
  revision: "$accounts_revision"
keycloak:
  image: $keycloak_image
  digest: $keycloak_digest
  revision: "$keycloak_revision"
EOF
)
candidate=$(yq -o=json -I=0 '.' <<< "$record")
jq -e -f "$scripts/pair-record-schema.jq" <<< "$candidate" > /dev/null || fail "the new record does not match the record schema"

report() {
  printf '%s\n' "Image pair record: \`$1\`" "- Accounts: \`$accounts_digest\` from \`$accounts_revision\`" \
    "- Keycloak: \`$keycloak_digest\` from \`$keycloak_revision\`" >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
  echo "$2"
}

if [[ -n "$parent" ]]; then
  if [[ "$SEED_PAIR" == true ]]; then
    same='.accounts, .keycloak'
  else
    same='del(.run)'
  fi
  if [[ "$(jq -cS "$same" <<< "$candidate")" == "$(jq -cS "$same" <<< "$previous")" ]]; then
    report "$parent" "The branch already has this record."
    exit 0
  fi
  [[ "$SEED_PAIR" != true ]] || fail "the branch already has a different record"
fi

subject="v$VERSION ${GITHUB_SHA:0:7} accounts=${accounts_digest:7:12} keycloak=${keycloak_digest:7:12}"
(( ${#subject} <= 72 )) || fail "record commit subject exceeds 72 characters"
blob=$(printf '%s\n' "$record" | git hash-object -w --stdin)
tree=$(printf '100644 blob %s\tpair.yaml\n' "$blob" | git mktree)
parents=()
if [[ -n "$parent" ]]; then
  parents=(-p "$parent")
fi
commit=$(git -c user.name='GitHub Actions' -c user.email=github-actions -c commit.gpgsign=false \
  commit-tree "$tree" "${parents[@]}" -m "$subject")
git push --quiet origin "$commit:$record_ref"
report "$commit" "Published record $commit."
