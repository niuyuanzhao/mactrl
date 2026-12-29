# Sourced from ~/.zshenv in every zsh, including non-interactive `zsh -c`.
# Functions (not aliases) so they also work where aliases are not expanded.

# Strip Claude Code's UCP egress proxy variables from shell children without
# disturbing any proxy or CA explicitly configured by the user.
if [[ -n "${MACTRL_UCP_EGRESS_PROXY:-}" ]]; then
    [[ "${HTTP_PROXY:-}" == "$MACTRL_UCP_EGRESS_PROXY" ]] && unset HTTP_PROXY
    [[ "${HTTPS_PROXY:-}" == "$MACTRL_UCP_EGRESS_PROXY" ]] && unset HTTPS_PROXY
    [[ "${ALL_PROXY:-}" == "$MACTRL_UCP_EGRESS_PROXY" ]] && unset ALL_PROXY
    [[ "${http_proxy:-}" == "$MACTRL_UCP_EGRESS_PROXY" ]] && unset http_proxy
    [[ "${https_proxy:-}" == "$MACTRL_UCP_EGRESS_PROXY" ]] && unset https_proxy
    [[ "${all_proxy:-}" == "$MACTRL_UCP_EGRESS_PROXY" ]] && unset all_proxy
    [[ "${NO_PROXY:-}" == "127.0.0.1,localhost,::1" ]] && unset NO_PROXY
    [[ "${no_proxy:-}" == "127.0.0.1,localhost,::1" ]] && unset no_proxy
    [[ "${NODE_EXTRA_CA_CERTS:-}" == */frontdoor-ca/ca.pem ]] && unset NODE_EXTRA_CA_CERTS
    unset MACTRL_UCP_EGRESS_PROXY
fi

# Point shells at the mactrl-managed Rust toolchain when present so `rustc`/`cargo`
# do not lazily initialize a second copy under ~/.rustup.
if [[ -z "${RUSTUP_HOME:-}" && -d "$HOME/.local/share/rust/rustup" ]]; then
    export RUSTUP_HOME="$HOME/.local/share/rust/rustup"
fi
if [[ -z "${CARGO_HOME:-}" && -d "$HOME/.local/share/rust/cargo" ]]; then
    export CARGO_HOME="$HOME/.local/share/rust/cargo"
fi

# Expose the shared Lean 4 + Mathlib sandbox when present so projects can reuse it
# instead of cloning a separate multi-GB Mathlib tree per repo.
_mactrl_lean_sandbox="${MACTRL_STATE_DIR:-$HOME/Library/Application Support/mactrl}/workspace/lean-sandbox"
if [[ -z "${MACTRL_LEAN_SANDBOX:-}" && -d "$_mactrl_lean_sandbox/.lake/packages" ]]; then
    export MACTRL_LEAN_SANDBOX="$_mactrl_lean_sandbox"
    export MACTRL_LEAN_PACKAGES="${MACTRL_LEAN_PACKAGES:-$_mactrl_lean_sandbox/.lake/packages}"
fi
unset _mactrl_lean_sandbox

# update: single entry point for machine maintenance (`mactrl update`).
# Bare `update` or flags (`--dry-run`, `--only`, ...) run `mactrl sync`;
# `update <name> ...` runs one built-in or plugin command. Interactive shells
# quietly re-source ~/.zshrc after mutating commands (without re-running fastfetch).
update() {
    local exit_code first="${1:-}"
    command mactrl update "$@"
    exit_code=$?
    if [[ $exit_code -eq 0 ]] && [[ -o interactive ]]; then
        case "$first" in
            --dry-run|-n|--help|-h|list|status|doctor|phases|check|plan|plugin) ;;
            *)
                MACTRL_RELOADING=1 source ~/.zshrc
                ;;
        esac
    fi
    return $exit_code
}

# brew: intercept ONLY the 4 mutating leaf verbs so explicit leaves stay recorded in
# homebrew.toml; all read-only and other Homebrew commands run `command brew` directly.
brew() {
    case "${1:-}" in
        install|uninstall|tap|untap)
            command mactrl brew "$@"
            ;;
        *)
            command brew "$@"
            ;;
    esac
}

_mactrl_shell_dir="${MACTRL_SHELL:-${MACOS_PLATFORM_SHELL:-}}"
if [[ -n "$_mactrl_shell_dir" && -f "$_mactrl_shell_dir/functions.zsh" ]]; then
    source "$_mactrl_shell_dir/functions.zsh"
fi
unset _mactrl_shell_dir
