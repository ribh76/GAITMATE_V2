#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"

if [[ ! -x .venv/bin/gaitmate-seed ]]; then
  echo "Install API dependencies first: .venv/bin/python -m pip install -e './apps/api[dev]'" >&2
  exit 1
fi

.venv/bin/alembic -c apps/api/alembic.ini upgrade head
.venv/bin/gaitmate-seed
