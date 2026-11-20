#!/usr/bin/env bash
# Start Codex using the U-M GPT Toolkit key in .env and the config in .codex-home/.
#
#   ./run-codex.sh            # start Codex
#   ./run-codex.sh exec "hi"  # any normal codex arguments work
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

set -a
source "$here/.env"
set +a

export CODEX_HOME="$here/.codex-home"
exec codex "$@"
