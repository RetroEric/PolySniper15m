#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

port=${1:-18786}
base="http://127.0.0.1:$port"
work=$(mktemp -d)
worker_pid=

cleanup() {
    if [ -n "$worker_pid" ]; then
        kill "$worker_pid" 2>/dev/null || true
        wait "$worker_pid" 2>/dev/null || true
    fi
    rm -rf "$work"
}
trap cleanup 0
trap 'exit 1' HUP INT TERM

unset ROUNDLINE_KEY_ID ROUNDLINE_SECRET_KEY ROUNDLINE_TRUSTED_HOST ROUNDLINE_TRUSTED_ORIGIN
unset ROUNDLINE_UPDATE_CHECKOUT ROUNDLINE_UPDATE_RELEASE ROUNDLINE_ACKNOWLEDGE_UNCERTAIN_ORDER
unset ROUNDLINE_RELAY_URL ROUNDLINE_RELAY_TOKEN ROUNDLINE_WEBHOOK_PATH GH_TOKEN GITHUB_TOKEN
unset CRYPTOPANIC_AUTH_TOKEN COINGECKO_PRO_API_KEY COINGECKO_DEMO_API_KEY
ROUNDLINE_CREDENTIAL_DIR="$work/credentials" ./run.sh --demo --data-dir "$work" --port "$port" >"$work/worker.log" 2>&1 &
worker_pid=$!

attempt=0
while [ "$attempt" -lt 30 ] && kill -0 "$worker_pid" 2>/dev/null; do
    if [ -f "$work/demo.sqlite" ] &&
        [ "$(curl --noproxy '*' -s --max-time 2 -o /dev/null -w '%{http_code}' "$base/healthz")" = 204 ] &&
        [ "$(curl --noproxy '*' -s --max-time 2 -o /dev/null -w '%{http_code}' "$base/readyz")" = 204 ] &&
        [ "$(curl --noproxy '*' -s --max-time 2 -o /dev/null -w '%{http_code}' "$base/api/state")" = 401 ] &&
        curl --noproxy '*' -fsS --max-time 2 "$base/setup" >"$work/setup.html" 2>/dev/null &&
        grep -q '<form' "$work/setup.html" && [ ! -e "$work/terminal.sqlite" ]; then
        printf '%s\n' 'Isolated demo ready. Synthetic feeds, maintenance, login protection and setup verified.'
        exit 0
    fi
    attempt=$((attempt + 1))
    sleep 1
done
cat "$work/worker.log" >&2
exit 1
