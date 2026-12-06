import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest
from helpers import (
    MENTION,
    FakeAppServer,
    FakeWeb,
    action,
    buttons,
    eventually,
    eyes,
    image_post,
    message,
    register_codex,
    running_bridge,
    shown_text,
)

from cctalk import config, slack
from cctalk.claude_side import PREVIEW_LIMIT, encode_line

RESTART = f"{MENTION}`cctalk codex` を起動し直してください"
SWITCHED = (
    f"{MENTION}TUI でスレッドが切り替わりました。`cctalk codex` を起動し直してください"
)
FENCE_POST = f"{MENTION}区切り"
NO_TARGET = "操作対象のスレッドがないため、指示を送れません"
COMMAND_APPROVAL = "item/commandExecution/requestApproval"
FILE_APPROVAL = "item/fileChange/requestApproval"
QUESTION = "item/tool/requestUserInput"


def thread(thread_id, ephemeral=False, parent=None, source="user") -> dict:
    return {
        "id": thread_id,
        "ephemeral": ephemeral,
        "parentThreadId": parent,
        "threadSource": source,
    }


USER = thread("t-user")
OTHER_USER = thread("t-user-2")
TITLE = thread("t-title", ephemeral=True, source="thread_title")
SUBAGENT = thread("t-sub", parent="t-user", source="subagent")
COLOR = {
    "id": "color",
    "header": "色",
    "question": "色は？",
    "isOther": True,
    "isSecret": False,
    "options": [
        {"label": "赤", "description": "r"},
        {"label": "青", "description": "b"},
    ],
}
NOTE = {
    "id": "note",
    "header": "補足",
    "question": "ほかに伝えることは？",
    "isOther": True,
    "isSecret": False,
    "options": None,
}


@dataclass
class Scene:
    bridge: object
    server: FakeAppServer
    web: FakeWeb
    channel: str
    writer: asyncio.StreamWriter
    final: list[dict] | None = None

    def posts(self) -> list[dict]:
        """場面を閉じたあとは、閉じる直前の投稿（終了の投稿を含まない）を返す。"""
        if self.final is not None:
            return self.final
        return self.web.session_posts(self.channel)

    def texts(self) -> list[str]:
        return [p["text"] for p in self.posts()]

    async def reply(self, text: str) -> dict:
        post = message(text, self.channel)
        await self.bridge.handle_slack(post)
        return post

    async def press(self, post: dict, choice: str) -> None:
        await self.bridge.handle_slack(
            action(buttons(post)[choice], choice, post["ts"], self.channel)
        )

    async def next_post(self, after: int) -> dict:
        return await eventually(
            lambda: self.posts()[after] if len(self.posts()) > after else None
        )

    async def first_post(self, *steps) -> dict:
        """steps（要求は (method, params, id)、通知は (method, params)）を順に送り、最初の投稿を返す。"""
        for step in steps:
            await self.server.send(*step)
        return await self.next_post(0)

    async def flush(self) -> None:
        """app-server からのメッセージは届いた順に処理するので、区切りの本文が出れば、それより前の分は処理済み。"""
        count = self.texts().count(FENCE_POST)
        await self.server.send("item/completed", final_item("t-user", "区切り"))
        await eventually(lambda: self.texts().count(FENCE_POST) > count)


@asynccontextmanager
async def codex_scene(
    socket_path, threads=(USER,), loaded=None, resume_failures=0, attached=True
):
    """attached: 接続時に対象が決まる場面なら、対象への thread/resume まで待つ。"""
    web = FakeWeb()
    app_socket = socket_path.parent / "codex" / "cd34ef56.sock"
    app_socket.parent.mkdir(exist_ok=True)
    async with (
        FakeAppServer(app_socket, threads, loaded) as server,
        running_bridge(socket_path, web) as bridge,
    ):
        server.resume_failures = resume_failures
        writer, channel = await register_codex(web, socket_path, app_socket)
        await eventually(
            lambda: (
                server.requests("thread/loaded/list")
                and len(server.requests("thread/read")) == len(server.loaded)
            )
        )
        if attached:
            await eventually(lambda: server.requests("thread/resume"))
        scene = Scene(bridge, server, web, channel, writer)
        yield scene
        scene.final = scene.posts()
        writer.close()


