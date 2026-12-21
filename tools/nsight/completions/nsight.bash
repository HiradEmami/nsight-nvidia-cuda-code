#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# bash completion for nsight

# Session names, and the aliases in their host.json.
_nsight_session_names() {
    local sessions_dir
    sessions_dir="${NSIGHT_SESSIONS:-$HOME/.nsight-sessions}"
    [ -d "$sessions_dir" ] && ls "$sessions_dir" 2>/dev/null
    sed -n 's/^ *"alias": "\([a-z0-9-]*\)",\{0,1\}$/\1/p' \
        "${NSIGHT_HOME:-$HOME/.nsight}"/sessions/*/host.json 2>/dev/null
}

# The environment images earlier sessions were given. A reference holds `:`, a completion
# word break, so the part before the last `:` is trimmed from each reply.
_nsight_environments() {
    COMPREPLY=($(compgen -W "$(sed -n 's/^ *"reference": *"\([^"]*\)".*/\1/p' \
        "${NSIGHT_HOME:-$HOME/.nsight}"/sessions/*/environment.json 2>/dev/null | sort -u)" -- "$cur"))
    declare -F __ltrim_colon_completions >/dev/null && __ltrim_colon_completions "$cur"
}

# `nsight session create` flags that take a value, and those whose value is a file.
_NSIGHT_CREATE_VALUE_FLAGS=" --branch --alias --environment --mount --spec --goal-context --notes --build --gate --bench --constraint --goal --done-when --substrate --cost-budget --max-cycles --backend "
_NSIGHT_CREATE_FILE_FLAGS=" --spec --goal-context --notes "
# Flags offered any number of times.
_NSIGHT_CREATE_REPEATABLE=" --mount --constraint --notes --cost-budget "

# True when word $1 of the create line is a flag's value, not the repo directory.
_nsight_create_is_value() {
    [[ "$_NSIGHT_CREATE_VALUE_FLAGS" == *" ${words[$1-1]} "* ]]
}

# Branch + tag names of the source repo given earlier on the create line (the
# first non-flag word after `create`), for completing --branch. Silent if that
# word isn't a git repo yet.
_nsight_source_refs() {
    local _w src=""
    for (( _w=3; _w<cword; _w++ )); do
        [[ "${words[_w]}" != --* ]] && ! _nsight_create_is_value "$_w" \
            && { src="${words[_w]}"; break; }
    done
    [ -n "$src" ] || return
    git -C "$src" for-each-ref --format='%(refname:short)' refs/heads refs/tags 2>/dev/null
}

