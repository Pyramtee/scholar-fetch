"""Generate static shell completion from the live argparse command tree."""

from __future__ import annotations

import argparse
import shlex
from dataclasses import dataclass, field
from typing import Any, Iterator

from .errors import ConfigError


@dataclass(frozen=True)
class _Option:
    flags: tuple[str, ...]
    choices: tuple[str, ...]
    takes_value: bool
    help: str


@dataclass
class _Node:
    path: tuple[str, ...]
    options: list[_Option] = field(default_factory=list)
    positionals: list[tuple[str, ...]] = field(default_factory=list)
    children: dict[str, _Node] = field(default_factory=dict)
    help_by_name: dict[str, str] = field(default_factory=dict)


def _help_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def _build_node(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()) -> _Node:
    node = _Node(path=path)
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            help_by_name = {
                choice.dest: _help_text(choice.help)
                for choice in action._choices_actions
            }
            for name, child in action.choices.items():
                child_node = _build_node(child, (*path, name))
                child_node.options = sorted(
                    child_node.options,
                    key=lambda option: tuple(option.flags),
                )
                node.children[name] = child_node
            # argparse exposes aliases as separate keys.  Keep their help
            # available to fish without changing the command tree.
            for name in node.children:
                help_by_name.setdefault(name, "")
            node.help_by_name = help_by_name
        elif action.option_strings:
            choices = tuple(str(choice) for choice in action.choices or ())
            node.options.append(
                _Option(
                    flags=tuple(action.option_strings),
                    choices=choices,
                    takes_value=action.nargs != 0,
                    help=_help_text(action.help),
                )
            )
        elif action.choices:
            node.positionals.append(tuple(str(choice) for choice in action.choices))
    node.options.sort(key=lambda option: tuple(option.flags))
    return node


def _walk(node: _Node) -> Iterator[_Node]:
    yield node
    for name in sorted(node.children):
        yield from _walk(node.children[name])


def _path(path: tuple[str, ...]) -> str:
    return " ".join(path)


def _wordlist(words: tuple[str, ...]) -> str:
    return shlex.join(words)


def _bash_words(words: tuple[str, ...]) -> str:
    return shlex.quote(_wordlist(words))


def _value_flags(nodes: list[_Node]) -> list[str]:
    return sorted(
        {
            flag
            for node in nodes
            for option in node.options
            if option.takes_value
            for flag in option.flags
        }
    )


def _generate_bash(root: _Node, nodes: list[_Node]) -> str:
    lines = [
        "# bash completion for scholar-fetch",
        "_scholar_fetch() {",
        "    local cur prev path word candidates",
        "    local i",
        "    COMPREPLY=()",
        '    cur="${COMP_WORDS[COMP_CWORD]}"',
        '    prev="${COMP_WORDS[COMP_CWORD-1]}"',
        '    path=""',
        "    i=1",
        "    while (( i < COMP_CWORD )); do",
        '        word="${COMP_WORDS[i]}"',
        '        case "$word" in',
    ]
    flags = _value_flags(nodes)
    if flags:
        lines.append(
            "            " + "|".join(shlex.quote(flag) for flag in flags) + ")"
        )
        lines.append("                ((i += 2))")
        lines.append("                continue")
        lines.append("                ;;")
    lines.extend(
        [
            "        esac",
            '        case "$path|$word" in',
        ]
    )
    transitions: list[tuple[str, str]] = []
    for node in nodes:
        for name in node.children:
            transitions.append(
                (_path(node.path) + "|" + name, _path(node.children[name].path))
            )
    for source, destination in sorted(transitions):
        lines.append(
            f"            {shlex.quote(source)}) path={shlex.quote(destination)} ;;"
        )
    lines.extend(["        esac", "        ((i += 1))", "    done", ""])

    lines.append('    case "$path|$prev" in')
    for node in nodes:
        for option in node.options:
            if not option.choices:
                continue
            # Each alias can be the previous word, so emit every flag.
            for flag in option.flags:
                key = _path(node.path) + "|" + flag
                lines.append(
                    f"        {shlex.quote(key)}) candidates={_bash_words(option.choices)} ;;"
                )
    lines.extend(["    esac", ""])

    lines.append('    if [[ -z "$candidates" ]]; then')
    lines.append('        case "$path" in')
    for node in nodes:
        commands = tuple(sorted(node.children))
        positional = tuple(choice for choices in node.positionals for choice in choices)
        if node.children or positional:
            words = tuple(dict.fromkeys((*commands, *positional)))
            lines.append(
                f"            {shlex.quote(_path(node.path))}) candidates={_bash_words(words)} ;;"
            )
    lines.extend(["        esac", "    fi", ""])

    lines.extend(
        [
            '    if [[ "$cur" == -* ]]; then',
            '        candidates=""',
            '        case "$path" in',
        ]
    )
    for node in nodes:
        options = " ".join(
            dict.fromkeys(flag for option in node.options for flag in option.flags)
        )
        if options:
            lines.append(
                f'        {shlex.quote(_path(node.path))}) candidates="$candidates {options}" ;;'
            )
    lines.extend(
        [
            "    esac",
            "    fi",
            "",
            '    COMPREPLY=( $(compgen -W "$candidates" -- "$cur") )',
            "}",
            "complete -F _scholar_fetch scholar-fetch",
            "",
        ]
    )
    return "\n".join(lines)


