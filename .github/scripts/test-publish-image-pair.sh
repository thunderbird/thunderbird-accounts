#!/usr/bin/env bash
set -euo pipefail

publisher="$(cd "$(dirname "$0")" && pwd)/publish-image-pair.sh"
scratch=$(mktemp -d)
trap 'find "$scratch" -depth -delete' EXIT

git init --bare --quiet "$scratch/remote"
git init --initial-branch=main --quiet "$scratch/work"
cd "$scratch/work"
git remote add origin "$scratch/remote"
git config user.name Test
git config user.email test
git config commit.gpgsign false

revision() {
  git commit --quiet --allow-empty -m "$1"
  git rev-parse HEAD
}

original=$(revision original)
first=$(revision first)
accounts_only=$(revision accounts-only)
keycloak_only=$(revision keycloak-only)
later=$(revision later)
git push --quiet origin main
unrelated=$(git commit-tree "$(git mktree < /dev/null)" -m unrelated)

accounts_image=ghcr.io/thunderbird/thunderbird-accounts
keycloak_image=ghcr.io/thunderbird/thunderbird-accounts-keycloak
digest() { printf 'sha256:%064d' "$1"; }

export MOCK_REGISTRY="$scratch/registry"
: > "$MOCK_REGISTRY"
index() {
  printf '%s %s %s\n' "$1@$2" "$3" "${4:-amd64,arm64}" >> "$MOCK_REGISTRY"
}
docker() {
  [[ "$#" == 6 && "$1 $2 $3 $4 $5" == 'buildx imagetools inspect --format {{json .Manifest}}' ]]
  local reference revision archs
  read -r reference revision archs < <(grep -F "$6 " "$MOCK_REGISTRY" | tail -1) || return 1
  jq -nc --arg digest "${reference#*@}" --arg revision "$revision" --arg archs "$archs" '
    {mediaType: "application/vnd.oci.image.index.v1+json", digest: $digest,
     manifests: ($archs | split(",") | map({platform: {os: "linux", architecture: .}}) +
       [{platform: {os: "unknown", architecture: "unknown"}}]),
     annotations: {"org.opencontainers.image.revision": $revision}}'
}
export -f docker

record_ref=refs/heads/kargo/accounts-pairs
record_head() {
  git --git-dir="$scratch/remote" rev-parse --verify --quiet "$record_ref" || true
}

publish() {
  GITHUB_SHA=$1 GITHUB_RUN_NUMBER=$2 VERSION=1.24.2 SEED_PAIR=$3 RECORD_BASELINE=$(record_head) \
    ACCOUNTS_RESULT=$4 ACCOUNTS_DIGEST=$5 KEYCLOAK_RESULT=$6 KEYCLOAK_DIGEST=$7 \
    SEED_ACCOUNTS_DIGEST=${8-} SEED_KEYCLOAK_DIGEST=${9-} \
    bash "$publisher" "${@:10}"
}

verify_record() {
  local head
  head=$(record_head)
  [[ "$(git --git-dir="$scratch/remote" ls-tree --name-only "$head")" == pair.yaml ]]
  git --git-dir="$scratch/remote" show "$head:pair.yaml" | yq -o=json '.' |
    jq -e --arg rev "$1" --argjson run "$2" --arg ad "$3" --arg ar "$4" --arg kd "$5" --arg kr "$6" \
      '. == {revision: $rev, version: "1.24.2", run: $run,
        accounts: {image: "ghcr.io/thunderbird/thunderbird-accounts", digest: $ad, revision: $ar},
        keycloak: {image: "ghcr.io/thunderbird/thunderbird-accounts-keycloak", digest: $kd, revision: $kr}}' > /dev/null
  [[ "$(git --git-dir="$scratch/remote" log -1 --format=%s "$head")" == "v1.24.2 ${1:0:7} accounts=${3:7:12} keycloak=${5:7:12}" ]]
}

assert_refused() {
  local before diagnostic=$1
  shift
  before=$(record_head)
  if publish "$@" > "$scratch/result" 2>&1; then
    echo "Expected refusal: $diagnostic" >&2
    exit 1
  fi
  if ! grep -Fq "$diagnostic" "$scratch/result"; then
    cat "$scratch/result" >&2
    exit 1
  fi
  [[ "$(record_head)" == "$before" ]]
}

index "$accounts_image" "$(digest 1)" "$original"
index "$keycloak_image" "$(digest 2)" "$original"
index "$accounts_image" "$(digest 3)" "$first"
index "$keycloak_image" "$(digest 4)" "$first"
index "$accounts_image" "$(digest 5)" "$accounts_only"
index "$keycloak_image" "$(digest 6)" "$keycloak_only"
index "$accounts_image" "$(digest 7)" "$later" amd64
index "$keycloak_image" "$(digest 8)" "$unrelated"
index "$accounts_image" "$(digest 10)" "$later"

