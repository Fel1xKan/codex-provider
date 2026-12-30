#!/usr/bin/env python3
from __future__ import annotations

import sys
from collections.abc import Sequence

from lib.common.errors import SwitchError
from lib.common.network import ensure_ssl_cert_file
from lib.xpx.parser import build_parser
from lib.xpx.parsers.run import split_run_argv


def main(argv: Sequence[str] | None = None) -> int:
    ensure_ssl_cert_file()
    effective_args = list(argv) if argv is not None else sys.argv[1:]
    agent_args: list[str] = []
    parse_args_list = effective_args
    if effective_args and effective_args[0] == "run":
        parse_args_list, agent_args = split_run_argv(effective_args)

    # 1. First-run legacy migration check
    if not any(
        a in parse_args_list
        for a in ("-V", "--version", "-h", "--help", "migrate", "--dry-run")
    ):
        from lib.xpx.commands.cmd_import_export import auto_migrate_legacy_if_needed

        auto_migrate_legacy_if_needed()

    # 2. Main xpx parser execution
    parser = build_parser(prog="xpx")

    # If no arguments are passed in an interactive terminal,
    # launch interactive control plane
    if not effective_args:
        if sys.stdin.isatty() and sys.stdout.isatty():
            from lib.xpx.interactive.wizards import run_interactive_main

            return run_interactive_main()
        parser.print_help()
        return 0

    if effective_args in (["i"], ["interactive"], ["menu"]):
        from lib.xpx.interactive.wizards import run_interactive_main

        return run_interactive_main()

    args = parser.parse_args(parse_args_list)
    if effective_args and effective_args[0] == "run":
        args.agent_args = agent_args

    if not hasattr(args, "func"):
        parser.print_help()
        return 0

    try:
        return args.func(args) or 0
    except SwitchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nOperation cancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
