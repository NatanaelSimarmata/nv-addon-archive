#!/usr/bin/env sh
# Jalankan server addon NovarioN di folder ini.
cd "$(dirname "$0")" || exit 1
exec python3 server.py "$@"