assert_refused 'the first record needs both images' "$first" 1 false success "$(digest 3)" skipped ''
assert_refused 'built from' "$first" 1 false success "$(digest 1)" success "$(digest 4)"
publish "$first" 1 false success "$(digest 3)" success "$(digest 4)"
verify_record "$first" 1 "$(digest 3)" "$first" "$(digest 4)" "$first"
[[ "$(git --git-dir="$scratch/remote" rev-list --count "$(record_head)")" == 1 ]]

publish "$accounts_only" 2 false success "$(digest 5)" skipped ''
verify_record "$accounts_only" 2 "$(digest 5)" "$accounts_only" "$(digest 4)" "$first"
publish "$keycloak_only" 3 false skipped '' success "$(digest 6)"
verify_record "$keycloak_only" 3 "$(digest 5)" "$accounts_only" "$(digest 6)" "$keycloak_only"

previous=$(record_head)
publish "$keycloak_only" 3 false skipped '' success "$(digest 6)" > "$scratch/result"
grep -Fq 'already has this record' "$scratch/result"
publish "$keycloak_only" 4 false skipped '' success "$(digest 6)" > "$scratch/result"
grep -Fq 'already has this record' "$scratch/result"
[[ "$(record_head)" == "$previous" ]]

assert_refused 'is not an ancestor' "$first" 5 false success "$(digest 3)" success "$(digest 4)"
assert_refused 'no failed sibling' "$later" 5 false success "$(digest 7)" failure ''
assert_refused 'no failed sibling' "$later" 5 false cancelled '' success "$(digest 6)"
assert_refused 'expected a successful build' "$later" 5 false skipped '' skipped ''
assert_refused 'invalid index digest' "$later" 5 false success '' skipped ''
assert_refused 'linux/amd64 and linux/arm64' "$later" 5 false success "$(digest 7)" skipped ''
assert_refused 'not a linux/amd64' "$later" 5 false success "$(digest 9)" skipped ''
if GITHUB_SHA=$later GITHUB_RUN_NUMBER=5 VERSION=1.24.2 SEED_PAIR=false \
  RECORD_BASELINE=$first ACCOUNTS_RESULT=success ACCOUNTS_DIGEST="$(digest 10)" KEYCLOAK_RESULT=skipped \
  KEYCLOAK_DIGEST='' bash "$publisher" > "$scratch/result" 2>&1; then
  echo 'Expected refusal for a moved baseline' >&2
  exit 1
fi
grep -Fq 'but builds were selected against' "$scratch/result"

index "$keycloak_image" "$(digest 6)" "$first"
assert_refused "was built from $first, expected $keycloak_only" "$later" 5 false success "$(digest 10)" skipped ''
index "$keycloak_image" "$(digest 6)" "$keycloak_only"

tampered=$(git --git-dir="$scratch/remote" show "$(record_head):pair.yaml"; echo 'note: extra')
blob=$(printf '%s\n' "$tampered" | git --git-dir="$scratch/remote" hash-object -w --stdin)
tree=$(printf '100644 blob %s\tpair.yaml\n' "$blob" | git --git-dir="$scratch/remote" mktree)
good=$(record_head)
git --git-dir="$scratch/remote" update-ref "$record_ref" \
  "$(git -c user.name=Test -c user.email=test --git-dir="$scratch/remote" commit-tree "$tree" -p "$good" -m tampered)"
assert_refused 'the current record is not valid' "$later" 5 false success "$(digest 10)" skipped ''
git --git-dir="$scratch/remote" update-ref "$record_ref" "$good"

git --git-dir="$scratch/remote" update-ref -d "$record_ref"
assert_refused 'invalid index digest' "$later" 6 true skipped '' skipped '' '' "$(digest 2)"
assert_refused 'not an ancestor' "$later" 6 true skipped '' skipped '' "$(digest 1)" "$(digest 8)"
publish "$later" 6 true skipped '' skipped '' "$(digest 1)" "$(digest 2)"
verify_record "$later" 6 "$(digest 1)" "$original" "$(digest 2)" "$original"
seed=$(record_head)
[[ "$(git --git-dir="$scratch/remote" rev-list --count "$seed")" == 1 ]]
publish "$later" 7 true skipped '' skipped '' "$(digest 1)" "$(digest 2)" > "$scratch/result"
grep -Fq 'already has this record' "$scratch/result"
[[ "$(record_head)" == "$seed" ]]
assert_refused 'already has a different record' "$later" 8 true skipped '' skipped '' "$(digest 3)" "$(digest 2)"

echo 'Image pair publishing tests passed.'
