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

# Keep MacTeX tools (pdflatex, xelatex, ...) reachable in non-login shells too.
[[ -d /Library/TeX/texbin ]] && path+=(/Library/TeX/texbin)

# Point shells at the mactrl-managed Rust toolchain when present so `rustc`/`cargo`
# do not lazily initialize a second copy under ~/.rustup.
if [[ -z "${RUSTUP_HOME:-}" && -d "$HOME/.local/share/rust/rustup" ]]; then
    export RUSTUP_HOME="$HOME/.local/share/rust/rustup"
fi
if [[ -z "${CARGO_HOME:-}" && -d "$HOME/.local/share/rust/cargo" ]]; then
    export CARGO_HOME="$HOME/.local/share/rust/cargo"
fi

# Expose shared compute toolchains directly to the standard commands (`julia`, `lean`,
# `sage`, `fricas`, `octave`, `minizinc`) without hijacking project-local setups:
# - `JULIA_PROJECT` stays unset; `JULIA_DEPOT_PATH` keeps `~/.julia` first and writable
#   with the shared depot read-through second; `JULIA_LOAD_PATH` stacks `@` and `@v#.#`
#   ahead of the shared JuMP/solver environment.
# - `LEAN_PATH` points at the shared Mathlib libraries when unset so bare `lean` can
#   `import Mathlib` from any directory while `lake` prepends each project's own libs.
_mactrl_state="${MACTRL_STATE_DIR:-$HOME/Library/Application Support/mactrl}"
_mactrl_brew="${MACTRL_BREW_PREFIX:-/opt/homebrew}"
_mactrl_lean_sandbox="$_mactrl_state/workspace/lean-sandbox"
if [[ -z "${MACTRL_LEAN_SANDBOX:-}" && -d "$_mactrl_lean_sandbox/.lake/packages" ]]; then
    export MACTRL_LEAN_SANDBOX="$_mactrl_lean_sandbox"
    export MACTRL_LEAN_PACKAGES="${MACTRL_LEAN_PACKAGES:-$_mactrl_lean_sandbox/.lake/packages}"
    if [[ -z "${LEAN_PATH:-}" ]]; then
        _mactrl_lean_libs=("$_mactrl_lean_sandbox"/.lake/build/lib/lean(N/) "$_mactrl_lean_sandbox"/.lake/packages/*/.lake/build/lib/lean(N/))
        (( ${#_mactrl_lean_libs} > 0 )) && export LEAN_PATH="${(j.:.)_mactrl_lean_libs}"
        unset _mactrl_lean_libs
    fi
fi
_mactrl_julia_root="$_mactrl_state/compute/julia"
# Launcher state only: without it a bare `julia` installs a second runtime under ~/.julia.
[[ -z "${JULIAUP_DEPOT_PATH:-}" && -d "$_mactrl_julia_root/juliaup" ]] && export JULIAUP_DEPOT_PATH="$_mactrl_julia_root"
if [[ -z "${MACTRL_JULIA_SANDBOX:-}" && -d "$_mactrl_julia_root/current" ]]; then
    export MACTRL_JULIA_SANDBOX="$_mactrl_julia_root/current"
    if [[ -d "$_mactrl_julia_root/depot" ]]; then
        [[ -z "${MACTRL_JULIA_DEPOT:-}" ]] && export MACTRL_JULIA_DEPOT="$_mactrl_julia_root/depot"
        [[ -z "${JULIA_DEPOT_PATH:-}" ]] && export JULIA_DEPOT_PATH="$HOME/.julia:$_mactrl_julia_root/depot:"
    fi
    [[ -z "${JULIA_LOAD_PATH:-}" ]] && export JULIA_LOAD_PATH="@:@v#.#:$_mactrl_julia_root/current:@stdlib"
    [[ -z "${MACTRL_JULIA_BIN:-}" && -x "$_mactrl_julia_root/current-bin" ]] && export MACTRL_JULIA_BIN="$_mactrl_julia_root/current-bin"
fi
if [[ -z "${MACTRL_SAGE_BIN:-}" ]]; then
    _mactrl_sage_bins=(/Applications/SageMath-*.app/Contents/Frameworks/Sage.framework/Versions/Current/local/bin/sage(NOn))
    if (( ${#_mactrl_sage_bins} > 0 )) && [[ -x "${_mactrl_sage_bins[1]}" ]]; then
        export MACTRL_SAGE_BIN="${_mactrl_sage_bins[1]}"
    elif [[ -x "/usr/local/bin/sage" ]]; then
        export MACTRL_SAGE_BIN="/usr/local/bin/sage"
    fi
    unset _mactrl_sage_bins
fi
[[ -z "${MACTRL_FRICAS_BIN:-}" && -x "$_mactrl_brew/bin/fricas" ]] && export MACTRL_FRICAS_BIN="$_mactrl_brew/bin/fricas"
[[ -z "${MACTRL_OCTAVE_BIN:-}" && -x "$_mactrl_brew/bin/octave-cli" ]] && export MACTRL_OCTAVE_BIN="$_mactrl_brew/bin/octave-cli"
[[ -z "${MACTRL_MINIZINC_BIN:-}" && -x "$_mactrl_brew/bin/minizinc" ]] && export MACTRL_MINIZINC_BIN="$_mactrl_brew/bin/minizinc"
unset _mactrl_state _mactrl_brew _mactrl_lean_sandbox _mactrl_julia_root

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
