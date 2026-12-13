#!/bin/sh
# yourSQLfriend installer for Linux and macOS
# Usage: curl -fsSL https://raw.githubusercontent.com/reisset/yourSQLfriend/main/install.sh | sh
#
# No Python needed: the installer uses uv (https://docs.astral.sh/uv/), which
# downloads its own private copy of Python if your computer doesn't have one.
#   1. Installs uv if it isn't already there.
#   2. Installs yourSQLfriend with uv (or upgrades it if already installed).
#   3. Makes the 'yoursqlfriend' command available in new terminals.
# If you already installed yourSQLfriend with pipx, it is upgraded with pipx
# instead, so your existing setup keeps working.
#
# Re-running the one-liner is always safe: it upgrades an existing install.
# (--update is still accepted for backwards compatibility; it does the same.)
#
# POSIX sh: must run under dash (Ubuntu's /bin/sh) and macOS's bash 3.2.
# Everything lives inside main(), which is called on the last line, so a
# download that is cut off half-way can never run a partial script.

set -e

PACKAGE="yoursqlfriend"
# The Python version uv uses for the app: "3.12" means any 3.12.x (uv picks the
# newest patch). It is the tested minimum from pyproject.toml and the version
# CI tests, so a brand-new Python release can't surprise anyone.
PYTHON_REQUEST="3.12"
UV_INSTALL_URL="https://astral.sh/uv/install.sh"
UV_DOCS_URL="https://docs.astral.sh/uv/getting-started/installation/"

# --- Terminal colors ---
if [ -t 1 ]; then
    RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
    BOLD='\033[1m'; NC='\033[0m'
else
    RED=''; GREEN=''; YELLOW=''; BOLD=''; NC=''
fi

info()  { printf "${GREEN}==>${NC} ${BOLD}%s${NC}\n" "$1"; }
note()  { printf "    %s\n" "$1"; }
warn()  { printf "${YELLOW}Warning:${NC} %s\n" "$1"; }
error() { printf "${RED}Error:${NC} %s\n" "$1" >&2; exit 1; }

# Prepend a directory to PATH for the rest of this script (if it exists and
# isn't already there). Written with if/then on purpose: a function whose last
# command is a failing `[ ... ] && ...` returns non-zero and `set -e` would abort.
add_to_path() {
    if [ -n "$1" ] && [ -d "$1" ]; then
        case ":$PATH:" in
            *":$1:"*) ;;
            *) PATH="$1:$PATH"; export PATH ;;
        esac
    fi
}

# Where uv's own installer puts the uv binary (newest builds use ~/.local/bin,
# older ones ~/.cargo/bin; XDG/UV_INSTALL_DIR overrides are honoured).
add_uv_dirs_to_path() {
    add_to_path "$HOME/.cargo/bin"
    add_to_path "$HOME/.local/bin"
    if [ -n "${XDG_DATA_HOME:-}" ]; then add_to_path "$XDG_DATA_HOME/../bin"; fi
    add_to_path "${XDG_BIN_HOME:-}"
    add_to_path "${UV_INSTALL_DIR:-}"
    add_to_path "${UV_INSTALL_DIR:-}/bin"
}

# --- pipx helpers (only used to look after existing pipx installs) ---
PIPX_PY=""
find_pipx() {
    if command -v pipx >/dev/null 2>&1; then
        PIPX_PY=""
        return 0
    fi
    # Module form (pip install --user pipx without ensurepath). Skipped on macOS:
    # there, /usr/bin/python3 can be a stub that pops up an Xcode install dialog.
    if [ "$(uname -s 2>/dev/null)" != "Darwin" ]; then
        for py in python3 python; do
            if command -v "$py" >/dev/null 2>&1 && "$py" -m pipx --version >/dev/null 2>&1 </dev/null; then
                PIPX_PY="$py"
                return 0
            fi
        done
    fi
    return 1
}

run_pipx() {
    if [ -n "$PIPX_PY" ]; then
        "$PIPX_PY" -m pipx "$@" </dev/null
    else
        pipx "$@" </dev/null
    fi
}

# True if the 'yoursqlfriend' command is reachable from the terminal the user
# ran this script from (PATH changes made by this script die with it).
on_original_path() {
    (PATH="$ORIGINAL_PATH"; command -v "$PACKAGE" >/dev/null 2>&1)
}

print_success() {
    printf "\n"
    printf "${GREEN}============================================${NC}\n"
    printf "${GREEN}  yourSQLfriend installed successfully!     ${NC}\n"
    printf "${GREEN}============================================${NC}\n"
    printf "\n"
    if on_original_path; then
        printf "  Type ${BOLD}yoursqlfriend${NC} to launch the app.\n"
    else
        printf "  Close and reopen your terminal so the PATH update takes effect,\n"
        printf "  then type: ${BOLD}yoursqlfriend${NC}\n"
    fi
    printf "\n"
    printf "  Options:\n"
    printf "    yoursqlfriend                    # default (port 5000)\n"
    printf "    yoursqlfriend --port 8080        # custom port\n"
    printf "    yoursqlfriend --no-browser       # don't auto-open browser\n"
    printf "\n"
    printf "  You also need a local LLM running (Ollama or LM Studio).\n"
    printf "  See: https://github.com/reisset/yourSQLfriend#llm-setup\n"
    printf "\n"
}

