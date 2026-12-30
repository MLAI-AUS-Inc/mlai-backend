#!/usr/bin/env bash
set -euo pipefail

key="${1:-}"
case "$key" in
  AGENT_RUNTIME_NATIVE_SERVICE_PRIVATE_KEY|\
  AGENT_RUNTIME_NATIVE_REGISTRY_KEY|\
  COMMUNITY_CHAT_ROLE_SERVICE_TOKEN|\
  COMMUNITY_CHAT_BOOST_SERVICE_TOKEN|\
  COMMUNITY_CHAT_EMAIL_CODE_PEPPER|\
  COMMUNITY_CHAT_EMAIL_CODE_DELIVERY_SECRET|\
  COMMUNITY_CHAT_ADAPTER_TOKEN|\
  MLAI_CHAT_ACCOUNT_KEY_SECRET|\
  SLACK_BRIDGE_BOT_TOKEN|\
  SLACK_BRIDGE_SIGNING_SECRET|\
  MESSAGE_SYNC_SLACK_APP_TOKEN|\
  MESSAGE_SYNC_SLACK_USER_APP_TOKEN|\
  MESSAGE_SYNC_SLACK_USER_SIGNING_SECRET|\
  BUZZ_BRIDGE_ADAPTER_TOKEN|\
  BUZZ_BRIDGE_CALLBACK_SECRET|\
  ROO_API_KEY|\
  ROO_PRIVATE_COMMAND_API_KEY|\
  INTERNAL_API_KEY|\
  LINEAR_API_KEY|\
  CRM_RESEND_WEBHOOK_SECRET|\
  POSTMASTER_OAUTH_CLIENT_ID|POSTMASTER_OAUTH_CLIENT_SECRET|POSTMASTER_OAUTH_REFRESH_TOKEN|SPAMHAUS_DQS_KEY|SAFE_BROWSING_API_KEY|WEB_RISK_API_KEY|RESEND_READ_API_KEY|CRM_NOTIFY_API_KEY|\
  CRM_SEED_GMAIL_PASSWORD|CRM_SEED_YAHOO_PASSWORD|CRM_SEED_ICLOUD_PASSWORD|\
  SYSTEM_EMAIL_RESEND_API_KEY|\
  SYSTEM_EMAIL_RESEND_WEBHOOK_SECRET|\
  KINDNESS_CREDITS_ENCODED|\
  MEDIA_INTEL_ACCESS_TOKEN|\
  SHOP_STRIPE_KEY|SHOP_STRIPE_WEBHOOK_SECRET|LISTMONK_API_TOKEN) ;;
  *)
    echo "Unsupported production secret key" >&2
    exit 64
    ;;
esac

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"
umask 077
secret="$(cat)"
minimum_length=32
if [[ "$key" == "SHOP_STRIPE_KEY" && ! "$secret" =~ ^(rk|sk)_(live|test)_[[:alnum:]]+$ ]]; then
  echo "Invalid Stripe API key." >&2
  exit 1
fi
if [[ "$key" == "SHOP_STRIPE_WEBHOOK_SECRET" && ! "$secret" =~ ^whsec_[[:alnum:]]+$ ]]; then
  echo "Invalid Stripe webhook secret." >&2
  exit 1
fi
if [[ "$key" == "SPAMHAUS_DQS_KEY" ]]; then
  minimum_length=26
  if ! [[ "$secret" =~ ^[a-zA-Z0-9]{26}$ ]]; then
    echo "Invalid secret payload for ${key}" >&2
    exit 1
  fi
fi
if [[ "$key" == CRM_SEED_*_PASSWORD ]]; then
  # Mail providers issue 16-character app passwords, shorter than our own secrets.
  minimum_length=16
  if ! [[ "$secret" =~ ^[A-Za-z0-9-]{16,64}$ ]]; then
    echo "Invalid secret payload for ${key}: expected only the app password" >&2
    exit 1
  fi
fi
if [[ "$key" == "RESEND_READ_API_KEY" ]] && ! [[ "$secret" =~ ^re_[A-Za-z0-9_]+$ ]]; then
  echo "Invalid secret payload for ${key}: expected only the re_... key, with no label, quotes or spaces" >&2
  exit 1
fi
if [[ "$key" == "MEDIA_INTEL_ACCESS_TOKEN" ]]; then
  # Only an mi_pat_ token installs; the validator never echoes it.
  printf '%s' "$secret" | python3 scripts/validate_wrapped_deploy_config.py --stdin "$key" || exit 1
fi
if [[ "$key" == "KINDNESS_CREDITS_ENCODED" ]] && ! [[ "$secret" =~ ^[A-Za-z0-9_-]+={0,2}$ ]]; then
  echo "Invalid secret payload for ${key}" >&2
  exit 1
fi
if [[ ${#secret} -lt "$minimum_length" ]]; then
  echo "Invalid secret payload for ${key}" >&2
  exit 1
fi
if [[ "$key" == "AGENT_RUNTIME_NATIVE_SERVICE_PRIVATE_KEY" || "$key" == "AGENT_RUNTIME_NATIVE_REGISTRY_KEY" || "$key" == "COMMUNITY_CHAT_ROLE_SERVICE_TOKEN" || "$key" == "COMMUNITY_CHAT_BOOST_SERVICE_TOKEN" ]]; then
  printf '%s' "$secret" | python3 scripts/validate_native_agent_deploy_config.py --stdin "$key"
fi

if [[ "$key" == "MLAI_CHAT_ACCOUNT_KEY_SECRET" ]]; then
  if [[ "$secret" == *$'\n'* || "$secret" == *$'\r'* ]]; then
    echo "Account key secret must be a single line" >&2
    exit 1
  fi
  existing="$(sed -n 's/^MLAI_CHAT_ACCOUNT_KEY_SECRET=//p' .env 2>/dev/null || true)"
  if [[ -n "$existing" && "$existing" != "$secret" ]]; then
    echo "Account key secret rotation requires explicit reconciliation" >&2
    exit 1
  fi
fi

tmp="$(mktemp .env.chat-secret.XXXXXX)"
if [[ -f .env ]]; then
  grep -v "^${key}=" .env > "$tmp" || true
fi
printf '%s=%s\n' "$key" "$secret" >> "$tmp"
chmod 600 "$tmp"
mv "$tmp" .env
