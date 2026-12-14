#!/usr/bin/env bash
set -e

# Into this repo's .venv — the one the units run (/opt/telemirror/.venv/bin/python),
# never the system Python or another venv left active.
if ! [ "${VIRTUAL_ENV:-}" -ef "$(dirname "$0")/.venv" ]; then
    echo "This repo's .venv isn't active: uv venv --seed --python 3.13 .venv && source .venv/bin/activate, then bash install.sh" >&2
    exit 1
fi

pip install --upgrade pip
pip install -r requirements.txt
