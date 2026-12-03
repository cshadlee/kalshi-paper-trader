#!/usr/bin/env bash
# Local runner: one cycle every 15 minutes (GitHub Actions does this once the repo exists).
cd "$(dirname "$0")"
while true; do
  python3 paper_trader.py >> data/local_loop.log 2>&1
  sleep 900
done
