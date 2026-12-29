#!/usr/bin/env bash
set -e
# Reduce glibc heap fragmentation and RAM usage on Render Free (512MB / 0.1 CPU)
export MALLOC_ARENA_MAX=2
export PYTHONUNBUFFERED=1
echo "[start.sh] Starting Hack Store Bot..."
exec python -u bot.py
