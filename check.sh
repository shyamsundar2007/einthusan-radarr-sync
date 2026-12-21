#!/usr/bin/env bash
# The one gate: formatting, lint, types. Never edits files.
# To fix: uv run ruff check --fix . && uv run ruff format .
set -euo pipefail
cd "$(dirname "$0")"
uv run --extra login ruff format --check .
uv run --extra login ruff check .
uv run --extra login mypy einthusan-dl.py einthusan-login.py einthusan-radarr-sync.py
