#!/bin/sh
set -eu
umask 077
cd -- "$(dirname -- "$0")/.."
# Source only the trusted configuration owned by this account. Keep it outside the web root.
set -a
. "${NOTICE_ENV_FILE:-./.env}"
set +a
exec "${PYTHON_BIN:-python3}" notice.py "$@"
