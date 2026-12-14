#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

(cd "$PROJECT_ROOT/python" && uv sync --dev)

mkdir -p resources
rm -f resources/main.exe resources/CodexForgeBackend.exe

(cd "$PROJECT_ROOT/python" && uv run python -m PyInstaller \
  --onefile \
  --console \
  --name CodexForgeBackend \
  --add-data ../docs/propmt:docs/propmt \
  main.py \
  --noconfirm \
  --distpath ../resources \
  --workpath ../build/backend \
  --specpath ../build)

echo "Built backend resources/CodexForgeBackend.exe"
