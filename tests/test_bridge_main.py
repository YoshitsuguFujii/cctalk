import asyncio
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import slack_sdk
import slack_sdk.socket_mode
from helpers import CONFIG, FakeWeb, connect_claude, message

from cctalk import bridge
from cctalk.bridge import socket_mode_listener

MANIFEST = Path(__file__).parent.parent / "manifest.yaml"


class FakeSocketModeClient:
    def __init__(self) -> None:
        self.responses: list[dict] = []

    def send_socket_mode_response(self, response: dict) -> None:
        self.responses.append(response)


def deliver(socket_path, request_type: str, text: str):
    """セッションを1つ登録し、そのチャンネルへの投稿を Socket Mode の要求として届ける。"""

    async def scenario():
        web, client = FakeWeb(), FakeSocketModeClient()
        running = bridge.Bridge(CONFIG, web, socket_path)
        await running.start()
        session, channel = await connect_claude(web, socket_path)
        listener = socket_mode_listener(running, asyncio.get_running_loop())
        request = SimpleNamespace(
            type=request_type, envelope_id="env1", payload=message(text, channel)
        )
        await asyncio.to_thread(listener, client, request)
        await asyncio.sleep(0.1)
        await session.stop()
        await running.close()
        return session, client

    return asyncio.run(scenario())


def test_Slackから届いたイベントは受け取りを返してからブリッジに渡す(socket_path):
    session, client = deliver(socket_path, "events_api", "テストを直して")

    assert client.responses == [{"envelope_id": "env1"}]
    assert session.notifications("notifications/claude/channel") == [
        {"content": "テストを直して", "meta": {}}
    ]


def test_メッセージとボタン操作以外の要求は受け取りだけを返す(socket_path):
    session, client = deliver(socket_path, "slash_commands", "テストを直して")

    assert client.responses == [{"envelope_id": "env1"}]
    assert session.notifications("notifications/claude/channel") == []


class StubSocketModeClient:
    def __init__(self, app_token: str) -> None:
        self.socket_mode_request_listeners = []
        self.closed = False

    def connect(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_cctalk_bridgeはSIGINTかSIGTERMを受けると有効なセッションのチャンネルをすべてアーカイブして終わる(
    socket_path, monkeypatch, signum
):
    web = FakeWeb()
    monkeypatch.setattr(slack_sdk, "WebClient", lambda token: web)
    monkeypatch.setattr(slack_sdk.socket_mode, "SocketModeClient", StubSocketModeClient)

    async def scenario():
        running = asyncio.create_task(bridge._run(CONFIG))
        first, first_channel = await connect_claude(web, socket_path, "ab12cd34")
        second, second_channel = await connect_claude(web, socket_path, "ef56ab78")
        os.kill(os.getpid(), signum)
        await asyncio.wait_for(running, 5)
        await first.stop()
        await second.stop()
        return first_channel, second_channel

    first_channel, second_channel = asyncio.run(scenario())

    assert sorted(web.archived) == sorted([first_channel, second_channel])


def test_設定ファイルが無ければcctalk_bridgeは理由を表示して起動しない(home):
    result = subprocess.run(
        [sys.executable, "-I", "-m", "cctalk", "bridge"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 1
    assert "設定ファイルがありません" in result.stderr


def test_manifestが求めるbotの権限は投稿とチャンネルの操作と画像の取得とリアクションの5つだけである():
    scopes = re.search(r"scopes:\n\s+bot:\n((?:\s+- .+\n)+)", MANIFEST.read_text())

    assert re.findall(r"- (.+)", scopes[1]) == [
        "chat:write",
        "groups:write",
        "groups:history",
        "files:read",
        "reactions:write",
    ]


def test_manifestが受け取るイベントはプライベートチャンネルのメッセージだけである():
    events = re.search(r"bot_events:\n((?:\s+- .+\n)+)", MANIFEST.read_text())

    assert re.findall(r"- (.+)", events[1]) == ["message.groups"]


@pytest.mark.parametrize(
    "line", ["socket_mode_enabled: true", "interactivity:\n    is_enabled: true"]
)
def test_manifestはSocketModeとボタン操作の受信を有効にする(line):
    assert line in MANIFEST.read_text()