def final_item(thread_id: str, text: str, phase="final_answer") -> dict:
    item = {"type": "agentMessage", "id": "m1", "text": text, "phase": phase}
    return {"threadId": thread_id, "turnId": "turn1", "item": item}


def command_request(thread_id="t-user", command="ls -la", cwd="/work/cx", **extra):
    return {
        "threadId": thread_id,
        "turnId": "turn1",
        "itemId": "exec-1",
        "kind": "command",
        "command": command,
        "cwd": cwd,
        **extra,
    }


def file_change_item(changes: list, item_id="patch-1") -> dict:
    item = {"type": "fileChange", "id": item_id, "changes": changes}
    return {"threadId": "t-user", "turnId": "turn1", "item": item}


def file_request(item_id="patch-1", grant_root=None) -> dict:
    return {
        "threadId": "t-user",
        "turnId": "turn1",
        "itemId": item_id,
        "reason": None,
        "grantRoot": grant_root,
    }


def question_request(questions: list, thread_id="t-user") -> dict:
    return {
        "threadId": thread_id,
        "turnId": "turn1",
        "itemId": "call-1",
        "questions": questions,
        "isBlocking": True,
    }


# 操作対象のスレッド


def test_接続時に利用者のスレッドが1つならそれだけを対象にし裏のスレッドとサブエージェントのスレッドは対象にしない(
    socket_path,
):
    async def scenario():
        threads = (TITLE, SUBAGENT, USER)
        async with codex_scene(socket_path, threads=threads) as scene:
            await scene.reply("テストを直して")
            await eventually(lambda: scene.server.requests("turn/start"))
        return scene.server

    server = asyncio.run(scenario())

    assert server.requests("thread/resume") == [
        {"threadId": "t-user", "excludeTurns": True}
    ]
    assert [p["threadId"] for p in server.requests("turn/start")] == ["t-user"]


@pytest.mark.parametrize(
    "candidate",
    [
        thread("t-x", ephemeral=True),
        thread("t-x", parent="t-user"),
        thread("t-x", source="subagent"),
    ],
    ids=["ephemeral", "親を持つ", "起点が利用者でない"],
)
def test_利用者のスレッドの条件を1つでも欠くスレッドは対象にせず指示を送らない(
    socket_path, candidate
):
    async def scenario():
        threads = (candidate,)
        async with codex_scene(socket_path, threads=threads, attached=False) as scene:
            await scene.reply("テストを直して")
            await eventually(lambda: NO_TARGET in scene.texts())
        return scene.server

    server = asyncio.run(scenario())

    assert server.requests("thread/resume") == []
    assert server.requests("turn/start") == []


def test_接続時に利用者のスレッドが2つ以上なら対象を決めず起動し直しを促し何も中継しない(
    socket_path,
):
    async def scenario():
        threads = (USER, OTHER_USER)
        async with codex_scene(socket_path, threads=threads, attached=False) as scene:
            await eventually(lambda: RESTART in scene.texts())
            await scene.server.send("item/completed", final_item("t-user", "本文"))
            await scene.server.send(QUESTION, question_request([COLOR]), request_id=1)
            await scene.reply("テストを直して")
            await eventually(lambda: NO_TARGET in scene.texts())
            await asyncio.sleep(0.2)
        return scene

    scene = asyncio.run(scenario())

    assert scene.texts() == [RESTART, NO_TARGET]
    assert scene.server.requests("thread/resume") == []
    assert scene.server.requests("turn/start") == []
    assert scene.server.responses() == []