def _zsh_array(words: tuple[str, ...]) -> str:
    return "(" + " ".join(shlex.quote(word) for word in words) + ")"


def _generate_zsh(root: _Node, nodes: list[_Node]) -> str:
    lines = [
        "#compdef scholar-fetch",
        "# zsh completion for scholar-fetch",
        "_scholar_fetch() {",
        "    local cur prev path word",
        "    local -a candidates",
        "    integer i",
        "    candidates=()",
        '    cur="${words[CURRENT]}"',
        '    prev="${words[CURRENT-1]}"',
        '    path=""',
        "    i=2",
        "    while (( i < CURRENT )); do",
        '        word="${words[i]}"',
        '        case "$word" in',
    ]
    flags = _value_flags(nodes)
    if flags:
        lines.append(
            "            " + "|".join(shlex.quote(flag) for flag in flags) + ")"
        )
        lines.append("                ((i += 2))")
        lines.append("                continue")
        lines.append("                ;;")
    lines.extend(["        esac", '        case "$path|$word" in'])
    transitions = []
    for node in nodes:
        for name in node.children:
            transitions.append(
                (_path(node.path) + "|" + name, _path(node.children[name].path))
            )
    for source, destination in sorted(transitions):
        lines.append(
            f"            {shlex.quote(source)}) path={shlex.quote(destination)} ;;"
        )
    lines.extend(["        esac", "        ((i += 1))", "    done", ""])

    lines.append('    case "$path|$prev" in')
    for node in nodes:
        for option in node.options:
            for flag in option.flags:
                if option.choices:
                    key = _path(node.path) + "|" + flag
                    lines.append(
                        f"        {shlex.quote(key)}) candidates={_zsh_array(option.choices)} ;;"
                    )
    lines.extend(["    esac", ""])

    lines.append("    if (( ${#candidates} == 0 )); then")
    lines.append('        case "$path" in')
    for node in nodes:
        commands = tuple(sorted(node.children))
        positional = tuple(choice for choices in node.positionals for choice in choices)
        words = tuple(dict.fromkeys((*commands, *positional)))
        if words:
            lines.append(
                f"            {shlex.quote(_path(node.path))}) candidates={_zsh_array(words)} ;;"
            )
    lines.extend(["        esac", "    fi", ""])

    lines.append('    if [[ "$cur" == -* ]]; then')
    lines.append("        candidates=()")
    lines.append('        case "$path" in')
    for node in nodes:
        options = tuple(
            dict.fromkeys(flag for option in node.options for flag in option.flags)
        )
        if options:
            lines.append(
                f"            {shlex.quote(_path(node.path))}) candidates={_zsh_array(options)} ;;"
            )
    lines.extend(
        [
            "        esac",
            "    fi",
            "",
            '    compadd -- "${candidates[@]}"',
            "}",
            '_scholar_fetch "$@"',
            "",
        ]
    )
    return "\n".join(lines)


