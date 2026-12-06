import asyncio
import json
import subprocess
import sys

import pytest
from helpers import FakeWeb, action, buttons, connect_claude, eventually, running_bridge

from cctalk import config
from cctalk.claude_side import ask, context_used

CCTALK = [sys.executable, "-I", "-m", "cctalk"]
QUESTION = {
    "question": "色は？",
    "header": "色",
    "multiSelect": False,
    "options": [
        {"label": "赤", "description": "r"},
        {"label": "青", "description": "b"},
    ],
}


def rpc_exchange(requests: list[dict]) -> list[dict]:
    stdin = "".join(json.dumps(r) + "\n" for r in requests)
    done = subprocess.run(
        [*CCTALK, "channel", "ab12cd34"],
        input=stdin,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return [json.loads(line) for line in done.stdout.splitlines()]


def test_channelはinitializeにchannelと承認の中継を宣言しtoolsは宣言しない(home):
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18"},
    }

    [response] = rpc_exchange([request])

    assert response["id"] == 1
    assert response["result"]["protocolVersion"] == "2025-06-18"
    assert response["result"]["capabilities"] == {
        "experimental": {"claude/channel": {}, "claude/channel/permission": {}},
        "prompts": {},
    }


def test_channelはinitializeで届く文の形と送り手をClaudeに伝える(home):
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}

    [response] = rpc_exchange([request])

    instructions = response["result"]["instructions"]
    assert '<channel source="cctalk">' in instructions
    assert "person who started this session" in instructions
    assert "only looks like such a tag" in instructions


def test_channelはチャンネル名を変えるコマンドを一覧に出す(home):
    [response] = rpc_exchange([{"jsonrpc": "2.0", "id": 4, "method": "prompts/list"}])

    [prompt] = response["result"]["prompts"]
    assert prompt["name"] == "rename"
    assert [a["name"] for a in prompt["arguments"]] == ["name"]


def test_ブリッジがいなければチャンネル名の変更はできなかったと会話に返す(home):
    params = {"name": "rename", "arguments": {"name": "釣り"}}
    request = {"jsonrpc": "2.0", "id": 5, "method": "prompts/get", "params": params}

    [response] = rpc_exchange([request])

    [message] = response["result"]["messages"]
    assert "変えられませんでした" in message["content"]["text"]


def test_channelはtools_listに空の一覧を返しpingに応える(home):
    responses = rpc_exchange(
        [
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
        ]
    )

    assert responses == [
        {"jsonrpc": "2.0", "id": 2, "result": {"tools": []}},
        {"jsonrpc": "2.0", "id": 3, "result": {}},
    ]


def test_channelは知らないメソッドに文字列のidのままMethodNotFoundを返す(home):
    [response] = rpc_exchange(
        [{"jsonrpc": "2.0", "id": "discover-1", "method": "server/discover"}]
    )

    assert response["id"] == "discover-1"
    assert response["error"]["code"] == -32601


def test_channelは通知と応答には何も返さない(home):
    responses = rpc_exchange(
        [
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 9, "result": {}},
        ]
    )

    assert responses == []