def test_接続時に利用者のスレッドがなければ最初にthread_startedで届いた利用者のスレッドを対象にする(
    socket_path,
):
    async def scenario():
        async with codex_scene(socket_path, threads=(), attached=False) as scene:
            for started in (TITLE, SUBAGENT, USER):
                await scene.server.send("thread/started", {"thread": started})
            await eventually(lambda: scene.server.requests("thread/resume"))
            await scene.reply("テストを直して")
            await eventually(lambda: scene.server.requests("turn/start"))
        return scene.server

    server = asyncio.run(scenario())

    assert server.requests("thread/resume") == [
        {"threadId": "t-user", "excludeTurns": True}
    ]
    assert [p["threadId"] for p in server.requests("turn/start")] == ["t-user"]


async def switch_by_started(scene):
    await scene.server.send("thread/started", {"thread": OTHER_USER})


async def switch_by_status(scene):
    """読み込まれていないスレッドを TUI が開き直すと、thread/status/changed だけが届く。"""
    scene.server.threads["t-user-2"] = OTHER_USER
    status = {"threadId": "t-user-2", "status": {"type": "active", "activeFlags": []}}
    await scene.server.send("thread/status/changed", status)


@pytest.mark.parametrize("switch", [switch_by_started, switch_by_status])
def test_別の利用者のスレッドが現れたら対象を外し保留を失効させ以後は何も中継しない(
    socket_path, switch
):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            approval = await scene.first_post((COMMAND_APPROVAL, command_request(), 7))
            await switch(scene)
            await eventually(lambda: SWITCHED in scene.texts())
            await scene.press(approval, "allow")
            await scene.server.send(COMMAND_APPROVAL, command_request(), request_id=8)
            await scene.server.send(QUESTION, question_request([COLOR]), request_id=9)
            await scene.server.send("item/completed", final_item("t-user", "本文"))
            other = final_item("t-user-2", "別の本文")
            await scene.server.send("item/completed", other)
            await scene.reply("テストを直して")
            await eventually(lambda: NO_TARGET in scene.texts())
            await asyncio.sleep(0.2)
        return scene, approval

    scene, approval = asyncio.run(scenario())

    assert scene.web.updated_text(approval["ts"]) == "失効しました"
    assert scene.texts()[1:] == [SWITCHED, NO_TARGET]
    assert scene.server.responses() == []
    assert scene.server.requests("turn/start") == []


def test_対象でないスレッドの承認の要求には応答せず内容もボタンも出さずに端末での対応を促す(
    socket_path,
):
    async def scenario():
        async with codex_scene(socket_path, threads=(USER, SUBAGENT)) as scene:
            request = command_request("t-sub", command="rm -rf build")
            await scene.server.send(COMMAND_APPROVAL, request, request_id=3)
            other_file = {**file_request(), "threadId": "t-sub"}
            await scene.server.send(FILE_APPROVAL, other_file, request_id=4)
            await scene.flush()
        return scene

    scene = asyncio.run(scenario())

    assert scene.texts() == [
        f"{MENTION}コマンド実行の承認は端末で対応してください",
        f"{MENTION}ファイル変更の承認は端末で対応してください",
        FENCE_POST,
    ]
    assert all(buttons(p) == {} for p in scene.posts())
    assert "rm -rf build" not in str(scene.posts())
    assert scene.server.responses() == []


def test_対象でないスレッドの本文と質問はSlackに出さず質問に応答もしない(socket_path):
    async def scenario():
        async with codex_scene(socket_path, threads=(USER, SUBAGENT)) as scene:
            await scene.server.send("item/completed", final_item("t-sub", "サブの本文"))
            question = question_request([COLOR], "t-sub")
            await scene.server.send(QUESTION, question, request_id=5)
            await scene.flush()
        return scene

    scene = asyncio.run(scenario())

    assert scene.texts() == [FENCE_POST]
    assert scene.server.responses() == []


def test_最初のターンの前でthread_resumeに失敗しても対象がactiveになれば再試行する(
    socket_path,
):
    async def scenario():
        async with codex_scene(socket_path, resume_failures=1) as scene:
            idle = {"threadId": "t-user", "status": {"type": "idle"}}
            await scene.server.send("thread/status/changed", idle)
            await scene.flush()
            resumes_while_idle = len(scene.server.requests("thread/resume"))
            active = {"threadId": "t-user", "status": {"type": "active"}}
            await scene.server.send("thread/status/changed", active)
            await scene.server.send("thread/status/changed", active)
            await scene.flush()
        return scene.server, resumes_while_idle

    server, resumes_while_idle = asyncio.run(scenario())

    assert resumes_while_idle == 1
    assert (
        server.requests("thread/resume")
        == [{"threadId": "t-user", "excludeTurns": True}] * 2
    )