def _fish_condition(path: tuple[str, ...]) -> str:
    if not path:
        return "__scholar_fetch_is_path"
    return f"__scholar_fetch_is_path {shlex.quote(_path(path))}"


def _generate_fish(root: _Node, nodes: list[_Node]) -> str:
    flags = _value_flags(nodes)
    lines = [
        "# fish completion for scholar-fetch",
        "function __scholar_fetch_path",
        "    set -l tokens (commandline -opc)",
        "    set -l parts",
        "    set -l skip 0",
        "    for word in $tokens[2..-1]",
        "        if test $skip -eq 1",
        "            set skip 0",
        "            continue",
        "        end",
        "        switch $word",
    ]
    if flags:
        for flag in flags:
            lines.append(f"            case {shlex.quote(flag)}")
            lines.extend(["                set skip 1", "                continue"])
        lines.extend(["            case '-*'", "                continue"])
    else:
        lines.append("            case '-*'")
        lines.append("                continue")
    lines.extend(
        [
            "            case '*'",
            "                set parts $parts $word",
            "        end",
            "    end",
            "    if set -q parts[1]",
            "        string join ' ' -- $parts",
            "    end",
            "end",
            "",
            "function __scholar_fetch_is_path",
            "    set -l expected $argv[1]",
            "    set -l actual (__scholar_fetch_path)",
            "    if test (count $actual) -eq 0",
            "        test (count $expected) -eq 0",
            "    else",
            '        test "$actual" = "$expected"',
            "    end",
            "end",
            "",
            "complete -c scholar-fetch -f",
        ]
    )

    def add_arguments(
        condition: str, words: tuple[str, ...], help_text: str = ""
    ) -> None:
        for word in words:
            line = f"complete -c scholar-fetch -n {shlex.quote(condition)} -a {shlex.quote(word)}"
            if help_text:
                line += f" -d {shlex.quote(help_text)}"
            lines.append(line)

    for node in nodes:
        condition = _fish_condition(node.path)
        help_by_name = node.help_by_name
        for name in sorted(node.children):
            add_arguments(
                condition,
                (name,),
                str(help_by_name.get(name, "")),
            )
        for choices in node.positionals:
            add_arguments(condition, choices)

        for option in node.options:
            for flag in option.flags:
                line = f"complete -c scholar-fetch -n {shlex.quote(condition)}"
                if flag.startswith("--"):
                    line += f" -l {shlex.quote(flag[2:])}"
                elif flag.startswith("-"):
                    line += f" -s {shlex.quote(flag[1:])}"
                else:
                    line += f" -a {shlex.quote(flag)}"
                if option.help:
                    line += f" -d {shlex.quote(option.help)}"
                if option.takes_value:
                    line += " -r"
                    if flag in {"--site", "--profile"}:
                        line += " -F"
                lines.append(line)

            if option.choices:
                for flag in option.flags:
                    value_condition = (
                        f"{condition}; and __fish_prev_arg_in {shlex.quote(flag)}"
                    )
                    add_arguments(value_condition, option.choices)

    lines.append("")
    return "\n".join(lines)


def generate(shell: str) -> str:
    """Return static completion source for bash, zsh, or fish."""

    if not isinstance(shell, str) or shell not in {"bash", "zsh", "fish"}:
        raise ConfigError("shell 必须是 bash、zsh 或 fish")

    from . import cli

    root = _build_node(cli.parser())
    nodes = list(_walk(root))
    if shell == "bash":
        return _generate_bash(root, nodes)
    if shell == "zsh":
        return _generate_zsh(root, nodes)
    return _generate_fish(root, nodes)


__all__ = ["generate"]
