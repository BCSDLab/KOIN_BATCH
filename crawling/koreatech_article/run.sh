#!/bin/bash
set -eu
cd "$(dirname "$0")"
mkdir -p logs
exec 9>logs/article.lock
flock -n 9 || exit 1
exec python3 notice_batch.py