# 指示と本文


def test_チャンネルへの投稿は対象のスレッドへthreadIdとinputだけのturn_startとして届く(
    socket_path,
):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            await scene.reply("テストを直して &amp; 実行")
            await eventually(lambda: scene.server.requests("turn/start"))
        return scene.server

    server = asyncio.run(scenario())

    assert server.requests("turn/start") == [
        {
            "threadId": "t-user",
            "input": [{"type": "text", "text": "テストを直して & 実行"}],
        }
    ]


def test_turn_startがエラーを返すとその文面をメンションなしでチャンネルに投稿する(
    socket_path,
):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            scene.server.turn_error = "thread not found"
            await scene.reply("テストを直して")
            post = await scene.next_post(0)
        return post

    post = asyncio.run(scenario())

    assert post["text"] == "指示を送れませんでした: thread not found"


def test_対象のスレッドの最終本文だけを投稿し途中の発言は投稿しない(socket_path):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            commentary = final_item("t-user", "途中経過", phase="commentary")
            await scene.server.send("item/completed", commentary)
            done = final_item("t-user", "終わりました")
            await scene.server.send("item/completed", done)
            await scene.flush()
        return scene

    scene = asyncio.run(scenario())

    assert scene.texts() == [f"{MENTION}終わりました", FENCE_POST]


# 承認


async def approval_post(socket_path, *steps) -> dict:
    async with codex_scene(socket_path) as scene:
        return await scene.first_post(*steps)


def test_コマンド実行の承認は作業ディレクトリとコマンドの全文をボタン付きで出す(
    socket_path,
):
    request = command_request(command="/bin/zsh -lc 'rm *.txt && echo <ok>'")

    post = asyncio.run(approval_post(socket_path, (COMMAND_APPROVAL, request, 1)))

    assert post["text"] == f"{MENTION}コマンド実行を許可しますか"
    assert (
        "```cwd: /work/cx\n/bin/zsh -lc 'rm *.txt &amp;&amp; echo &lt;ok&gt;'```"
        in shown_text(post)
    )
    assert set(buttons(post)) == {"allow", "deny"}


@pytest.mark.parametrize(
    ("choice", "decision"), [("allow", "accept"), ("deny", "decline")]
)
def test_承認のボタンを押すとその要求IDにacceptかdeclineだけを1回返す(
    socket_path, choice, decision
):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            post = await scene.first_post((COMMAND_APPROVAL, command_request(), 0))
            await scene.press(post, choice)
            await scene.press(post, choice)
            await eventually(lambda: scene.server.responses())
            await scene.flush()
        return scene, post

    scene, post = asyncio.run(scenario())

    assert scene.server.responses() == [{"id": 0, "result": {"decision": decision}}]
    assert scene.web.updated_text(post["ts"]) == "失効しました"


@pytest.mark.parametrize(
    ("command", "shows_buttons"),
    [
        ("a" * (PREVIEW_LIMIT - 14), True),
        ("a" * (PREVIEW_LIMIT - 13), False),
        ("echo ```x```", False),
    ],
    ids=[
        "表示がちょうど上限の長さ",
        "表示が上限を1文字超える",
        "コードブロックの区切りを含む",
    ],
)
def test_コマンドの表示が上限を超えるかコードブロックの区切りを含むとボタンを出さない(
    socket_path, command, shows_buttons
):
    # 表示は「cwd: /work/cx」の行（13文字）、改行、コマンド
    request = command_request(command=command)

    post = asyncio.run(approval_post(socket_path, (COMMAND_APPROVAL, request, 1)))

    assert bool(buttons(post)) is shows_buttons
    if not shows_buttons:
        assert post["text"] == f"{MENTION}コマンド実行の承認は端末で対応してください"


