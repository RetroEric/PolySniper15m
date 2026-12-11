#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ ! -f dist/index.html ]; then
  npm ci
  npm run build
fi
exec uv run --locked --python 3.11 python -m terminal.app "$@"
