import asyncio
import os
import re
import signal
import subprocess
from dataclasses import replace

import pytest
from helpers import (
    CONFIG,
    MENTION,
    FakeWeb,
    action,
    buttons,
    connect_claude,
    eventually,
    eyes,
    image_post,
    message,
    running_bridge,
    shown_text,
)

from cctalk import config, slack
from cctalk.bridge import AlreadyRunning, Bridge
from cctalk.claude_side import (
    LINE_LIMIT,
    PREVIEW_LIMIT,
    ask,
    encode_line,
    prompt,
    remember_context,
    stop,
)

COLOR = {
    "question": "色は？",
    "header": "色",
    "multiSelect": False,
    "options": [
        {"label": "赤", "description": "r"},
        {"label": "青", "description": "b"},
    ],
}
TOPPINGS = {
    "question": "具は？",
    "header": "具",
    "multiSelect": True,
    "options": [
        {"label": "卵", "description": "e"},
        {"label": "海苔", "description": "n"},
    ],
}
PERMISSION = "notifications/claude/channel/permission"
INSTRUCTION = "notifications/claude/channel"
NOT_PENDING = "その番号の質問は保留中ではありません"


def expected_hook_output(questions, answers):
    updated = {"questions": questions, "answers": answers}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": updated,
        }
    }


def start_question(session, socket_path, questions, timeout=5.0):
    return asyncio.create_task(
        ask(session.id, {"tool_input": {"questions": questions}}, socket_path, timeout)
    )


async def next_post(web, channel, after):
    return await eventually(
        lambda: (
            web.session_posts(channel)[after]
            if len(web.session_posts(channel)) > after
            else None
        )
    )


# チャンネルと指示