@pytest.mark.parametrize(
    "extra",
    [
        {"kind": "writeStdin"},
        {"networkApprovalContext": {"host": "example.com", "protocol": "https"}},
        {"additionalPermissions": {"network": {"enabled": True}}},
    ],
    ids=["端末への入力", "ネットワーク", "追加の権限"],
)
def test_コマンドの実行以外を許可させる承認はボタンを出さず端末での対応を促す(
    socket_path, extra
):
    request = command_request(**extra)

    post = asyncio.run(approval_post(socket_path, (COMMAND_APPROVAL, request, 1)))

    assert buttons(post) == {}
    assert post["text"] == f"{MENTION}コマンド実行の承認は端末で対応してください"


ADD = {"path": "/work/cx/a.txt", "kind": {"type": "add"}, "diff": "one\ntwo\n"}
MOVE = {
    "path": "/work/cx/b.txt",
    "kind": {"type": "update", "move_path": "/work/cx/c.txt"},
    "diff": "@@ -1 +1 @@\n-x\n+y\n",
}


def test_ファイル変更の承認は直前に届いた変更の全件のパスと差分の全文をボタン付きで出す(
    socket_path,
):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            post = await scene.first_post(
                ("item/started", file_change_item([ADD, MOVE])),
                (FILE_APPROVAL, file_request(), 2),
            )
            await scene.press(post, "allow")
            await eventually(lambda: scene.server.responses())
        return scene, post

    scene, post = asyncio.run(scenario())

    assert post["text"] == f"{MENTION}ファイル変更を許可しますか"
    assert shown_text(post).endswith(
        "```add /work/cx/a.txt\none\ntwo\n\n"
        "update /work/cx/b.txt -&gt; /work/cx/c.txt\n@@ -1 +1 @@\n-x\n+y\n```"
    )
    assert scene.server.responses() == [{"id": 2, "result": {"decision": "accept"}}]


@pytest.mark.parametrize(
    ("diff_length", "shows_buttons"),
    [(PREVIEW_LIMIT - 19, True), (PREVIEW_LIMIT - 18, False)],
)
def test_ファイル変更の表示が上限を超えるとボタンを出さない(
    socket_path, diff_length, shows_buttons
):
    # 表示は「add /work/cx/a.txt」の行（18文字）、改行、差分
    change = {**ADD, "diff": "x" * diff_length}

    post = asyncio.run(
        approval_post(
            socket_path,
            ("item/started", file_change_item([change])),
            (FILE_APPROVAL, file_request(), 2),
        )
    )

    assert bool(buttons(post)) is shows_buttons


@pytest.mark.parametrize(
    "steps",
    [
        [(FILE_APPROVAL, file_request(), 2)],
        [
            ("item/started", file_change_item([ADD])),
            ("item/completed", file_change_item([ADD])),
            (FILE_APPROVAL, file_request(), 2),
        ],
        [
            ("item/started", file_change_item([ADD], item_id="patch-other")),
            (FILE_APPROVAL, file_request(), 2),
        ],
        [
            ("item/started", file_change_item([ADD])),
            (FILE_APPROVAL, file_request(grant_root="/work"), 2),
        ],
        [
            ("item/started", file_change_item([{**ADD, "diff": "a\n```\nb"}])),
            (FILE_APPROVAL, file_request(), 2),
        ],
        [
            (
                "item/started",
                file_change_item([ADD, {"path": "/x", "kind": ADD["kind"]}]),
            ),
            (FILE_APPROVAL, file_request(), 2),
        ],
    ],
    ids=[
        "差分が届いていない",
        "変更が終わった",
        "別の変更の差分しかない",
        "書き込み先の許可を求める",
        "コードブロックの区切りを含む",
        "差分の無い変更を含む",
    ],
)
def test_差分の全文を見せられないファイル変更の承認はボタンを出さず端末での対応を促す(
    socket_path, steps
):
    post = asyncio.run(approval_post(socket_path, *steps))

    assert buttons(post) == {}
    assert post["text"] == f"{MENTION}ファイル変更の承認は端末で対応してください"