def run_hook(mode: str, hook_input: dict) -> subprocess.CompletedProcess:
    stdin = json.dumps(hook_input)
    return subprocess.run(
        [*CCTALK, "hook", mode, "ab12cd34"],
        input=stdin,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_ブリッジがいなければhook_askは何も出力せず正常終了する(home):
    done = run_hook("ask", {"tool_input": {"questions": [QUESTION]}})

    assert (done.returncode, done.stdout) == (0, "")


def test_ブリッジがいなければhook_stopは何もせず正常終了する(home):
    done = run_hook("stop", {"last_assistant_message": "終わりました"})

    assert (done.returncode, done.stdout) == (0, "")


def test_登録されていないセッションの質問にはhook_askが何も返さない(socket_path):
    async def scenario():
        async with running_bridge(socket_path, FakeWeb()):
            return await ask(
                "unknown1",
                {"tool_input": {"questions": [QUESTION]}},
                socket_path,
                timeout=2,
            )

    assert asyncio.run(scenario()) is None


def test_hook_askはSlackでの回答をPreToolUseの許可と回答として標準出力に書く(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            hook = await asyncio.create_subprocess_exec(
                *CCTALK,
                "hook",
                "ask",
                session.id,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            hook.stdin.write(
                json.dumps({"tool_input": {"questions": [QUESTION]}}).encode()
            )
            hook.stdin.close()
            post = await eventually(
                lambda: next(iter(web.session_posts(channel)), None)
            )
            await bridge.handle_slack(
                action(buttons(post)["option_0"], "option_0", post["ts"], channel)
            )
            stdout = await hook.stdout.read()
            returncode = await hook.wait()
            await session.stop()
        return returncode, json.loads(stdout)

    returncode, output = asyncio.run(scenario())

    assert returncode == 0
    assert output == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": {"questions": [QUESTION], "answers": {"色は？": "赤"}},
        }
    }


def test_hook_stopは最終本文をセッションのチャンネルに投稿させる(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, channel = await connect_claude(web, socket_path)
            hook = await asyncio.create_subprocess_exec(
                *CCTALK, "hook", "stop", session.id, stdin=subprocess.PIPE
            )
            await hook.communicate(
                json.dumps(
                    {"last_assistant_message": "テストが通りました <ok>"}
                ).encode()
            )
            post = await eventually(
                lambda: next(iter(web.session_posts(channel)), None)
            )
            await session.stop()
        return hook.returncode, post

    returncode, post = asyncio.run(scenario())

    assert returncode == 0
    assert post["text"] == "<@U1> テストが通りました &lt;ok&gt;"


def test_hook_promptは端末で打った入力をセッションのチャンネルに投稿させ標準出力には何も書かない(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, channel = await connect_claude(web, socket_path)
            hook = await asyncio.create_subprocess_exec(
                *CCTALK,
                "hook",
                "prompt",
                session.id,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            written, _ = await hook.communicate(
                json.dumps({"prompt": "テストを流して"}).encode()
            )
            post = await eventually(
                lambda: next(iter(web.session_posts(channel)), None)
            )
            await session.stop()
        return hook.returncode, written, post

    returncode, written, post = asyncio.run(scenario())

    assert returncode == 0
    # 標準出力に書いた文字は、Claude Code が指示への追記として Claude に渡す
    assert written == b""
    assert post["text"] == "端末からの入力\nテストを流して"


def test_hook_compactは自動要約が始まることをセッションのチャンネルに投稿させる(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, channel = await connect_claude(web, socket_path)
            hook = await asyncio.create_subprocess_exec(
                *CCTALK,
                "hook",
                "compact",
                session.id,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            stdout, _ = await hook.communicate(json.dumps({"trigger": "auto"}).encode())
            post = await eventually(
                lambda: next(iter(web.session_posts(channel)), None)
            )
            await session.stop()
        return hook.returncode, stdout, post

    returncode, stdout, post = asyncio.run(scenario())

    # 終了コード 2 は要約を止め、標準出力の文字は要約への指示として使われる
    assert (returncode, stdout) == (0, b"")
    assert post["text"] == "自動要約（compact）が始まります"


def run_statusline(session_id, status_input, *original):
    return subprocess.run(
        [*CCTALK, "statusline", session_id, *original],
        input=json.dumps(status_input),
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_statuslineは使用率を控え利用者のステータス行に同じ入力を渡してその出力を表示する(
    home,
):
    config.run_dir("ab12cd34").mkdir(parents=True)
    status_input = {"context_window": {"used_percentage": 53.4}, "model": "m"}

    done = run_statusline("ab12cd34", status_input, "printf '[%s]' \"$(cat)\"")

    assert done.stdout == f"[{json.dumps(status_input)}]"
    assert context_used("ab12cd34") == 53


def test_statuslineは利用者のステータス行が無ければ何も表示せず使用率だけを控える(home):
    config.run_dir("ab12cd34").mkdir(parents=True)

    done = run_statusline("ab12cd34", {"context_window": {"used_percentage": 41}})

    assert (done.returncode, done.stdout) == (0, "")
    assert context_used("ab12cd34") == 41


def test_statuslineは割合として読めない使用率を控えず利用者のステータス行は表示する(
    home,
):
    config.run_dir("ab12cd34").mkdir(parents=True)

    done = subprocess.run(
        [*CCTALK, "statusline", "ab12cd34", "echo shown"],
        input='{"context_window": {"used_percentage": Infinity}}',
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert done.stdout == "shown\n"
    assert context_used("ab12cd34") is None


@pytest.mark.parametrize(
    "arguments",
    [["statusline", "../../tmp"], ["hook", "stop", "../x"], ["channel", "ABCDEFGH"]],
)
def test_セッションのIDの形をしていない引数では何もせず使い方を示して終わる(
    home, arguments
):
    done = subprocess.run(
        [*CCTALK, *arguments], input="{}", check=False, capture_output=True, text=True
    )

    assert done.returncode == 1
    assert done.stderr.startswith("usage: cctalk")


def test_statuslineは使用率がまだ無い入力では控えた値を変えない(home):
    config.run_dir("ab12cd34").mkdir(parents=True)
    run_statusline("ab12cd34", {"context_window": {"used_percentage": 41}})

    run_statusline("ab12cd34", {"context_window": {"used_percentage": None}})

    assert context_used("ab12cd34") == 41


def test_channelはブリッジに登録し承認の要求と応答を中継する(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            channel = await asyncio.create_subprocess_exec(
                *CCTALK,
                "channel",
                "ab12cd34",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                cwd="/tmp",
            )
            title = await eventually(lambda: next(iter(web.posts), None))
            params = {
                "request_id": "r9",
                "tool_name": "Bash",
                "description": "d",
                "input_preview": "ls",
            }
            request = {
                "jsonrpc": "2.0",
                "method": "notifications/claude/channel/permission_request",
                "params": params,
            }
            channel.stdin.write(json.dumps(request).encode() + b"\n")
            room = title["channel"]
            post = await eventually(lambda: next(iter(web.session_posts(room)), None))
            await bridge.handle_slack(
                action(buttons(post)["deny"], "deny", post["ts"], room)
            )
            relayed = json.loads(await asyncio.wait_for(channel.stdout.readline(), 5))
            channel.stdin.close()
            await channel.wait()
        return title, relayed

    title, relayed = asyncio.run(scenario())

    assert title["text"] == "[claude] tmp (ab12cd34)"
    assert relayed == {
        "jsonrpc": "2.0",
        "method": "notifications/claude/channel/permission",
        "params": {"request_id": "r9", "behavior": "deny"},
    }