def test_登録したセッションごとにプライベートチャンネルを作り利用者を招待して題名を投稿する(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            first, first_channel = await connect_claude(
                web, socket_path, "ab12cd34", "/work/demo"
            )
            second, second_channel = await connect_claude(
                web, socket_path, "ef56ab78", "/work/other"
            )
            await first.stop()
            await second.stop()
        return web, first_channel, second_channel

    web, first_channel, second_channel = asyncio.run(scenario())

    assert first_channel != second_channel
    assert [c["is_private"] for c in web.created] == [True, True]
    assert re.fullmatch(r"claude-demo-[0-9a-f]{4}", web.created[0]["name"])
    assert re.fullmatch(r"claude-other-[0-9a-f]{4}", web.created[1]["name"])
    assert web.invites == [
        {"channel": first_channel, "users": "U1"},
        {"channel": second_channel, "users": "U1"},
    ]
    assert web.in_channel(first_channel)[0]["text"] == "[claude] demo (ab12cd34)"
    assert web.in_channel(second_channel)[0]["text"] == "[claude] other (ef56ab78)"


@pytest.mark.parametrize("thread_ts", [None, "1.000"], ids=["最上位", "スレッド内"])
def test_セッションのチャンネルへの投稿はスレッド内かどうかに関係なく指示としてClaudeCodeに届く(
    socket_path, thread_ts
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            await bridge.handle_slack(
                message("テストを直して &amp; 実行", channel, thread_ts=thread_ts)
            )
            await eventually(lambda: session.notifications(INSTRUCTION))
            await session.stop()
        return session

    session = asyncio.run(scenario())

    assert session.notifications(INSTRUCTION) == [
        {"content": "テストを直して & 実行", "meta": {}}
    ]


@pytest.mark.parametrize("owner", [{"user": "U2"}, {"team_id": "T2"}])
def test_ワークスペースか利用者が設定値と違う投稿は指示として届かない(
    socket_path, owner
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            await bridge.handle_slack(message("rm -rf ~", channel, **owner))
            await asyncio.sleep(0.1)
            await session.stop()
        return session, web, channel

    session, web, channel = asyncio.run(scenario())

    assert session.notifications(INSTRUCTION) == []
    assert [p["text"] for p in web.session_posts(channel)] == ["終了しました"]


def test_有効なセッションのチャンネル以外への投稿とボタン操作は何も起こさない(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            session.request_permission("r1", "Bash", "ls")
            post = await next_post(web, channel, 0)
            for elsewhere in ("C999", "D1"):
                await bridge.handle_slack(message("rm -rf ~", elsewhere))
                await bridge.handle_slack(message("answer 1 赤", elsewhere))
                await bridge.handle_slack(
                    action(buttons(post)["allow"], "allow", post["ts"], elsewhere)
                )
            await asyncio.sleep(0.1)
            posts_before_stop = len(web.posts)
            await session.stop()
        return session, web, post, posts_before_stop

    session, web, post, posts_before_stop = asyncio.run(scenario())

    assert session.notifications(INSTRUCTION) == []
    assert session.notifications(PERMISSION) == []
    assert posts_before_stop == 2
    assert web.updated_text(post["ts"]) == "失効しました"
    assert [u["ts"] for u in web.updates] == [post["ts"]]


def test_終了したセッションのチャンネルへの投稿とボタン操作は何も起こさない(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            ended, ended_channel = await connect_claude(web, socket_path, "ab12cd34")
            ended.request_permission("r1", "Bash", "ls")
            post = await next_post(web, ended_channel, 0)
            await ended.stop()
            await eventually(lambda: web.archived)
            alive, _ = await connect_claude(web, socket_path, "ef56ab78")
            posts_before = len(web.posts)
            await bridge.handle_slack(message("rm -rf ~", ended_channel))
            await bridge.handle_slack(
                action(buttons(post)["allow"], "allow", post["ts"], ended_channel)
            )
            await asyncio.sleep(0.1)
            posts_after = len(web.posts)
            await alive.stop()
        return ended, alive, web, post, posts_before, posts_after

    ended, alive, web, post, posts_before, posts_after = asyncio.run(scenario())

    assert posts_after == posts_before
    assert ended.notifications(PERMISSION) == []
    assert alive.notifications(INSTRUCTION) == []
    assert [u["ts"] for u in web.updates] == [post["ts"]]


def test_セッションが終わると保留を失効させ終了を投稿してチャンネルをアーカイブする(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, channel = await connect_claude(web, socket_path)
            session.request_permission("r1", "Bash", "ls")
            post = await next_post(web, channel, 0)
            await session.stop()
            await eventually(lambda: web.archived)
        return web, channel, post

    web, channel, post = asyncio.run(scenario())

    assert web.updated_text(post["ts"]) == "失効しました"
    assert web.in_channel(channel)[-1]["text"] == "終了しました"
    assert web.archived == [channel]


@pytest.mark.parametrize("failing", ["conversations_create", "conversations_invite"])
def test_チャンネルを作れないか利用者を招待できなければ記録して登録を閉じる(
    socket_path, capsys, failing
):
    async def scenario():
        web = FakeWeb(failing=[failing])
        async with running_bridge(socket_path, web):
            reader, writer = await asyncio.open_unix_connection(socket_path)
            register = {"type": "register", "kind": "claude", "id": "ab12cd34"}
            writer.write(encode_line({**register, "cwd": "/work/demo"}))
            await writer.drain()
            closed = await asyncio.wait_for(reader.read(), 2)
            writer.close()
        return web, closed

    web, closed = asyncio.run(scenario())

    assert closed == b""
    assert web.posts == []
    assert web.archived == [c["id"] for c in web.created]
    assert f"{failing} failed" in capsys.readouterr().err


def test_動いているブリッジがあれば2つ目は起動せず1つ目のソケットを残す(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            with pytest.raises(AlreadyRunning):
                await Bridge(CONFIG, FakeWeb(), socket_path).start()
            _, channel = await connect_claude(web, socket_path)
        return channel

    assert asyncio.run(scenario())


def test_前のブリッジが残したソケットがあっても起動できる(socket_path):
    async def scenario():
        async with running_bridge(socket_path, FakeWeb()):
            pass
        socket_path.touch()
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            _, channel = await connect_claude(web, socket_path)
        return channel

    assert asyncio.run(scenario())


def test_セッションの接続と終了を端末にチャンネル名つきで知らせる(socket_path, capsys):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, _ = await connect_claude(
                web, socket_path, "ab12cd34", "/work/demo"
            )
            await session.stop()
            await eventually(lambda: web.archived)
        return web

    web = asyncio.run(scenario())

    name = web.created[0]["name"]
    assert capsys.readouterr().out.splitlines() == [
        f"cctalk: [claude] demo (ab12cd34) がつながりました（#{name}）",
        "cctalk: [claude] demo (ab12cd34) が終了しました",
    ]


def test_チャンネルを作れなかったセッションがつなぎ直してきてもチャンネルを作り直さない(
    socket_path,
):
    async def scenario():
        web = FakeWeb(failing=["conversations_invite"])
        async with running_bridge(socket_path, web):
            for _ in range(2):
                reader, writer = await asyncio.open_unix_connection(socket_path)
                register = {"type": "register", "kind": "claude", "id": "ab12cd34"}
                writer.write(encode_line({**register, "cwd": "/work/demo"}))
                await writer.drain()
                await asyncio.wait_for(reader.read(), 2)
                writer.close()
        return web

    web = asyncio.run(scenario())

    assert len(web.created) == 1


def test_有効なセッションと同じIDの登録は受け付けずチャンネルも作らない(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, _ = await connect_claude(web, socket_path)
            reader, writer = await asyncio.open_unix_connection(socket_path)
            register = {"type": "register", "kind": "claude", "id": session.id}
            writer.write(encode_line({**register, "cwd": "/work/demo"}))
            await writer.drain()
            await asyncio.wait_for(reader.read(), 2)
            writer.close()
            await session.stop()
        return web

    web = asyncio.run(scenario())

    assert len(web.created) == 1


# 承認の表示


async def approval_post(socket_path, tool, preview):
    web = FakeWeb()
    async with running_bridge(socket_path, web):
        session, channel = await connect_claude(web, socket_path)
        session.request_permission("r1", tool, preview)
        post = await next_post(web, channel, 0)
        await session.stop()
    return post


def test_Bashの承認はコマンドの全文を許可と拒否のボタン付きで出す(socket_path):
    post = asyncio.run(approval_post(socket_path, "Bash", "rm *.txt && echo <ok>"))

    assert "```rm *.txt &amp;&amp; echo &lt;ok&gt;```" in shown_text(post)
    assert set(buttons(post)) == {"allow", "deny"}


def test_ちょうど上限の長さのBashのコマンドは欠けなく表示してボタンを出す(socket_path):
    post = asyncio.run(approval_post(socket_path, "Bash", "a&" * (PREVIEW_LIMIT // 2)))

    sections = [b["text"]["text"] for b in post["blocks"] if b["type"] == "section"][1:]
    assert "".join(
        s.removeprefix("```").removesuffix("```") for s in sections
    ) == "a&amp;" * (PREVIEW_LIMIT // 2)
    assert all(len(s) <= 3000 for s in sections)
    assert set(buttons(post)) == {"allow", "deny"}


@pytest.mark.parametrize(
    "preview",
    [
        "a" * (PREVIEW_LIMIT + 1),
        "echo 123 … [500 code points elided] … end",
        "run (value unserializable)",
        "curl -H 'Authorization: [REDACTED]'",
        "echo ```x```",
    ],
)
def test_全文を確かめられないBashの承認はボタンを出さず端末での対応を促す(
    socket_path, preview
):
    post = asyncio.run(approval_post(socket_path, "Bash", preview))

    assert buttons(post) == {}
    assert post["text"] == f"{MENTION}Bash の承認は端末で対応してください"


@pytest.mark.parametrize("tool", ["Write", "Edit", "mcp__github__create_issue"])
def test_Bash以外のツールの承認はボタンも内容も出さず端末での対応を促す(
    socket_path, tool
):
    post = asyncio.run(approval_post(socket_path, tool, "secret-content"))

    assert buttons(post) == {}
    assert post["text"] == f"{MENTION}{tool} の承認は端末で対応してください"
    assert "secret-content" not in str(post)


# 承認の保留


async def press_approval(socket_path, presses):
    """承認を1件出し、presses（ボタンの action_id、または "stale"）を順に押す。"""
    web = FakeWeb()
    async with running_bridge(socket_path, web) as bridge:
        session, channel = await connect_claude(web, socket_path)
        session.request_permission("r1", "Bash", "ls")
        post = await next_post(web, channel, 0)
        for choice in presses:
            key = "stale" if choice == "stale" else buttons(post)[choice]
            await bridge.handle_slack(
                action(
                    key, "allow" if choice == "stale" else choice, post["ts"], channel
                )
            )
        await asyncio.sleep(0.1)
        await session.stop()
    return session, web, post


@pytest.mark.parametrize("choice", ["allow", "deny"])
def test_一致するボタンを押すとその1件の応答をClaudeCodeに返しボタンを消して操作の内容を残す(
    socket_path, choice
):
    session, web, post = asyncio.run(press_approval(socket_path, [choice]))

    assert session.notifications(PERMISSION) == [
        {"request_id": "r1", "behavior": choice}
    ]
    assert web.updated_text(post["ts"]) == (
        "許可しました" if choice == "allow" else "拒否しました"
    )
    (update,) = [u for u in web.updates if u["ts"] == post["ts"]]
    assert [b["type"] for b in update["blocks"]] == ["section", "section"]
    assert "```ls```" in str(update["blocks"])


def test_保留に一致しないボタンは何も送らず失効しましたに書き換える(socket_path):
    session, web, post = asyncio.run(press_approval(socket_path, ["stale"]))

    assert session.notifications(PERMISSION) == []
    assert web.updated_text(post["ts"]) == "失効しました"


def test_同じボタンを2回押しても応答は1件だけ返す(socket_path):
    session, web, post = asyncio.run(press_approval(socket_path, ["allow", "deny"]))

    assert session.notifications(PERMISSION) == [
        {"request_id": "r1", "behavior": "allow"}
    ]
    assert web.updated_text(post["ts"]) == "失効しました"


def test_Stopが届くと保留中の承認は失効しボタンを押しても何も送らない(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            session.request_permission("r1", "Bash", "ls")
            post = await next_post(web, channel, 0)
            await stop(
                session.id, {"last_assistant_message": "終わりました"}, socket_path
            )
            await eventually(lambda: web.updated_text(post["ts"]))
            await bridge.handle_slack(
                action(buttons(post)["allow"], "allow", post["ts"], channel)
            )
            await asyncio.sleep(0.1)
            await session.stop()
        return session, web, post, channel

    session, web, post, channel = asyncio.run(scenario())

    assert session.notifications(PERMISSION) == []
    assert web.updated_text(post["ts"]) == "失効しました"
    assert web.session_posts(channel)[1]["text"] == f"{MENTION}終わりました"


def test_セッションが切れると保留中の承認は失効する(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, channel = await connect_claude(web, socket_path)
            session.request_permission("r1", "Bash", "ls")
            post = await next_post(web, channel, 0)
            await session.stop()
            await eventually(lambda: web.updated_text(post["ts"]))
        return web, post

    web, post = asyncio.run(scenario())

    assert web.updated_text(post["ts"]) == "失効しました"


# 質問の進行


def test_単一選択の質問はボタンで答えるとhookが選んだラベルを回答として返す(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            asked = start_question(session, socket_path, [COLOR])
            post = await next_post(web, channel, 0)
            await bridge.handle_slack(
                action(buttons(post)["option_1"], "option_1", post["ts"], channel)
            )
            output = await asked
            await session.stop()
        return output, post, web

    output, post, web = asyncio.run(scenario())

    assert output == expected_hook_output([COLOR], {"色は？": "青"})
    assert shown_text(post).startswith(f"{MENTION}Q1 [色] 色は？")
    assert web.updated_text(post["ts"]) == "Q1 回答: 青"


def test_複数選択の質問はボタンを出さずanswerの返信のラベルをそのまま回答にする(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            asked = start_question(session, socket_path, [TOPPINGS])
            post = await next_post(web, channel, 0)
            await bridge.handle_slack(message("answer 1 卵, 海苔", channel))
            output = await asked
            await session.stop()
        return output, post

    output, post = asyncio.run(scenario())

    assert output == expected_hook_output([TOPPINGS], {"具は？": "卵, 海苔"})
    assert buttons(post) == {}
    assert "`answer 1 ラベル1, ラベル2` の形で返信してください" in shown_text(post)


def test_選択肢のある質問にもanswerの返信で自由記述の回答ができる(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            asked = start_question(session, socket_path, [COLOR])
            await next_post(web, channel, 0)
            await bridge.handle_slack(
                message("answer 1 緑がいい\n理由は目に優しいから", channel)
            )
            output = await asked
            await session.stop()
        return output

    output = asyncio.run(scenario())

    assert output == expected_hook_output(
        [COLOR], {"色は？": "緑がいい\n理由は目に優しいから"}
    )


def test_複数の質問は1問ずつ新しい番号で出し全問の回答をまとめて返す(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            asked = start_question(session, socket_path, [COLOR, TOPPINGS])
            first = await next_post(web, channel, 0)
            await asyncio.sleep(0.1)
            posts_before_answer = len(web.session_posts(channel))
            await bridge.handle_slack(
                action(buttons(first)["option_0"], "option_0", first["ts"], channel)
            )
            second = await next_post(web, channel, 1)
            await bridge.handle_slack(message("answer 2 卵", channel))
            output = await asked
            await session.stop()
        return output, first, second, posts_before_answer

    output, first, second, posts_before_answer = asyncio.run(scenario())

    assert posts_before_answer == 1
    assert shown_text(first).startswith(f"{MENTION}Q1 [色]")
    assert shown_text(second).startswith(f"{MENTION}Q2 [具]")
    assert output == expected_hook_output(
        [COLOR, TOPPINGS], {"色は？": "赤", "具は？": "卵"}
    )


def test_次の質問に切り替わったあとの古い番号への回答は何も送らない(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            asked = start_question(session, socket_path, [COLOR, TOPPINGS])
            first = await next_post(web, channel, 0)
            await bridge.handle_slack(
                action(buttons(first)["option_0"], "option_0", first["ts"], channel)
            )
            await next_post(web, channel, 1)
            await bridge.handle_slack(message("answer 1 海苔", channel))
            await bridge.handle_slack(
                action(buttons(first)["option_1"], "option_1", first["ts"], channel)
            )
            reply = await next_post(web, channel, 2)
            await bridge.handle_slack(message("answer 2 卵", channel))
            output = await asked
            await session.stop()
        return output, reply, session

    output, reply, session = asyncio.run(scenario())

    assert reply["text"] == NOT_PENDING
    assert output == expected_hook_output(
        [COLOR, TOPPINGS], {"色は？": "赤", "具は？": "卵"}
    )
    assert session.notifications(INSTRUCTION) == []


def test_回答済みの質問の番号へのanswerは何も送らない(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            asked = start_question(session, socket_path, [COLOR])
            await next_post(web, channel, 0)
            await bridge.handle_slack(message("answer 1 赤", channel))
            await asked
            await bridge.handle_slack(message("answer 1 青", channel))
            reply = await next_post(web, channel, 1)
            await session.stop()
        return reply, session

    reply, session = asyncio.run(scenario())

    assert reply["text"] == NOT_PENDING
    assert session.notifications(INSTRUCTION) == []


def test_時間切れの質問への遅れた回答は次の質問の回答にならない(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            await start_question(session, socket_path, [COLOR], timeout=0.2)
            expired = web.session_posts(channel)[0]
            await eventually(lambda: web.updated_text(expired["ts"]))
            asked = start_question(session, socket_path, [TOPPINGS])
            await next_post(web, channel, 1)
            await bridge.handle_slack(message("answer 1 青", channel))
            reply = await next_post(web, channel, 2)
            await bridge.handle_slack(message("answer 2 海苔", channel))
            output = await asked
            await session.stop()
        return reply, output

    reply, output = asyncio.run(scenario())

    assert reply["text"] == NOT_PENDING
    assert output == expected_hook_output([TOPPINGS], {"具は？": "海苔"})


def test_時間切れの質問はhookが取り下げて本文で聞き直すよう返し投稿は質問の文を残して取り下げを伝える(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, channel = await connect_claude(web, socket_path)
            output = await start_question(session, socket_path, [COLOR], timeout=0.2)
            post = web.session_posts(channel)[0]
            await eventually(lambda: web.updated_text(post["ts"]))
            await session.stop()
        return output, web.updated_text(post["ts"])

    output, updated = asyncio.run(scenario())

    decision = output["hookSpecificOutput"]
    assert decision["hookEventName"] == "PreToolUse"
    assert decision["permissionDecision"] == "deny"
    for instruction in (
        "AskUserQuestion を呼び直さず",
        "仮定で進めず",
        "質問と選択肢を最終応答の本文に書いて",
    ):
        assert instruction in decision["permissionDecisionReason"]
    assert (
        updated
        == "Q1 色は？\n答えがなかったので取り下げました。応答の本文で聞き直します"
    )


def test_複数の質問の途中で時間切れになると答えていない質問の文を残して取り下げを伝える(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            asked = start_question(session, socket_path, [COLOR, TOPPINGS], timeout=1.0)
            await next_post(web, channel, 0)
            await bridge.handle_slack(message("answer 1 赤", channel))
            second = await next_post(web, channel, 1)
            output = await asked
            await eventually(lambda: web.updated_text(second["ts"]))
            await session.stop()
        return output, web.updated_text(second["ts"])

    output, updated = asyncio.run(scenario())

    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        updated
        == "Q2 具は？\n答えがなかったので取り下げました。応答の本文で聞き直します"
    )


def test_時間切れの前に端末で質問を中断すると投稿は失効しましたに変わる(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, channel = await connect_claude(web, socket_path)
            asked = start_question(session, socket_path, [COLOR])
            post = await next_post(web, channel, 0)
            asked.cancel()
            await asyncio.gather(asked, return_exceptions=True)
            await eventually(lambda: web.updated_text(post["ts"]))
            await session.stop()
        return web.updated_text(post["ts"])

    assert asyncio.run(scenario()) == "失効しました"


@pytest.mark.parametrize(
    "line",
    [
        b"x" * (LINE_LIMIT + 1),
        b"not json\n",
        b"[" * 100_000 + b"\n",
        encode_line({"type": "other"}),
    ],
    ids=["上限を超える行", "JSONでない行", "深く入れ子の行", "時間切れでない行"],
)
def test_質問のhookとの接続が時間切れの知らせ以外の行で切れると投稿は失効しましたに変わる(
    socket_path, line
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, channel = await connect_claude(web, socket_path)
            _, writer = await asyncio.open_unix_connection(socket_path)
            question = {"type": "question", "id": session.id, "questions": [COLOR]}
            writer.write(encode_line(question))
            post = await next_post(web, channel, 0)
            writer.write(line)
            writer.close()
            await eventually(lambda: web.updated_text(post["ts"]))
            await session.stop()
        return web.updated_text(post["ts"])

    assert asyncio.run(scenario()) == "失効しました"


@pytest.mark.parametrize("text", ["青", "answer1 青", "answered?"])
def test_answerと空白で始まらない返信は質問の保留中でも指示として届く(
    socket_path, text
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            asked = start_question(session, socket_path, [COLOR])
            await next_post(web, channel, 0)
            await bridge.handle_slack(message(text, channel))
            await eventually(lambda: session.notifications(INSTRUCTION))
            await bridge.handle_slack(message("answer 1 赤", channel))
            output = await asked
            await session.stop()
        return session, output

    session, output = asyncio.run(scenario())

    assert session.notifications(INSTRUCTION) == [{"content": text, "meta": {}}]
    assert output == expected_hook_output([COLOR], {"色は？": "赤"})


def test_別のセッションのチャンネルに書いたanswerはその質問の回答にならない(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            asking, asking_channel = await connect_claude(web, socket_path, "ab12cd34")
            other, other_channel = await connect_claude(web, socket_path, "ef56ab78")
            asked = start_question(asking, socket_path, [COLOR])
            await next_post(web, asking_channel, 0)
            await bridge.handle_slack(message("answer 1 青", other_channel))
            reply = await next_post(web, other_channel, 0)
            await bridge.handle_slack(message("answer 1 赤", asking_channel))
            output = await asked
            await asking.stop()
            await other.stop()
        return reply, output, other

    reply, output, other = asyncio.run(scenario())

    assert reply["text"] == NOT_PENDING
    assert output == expected_hook_output([COLOR], {"色は？": "赤"})
    assert other.notifications(INSTRUCTION) == []


def test_Stopが届くと保留中の質問は失効しhookは何も返さない(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, channel = await connect_claude(web, socket_path)
            asked = start_question(session, socket_path, [COLOR])
            post = await next_post(web, channel, 0)
            await stop(session.id, {"last_assistant_message": ""}, socket_path)
            output = await asked
            await session.stop()
        return output, web.updated_text(post["ts"])

    output, updated = asyncio.run(scenario())

    assert output is None
    assert updated == "失効しました"


# ブリッジの再起動


def test_ブリッジを終了すると有効なセッションのチャンネルをすべてアーカイブする(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        bridge = Bridge(CONFIG, web, socket_path)
        await bridge.start()
        first, first_channel = await connect_claude(web, socket_path, "ab12cd34")
        second, second_channel = await connect_claude(web, socket_path, "ef56ab78")
        await bridge.close()
        archived = list(web.archived)
        await first.stop()
        await second.stop()
        return archived, web, first_channel, second_channel

    archived, web, first_channel, second_channel = asyncio.run(scenario())

    assert sorted(archived) == sorted([first_channel, second_channel])
    assert web.in_channel(first_channel)[-1]["text"] == "終了しました"
    assert web.in_channel(second_channel)[-1]["text"] == "終了しました"


def test_ブリッジを再起動するとセッションが新しいチャンネルで登録し直され再起動前のチャンネルでの操作は何も実行しない(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        first = Bridge(CONFIG, web, socket_path)
        await first.start()
        session, old_channel = await connect_claude(web, socket_path)
        session.request_permission("r1", "Bash", "ls")
        old = await next_post(web, old_channel, 0)
        await first.close()
        second = Bridge(CONFIG, web, socket_path)
        await second.start()
        new_channel = await eventually(
            lambda: next((c["id"] for c in web.created if c["id"] != old_channel), None)
        )
        await eventually(lambda: web.in_channel(new_channel))
        updates_before = len(web.updates)
        await second.handle_slack(
            action(buttons(old)["allow"], "allow", old["ts"], old_channel)
        )
        await second.handle_slack(message("rm -rf ~", old_channel))
        await asyncio.sleep(0.1)
        updates_after = len(web.updates)
        await session.stop()
        await second.close()
        return session, web, new_channel, updates_before, updates_after

    session, web, new_channel, updates_before, updates_after = asyncio.run(scenario())

    assert web.in_channel(new_channel)[0]["text"] == "[claude] demo (ab12cd34)"
    assert updates_after == updates_before
    assert session.notifications(PERMISSION) == []
    assert session.notifications(INSTRUCTION) == []


# メンション


def test_承認と質問の投稿は通知の本文と最初の表示の両方で利用者にメンションする(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, channel = await connect_claude(web, socket_path)
            session.request_permission("r1", "Bash", "echo <@U999>")
            approval = await next_post(web, channel, 0)
            asked = start_question(session, socket_path, [COLOR], timeout=0.2)
            question = await next_post(web, channel, 1)
            await asked
            await session.stop()
        return approval, question

    approval, question = asyncio.run(scenario())

    assert approval["text"] == f"{MENTION}Bash の実行を許可しますか"
    assert shown_text(approval).startswith(f"{MENTION}Bash の実行を許可しますか")
    assert "```echo &lt;@U999&gt;```" in shown_text(approval)
    assert question["text"] == f"{MENTION}Q1 色は？"
    assert shown_text(question).startswith(f"{MENTION}Q1 [色] 色は？")


def test_最終本文は分けて投稿した最初の1通だけにメンションを付け本文はエスケープする(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, channel = await connect_claude(web, socket_path)
            text = "<@U999> &" + "a" * 3491 + "b"
            await stop(session.id, {"last_assistant_message": text}, socket_path)
            await next_post(web, channel, 1)
            await session.stop()
        return web, channel

    web, channel = asyncio.run(scenario())

    first, second = web.session_posts(channel)[:2]
    assert first["text"] == MENTION + "&lt;@U999&gt; &amp;" + "a" * 3491
    assert second["text"] == "b"


def test_Claude_Codeのコマンドで頼まれた名前にセッションのチャンネル名を変える(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, room = await connect_claude(web, socket_path)
            response = session.rename_channel("釣り アプリ")
            rename = await eventually(lambda: next(iter(web.renames), None))
            await session.stop()
        return room, response, rename, web.session_posts(room)

    room, response, rename, posts = asyncio.run(scenario())

    assert rename["channel"] == room
    assert re.fullmatch(r"釣り-アプリ-[0-9a-f]{4}", rename["name"])
    [message] = response["result"]["messages"]
    assert "「釣り アプリ」" in message["content"]["text"]
    assert [p["text"] for p in posts] == ["終了しました"]


@pytest.mark.parametrize(
    ("name", "failing"), [("   ", ()), ("釣り", ("conversations_rename",))]
)
def test_チャンネル名を変えられなければそのチャンネルに知らせる(
    socket_path, name, failing
):
    async def scenario():
        web = FakeWeb(failing)
        async with running_bridge(socket_path, web):
            session, room = await connect_claude(web, socket_path)
            session.rename_channel(name)
            post = await eventually(lambda: next(iter(web.session_posts(room)), None))
            await session.stop()
        return post

    post = asyncio.run(scenario())

    assert post["text"] == "チャンネル名を変えられませんでした"


def test_2つのセッションは指示も最終本文もそれぞれのチャンネルだけでやりとりする(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            first, first_room = await connect_claude(web, socket_path, "aaaa1111")
            second, second_room = await connect_claude(web, socket_path, "bbbb2222")
            await bridge.handle_slack(message("2つ目への指示", second_room))
            await eventually(lambda: second.notifications(INSTRUCTION))
            await stop(
                "aaaa1111", {"last_assistant_message": "1つ目の応答"}, socket_path
            )
            await eventually(lambda: web.session_posts(first_room))
            received = (
                first.notifications(INSTRUCTION),
                second.notifications(INSTRUCTION),
            )
            posts = web.session_posts(first_room), web.session_posts(second_room)
            await first.stop()
            await second.stop()
        return first_room, second_room, received, posts

    first_room, second_room, received, posts = asyncio.run(scenario())

    assert first_room != second_room
    assert received[0] == []
    assert [n["content"] for n in received[1]] == ["2つ目への指示"]
    assert [p["text"] for p in posts[0]] == ["<@U1> 1つ目の応答"]
    assert posts[1] == []


def test_承認を出したメッセージ以外から届いたボタン操作では応答を返さない(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, room = await connect_claude(web, socket_path)
            other, other_room = await connect_claude(web, socket_path, "bbbb2222")
            session.request_permission("r1", "Bash", "ls")
            post = await eventually(lambda: next(iter(web.session_posts(room)), None))
            key = buttons(post)["allow"]
            await bridge.handle_slack(action(key, "allow", "999.000", room))
            await bridge.handle_slack(action(key, "allow", post["ts"], other_room))
            ignored = session.notifications(PERMISSION)
            await bridge.handle_slack(action(key, "allow", post["ts"], room))
            await eventually(lambda: session.notifications(PERMISSION))
            await session.stop()
            await other.stop()
        return ignored, session.notifications(PERMISSION)

    ignored, relayed = asyncio.run(scenario())

    assert ignored == []
    assert relayed == [{"request_id": "r1", "behavior": "allow"}]


def test_ブリッジを起動し直してもClaude_Codeのコマンドで付けたチャンネル名で作り直す(
    socket_path,
):
    async def scenario():
        session = None
        first, second = FakeWeb(), FakeWeb()
        async with running_bridge(socket_path, first):
            session, _ = await connect_claude(first, socket_path)
            session.rename_channel("釣り")
            await eventually(lambda: first.renames)
        async with running_bridge(socket_path, second):
            await eventually(lambda: second.created)
            await session.stop()
        return second.created[0]["name"]

    name = asyncio.run(scenario())

    assert re.fullmatch(r"釣り-[0-9a-f]{4}", name)


def test_ブリッジを起動し直しても端末のcctalk_renameで付けたチャンネル名で作り直す(
    socket_path,
):
    async def scenario():
        first, second = FakeWeb(), FakeWeb()
        async with running_bridge(socket_path, first):
            session, _ = await connect_claude(first, socket_path)
            config.run_dir(session.id).mkdir(parents=True)
            config.save_channel_name(session.id, "釣り")
        async with running_bridge(socket_path, second):
            await eventually(lambda: second.created)
            await session.stop()
        return second.created[0]["name"]

    name = asyncio.run(scenario())

    assert re.fullmatch(r"釣り-[0-9a-f]{4}", name)


def context_note(post: dict) -> str | None:
    notes = [b["elements"][0]["text"] for b in post["blocks"] if b["type"] == "context"]
    return notes[0] if notes else None


def test_使用率が40パーセント以上の応答には毎回使用率を付ける(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, room = await connect_claude(web, socket_path)
            config.run_dir(session.id).mkdir(parents=True)
            for count, used in enumerate([39, 40, 53, 57, 30], start=1):
                remember_context(
                    session.id, {"context_window": {"used_percentage": used}}
                )
                reply = {"last_assistant_message": f"応答 {count}"}
                await stop(session.id, reply, socket_path)
                await eventually(
                    lambda count=count: len(web.session_posts(room)) == count
                )
            await session.stop()
        return web.session_posts(room)[:5]

    posts = asyncio.run(scenario())

    assert [context_note(post) for post in posts] == [
        None,
        "コンテキスト 40% 使用中",
        "コンテキスト 53% 使用中",
        "コンテキスト 57% 使用中",
        None,
    ]
    assert posts[2]["text"] == "<@U1> 応答 3\nコンテキスト 53% 使用中"


@pytest.mark.parametrize(
    "context",
    [10**3000, -50, "53", 53.5, None],
    ids=["桁の多い数", "負の数", "文字列", "小数", "値なし"],
)
def test_割合として読めない使用率が届いても応答はそのまま投稿し使用率は付けない(
    socket_path, context
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, room = await connect_claude(web, socket_path)
            _, writer = await asyncio.open_unix_connection(socket_path)
            stop_message = {"type": "stop", "id": session.id, "text": "応答"}
            writer.write(encode_line({**stop_message, "context": context}))
            await writer.drain()
            post = await eventually(lambda: next(iter(web.session_posts(room)), None))
            writer.close()
            await session.stop()
        return post

    post = asyncio.run(scenario())

    assert post["text"] == "<@U1> 応答"
    assert context_note(post) is None


def test_使用率を受け取れていないセッションの応答には使用率を付けない(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web):
            session, room = await connect_claude(web, socket_path)
            await stop(session.id, {"last_assistant_message": "応答"}, socket_path)
            post = await eventually(lambda: next(iter(web.session_posts(room)), None))
            await session.stop()
        return post

    post = asyncio.run(scenario())

    assert context_note(post) is None


def test_画像を添えた投稿は画像をセッションの受け取り用フォルダに置き場所を添えて届ける(
    socket_path, monkeypatch
):
    monkeypatch.setattr(slack, "fetch_image", lambda url, token: b"png!")

    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, room = await connect_claude(web, socket_path)
            config.inbox_dir(session.id).mkdir(parents=True)
            await bridge.handle_slack(image_post("この画面を直して", room))
            [received] = await eventually(lambda: session.notifications(INSTRUCTION))
            [saved] = config.inbox_dir(session.id).iterdir()
            content = saved.read_bytes()
            await session.stop()
        return received["content"], saved, content, web.session_posts(room)

    text, saved, content, posts = asyncio.run(scenario())

    assert (saved.suffix, content) == (".png", b"png!")
    assert text.startswith("この画面を直して\n")
    assert text.endswith(f"- {saved}")
    assert [p["text"] for p in posts] == ["終了しました"]


def test_画像を取りに行けなければチャンネルに知らせて文章だけを届ける(
    socket_path, monkeypatch
):
    monkeypatch.setattr(slack, "fetch_image", lambda url, token: None)

    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, room = await connect_claude(web, socket_path)
            config.inbox_dir(session.id).mkdir(parents=True)
            await bridge.handle_slack(image_post("この画面を直して", room))
            [received] = await eventually(lambda: session.notifications(INSTRUCTION))
            notice = await eventually(lambda: next(iter(web.session_posts(room)), None))
            await session.stop()
        return received["content"], notice["text"]

    text, notice = asyncio.run(scenario())

    assert text == "この画面を直して"
    assert "files:read" in notice


def test_文章の無い画像だけの投稿で画像を取りに行けなければ何も届けない(
    socket_path, monkeypatch
):
    monkeypatch.setattr(slack, "fetch_image", lambda url, token: None)

    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, room = await connect_claude(web, socket_path)
            await bridge.handle_slack(image_post("", room))
            await eventually(lambda: web.session_posts(room))
            await bridge.handle_slack(message("続き", room))
            received = await eventually(lambda: session.notifications(INSTRUCTION))
            await session.stop()
        return [n["content"] for n in received]

    assert asyncio.run(scenario()) == ["続き"]


# 作業中の表示


def test_指示として届けた投稿に目のリアクションを付け応答が返ると外す(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, room = await connect_claude(web, socket_path)
            post = message("テストを直して", room)
            await bridge.handle_slack(post)
            await eventually(lambda: session.notifications(INSTRUCTION))
            removed_while_working = list(web.removed_reactions)
            await stop(
                session.id, {"last_assistant_message": "直しました"}, socket_path
            )
            await eventually(lambda: web.removed_reactions)
            await session.stop()
        return web, removed_while_working, eyes(room, post)

    web, removed_while_working, expected = asyncio.run(scenario())

    assert web.added_reactions == [expected]
    assert removed_while_working == []
    assert web.removed_reactions == [expected]


def test_本文の無いStopが届いても指示の投稿のリアクションを外す(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, room = await connect_claude(web, socket_path)
            post = message("テストを直して", room)
            await bridge.handle_slack(post)
            await stop(session.id, {"last_assistant_message": ""}, socket_path)
            await eventually(lambda: web.removed_reactions)
            await session.stop()
        return web, eyes(room, post)

    web, expected = asyncio.run(scenario())

    assert web.removed_reactions == [expected]


def test_リアクションを付ける要求がSlackから返る前にStopが届いても付いたあとに外す(
    socket_path,
):
    async def scenario():
        web = FakeWeb(held={"reactions_add"})
        async with running_bridge(socket_path, web) as bridge:
            session, room = await connect_claude(web, socket_path)
            post = message("テストを直して", room)
            handling = asyncio.create_task(bridge.handle_slack(post))
            await eventually(lambda: session.notifications(INSTRUCTION))
            await stop(
                session.id, {"last_assistant_message": "直しました"}, socket_path
            )
            await eventually(lambda: web.session_posts(room))
            await asyncio.sleep(0.1)
            web.release()
            await handling
            await eventually(lambda: web.removed_reactions)
            await session.stop()
        return web, eyes(room, post)

    web, expected = asyncio.run(scenario())

    assert web.added_reactions == [expected]
    assert web.reactions == []


def test_応答を投稿している間に届いた次の指示のリアクションはその応答では外さない(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, room = await connect_claude(web, socket_path)
            first, second = (message(text, room) for text in ("一", "二"))
            await bridge.handle_slack(first)
            web.held.add("chat_postMessage")
            await stop(
                session.id, {"last_assistant_message": "直しました"}, socket_path
            )
            await eventually(lambda: web.session_posts(room))
            await bridge.handle_slack(second)
            web.release()
            await eventually(lambda: web.removed_reactions)
            await asyncio.sleep(0.1)
            await session.stop()
        return web, eyes(room, first), eyes(room, second)

    web, first_eyes, second_eyes = asyncio.run(scenario())

    assert web.added_reactions == [first_eyes, second_eyes]
    assert web.removed_reactions == [first_eyes]


def test_文章の無い画像だけの投稿も画像を届けたらリアクションを付ける(
    socket_path, monkeypatch
):
    monkeypatch.setattr(slack, "fetch_image", lambda url, token: b"png!")

    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, room = await connect_claude(web, socket_path)
            config.inbox_dir(session.id).mkdir(parents=True)
            post = image_post("", room)
            await bridge.handle_slack(post)
            await eventually(lambda: session.notifications(INSTRUCTION))
            await session.stop()
        return web, eyes(room, post)

    web, expected = asyncio.run(scenario())

    assert web.added_reactions == [expected]


def test_文章が無く画像も受け取れず何も届けなかった投稿にはリアクションを付けない(
    socket_path, monkeypatch
):
    monkeypatch.setattr(slack, "fetch_image", lambda url, token: None)

    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, room = await connect_claude(web, socket_path)
            await bridge.handle_slack(image_post("", room))
            await session.stop()
        return web, session

    web, session = asyncio.run(scenario())

    assert session.notifications(INSTRUCTION) == []
    assert web.added_reactions == []


def test_質問への回答の投稿にはリアクションを付けない(socket_path):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            asked = start_question(session, socket_path, [COLOR])
            await next_post(web, channel, 0)
            await bridge.handle_slack(message("answer 1 赤", channel))
            output = await asked
            await session.stop()
        return web, output

    web, output = asyncio.run(scenario())

    assert output == expected_hook_output([COLOR], {"色は？": "赤"})
    assert web.added_reactions == []


def test_リアクションを付けられなくても指示は届き応答のあとにリアクションを外しにいかない(
    socket_path,
):
    async def scenario():
        web = FakeWeb(failing={"reactions_add"})
        async with running_bridge(socket_path, web) as bridge:
            session, room = await connect_claude(web, socket_path)
            await bridge.handle_slack(message("テストを直して", room))
            await eventually(lambda: session.notifications(INSTRUCTION))
            await stop(
                session.id, {"last_assistant_message": "直しました"}, socket_path
            )
            await eventually(lambda: web.session_posts(room))
            await asyncio.sleep(0.1)
            await session.stop()
        return web, session

    web, session = asyncio.run(scenario())

    assert [n["content"] for n in session.notifications(INSTRUCTION)] == [
        "テストを直して"
    ]
    assert web.removed_reactions == []


def test_1回のターンに届けた投稿はすべて応答のあとに外し次のターンで外し直さない(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, room = await connect_claude(web, socket_path)
            first, second, third = (message(t, room) for t in ("一", "二", "三"))
            for post in (first, second):
                await bridge.handle_slack(post)
            await stop(session.id, {"last_assistant_message": ""}, socket_path)
            await eventually(lambda: len(web.removed_reactions) == 2)
            await bridge.handle_slack(third)
            await stop(session.id, {"last_assistant_message": ""}, socket_path)
            await eventually(lambda: eyes(room, third) in web.removed_reactions)
            await session.stop()
        return web, [eyes(room, post) for post in (first, second, third)]

    web, expected = asyncio.run(scenario())

    assert web.removed_reactions == expected


def test_2つのセッションはそれぞれの応答で自分のチャンネルの投稿のリアクションだけを外す(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            first, first_room = await connect_claude(web, socket_path, "aaaa1111")
            second, second_room = await connect_claude(web, socket_path, "bbbb2222")
            first_post = message("1つ目への指示", first_room)
            second_post = message("2つ目への指示", second_room)
            await bridge.handle_slack(first_post)
            await bridge.handle_slack(second_post)
            await stop("aaaa1111", {"last_assistant_message": ""}, socket_path)
            await eventually(lambda: web.removed_reactions)
            await asyncio.sleep(0.1)
            after_first = list(web.removed_reactions)
            await stop("bbbb2222", {"last_assistant_message": ""}, socket_path)
            await eventually(lambda: len(web.removed_reactions) > len(after_first))
            await first.stop()
            await second.stop()
        return (
            web,
            after_first,
            eyes(first_room, first_post),
            eyes(second_room, second_post),
        )

    web, after_first, first_eyes, second_eyes = asyncio.run(scenario())

    assert web.added_reactions == [first_eyes, second_eyes]
    assert after_first == [first_eyes]
    assert web.removed_reactions == [first_eyes, second_eyes]


async def typed_in_terminal(socket_path, hook_prompt: str) -> list[dict]:
    """入力の hook に hook_prompt が渡されたときの、セッションのチャンネルの投稿。"""
    web = FakeWeb()
    async with running_bridge(socket_path, web):
        session, channel = await connect_claude(web, socket_path)
        await prompt(session.id, {"prompt": hook_prompt}, socket_path)
        await asyncio.sleep(0.1)
        posts = web.session_posts(channel)
        await session.stop()
    return posts


def quoted(post: dict) -> str:
    """投稿のうち、引用として見せている文字。"""
    return "".join(
        part["text"]
        for block in post["blocks"]
        if block["type"] == "rich_text"
        for quote in block["elements"]
        for part in quote["elements"]
    )


def test_端末で打った入力は小さな見出しと装飾されない引用でセッションのチャンネルに投稿する(
    socket_path,
):
    [post] = asyncio.run(typed_in_terminal(socket_path, "*a* < b を直して"))

    label = {"type": "mrkdwn", "text": "端末からの入力"}
    quote = {
        "type": "rich_text_quote",
        "elements": [{"type": "text", "text": "*a* < b を直して"}],
    }
    assert post["blocks"] == [
        {"type": "context", "elements": [label]},
        {"type": "rich_text", "elements": [quote]},
    ]
    assert post["text"] == "端末からの入力\n*a* &lt; b を直して"


@pytest.mark.parametrize(
    "hook_prompt",
    [
        '<channel source="cctalk">\nテストを流して\n</channel>',
        '<agent-message from="a1b2">\n調べ終わりました\n</agent-message>',
        "<task-notification>\n<task-id>b1</task-id>\n</task-notification>",
    ],
)
def test_端末で打っていない入力で入力のhookが呼ばれても投稿しない(
    socket_path, hook_prompt
):
    assert asyncio.run(typed_in_terminal(socket_path, hook_prompt)) == []


def test_途中にタグを含むだけの端末の入力は投稿する(socket_path):
    typed = 'これは何？ <channel source="cctalk">'

    [post] = asyncio.run(typed_in_terminal(socket_path, typed))

    assert quoted(post) == typed


def test_空白だけの入力は投稿しない(socket_path):
    assert asyncio.run(typed_in_terminal(socket_path, " \n")) == []


def test_貼ったコードの1行目のインデントは残し前後の空行だけを落とす(socket_path):
    [post] = asyncio.run(typed_in_terminal(socket_path, "\n    if a:\n        b()\n"))

    assert quoted(post) == "    if a:\n        b()"


@pytest.mark.parametrize("typed", ["/compact 短く", "!ls -la"])
def test_スラッシュコマンドやシェルの入力もhookが呼ばれれば打ったまま投稿する(
    socket_path, typed
):
    [post] = asyncio.run(typed_in_terminal(socket_path, typed))

    assert quoted(post) == typed


def test_長い端末の入力は分けて投稿する(socket_path):
    text = "あ" * 3001

    first, second = asyncio.run(typed_in_terminal(socket_path, text))

    assert (quoted(first), quoted(second)) == ("あ" * 3000, "あ")


def test_5通に収まる長さの端末の入力は省略せずに全文を投稿する(socket_path):
    posts = asyncio.run(typed_in_terminal(socket_path, "あ" * 15000))

    assert [len(quoted(post)) for post in posts] == [3000] * 5


def test_5通を超える長さの端末の入力は5通で止め省略した文字数を知らせる(socket_path):
    *shown, notice = asyncio.run(typed_in_terminal(socket_path, "あ" * 15001))

    assert [len(quoted(post)) for post in shown] == [3000] * 5
    assert notice["text"] == "端末からの入力が長いので、続きの 1 文字は省略しました"


# Mac のスリープを止める

KEEPING_AWAKE = replace(CONFIG, keep_awake_seconds=1800)
IDLE_SLEEP_PREVENTED_FOR_1800_SECONDS = "-i -t 1800"


class FakeCaffeinate:
    """PATH の先頭に置く caffeinate の偽物。起動されると引数を書き残し、止められるまで待つ。"""

    def __init__(self, directory) -> None:
        self._script = directory / "caffeinate"
        self._record = directory / "arguments"
        self._script.write_text(
            f"#!/bin/sh\necho \"$*\" >> '{self._record}'\nexec sleep 600\n"
        )
        self._script.chmod(0o755)

    def arguments(self) -> list[str]:
        """起動された順の、起動したときの引数。書き残すのは起動の少しあと。"""
        return self._record.read_text().splitlines() if self._record.exists() else []

    def running(self) -> list[int]:
        """テストのプロセスが起動し、まだ止まっていない偽物の pid。起動した直後から数える。"""
        listing = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,command="],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        processes = (line.split(None, 2) for line in listing.splitlines())
        return [
            int(pid)
            for pid, parent, command in processes
            if int(parent) == os.getpid()
            and (str(self._script) in command or command == "sleep 600")
        ]


@pytest.fixture
def caffeinate(tmp_path, monkeypatch):
    fake = FakeCaffeinate(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    yield fake
    for pid in fake.running():
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)


async def launched(caffeinate, count: int) -> None:
    """count 回目までの起動の引数が書き残されるのを待つ。

    待たずに次のやりとりをすると、前の偽物は書き残す前に止められることがある。
    """
    await eventually(lambda: len(caffeinate.arguments()) == count)


def test_スリープを止める秒数を設定していなければ利用者の投稿でもcaffeinateを起動しない(
    socket_path, caffeinate
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web) as bridge:
            session, channel = await connect_claude(web, socket_path)
            await bridge.handle_slack(message("テストを直して", channel))
            await eventually(lambda: session.notifications(INSTRUCTION))
            running = caffeinate.running()
            await session.stop()
        return running

    assert asyncio.run(scenario()) == []


def test_スリープを止める秒数を設定していれば利用者の投稿でアイドルでのスリープをその秒数だけ止めるcaffeinateを起動する(
    socket_path, caffeinate
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web, KEEPING_AWAKE) as bridge:
            session, channel = await connect_claude(web, socket_path)
            await launched(caffeinate, 1)
            await bridge.handle_slack(message("テストを直して", channel))
            await launched(caffeinate, 2)
            arguments = caffeinate.arguments()
            await session.stop()
        return arguments

    assert IDLE_SLEEP_PREVENTED_FOR_1800_SECONDS in asyncio.run(scenario())[-1]


def test_スリープを止める秒数を設定していれば利用者のボタン操作でアイドルでのスリープをその秒数だけ止めるcaffeinateを起動する(
    socket_path, caffeinate
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web, KEEPING_AWAKE) as bridge:
            session, channel = await connect_claude(web, socket_path)
            await launched(caffeinate, 1)
            session.request_permission("r1", "Bash", "ls")
            post = await next_post(web, channel, 0)
            await launched(caffeinate, 2)
            await bridge.handle_slack(
                action(buttons(post)["allow"], "allow", post["ts"], channel)
            )
            await launched(caffeinate, 3)
            arguments = caffeinate.arguments()
            await session.stop()
        return arguments

    assert IDLE_SLEEP_PREVENTED_FOR_1800_SECONDS in asyncio.run(scenario())[-1]


def test_スリープを止める秒数を設定していればブリッジが最終本文を投稿したときもアイドルでのスリープをその秒数だけ止めるcaffeinateを起動する(
    socket_path, caffeinate
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web, KEEPING_AWAKE):
            session, _ = await connect_claude(web, socket_path)
            await launched(caffeinate, 1)
            await stop(
                session.id, {"last_assistant_message": "直しました"}, socket_path
            )
            await launched(caffeinate, 2)
            arguments = caffeinate.arguments()
            await session.stop()
        return arguments

    assert IDLE_SLEEP_PREVENTED_FOR_1800_SECONDS in asyncio.run(scenario())[-1]


def test_caffeinateにはブリッジのプロセスが終わったら秒数が残っていても終わるよう指定する(
    socket_path, caffeinate
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web, KEEPING_AWAKE):
            session, _ = await connect_claude(web, socket_path)
            await launched(caffeinate, 1)
            arguments = caffeinate.arguments()[0].split()
            await session.stop()
        return arguments

    arguments = asyncio.run(scenario())

    assert arguments[arguments.index("-w") + 1] == str(os.getpid())


@pytest.mark.parametrize(
    "rejected",
    [
        lambda channel, post: message("テストを直して", channel, user="U2"),
        lambda channel, post: message("テストを直して", "C999"),
        lambda channel, post: action(
            buttons(post)["allow"], "allow", post["ts"], channel, user="U2"
        ),
    ],
    ids=[
        "別の利用者の投稿",
        "セッションのチャンネル以外への投稿",
        "別の利用者のボタン操作",
    ],
)
def test_ブリッジが受け付けない投稿とボタン操作ではcaffeinateを起動し直さない(
    socket_path, caffeinate, rejected
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web, KEEPING_AWAKE) as bridge:
            session, channel = await connect_claude(web, socket_path)
            await launched(caffeinate, 1)
            session.request_permission("r1", "Bash", "ls")
            post = await next_post(web, channel, 0)
            await launched(caffeinate, 2)
            before = caffeinate.running()
            await bridge.handle_slack(rejected(channel, post))
            after = caffeinate.running()
            await session.stop()
        return before, after

    before, after = asyncio.run(scenario())

    assert len(before) == 1
    assert after == before


def test_次のやりとりで起動したcaffeinateが前のcaffeinateに代わり動いているのは常に1つだけである(
    socket_path, caffeinate
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web, KEEPING_AWAKE) as bridge:
            session, channel = await connect_claude(web, socket_path)
            await launched(caffeinate, 1)
            first = caffeinate.running()
            await bridge.handle_slack(message("テストを直して", channel))
            await launched(caffeinate, 2)
            second = caffeinate.running()
            await session.stop()
        return first, second

    first, second = asyncio.run(scenario())

    assert len(first) == len(second) == 1
    assert first != second


def test_ブリッジを止めるとセッションの終わりの投稿のあとでcaffeinateも止める(
    socket_path, caffeinate
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web, KEEPING_AWAKE):
            session, _ = await connect_claude(web, socket_path)
            await launched(caffeinate, 1)
            before = caffeinate.running()
        await session.stop()
        return before, caffeinate.running()

    before, after = asyncio.run(scenario())

    assert len(before) == 1
    assert after == []


def missing(directory) -> None:
    pass


def not_executable(directory) -> None:
    (directory / "caffeinate").write_text("#!/bin/sh\n")
    (directory / "caffeinate").chmod(0o644)


@pytest.mark.parametrize(
    "prepare",
    [missing, not_executable],
    ids=["caffeinateが無い", "caffeinateに実行の権限が無い"],
)
def test_caffeinateを起動できなくても利用者の投稿は指示としてClaudeCodeに届く(
    socket_path, tmp_path, monkeypatch, prepare
):
    prepare(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))

    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web, KEEPING_AWAKE) as bridge:
            session, channel = await connect_claude(web, socket_path)
            await bridge.handle_slack(message("テストを直して", channel))
            await eventually(lambda: session.notifications(INSTRUCTION))
            await session.stop()
        return session

    session = asyncio.run(scenario())

    assert session.notifications(INSTRUCTION) == [
        {"content": "テストを直して", "meta": {}}
    ]


def test_新しいcaffeinateを起動できないときは前のcaffeinateを止めずに利用者の投稿を指示として届ける(
    socket_path, caffeinate, tmp_path, monkeypatch
):
    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web, KEEPING_AWAKE) as bridge:
            session, channel = await connect_claude(web, socket_path)
            await launched(caffeinate, 1)
            before = caffeinate.running()
            path = os.environ["PATH"]
            not_executable(tmp_path)
            # PATH に残すと、実行できない偽物を飛ばして本物の caffeinate を起動する
            monkeypatch.setenv("PATH", str(tmp_path))
            await bridge.handle_slack(message("テストを直して", channel))
            await eventually(lambda: session.notifications(INSTRUCTION))
            monkeypatch.setenv("PATH", path)
            after = caffeinate.running()
            await session.stop()
        return session, before, after

    session, before, after = asyncio.run(scenario())

    assert session.notifications(INSTRUCTION) == [
        {"content": "テストを直して", "meta": {}}
    ]
    assert len(before) == 1
    assert after == before


def test_スリープを止める秒数を設定していてcaffeinateが見つからなければ起動時に1度だけ知らせる(
    socket_path, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("PATH", str(tmp_path))

    async def scenario():
        web = FakeWeb()
        async with running_bridge(socket_path, web, KEEPING_AWAKE) as bridge:
            session, channel = await connect_claude(web, socket_path)
            await bridge.handle_slack(message("テストを直して", channel))
            await eventually(lambda: session.notifications(INSTRUCTION))
            await session.stop()

    asyncio.run(scenario())

    assert capsys.readouterr().out.count("caffeinate が見つからない") == 1


def test_スリープを止める秒数を設定していなければcaffeinateが見つからなくても起動時に知らせない(
    socket_path, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("PATH", str(tmp_path))

    async def scenario():
        async with running_bridge(socket_path, FakeWeb()):
            pass

    asyncio.run(scenario())

    assert "caffeinate" not in capsys.readouterr().out