def test_端末で先に答えると承認のメッセージを回答済みに書き換えボタンを押しても何も返さない(
    socket_path,
):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            post = await scene.first_post((COMMAND_APPROVAL, command_request(), 4))
            resolved = {"threadId": "t-user", "requestId": 4}
            await scene.server.send("serverRequest/resolved", resolved)
            await eventually(lambda: scene.web.updated_text(post["ts"]))
            updated = scene.web.updated_text(post["ts"])
            await scene.press(post, "allow")
            await scene.flush()
        return scene, post, updated

    scene, post, updated = asyncio.run(scenario())

    assert updated == "回答済み"
    assert scene.web.updated_text(post["ts"]) == "失効しました"
    assert scene.server.responses() == []


# 質問


def test_質問は1問ずつボタンとanswerの返信で答えCodexの回答の形でまとめて返す(
    socket_path,
):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            first = await scene.first_post(
                (QUESTION, question_request([COLOR, NOTE]), 5)
            )
            await scene.press(first, "option_1")
            second = await scene.next_post(1)
            await scene.reply("answer 2 急ぎません\n明日で大丈夫")
            await eventually(lambda: scene.server.responses())
        return scene, first, second

    scene, first, second = asyncio.run(scenario())

    assert shown_text(first).startswith(f"{MENTION}Q1 [色] 色は？")
    assert shown_text(second).startswith(f"{MENTION}Q2 [補足] ほかに伝えることは？")
    assert buttons(second) == {}
    assert scene.server.responses() == [
        {
            "id": 5,
            "result": {
                "answers": {
                    "color": {"answers": ["青"]},
                    "note": {"answers": ["急ぎません\n明日で大丈夫"]},
                }
            },
        }
    ]
    assert scene.server.requests("turn/start") == []


def test_秘密の入力を求める質問を含むときはSlackに出さず端末で答えるよう促す(
    socket_path,
):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            secret = {
                **NOTE,
                "id": "token",
                "question": "トークンは？",
                "isSecret": True,
            }
            question = question_request([COLOR, secret])
            await scene.server.send(QUESTION, question, request_id=6)
            await scene.flush()
        return scene

    scene = asyncio.run(scenario())

    assert scene.texts() == [f"{MENTION}質問は端末で答えてください", FENCE_POST]
    assert "色は？" not in str(scene.posts())
    assert scene.server.responses() == []


def test_端末で先に答えた質問は回答済みに書き換えanswerの返信は何も送らない(
    socket_path,
):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            post = await scene.first_post((QUESTION, question_request([COLOR]), 6))
            resolved = {"threadId": "t-user", "requestId": 6}
            await scene.server.send("serverRequest/resolved", resolved)
            await eventually(lambda: scene.web.updated_text(post["ts"]))
            await scene.reply("answer 1 赤")
            reply = await scene.next_post(1)
            await scene.flush()
        return scene, post, reply

    scene, post, reply = asyncio.run(scenario())

    assert scene.web.updated_text(post["ts"]) == "回答済み"
    assert reply["text"] == "その番号の質問は保留中ではありません"
    assert scene.server.responses() == []
    assert scene.server.requests("turn/start") == []


def test_承認と質問以外の要求には応答せず端末での対応を促す(socket_path):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            params = {"threadId": "t-user", "turnId": "turn1", "itemId": "x"}
            method = "item/permissions/requestApproval"
            await scene.server.send(method, params, request_id=8)
            await scene.flush()
        return scene

    scene = asyncio.run(scenario())

    assert scene.texts() == [
        f"{MENTION}item/permissions/requestApproval の要求は端末で対応してください",
        FENCE_POST,
    ]
    assert scene.server.responses() == []


# 登録


def test_登録の接続が切れるとapp_serverとの接続を閉じチャンネルをアーカイブし投稿を届けない(
    socket_path,
):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            scene.writer.close()
            await asyncio.wait_for(scene.server.disconnected.wait(), 2)
            await eventually(lambda: scene.web.archived)
            await scene.reply("テストを直して")
            await asyncio.sleep(0.1)
        return scene

    scene = asyncio.run(scenario())

    assert scene.web.archived == [scene.channel]
    assert scene.web.in_channel(scene.channel)[-1]["text"] == "終了しました"
    assert scene.server.requests("turn/start") == []


