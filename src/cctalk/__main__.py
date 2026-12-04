import sys

from cctalk.bridge import bridge_main
from cctalk.claude_side import channel_main, hook_main, statusline_main
from cctalk.config import SESSION_ID
from cctalk.init import init_main
from cctalk.launch import run_claude, run_codex

HOOKS = ("ask", "stop", "compact")
USAGE = (
    "usage: cctalk init | cctalk bridge | cctalk claude [claude の引数...] | cctalk codex [codex の引数...]"
    " | cctalk channel <id> | cctalk hook <ask|stop|compact> <id>"
    " | cctalk statusline <id> [元のコマンド]"
)


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    command, rest = (args[0], args[1:]) if args else ("", [])
    if command == "init" and not rest:
        init_main()
    elif command == "bridge" and not rest:
        bridge_main()
    elif command == "claude":
        sys.exit(run_claude(rest))
    elif command == "codex":
        sys.exit(run_codex(rest))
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


def _is_session(text: str) -> bool:
    # ID はセッション用のフォルダの名前になる。ID の形でない引数を通すと、その外のパスを指せる
    return SESSION_ID.fullmatch(text) is not None


if __name__ == "__main__":
    main()
