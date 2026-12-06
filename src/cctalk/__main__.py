import sys
import unicodedata
from difflib import get_close_matches

from cctalk.bridge import bridge_main
from cctalk.claude_side import HOOKS, channel_main, hook_main, statusline_main
from cctalk.config import SESSION_ID
from cctalk.init import init_main
from cctalk.launch import run_claude, run_codex
from cctalk.rename import rename_main

COMMANDS = (
    ("init", "", "設定ファイルを作る"),
    ("bridge", "", "ブリッジを起動する"),
    ("claude", "[claude の引数...]", "遠隔操作したい Claude Code のセッションを起動する"),
    ("codex", "[codex の引数...]", "遠隔操作したい Codex のセッションを起動する"),
    ("rename", "<名前>", "セッションの中で打ち、その Slack チャンネルの名前を変える"),
)
INTERNAL_COMMANDS = ("channel", "hook", "statusline")
HELP_FLAGS = ("-h", "--help", "help")


def _usage() -> str:
    forms = [f"cctalk {name} {arguments}".rstrip() for name, arguments, _ in COMMANDS]
    width = max(map(_display_width, forms))
    lines = [
        f"  {form}{' ' * (width - _display_width(form))}  {description}"
        for form, (_, _, description) in zip(forms, COMMANDS)
    ]
    return "\n".join(["usage: cctalk <コマンド> [引数...]", *lines])


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


USAGE = _usage()


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    command, rest = (args[0], args[1:]) if args else ("", [])
    if command in HELP_FLAGS:
        print(USAGE)
        sys.exit(0)
    if command and command not in INTERNAL_COMMANDS + tuple(name for name, _, _ in COMMANDS):
        sys.exit(_unknown_command(command))
    if command == "init" and not rest:
        init_main()
    elif command == "bridge" and not rest:
        bridge_main()
    elif command == "claude":
        sys.exit(run_claude(rest))
    elif command == "codex":
        sys.exit(run_codex(rest))
    elif command == "rename" and rest:
        rename_main(" ".join(rest))
    elif command == "channel" and len(rest) == 1 and _is_session(rest[0]):
        channel_main(rest[0])
    elif (
        command == "hook"
        and len(rest) == 2
        and rest[0] in HOOKS
        and _is_session(rest[1])
    ):
        hook_main(rest[0], rest[1])
    elif command == "statusline" and len(rest) in (1, 2) and _is_session(rest[0]):
        statusline_main(rest[0], rest[1] if len(rest) == 2 else None)
    else:
        sys.exit(USAGE)


def _unknown_command(command: str) -> str:
    lines = [f"cctalk: '{command}' というコマンドはありません"]
    matches = get_close_matches(command, [name for name, _, _ in COMMANDS], n=1)
    if matches:
        lines.append(f"もしかして: cctalk {matches[0]}")
    return "\n".join([*lines, USAGE])


def _is_session(text: str) -> bool:
    # ID はセッション用のフォルダの名前になる。ID の形でない引数を通すと、その外のパスを指せる
    return SESSION_ID.fullmatch(text) is not None


if __name__ == "__main__":
    main()