def test_セッション専用のソケット以外を登録されてもそのapp_serverにつながずチャンネルも作らない(
    socket_path,
):
    async def scenario():
        web = FakeWeb()
        other_socket = socket_path.parent / "other.sock"
        async with (
            FakeAppServer(other_socket, (USER,)) as server,
            running_bridge(socket_path, web),
        ):
            _, writer = await asyncio.open_unix_connection(socket_path)
            register = {
                "type": "register",
                "kind": "codex",
                "id": "cd34ef56",
                "cwd": "/work/cx",
                "socket": str(other_socket),
            }
            writer.write(encode_line(register))
            await writer.drain()
            await asyncio.sleep(0.2)
            writer.close()
        return server, web

    server, web = asyncio.run(scenario())

    assert server.received == []
    assert web.created == []
    assert web.posts == []


# 作業中の表示


def turn_completed(thread_id="t-user", status="completed") -> dict:
    turn = {"id": "turn1", "items": [], "status": status, "error": None}
    return {"threadId": thread_id, "turn": turn}


def test_turn_startが成功した投稿に目のリアクションを付け最終本文ではなくターンの終わりに外す(
    socket_path,
):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            post = await scene.reply("テストを直して")
            await scene.server.send("item/completed", final_item("t-user", "直した"))
            await scene.flush()
            removed_after_text = list(scene.web.removed_reactions)
            await scene.server.send("turn/completed", turn_completed())
            await eventually(lambda: scene.web.removed_reactions)
        return scene, eyes(scene.channel, post), removed_after_text

    scene, expected, removed_after_text = asyncio.run(scenario())

    assert scene.web.added_reactions == [expected]
    assert removed_after_text == []
    assert scene.web.removed_reactions == [expected]


@pytest.mark.parametrize("status", ["interrupted", "failed"])
def test_中断や失敗で終わったターンでもリアクションを外す(socket_path, status):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            post = await scene.reply("テストを直して")
            await scene.server.send("turn/completed", turn_completed(status=status))
            await eventually(lambda: scene.web.removed_reactions)
        return scene, eyes(scene.channel, post)

    scene, expected = asyncio.run(scenario())

    assert scene.web.removed_reactions == [expected]


def test_リアクションを付ける要求がSlackから返る前にターンが終わっても付いたあとに外す(
    socket_path,
):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            scene.web.held.add("reactions_add")
            post = message("テストを直して", scene.channel)
            handling = asyncio.create_task(scene.bridge.handle_slack(post))
            await eventually(lambda: scene.server.requests("turn/start"))
            await scene.server.send("item/completed", final_item("t-user", "直した"))
            await scene.server.send("turn/completed", turn_completed())
            await eventually(lambda: scene.texts())
            await asyncio.sleep(0.1)
            scene.web.release()
            await handling
            await eventually(lambda: scene.web.removed_reactions)
        return scene, eyes(scene.channel, post)

    scene, expected = asyncio.run(scenario())

    assert scene.web.added_reactions == [expected]
    assert scene.web.reactions == []


def test_TUIでスレッドが切り替わったら指示の投稿のリアクションを外す(socket_path):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            post = await scene.reply("テストを直して")
            await switch_by_started(scene)
            await eventually(lambda: scene.web.removed_reactions)
        return scene, eyes(scene.channel, post)

    scene, expected = asyncio.run(scenario())

    assert scene.texts() == [SWITCHED]
    assert scene.web.removed_reactions == [expected]


def test_対象でないスレッドのターンの終わりではリアクションを外さない(socket_path):
    async def scenario():
        async with codex_scene(socket_path, threads=(USER, SUBAGENT)) as scene:
            post = await scene.reply("テストを直して")
            await scene.server.send("turn/completed", turn_completed("t-sub"))
            await scene.flush()
            removed_after_other = list(scene.web.removed_reactions)
            await scene.server.send("turn/completed", turn_completed())
            await eventually(lambda: scene.web.removed_reactions)
        return scene, eyes(scene.channel, post), removed_after_other

    scene, expected, removed_after_other = asyncio.run(scenario())

    assert removed_after_other == []
    assert scene.web.removed_reactions == [expected]


