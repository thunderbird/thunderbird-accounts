#!/usr/bin/env bash
set -euo pipefail

scripts="$(cd "$(dirname "$0")" && pwd)"
pair_record_branch=kargo/accounts-pairs

fail() {
  echo "Cannot select image builds: $*" >&2
  exit 1
}

accounts_inputs=(
  'assets/**'
  'static/**'
  'templates/**'
  # The accounts frontend bundle imports the shared keycloak theme
  # via the `@kc` vite alias (-> keycloak/themes/tbpro/assets), so
  # `npm run build` compiles it into the accounts image. Theme edits
  # must therefore rebuild accounts too.
  'keycloak/themes/**'
  # The accounts Dockerfile COPYs the whole scripts/ dir.
  'scripts/**'
  'Dockerfile'
  'manage.py'
  'MANIFEST.in'
  'package.json'
  'package-lock.json'
  'pyproject.toml'
  'README.md'
  'src/**'
  'uv.lock'
  # Frontend build inputs COPYd by the Dockerfile (note: .mts, plus
  # tsconfig.json and env.d.ts).
  'vite.config.mts'
  'tsconfig.json'
  'env.d.ts'
)
keycloak_inputs=(
  'keycloak/**'
  'Dockerfile.keycloak'
  'package.json'
  'package-lock.json'
  'scripts/entry-keycloak.sh'
  'scripts/apply-cli-config.sh'
  'scripts/PgAdvisoryLockRun.java'
)

[[ "$GITHUB_SHA" =~ ^[0-9a-f]{40}$ ]] || fail "invalid source revision"

record=
pair=
if git ls-remote --exit-code --heads origin "refs/heads/$pair_record_branch" > /dev/null; then
  git fetch --quiet --no-tags origin "refs/heads/$pair_record_branch"
  record=$(git rev-parse FETCH_HEAD)
  pair=$(bash "$scripts/read-pair-record.sh" "$record") || fail "the current record cannot be used as a build baseline"
else
  [[ $? == 2 ]] || fail "could not check the remote record branch"
fi

changed() {
  local key=$1 revision pathspecs=()
  shift
  [[ "$GITHUB_EVENT_NAME" == push ]] || { echo true; return; }
  [[ -n "$pair" ]] || { echo false; return; }
  revision=$(jq -r --arg key "$key" '.[$key].revision' <<< "$pair")
  git merge-base --is-ancestor "$revision" "$GITHUB_SHA" 2> /dev/null || { echo true; return; }
  for input in "$@"; do
    pathspecs+=(":(glob)$input")
  done
  if git diff --quiet "$revision" "$GITHUB_SHA" -- "${pathspecs[@]}"; then
    echo false
  else
    echo true
  fi
}

if [[ -z "$pair" && "$GITHUB_EVENT_NAME" == push ]]; then
  echo "::warning::$pair_record_branch has no record yet, so this push builds no image. Seed the record or run publish-images on main."
fi
accounts_changed=$(changed accounts "${accounts_inputs[@]}")
keycloak_changed=$(changed keycloak "${keycloak_inputs[@]}")
printf '%s\n' "record=$record" "accounts-changed=$accounts_changed" "keycloak-changed=$keycloak_changed" |
  tee -a "${GITHUB_OUTPUT:-/dev/null}"
