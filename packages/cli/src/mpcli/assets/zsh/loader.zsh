# Interactive zsh setup, sourced from ~/.zshrc. Generated values come from
# settings.zsh next to this file (plugin directory, plugin order, toggles).
setopt INTERACTIVE_COMMENTS
[[ -n "$ZSH_VERSION" ]] || return 0

: "${MACTRL_SHELL:=${MACOS_PLATFORM_SHELL:-${${(%):-%x}:A:h}}}"
_mactrl_brew_prefix="${MACTRL_BREW_PREFIX:-${MACOS_PLATFORM_BREW_PREFIX:-/opt/homebrew}}"
[[ -f "$MACTRL_SHELL/settings.zsh" ]] && source "$MACTRL_SHELL/settings.zsh"

# Rebuild PATH: login shells run path_helper after ~/.zshenv and reorder PATH.
typeset -U path PATH
path=("$HOME/.local/bin" "$_mactrl_brew_prefix/bin" "$_mactrl_brew_prefix/sbin" /usr/local/bin /usr/bin /bin /usr/sbin /sbin $path)
unset _mactrl_brew_prefix

# Completion system first; plugins below depend on it.
if [[ -n "${mp_zsh_plugin_dir:-}" && -d "$mp_zsh_plugin_dir/zsh-completions/src" ]]; then
    fpath=("$mp_zsh_plugin_dir/zsh-completions/src" $fpath)
fi
if [[ -d "$MACTRL_SHELL/completions" ]]; then
    fpath=("$MACTRL_SHELL/completions" $fpath)
fi
autoload -Uz compinit
compinit -i

zstyle ':completion:*' menu select
zstyle ':completion:*' matcher-list 'm:{a-zA-Z}={A-Za-z}' 'r:|=*' 'l:|=* r:|=*'
zstyle ':completion:*' completer _complete _match _approximate
zstyle ':completion:*:match:*' original only
zstyle ':completion:*:approximate:*' max-errors 1 numeric
zstyle ':completion:*' list-colors ${(s.:.)LS_COLORS}
zstyle ':completion:*:descriptions' format '[%d]'
zstyle ':completion:*' group-name ''
zstyle ':fzf-tab:*' use-fzf-default-opts yes
# Preview directory candidates only; fzf-tab exports $realpath for file candidates.
zstyle ':fzf-tab:complete:*' fzf-preview '[ -d "$realpath" ] && ls -1 -- "$realpath"'

# Keep Tab bound to completion even if a plugin leaves ^I undefined.
bindkey '^I' expand-or-complete

_mp_apply_plugin_config() {
    case "$1" in
        zsh-autosuggestions)
            export ZSH_AUTOSUGGEST_HIGHLIGHT_STYLE='fg=8'
            ;;
        zsh-history-substring-search)
            bindkey '^[[A' history-substring-search-up
            bindkey '^[[B' history-substring-search-down
            ;;
    esac
}

[[ -f "$MACTRL_SHELL/aliases.zsh" ]] && source "$MACTRL_SHELL/aliases.zsh"
if [[ "${mp_terminal_autoquit:-1}" == 1 && -f "$MACTRL_SHELL/terminal-autoquit.zsh" ]]; then
    source "$MACTRL_SHELL/terminal-autoquit.zsh"
fi

# Plugins load in declared order; the last one loads last.
typeset _mp_plugin _mp_dir
for _mp_plugin in "${mp_zsh_plugins[@]}"; do
    _mp_dir="$mp_zsh_plugin_dir/$_mp_plugin"
    [[ -d "$_mp_dir" ]] || continue
    if [[ -f "$_mp_dir/$_mp_plugin.zsh" ]]; then
        source "$_mp_dir/$_mp_plugin.zsh"
    elif [[ -f "$_mp_dir/$_mp_plugin.plugin.zsh" ]]; then
        source "$_mp_dir/$_mp_plugin.plugin.zsh"
    fi
    _mp_apply_plugin_config "$_mp_plugin"
done
unset _mp_plugin _mp_dir
unset -f _mp_apply_plugin_config

if [[ -z "${MACTRL_RELOADING:-}" && "${mp_fastfetch:-1}" == 1 ]] && [[ -o interactive ]] && command -v fastfetch &>/dev/null; then
    fastfetch
fi