def test_turn_startがエラーを返した投稿にはリアクションを付けない(socket_path):
    async def scenario():
        async with codex_scene(socket_path) as scene:
            scene.server.turn_error = "thread not found"
            await scene.reply("テストを直して")
        return scene

    scene = asyncio.run(scenario())

    assert scene.texts() == ["指示を送れませんでした: thread not found"]
    assert scene.web.added_reactions == []


def test_操作対象のスレッドがなく送れなかった投稿にはリアクションを付けない(
    socket_path,
):
    async def scenario():
        threads = (TITLE,)
        async with codex_scene(socket_path, threads=threads, attached=False) as scene:
            await scene.reply("テストを直して")
        return scene

    scene = asyncio.run(scenario())

    assert scene.texts() == [NO_TARGET]
    assert scene.web.added_reactions == []


async def post_image(scene, text: str) -> None:
    """受け取り用フォルダのあるセッションに、画像を添えた投稿を届ける。"""
    config.inbox_dir("cd34ef56").mkdir(parents=True)
    await scene.bridge.handle_slack(image_post(text, scene.channel))


def test_画像を添えた投稿は画像を受け取り用フォルダに置きlocalImageとして文章と一緒に届ける(
    socket_path, monkeypatch
):
    monkeypatch.setattr(slack, "fetch_image", lambda url, token: b"png!")

    async def scenario():
        async with codex_scene(socket_path) as scene:
            await post_image(scene, "この画面を直して")
            [turn] = await eventually(lambda: scene.server.requests("turn/start"))
            [saved] = config.inbox_dir("cd34ef56").iterdir()
            content = saved.read_bytes()
        return turn, saved, content, scene.texts()

    turn, saved, content, texts = asyncio.run(scenario())

    assert (saved.suffix, content) == (".png", b"png!")
    assert turn["input"] == [
        {"type": "text", "text": "この画面を直して"},
        {"type": "localImage", "path": str(saved)},
    ]
    assert texts == []


def test_文章の無い画像だけの投稿は画像だけを届けリアクションを付ける(
    socket_path, monkeypatch
):
    monkeypatch.setattr(slack, "fetch_image", lambda url, token: b"png!")

    async def scenario():
        async with codex_scene(socket_path) as scene:
            await post_image(scene, "")
            [turn] = await eventually(lambda: scene.server.requests("turn/start"))
            [saved] = config.inbox_dir("cd34ef56").iterdir()
            await eventually(lambda: scene.web.added_reactions)
        return turn, saved

    turn, saved = asyncio.run(scenario())

    assert turn["input"] == [{"type": "localImage", "path": str(saved)}]


def test_画像を取りに行けなければチャンネルに知らせて文章だけを届ける(
    socket_path, monkeypatch
):
    monkeypatch.setattr(slack, "fetch_image", lambda url, token: None)

    async def scenario():
        async with codex_scene(socket_path) as scene:
            await post_image(scene, "この画面を直して")
            [turn] = await eventually(lambda: scene.server.requests("turn/start"))
        return turn, scene.texts()

    turn, texts = asyncio.run(scenario())

    assert turn["input"] == [{"type": "text", "text": "この画面を直して"}]
    assert ["files:read" in text for text in texts] == [True]


def test_文章の無い画像だけの投稿で画像を取りに行けなければ指示として送らずリアクションも付けない(
    socket_path, monkeypatch
):
    monkeypatch.setattr(slack, "fetch_image", lambda url, token: None)

    async def scenario():
        async with codex_scene(socket_path) as scene:
            await post_image(scene, "")
            await eventually(scene.texts)
        return scene

    scene = asyncio.run(scenario())

    assert scene.server.requests("turn/start") == []
    assert scene.web.added_reactions == []
