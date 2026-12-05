#!/bin/sh
# Test override: exports env vars from options.json for the casa service.
# In HA, the service run script uses bashio::config. Here we write to
# /var/run/s6/container_environment/ which s6 reads automatically.
# Both paths can be overridden so tests/test_test_local_env_parity.py can run
# this script outside a container.
OPTIONS="${OPTIONS:-/data/options.json}"
S6_ENV="${S6_ENV:-/var/run/s6/container_environment}"

mkdir -p "$S6_ENV"

# Parity with the real svc-casa/run: the add-on option is the ONLY source of a
# WEBHOOK_SECRET override. casa_core treats a non-empty WEBHOOK_SECRET as
# authoritative over /data/webhook_secret, so a value inherited from the
# container environment (a stray `docker run -e`) would outrank the file that
# every signer actually uses, and nothing would verify. Clear it first, then
# let the loop below re-export it only when the option really sets it.
rm -f "${S6_ENV}/WEBHOOK_SECRET"

# Export each option as an s6 container env var.
# v0.125.0 (#228) removed telegram_delivery_mode, honcho_api_url and
# honcho_api_key from config.yaml's schema, so exporting them was dead
# weight (#262).
# Each is written only when the option holds a value; `// empty` also drops a
# false boolean, so PHONE_ENABLED is written only when phone_enabled is true,
# as in the real run script.
for key in public_url telegram_bot_token telegram_chat_id \
           webhook_secret casa_tz contacts_default_region \
           log_level specialist_max_concurrency specialist_cost_alert_threshold \
           phone_enabled phone_transfer_number phone_line_number phone_owner_name \
           live_voices live_api_host; do
    val=$(jq -r ".${key} // empty" "$OPTIONS")
    upper_key=$(echo "$key" | tr '[:lower:]' '[:upper:]')
    if [ -n "$val" ]; then
        printf '%s' "$val" > "${S6_ENV}/${upper_key}"
    fi
done

# Written whatever the options say, with the real run script's fallbacks: the
# models (#205), the terminal switch and the Telegram transport.
model=$(jq -r '.primary_agent_model // empty' "$OPTIONS")
printf '%s' "${model:-opus}" > "${S6_ENV}/PRIMARY_AGENT_MODEL"
model=$(jq -r '.voice_agent_model // empty' "$OPTIONS")
printf '%s' "${model:-haiku}" > "${S6_ENV}/VOICE_AGENT_MODEL"
jq -r '.enable_terminal // false' "$OPTIONS" | tr -d '\n' > "${S6_ENV}/ENABLE_TERMINAL"
val=$(jq -r '.telegram_transport // empty' "$OPTIONS")
printf '%s' "${val:-polling}" > "${S6_ENV}/TELEGRAM_TRANSPORT"

# Settings the real run script fixes for every CLI session Casa starts. The
# e2e image swaps in a mock SDK that starts no CLI, so these do not change what
# its tests run; they keep the environment Casa is given the same as in
# production.
printf '1' > "${S6_ENV}/CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH"
printf '1h' > "${S6_ENV}/CLAUDE_CODE_PROMPT_CACHE_TTL"
printf '1' > "${S6_ENV}/NO_COLOR"

# Special case: the Claude Code CLI expects CLAUDE_CODE_OAUTH_TOKEN
# (not CLAUDE_OAUTH_TOKEN). The real HA run script maps this explicitly.
val=$(jq -r '.claude_oauth_token // empty' "$OPTIONS")
if [ -n "$val" ]; then
    printf '%s' "$val" > "${S6_ENV}/CLAUDE_CODE_OAUTH_TOKEN"
fi

# scope_threshold -> CASA_SCOPE_THRESHOLD was removed here in #262: the option
# is gone from config.yaml's schema and the real svc-casa/run no longer
# exports it either.

# Static version for test mode
printf 'dev' > "${S6_ENV}/CASA_VERSION"

TELEGRAM_BOT_API_BASE="$(jq -r '.telegram_bot_api_base // ""' "$OPTIONS")"
export TELEGRAM_BOT_API_BASE
if [ -n "$TELEGRAM_BOT_API_BASE" ]; then
  printf '%s' "$TELEGRAM_BOT_API_BASE" > "${S6_ENV}/TELEGRAM_BOT_API_BASE"
fi

echo "[INFO] Environment exported from options.json (local test mode)."
