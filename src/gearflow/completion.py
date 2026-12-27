"""Generate completion from the parsers, without inspecting any repository."""

import argparse

from .monitor.cli import parser as monitor_parser
from .short import MachineParser, register


def choices(root):
    for action in root._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices
    return {}


def generate(root, shell):
    machine = MachineParser()
    register(machine.add_subparsers(dest="command"), True)
    children = choices(root)
    children.update(choices(monitor_parser("gearflow", "check")[0]))
    children["ml"] = machine
    table = {}

    def collect(parser, words):
        commands = choices(parser)
        flags = [option for arg in parser._actions for option in arg.option_strings]
        table[" ".join(words)] = " ".join([*commands, *flags])
        for name, sub in commands.items():
            collect(sub, [*words, name])

    collect(root, [])
    if shell == "bash":
        print("""_gearflow_complete() {
    local key='' options
    if (( COMP_CWORD > 1 )); then key=${COMP_WORDS[1]}; fi
    if (( COMP_CWORD > 2 )); then
        case "$key" in task|ml) key+=" ${COMP_WORDS[2]}" ;; esac
    fi
    if (( COMP_CWORD > 3 )) && [[ $key == 'ml task' ]]; then key+=" ${COMP_WORDS[3]}"; fi
    case "$key" in""")
        for key, options in table.items():
            print(f"        '{key}') options='{options}' ;;")
        print("""    esac
    COMPREPLY=( $(compgen -W "$options" -- "${COMP_WORDS[COMP_CWORD]}") )
}
complete -o default -F _gearflow_complete gearflow""")
    else:
        print("""function __gearflow_choices
    set -l words (commandline -opc)
    set -l key
    for word in $words[2..-1]
        if string match -q -- '-*' $word
            break
        end
        set -a key $word
    end
    switch (string join ' ' -- $key '')""")
        for key, options in table.items():
            print(
                f"        case '{key + ' ' if key else ''}'\n            printf '%s\\n' {options}"
            )
        print("""    end
end
complete -c gearflow -a '(__gearflow_choices)'""")