_nsight() {
    local cur prev words cword
    # Use bash-completion's _init_completion if available; fall back to manual init
    if declare -f _init_completion >/dev/null 2>&1; then
        _init_completion || return
    else
        COMPREPLY=()
        cur="${COMP_WORDS[COMP_CWORD]}"
        prev="${COMP_WORDS[COMP_CWORD-1]}"
        words=("${COMP_WORDS[@]}")
        cword=$COMP_CWORD
    fi
    # Without bash-completion, file and directory names come from compgen.
    declare -F _filedir >/dev/null 2>&1 || _filedir() {
        local IFS=$'\n'
        if [ "${1:-}" = -d ]; then COMPREPLY=($(compgen -d -- "$cur")); else COMPREPLY=($(compgen -f -- "$cur")); fi
    }

    # What the installed integrations add (nsight-integrations): configure commands and their
    # options, substrate kinds. Nothing when the registry cannot be asked.
    _nsight_provider() { "${NSIGHT_LIBEXEC:-$HOME/.local/libexec/nsight}/nsight-provider" "$@" 2>/dev/null; }
    _nsight_integration() { "${NSIGHT_LIBEXEC:-$HOME/.local/libexec/nsight}/nsight-integrations" "$@" 2>/dev/null; }

    local _commands="configure allowurl rejecturl session skill help"
    local _session_verbs="create ls resume review accept summary inject allowurl rejecturl share rm alias config"
    local _skill_verbs="list install rm"

    if [ "$cword" -eq 1 ]; then
        COMPREPLY=($(compgen -W "$_commands" -- "$cur"))
        return
    fi

    # Every verb takes --help; `nsight configure` and the session verbs with flags of their own offer it
    # with them.
    if [[ "$cur" == -* ]] && [ "$cword" -ge 2 ] && [ "${words[1]}" != configure ] \
        && ! [[ "${words[1]}" =~ ^session$ && "${words[2]}" =~ ^(create|rm|resume|ls)$ ]]; then
        COMPREPLY=($(compgen -W "--help" -- "$cur"))
        return
    fi

    case "${words[1]}" in
        help)
            if [ "$cword" -eq 2 ]; then
                COMPREPLY=($(compgen -W "${_commands% help}" -- "$cur"))
            elif [ "$cword" -eq 3 ]; then
                case "${words[2]}" in
                    session) COMPREPLY=($(compgen -W "$_session_verbs" -- "$cur")) ;;
                    skill)   COMPREPLY=($(compgen -W "$_skill_verbs" -- "$cur")) ;;
                esac
            fi
            return
            ;;
        configure)
            if [ "$cword" -eq 2 ]; then
                if [[ "$cur" == -* ]]; then
                    COMPREPLY=($(compgen -W "--json --help" -- "$cur"))
                else
                    COMPREPLY=($(compgen -W "$(printf '%s\n' help claude codex notify $(_nsight_integration commands) | sort)" -- "$cur"))
                fi
            elif [ "${words[2]}" = claude ] || [ "${words[2]}" = codex ]; then
                if [ "$prev" = "--preset" ]; then
                    COMPREPLY=($(compgen -W "$(_nsight_provider presets "${words[2]}")" -- "$cur"))
                    return
                fi
                COMPREPLY=($(compgen -W "--preset --credential --secret-stdin --help" -- "$cur"))
            elif [ "${words[2]}" = notify ]; then
                COMPREPLY=($(compgen -W "--preset --host --port --security --user --no-login --to --from --from-name --max-messages --secret-stdin --no-check --test --show --help" -- "$cur"))
            else
                local _flags
                _flags=$(_nsight_integration flags "${words[2]}")
                [ -z "$_flags" ] || COMPREPLY=($(compgen -W "$_flags --help" -- "$cur"))
            fi
            return
            ;;
        session)
            if [ "$cword" -eq 2 ]; then
                COMPREPLY=($(compgen -W "$_session_verbs" -- "$cur"))
                return
            fi
            case "${words[2]}" in
                create)
                    if [ "$prev" = "--branch" ]; then
                        COMPREPLY=($(compgen -W "$(_nsight_source_refs)" -- "$cur"))
                    elif [ "$prev" = "--environment" ]; then
                        _nsight_environments
                    elif [ "$prev" = "--backend" ]; then
                        COMPREPLY=($(compgen -W "claude codex" -- "$cur"))
                    elif [[ "$_NSIGHT_CREATE_FILE_FLAGS" == *" $prev "* ]]; then
                        _filedir              # a spec or notes file
                    elif [ "$prev" = "--mount" ]; then
                        _filedir -d           # complete a host dir to mount (host[:container])
                    elif [ "$prev" = "--substrate" ]; then
                        COMPREPLY=($(compgen -W "$(_nsight_integration kinds | sed 's/$/:/')" -- "$cur"))
                        compopt -o nospace 2>/dev/null
                    elif [ "$prev" = "--cost-budget" ]; then
                        COMPREPLY=($(compgen -W "$("${NSIGHT_LIBEXEC:-$HOME/.local/libexec/nsight}/nsight-session-config" meters 2>/dev/null | sed 's/$/=/')" -- "$cur"))
                        compopt -o nospace 2>/dev/null
                    elif [[ "$_NSIGHT_CREATE_VALUE_FLAGS" == *" $prev "* ]]; then
                        :                     # free text: a command, goal, or number
                    else
                        # Offer flags after a directory has been given: each flag once, the
                        # repeatable ones any number of times. A flag's value word is not the
                        # directory, so it must not set _has_dir.
                        local _has_dir=false _used=" " _w _f _flags=""
                        for (( _w=3; _w<cword; _w++ )); do
                            [[ "${words[_w]}" != --* ]] && ! _nsight_create_is_value "$_w" \
                                && _has_dir=true
                            [[ "${words[_w]}" == --* ]] && _used="$_used${words[_w]} "
                        done
                        if ! $_has_dir && [[ "$cur" != --* ]]; then
                            _filedir -d
                        else
                            for _f in $_NSIGHT_CREATE_VALUE_FLAGS --no-intake --no-image-check --headless --help; do
                                [[ "$_NSIGHT_CREATE_REPEATABLE" == *" $_f "* ]] \
                                    || [[ "$_used" != *" $_f "* ]] && _flags="$_flags $_f"
                            done
                            COMPREPLY=($(compgen -W "$_flags" -- "$cur"))
                        fi
                    fi
                    ;;
                config)
                    if [ "$cword" -eq 3 ]; then
                        COMPREPLY=($(compgen -W "$(_nsight_session_names)" -- "$cur"))
                    elif [ "$cword" -eq 4 ]; then
                        COMPREPLY=($(compgen -W "show get set add unset check fields meters" -- "$cur"))
                    elif [ "$cword" -eq 6 ] && [ "${words[4]}" = set ] && [ "${words[5]}" = environment ]; then
                        _nsight_environments
                    elif [ "$cword" -eq 5 ]; then
                        case "${words[4]}" in
                            get|set|unset)
                                # `limits.cost_usd.<meter>` is a pattern: one word per meter a cap can name.
                                local _tool="${NSIGHT_LIBEXEC:-$HOME/.local/libexec/nsight}/nsight-session-config" _m _f _fields=""
                                for _f in $("$_tool" fields 2>/dev/null | awk '{print $1}') substrate; do
                                    if [ "$_f" = 'limits.cost_usd.<meter>' ]; then
                                        for _m in $("$_tool" meters 2>/dev/null); do _fields="$_fields limits.cost_usd.$_m"; done
                                    else
                                        _fields="$_fields $_f"
                                    fi
                                done
                                COMPREPLY=($(compgen -W "$_fields" -- "$cur")) ;;
                            add) COMPREPLY=($(compgen -W "constraints" -- "$cur")) ;;
                        esac
                    fi
                    ;;
                rm)
                    # Names (any number, --force/--yes among them) or --older-than <dur>; the flag
                    # shows among the names so a bare <tab> reveals it.
                    if [ "$prev" = "--older-than" ]; then
                        COMPREPLY=($(compgen -W "1d 1w 2w 4w 8w" -- "$cur"))
                    elif [[ " ${words[*]:3:cword-3} " == *" --older-than "* ]]; then
                        COMPREPLY=($(compgen -W "--yes" -- "$cur"))
                    elif [ "$cword" -gt 3 ]; then
                        COMPREPLY=($(compgen -W "--force --yes $(_nsight_session_names)" -- "$cur"))
                    elif [[ "$cur" == -* ]]; then
                        COMPREPLY=($(compgen -W "--force --yes --older-than --help" -- "$cur"))
                    else
                        COMPREPLY=($(compgen -W "--older-than $(_nsight_session_names)" -- "$cur"))
                    fi
                    ;;
                ls)
                    # Each flag once; --limit takes a number.
                    if [ "$prev" != "--limit" ]; then
                        local _used=" ${words[*]:3:cword-3} " _f _flags=""
                        for _f in --running --limit --help; do
                            [[ "$_used" == *" $_f "* ]] || _flags="$_flags $_f"
                        done
                        COMPREPLY=($(compgen -W "$_flags" -- "$cur"))
                    fi
                    ;;
                resume)
                    if [ "$cword" -eq 3 ]; then
                        COMPREPLY=($(compgen -W "$(_nsight_session_names)" -- "$cur"))
                    elif [ "$cword" -eq 4 ]; then
                        COMPREPLY=($(compgen -W "--headless --help" -- "$cur"))
                    fi
                    ;;
                review|accept|summary)
                    [ "$cword" -eq 3 ] && COMPREPLY=($(compgen -W "$(_nsight_session_names)" -- "$cur"))
                    ;;
                alias)
                    if [ "$cword" -eq 3 ]; then
                        COMPREPLY=($(compgen -W "$(_nsight_session_names)" -- "$cur"))
                    elif [ "$cword" -eq 4 ]; then
                        COMPREPLY=($(compgen -W "--clear" -- "$cur"))
                    fi
                    ;;
                share)
                    if [ "$cword" -eq 3 ]; then
                        COMPREPLY=($(compgen -W "$(_nsight_session_names)" -- "$cur"))
                    elif [ "$cword" -eq 4 ]; then
                        _filedir -d
                    fi
                    ;;
                inject)
                    if [ "$cword" -eq 3 ]; then
                        COMPREPLY=($(compgen -W "$(_nsight_session_names)" -- "$cur"))
                    elif [ "$cword" -eq 4 ]; then
                        _filedir
                    fi
                    ;;
                allowurl|rejecturl)
                    [ "$cword" -eq 3 ] && COMPREPLY=($(compgen -W "$(_nsight_session_names)" -- "$cur"))
                    ;;
            esac
            ;;
        skill)
            if [ "$cword" -eq 2 ]; then
                COMPREPLY=($(compgen -W "$_skill_verbs" -- "$cur"))
                return
            fi
            case "${words[2]}" in
                install)
                    _filedir -d
                    ;;
                rm)
                    [ "$cword" -eq 3 ] && COMPREPLY=($(compgen -W "$(ls "${NSIGHT_HOME:-$HOME/.nsight}/skills" 2>/dev/null)" -- "$cur"))
                    ;;
            esac
            ;;
    esac
}

complete -F _nsight nsight
