#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ ! -f dist/index.html ] || [ ! -f dist/status.html ]; then
  (
    unset ROUNDLINE_KEY_ID ROUNDLINE_SECRET_KEY ROUNDLINE_CREDENTIAL_DIR ROUNDLINE_RELAY_TOKEN ROUNDLINE_WEBHOOK_PATH
    unset CRYPTOPANIC_AUTH_TOKEN COINGECKO_PRO_API_KEY COINGECKO_DEMO_API_KEY GH_TOKEN GITHUB_TOKEN
    npm ci --include=dev
    npm run build
  )
fi
exec uv run --locked --python 3.11 python -m terminal.app "$@"
