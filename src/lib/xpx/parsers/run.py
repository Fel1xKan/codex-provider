"""Run command parser and positional-boundary argv splitter."""

from __future__ import annotations

import argparse

from lib.xpx.commands.cmd_run import run_ephemeral

_VALUE_OPTIONS = frozenset({"--model", "--account", "--header", "--env", "--wire-api"})
_BOOL_OPTIONS = frozenset(
    {
        "-h",
        "--help",
        "--share-session",
        "--dry-run",
        "--keep-tmp",
        "--fast",
        "--no-fast",
        "--web-search",
        "--no-web-search",
    }
)


def split_run_argv(effective_args: list[str]) -> tuple[list[str], list[str]]:
    """Split ``xpx run`` arguments at the positional boundary.

    Syntax: ``xpx run [xpx-options] <target> <provider|account> [agent-args...]``.
    Once ``<target>`` and ``<provider|account>`` (or ``--account``) are seen,
    all remaining tokens are preserved verbatim in ``agent_args`` (stripping a
    single leading ``--`` if supplied).
    """
    if not effective_args or effective_args[0] != "run":
        return list(effective_args), []

    xpx_args: list[str] = ["run"]
    agent_args: list[str] = []
    rest = effective_args[1:]

    i = 0
    positionals_seen = 0
    has_account = False

    def _consume_tail(idx: int) -> list[str]:
        tail = rest[idx:]
        if tail and tail[0] == "--":
            tail = tail[1:]
        return list(tail)

    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            agent_args = list(rest[i + 1 :])
            break

        opt_name = tok.split("=", 1)[0] if tok.startswith("--") else tok
        if opt_name in _VALUE_OPTIONS:
            xpx_args.append(tok)
            if opt_name == "--account":
                has_account = True
            if "=" not in tok and i + 1 < len(rest):
                i += 1
                xpx_args.append(rest[i])
            i += 1
            if has_account and positionals_seen >= 1:
                agent_args = _consume_tail(i)
                break
            continue

        if tok in _BOOL_OPTIONS:
            xpx_args.append(tok)
            i += 1
            continue

        if tok.startswith("-"):
            xpx_args.append(tok)
            i += 1
            continue

        xpx_args.append(tok)
        positionals_seen += 1
        i += 1
        if (has_account and positionals_seen >= 1) or positionals_seen >= 2:
            agent_args = _consume_tail(i)
            break

    return xpx_args, agent_args


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``run`` subcommand."""
    p_run = subparsers.add_parser(
        "run",
        help="Launch an agent CLI with an isolated temporary provider or account",
        usage=("%(prog)s [options] <target> <provider|account> [--] [agent-args...]"),
        description=(
            "Run a target agent CLI (agy, codex, pi, claude, opencode) using a "
            "temporary isolated configuration without altering your global "
            "client state. All arguments after <provider|account> are passed "
            "directly to the target agent."
        ),
    )
    p_run.add_argument(
        "target",
        help="Target agent CLI (agy, codex, pi, claude, opencode)",
    )
    p_run.add_argument(
        "profile",
        nargs="?",
        help="Provider spec (e.g. deepseek, deepseek/model) or account name (for agy)",
    )
    p_run.add_argument("--account", help="Named OAuth account to use (e.g. for agy)")
    p_run.add_argument("--model", help="Explicit model override")
    p_run.add_argument(
        "--share-session",
        action="store_true",
        help="Share session/history storage with the main client so it can be resumed",
    )
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        help="Print isolated environment and command without launching",
    )
    p_run.add_argument(
        "--keep-tmp",
        action="store_true",
        help="Keep temporary isolation directory after exit for inspection",
    )
    p_run.add_argument(
        "--header", action="append", help="Temporary header override (key=value)"
    )
    p_run.add_argument(
        "--env",
        action="append",
        metavar="KEY=VALUE",
        help="Extra environment variable override for the launched agent",
    )
    p_run.add_argument(
        "--wire-api",
        choices=["chat", "responses"],
        help="Temporary Codex wire API override (Codex only)",
    )
    p_run.add_argument(
        "--fast",
        action="store_true",
        default=None,
        help="Enable fast mode for this run (Codex only)",
    )
    p_run.add_argument(
        "--no-fast",
        action="store_false",
        dest="fast",
        help="Disable fast mode for this run (Codex only)",
    )
    p_run.add_argument(
        "--web-search",
        action="store_true",
        default=None,
        help="Enable Codex web search for this run (Codex only)",
    )
    p_run.add_argument(
        "--no-web-search",
        action="store_false",
        dest="web_search",
        help="Disable Codex web search for this run (Codex only)",
    )
    p_run.set_defaults(func=run_ephemeral)
