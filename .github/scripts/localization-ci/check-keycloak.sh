set -euo pipefail
image="$1"
fixture=$(mktemp -d)
name=localization-ci-keycloak
chmod 755 "$fixture"
trap 'docker stop "$name" >/dev/null 2>&1 || true' EXIT

cat > "$fixture/tbpro-realm.json" <<'JSON'
{"realm":"tbpro","enabled":true,"internationalizationEnabled":true,"supportedLocales":["en","de"],"defaultLocale":"de","loginTheme":"tbpro"}
JSON
cat > "$fixture/tbpro-unset-realm.json" <<'JSON'
{"realm":"tbpro-unset","enabled":true,"internationalizationEnabled":false,"loginTheme":"tbpro"}
JSON
sed 's/^realm: tbpro$/realm: tbpro-unset/' keycloak/config-cli/tbpro-mfa-stepup.yaml > "$fixture/tbpro-unset.yaml"

docker run --detach --rm --name "$name" --entrypoint /opt/keycloak/bin/kc.sh \
  --publish 127.0.0.1::8080 \
  -e KC_BOOTSTRAP_ADMIN_USERNAME=ci-local-admin -e KC_BOOTSTRAP_ADMIN_PASSWORD=ci-local-only \
  -e JAVA_OPTS_KC_HEAP='-Xms128m -Xmx512m' \
  --mount "type=bind,source=$fixture,target=/opt/keycloak/data/import,readonly" \
  "$image" start-dev --import-realm
origin=$(docker port "$name" 8080/tcp)
for attempt in {1..90}; do
  if curl -fs "http://$origin/realms/tbpro/.well-known/openid-configuration" >/dev/null; then
    break
  fi
  sleep 1
done
curl -fs "http://$origin/realms/tbpro/.well-known/openid-configuration" >/dev/null

kcadm() {
  docker exec "$name" /opt/keycloak/bin/kcadm.sh "$@" --config /tmp/local-ci-config
}
apply_config() {
  docker exec \
    -e KEYCLOAK_URL=http://localhost:8080 -e KEYCLOAK_REALM=master -e KEYCLOAK_GRANTTYPE=password \
    -e KEYCLOAK_CLIENTID=admin-cli -e KEYCLOAK_USER=ci-local-admin -e KEYCLOAK_PASSWORD=ci-local-only \
    -e IMPORT_FILES_LOCATIONS="$1" -e IMPORT_VARSUBSTITUTION_ENABLED=true -e IMPORT_CACHE_ENABLED=false \
    -e IMPORT_MANAGED_AUTHENTICATIONFLOW=no-delete -e IMPORT_MANAGED_CLIENT=no-delete \
    -e MFA_L1_LOA_MAX_AGE=7776000 -e TBPRO_MAIL_GATE=DISABLED \
    "$name" java -Xmx256m -jar /opt/keycloak/keycloak-config-cli.jar
}
kcadm config credentials --server http://localhost:8080 --realm master --user ci-local-admin --password ci-local-only
for realm in tbpro tbpro-unset; do
  before=$(kcadm get "realms/$realm" | jq -c '{internationalizationEnabled,supportedLocales,defaultLocale}')
  config=/opt/keycloak/config-cli/tbpro-mfa-stepup.yaml
  if [[ "$realm" = tbpro-unset ]]; then
    config=/opt/keycloak/data/import/tbpro-unset.yaml
  fi
  apply_config "$config"
  after=$(kcadm get "realms/$realm" | jq -c '{internationalizationEnabled,supportedLocales,defaultLocale}')
  echo "$realm before: $before"
  echo "$realm after:  $after"
  jq -e '.internationalizationEnabled and (.supportedLocales | sort == ["de","en","fr","it","ja"])' <<< "$after"
  [[ $(jq -r '.defaultLocale' <<< "$before") = "$(jq -r '.defaultLocale' <<< "$after")" ]]
done
