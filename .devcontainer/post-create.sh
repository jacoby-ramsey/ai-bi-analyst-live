#!/usr/bin/env bash
# Runs once when the dev container is created (see devcontainer.json).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

# Docker creates new named volumes owned by root; hand them to the vscode user.
sudo chown -R vscode:vscode "${CODEX_HOME}" .venv

# 1. Codex config: install the project's U-M config into the container's CODEX_HOME.
#    Only if none is there yet, so later edits (and Codex's own writes) are kept.
if [[ ! -f "${CODEX_HOME}/config.toml" ]]; then
    cp .codex-home/config.toml "${CODEX_HOME}/config.toml"
    echo "[post-create] Installed U-M Codex config into ${CODEX_HOME}."
fi

# 2. Key check: the U-M key should arrive from .env via --env-file.
if [[ -z "${UMICH_OPENAI_API_KEY:-}" ]]; then
    echo "[post-create] WARNING: UMICH_OPENAI_API_KEY is not set. Check .env, then rebuild the container." >&2
fi

# 3. Codex CLI for the terminal. CODEX_HOME is unset for the installer only, so the
#    binary goes into the image's home folder rather than the state volume.
curl -fsSL https://chatgpt.com/codex/install.sh | env -u CODEX_HOME CODEX_NON_INTERACTIVE=1 sh

# 4. Python environment for the app and tests.
python -m venv .venv
.venv/bin/pip install --quiet -r requirements.txt -r requirements-dev.txt

echo "[post-create] Done."
