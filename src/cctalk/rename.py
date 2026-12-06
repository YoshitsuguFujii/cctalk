import asyncio
import os
import sys
from pathlib import Path

from cctalk import config
from cctalk.claude_side import send_line

OUTSIDE_SESSION = (
    "cctalk: cctalk claude か cctalk codex で起動したセッションの中で実行してください"
)
NO_BRIDGE = (
    "cctalk: ブリッジにつながらないので、Slack のチャンネル名は変えられませんでした"
)
REQUESTED = (
    "cctalk: Slack のチャンネル名を変えるよう、ブリッジに頼みました。"
    "結果は Slack のチャンネルに出ます"
)


def rename_main(name: str) -> None:
    session_id = os.environ.get(config.SESSION_ENV, "")
    if not config.SESSION_ID.fullmatch(session_id):
        sys.exit(OUTSIDE_SESSION)
    if not asyncio.run(request_rename(session_id, name, config.bridge_socket())):
        sys.exit(NO_BRIDGE)
    config.save_channel_name(session_id, name)
    print(REQUESTED)


async def request_rename(session_id: str, name: str, socket_path: Path) -> bool:
    try:
        _, writer = await asyncio.open_unix_connection(socket_path)
        await send_line(writer, {"type": "rename", "id": session_id, "name": name})
        writer.close()
        await writer.wait_closed()
    except OSError:
        return False
    return True
