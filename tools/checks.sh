#!/usr/bin/env bash
# Tests, lint, and a validation of ambiance.example.yaml. CI runs the same.
set -euo pipefail
cd "$(dirname "$0")/.."
uv run --no-project --with pytest --with pyyaml pytest -p no:cacheprovider tests/ambiance -q
uvx ruff check --select F,E9,B --ignore B008,B905 custom_components/ambiance tests tools
uv run -q tools/ambiance_check.py ambiance.example.yaml --lat 48.85 --lon 2.35 --tz Europe/Paris