# --- Existing pipx install: upgrade it in place, don't add a second copy ---
upgrade_with_pipx() {
    info "Found an existing yourSQLfriend installed with pipx - upgrading it with pipx..."
    if ! run_pipx upgrade "$PACKAGE"; then
        error "pipx could not upgrade $PACKAGE.
  Try repairing it:      pipx reinstall $PACKAGE
  Or switch to uv:       pipx uninstall $PACKAGE   (then re-run this installer)"
    fi
    note "Note: new installs now use uv (no Python needed); your pipx setup keeps working as before."
    if ! command -v "$PACKAGE" >/dev/null 2>&1; then
        warn "'$PACKAGE' is installed but not on your PATH. Run: pipx ensurepath"
    fi
    print_success
}

# --- Install uv if needed ---
ensure_uv() {
    add_uv_dirs_to_path
    if command -v uv >/dev/null 2>&1; then
        info "Using $(uv --version 2>/dev/null || echo uv)"
        return 0
    fi

    info "Installing uv (a small tool that installs Python apps - no Python needed)..."
    tmp_dir=$(mktemp -d 2>/dev/null || mktemp -d -t yoursqlfriend)
    uv_script="$tmp_dir/uv-install.sh"

    if command -v curl >/dev/null 2>&1; then
        curl -LsSf "$UV_INSTALL_URL" -o "$uv_script" || {
            rm -rf "$tmp_dir"
            error "Could not download the uv installer from $UV_INSTALL_URL
  Check your internet connection (or proxy settings) and try again."
        }
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$uv_script" "$UV_INSTALL_URL" || {
            rm -rf "$tmp_dir"
            error "Could not download the uv installer from $UV_INSTALL_URL
  Check your internet connection (or proxy settings) and try again."
        }
    else
        rm -rf "$tmp_dir"
        error "Neither curl nor wget is available, so uv can't be downloaded.
  Install curl (e.g. sudo apt install curl), or install uv yourself:
    $UV_DOCS_URL"
    fi

    # </dev/null: when this script is piped into sh, stdin IS the script.
    if ! sh "$uv_script" </dev/null; then
        rm -rf "$tmp_dir"
        error "The uv installer failed (see the messages above).
  You can install uv yourself and then re-run this installer:
    $UV_DOCS_URL"
    fi
    rm -rf "$tmp_dir"

    add_uv_dirs_to_path
    if ! command -v uv >/dev/null 2>&1; then
        error "uv was installed but this script can't find it.
  Close and reopen your terminal, then re-run this installer."
    fi
    info "Installed $(uv --version 2>/dev/null || echo uv)"
}

install_with_uv() {
    if ! uv tool --help >/dev/null 2>&1; then
        error "Your copy of uv is too old (it has no 'uv tool' command).
  Update it with:  uv self update   (or via the package manager you installed it with)
  Then re-run this installer."
    fi

    if uv tool list 2>/dev/null </dev/null | grep -q "^$PACKAGE "; then
        info "Upgrading $PACKAGE..."
        # --refresh-package: uv caches PyPI's package list for ~10 minutes, so
        # without it an upgrade right after a release says "Nothing to upgrade".
        if ! uv tool upgrade --refresh-package "$PACKAGE" "$PACKAGE" </dev/null; then
            warn "Upgrade failed - reinstalling instead..."
            uv tool install --force --refresh-package "$PACKAGE" --python "$PYTHON_REQUEST" "$PACKAGE" </dev/null || error "Could not upgrade $PACKAGE (see the messages above).
  Check your internet connection and try again."
        fi
    else
        info "Installing $PACKAGE (uv will fetch Python $PYTHON_REQUEST if needed)..."
        if ! uv tool install --python "$PYTHON_REQUEST" "$PACKAGE" </dev/null; then
            error "Could not install $PACKAGE (see the messages above).
  - No internet? Check your connection (or proxy settings) and try again.
  - 'Executable already exists'? An older copy is in the way. Remove it, or run:
      uv tool install --force --python $PYTHON_REQUEST $PACKAGE"
        fi
    fi

    # Put uv's tool folder on PATH for future terminals (edits your shell profile).
    if ! uv tool update-shell </dev/null >/dev/null 2>&1; then
        warn "Could not update your shell PATH automatically. If 'yoursqlfriend' isn't found later, run: uv tool update-shell"
    fi
    tool_bin=$(uv tool dir --bin 2>/dev/null) || tool_bin=""
    add_to_path "$tool_bin"

    if ! command -v "$PACKAGE" >/dev/null 2>&1; then
        warn "Installation finished but '$PACKAGE' wasn't found. Open a new terminal and try again; if it's still missing, run: uv tool update-shell"
    fi
    print_success
}

main() {
    for arg in "$@"; do
        case "$arg" in
            --update) ;;  # kept for old instructions; installing always upgrades now
            --help|-h)
                printf "Usage: curl -fsSL <url> | sh\n"
                printf "\nInstalls (or upgrades) yourSQLfriend using uv.\n"
                printf "No Python needed - uv downloads Python %s if required.\n" "$PYTHON_REQUEST"
                printf "Existing pipx installs are upgraded with pipx instead.\n"
                exit 0
                ;;
            *) warn "Unknown argument: $arg" ;;
        esac
    done

    ORIGINAL_PATH="$PATH"

    # pipx puts apps (and itself, with pip --user) in ~/.local/bin.
    add_to_path "$HOME/.local/bin"
    if find_pipx && run_pipx list 2>/dev/null | grep -q "package $PACKAGE "; then
        upgrade_with_pipx
        exit 0
    fi

    ensure_uv
    install_with_uv
}

main "$@"
