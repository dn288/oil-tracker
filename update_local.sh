#!/usr/bin/env bash
# Run the Weekly Oil Market Tracker locally (from your residential IP, avoiding
# Akamai cloud-IP blocks on EIA) and push the updated snapshot to GitHub.
#
# One-time setup:
#   echo 'EIA_API_KEY=your_key_here' > .env
#   chmod +x update_local.sh
#
# Run anytime:
#   ./update_local.sh

set -euo pipefail

cd "$(dirname "$0")"

# Load .env if present (gitignored)
if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

if [ -z "${EIA_API_KEY:-}" ]; then
  echo "Note: EIA_API_KEY is not set in environment or .env; falling back to EIA HTML scraper."
fi

git pull --ff-only origin main

python3 fetch_and_build.py
cp dashboard.html index.html

git add dashboard.html index.html weekly_brief.md data/
if git diff --staged --quiet; then
  echo "No changes to commit."
else
  git commit -m "Weekly oil tracker update ($(date -u +'%Y-%m-%d'))"
  git push origin main
  echo "Pushed updated snapshot to GitHub."
fi
