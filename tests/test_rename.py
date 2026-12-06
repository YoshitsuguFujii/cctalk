import asyncio
import re

import pytest
from helpers import FakeWeb, connect_claude, eventually, running_bridge

from cctalk import config
from cctalk.__main__ import main
from cctalk.rename import request_rename


def run(*args):
    with pytest.raises(SystemExit) as exited:
        main(list(args))
    return exited.value.code


def test_セッションの中で打ったcctalk_renameはそのセッションのチャンネル名を変え名前を控える(
    socket_path, monkeypatch, capsys
):
    monkeypatch.setenv("CCTALK_SESSION", "ab12cd34")

    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, room = await connect_claude(web, socket_path)
            config.run_dir(session.id).mkdir(parents=True)
            await asyncio.to_thread(main, ["rename", "釣り", "アプリ"])
            rename = await eventually(lambda: next(iter(web.renames), None))
            await session.stop()
        return room, rename

    room, rename = asyncio.run(scenario())

    assert rename["channel"] == room
    assert re.fullmatch(r"釣り-アプリ-[0-9a-f]{4}", rename["name"])
    assert config.saved_channel_name("ab12cd34") == "釣り アプリ"
    assert "ブリッジに頼みました" in capsys.readouterr().out


@pytest.mark.parametrize("session_id", [None, "", "../../tmp", "ABCDEFGH"])
def test_セッションの外で打ったcctalk_renameは何も頼まずセッションの中で打つよう案内する(
    socket_path, monkeypatch, session_id
):
    if session_id is None:
        monkeypatch.delenv("CCTALK_SESSION", raising=False)
    else:
        monkeypatch.setenv("CCTALK_SESSION", session_id)

    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            message = await asyncio.to_thread(run, "rename", "釣り")
            await asyncio.sleep(0.1)
        return message, web.renames

    message, renames = asyncio.run(scenario())

    assert "セッションの中で実行してください" in message
    assert renames == []


def test_ブリッジが動いていなければcctalk_renameは変えられなかったことを示し名前を控えない(
    home, monkeypatch
):
    monkeypatch.setenv("CCTALK_SESSION", "ab12cd34")
    config.run_dir("ab12cd34").mkdir(parents=True)

    message = run("rename", "釣り")

    assert "ブリッジにつながらない" in message
    assert config.saved_channel_name("ab12cd34") is None


def test_動いていないセッションへの名前の変更の依頼では何も変えない(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, _ = await connect_claude(web, socket_path)
            requested = await request_rename("ffffffff", "釣り", socket_path)
            await asyncio.sleep(0.1)
            await session.stop()
        return requested, web.renames

    requested, renames = asyncio.run(scenario())

    assert requested
    assert renames == []


def test_名前だけを打たないcctalk_renameは使い方を示す():
    assert "cctalk rename <名前>" in run("rename")
