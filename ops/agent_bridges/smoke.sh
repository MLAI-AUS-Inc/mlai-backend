#!/bin/sh
# Read-only check of the private bridge host, run from the backend host.
# Needs: AGENT_RUNTIME_BRIDGE_PROVISION_URL, AGENT_RUNTIME_BRIDGE_PROVISION_SECRET,
#        AGENT_RUNTIME_DOT_MATRIX_ORIGIN, AGENT_RUNTIME_BRIDGE_MATRIX_TOKEN,
#        AGENT_RUNTIME_BRIDGE_MATRIX_SERVER, and AGENT_RUNTIME_DOT_MATRIX_CA_FILE if a private CA is used.
# Prints no secrets. Creates nothing.
set -eu
: "${AGENT_RUNTIME_BRIDGE_PROVISION_URL:?}" "${AGENT_RUNTIME_BRIDGE_PROVISION_SECRET:?}"
: "${AGENT_RUNTIME_DOT_MATRIX_ORIGIN:?}" "${AGENT_RUNTIME_BRIDGE_MATRIX_TOKEN:?}" "${AGENT_RUNTIME_BRIDGE_MATRIX_SERVER:?}"
ca=""
if [ -n "${AGENT_RUNTIME_DOT_MATRIX_CA_FILE:-}" ]; then ca="--cacert $AGENT_RUNTIME_DOT_MATRIX_CA_FILE"; fi
backend="@mlai-backend:$AGENT_RUNTIME_BRIDGE_MATRIX_SERVER"
# Header files keep the tokens out of the process list.
auth=$(mktemp); trap 'rm -f "$auth"' EXIT; chmod 600 "$auth"

printf 'Authorization: Bearer %s\n' "$AGENT_RUNTIME_BRIDGE_MATRIX_TOKEN" > "$auth"
echo "Homeserver identity for the backend appservice:"
# shellcheck disable=SC2086
curl -fsS $ca -H "@$auth" "$AGENT_RUNTIME_DOT_MATRIX_ORIGIN/_matrix/client/v3/account/whoami" | python3 -c 'import json,sys; print(" ", json.load(sys.stdin).get("user_id"))'

printf 'Authorization: Bearer %s\n' "$AGENT_RUNTIME_BRIDGE_PROVISION_SECRET" > "$auth"
echo "Bridge login flows:"
# shellcheck disable=SC2086
curl -fsS $ca -H "@$auth" --get --data-urlencode "user_id=$backend" \
  "$AGENT_RUNTIME_BRIDGE_PROVISION_URL/_matrix/provision/v3/whoami" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("  bot:", d.get("bridge_bot")); print("  flows:", [f.get("id") for f in d.get("login_flows", [])])'
echo "OK"
