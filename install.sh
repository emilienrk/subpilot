#!/usr/bin/env bash
# Installs subpilot, or updates it: curl -fsSL https://raw.githubusercontent.com/emilienrk/subpilot/main/install.sh | bash
#
# SUBPILOT_HOME    where everything goes (~/.subpilot)
# SUBPILOT_EXTRAS  optional parts, for example "tts stt"
# TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_USER_ID, when both are set, replace the questions.
set -euo pipefail

main() {
    if (( EUID == 0 )); then
        echo "Run subpilot as a normal user, not root." >&2
        exit 1
    fi
    local home="${SUBPILOT_HOME:-$HOME/.subpilot}" repository="${SUBPILOT_REPOSITORY:-https://github.com/emilienrk/subpilot}"
    local app="$home/app" bin="$HOME/.local/bin" extras=()
    export PATH="$bin:$PATH" SUBPILOT_HOME="$home"

    command -v git >/dev/null || { echo "✗ git is missing: install it first" >&2; exit 1; }
    if ! command -v uv >/dev/null; then
        echo "→ Installing uv"
        curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$bin" UV_NO_MODIFY_PATH=1 sh
    fi

    mkdir -p "$home" "$bin"
    chmod 700 "$home"
    if [ -d "$app/.git" ]; then
        echo "→ Updating $app"
        git -C "$app" pull --ff-only --quiet
    else
        echo "→ Downloading to $app"
        git clone --quiet "$repository" "$app"
    fi

    echo "→ Installing the dependencies"
    for extra in ${SUBPILOT_EXTRAS:-}; do extras+=(--extra "$extra"); done
    uv sync --python 3.14 --quiet --no-dev --inexact --project "$app" ${extras[@]+"${extras[@]}"}
    ln -sf "$app/.venv/bin/subpilot" "$bin/subpilot"
    echo "✓ The subpilot command is in $bin"

    if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_ALLOWED_USER_ID:-}" ]; then
        subpilot setup </dev/null
    elif (: </dev/tty) 2>/dev/null; then
        subpilot setup </dev/tty # stdin is this script
    else
        echo "Next: \`subpilot setup\`, then \`subpilot service\`."
        return
    fi
    subpilot service
}

main # last, so that a download cut short runs nothing
