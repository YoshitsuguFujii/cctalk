import asyncio
import re

import pytest
from helpers import CONFIG, PNG, FakeWeb, action, message

from cctalk import slack
from cctalk.slack import (
    IMAGE_LIMIT,
    Action,
    Message,
    OwnerGate,
    Slack,
    channel_name,
)

ACTIVE = {"C1"}


def test_所有者の有効なセッションのチャンネルへの投稿を受け付ける():
    payload = message("hello", "C1")

    admitted = OwnerGate(CONFIG).admit(payload, ACTIVE)

    assert admitted == Message("hello", "C1", payload["event"]["ts"])


def test_スレッド内の返信もチャンネルへの投稿として受け付ける():
    payload = message("hello", "C1", thread_ts="1.000")

    admitted = OwnerGate(CONFIG).admit(payload, ACTIVE)

    assert admitted == Message("hello", "C1", payload["event"]["ts"])


def test_Slackがエスケープした記号を元に戻して受け付ける():
    admitted = OwnerGate(CONFIG).admit(
        message("a &lt; b &amp;&amp; c &gt; d", "C1"), ACTIVE
    )

    assert admitted.text == "a < b && c > d"


@pytest.mark.parametrize("field", ["team_id", "user"])
def test_ワークスペースか利用者が設定値と違う投稿は無視する(field):
    payload = message("hello", "C1", **{field: "OTHER"})

    assert OwnerGate(CONFIG).admit(payload, ACTIVE) is None


@pytest.mark.parametrize("channel", ["C2", "D1"], ids=["別のチャンネル", "DM"])
def test_有効なセッションのチャンネル以外への投稿は無視する(channel):
    assert OwnerGate(CONFIG).admit(message("hello", channel), ACTIVE) is None


@pytest.mark.parametrize(
    "extra",
    [{"subtype": "message_changed"}, {"subtype": "bot_message"}, {"bot_id": "B1"}],
)
def test_編集されたメッセージとbotの投稿は無視する(extra):
    assert OwnerGate(CONFIG).admit(message("hello", "C1", **extra), ACTIVE) is None


def test_同じイベントIDで再配信されたメッセージは無視する():
    gate = OwnerGate(CONFIG)
    payload = message("hello", "C1")

    assert gate.admit(payload, ACTIVE) is not None
    assert gate.admit(payload, ACTIVE) is None


def test_所有者の有効なセッションのチャンネルでのボタン操作を受け付ける():
    admitted = OwnerGate(CONFIG).admit(action("k1", "allow", "5.000", "C1"), ACTIVE)

    assert admitted == Action("k1", "allow", "C1", "5.000")


@pytest.mark.parametrize("field", ["team", "user"])
def test_ワークスペースか利用者が設定値と違うボタン操作は無視する(field):
    payload = action("k1", "allow", "5.000", "C1", **{field: "OTHER"})

    assert OwnerGate(CONFIG).admit(payload, ACTIVE) is None


@pytest.mark.parametrize("channel", ["C2", "D1"], ids=["別のチャンネル", "DM"])
def test_有効なセッションのチャンネル以外でのボタン操作は無視する(channel):
    payload = action("k1", "allow", "5.000", channel)

    assert OwnerGate(CONFIG).admit(payload, ACTIVE) is None


def test_チャンネル名は種類と小文字にして英数字以外をハイフンにしたディレクトリ名と4桁の16進である():
    assert re.fullmatch(
        r"codex-my-app-v2-x-[0-9a-f]{4}", channel_name("codex", "My App_v2.X")
    )


def test_チャンネル名は長いディレクトリ名を切り詰めて80文字に収める():
    name = channel_name("claude", "a" * 100)

    assert len(name) == 80
    assert re.fullmatch(r"claude-a{68}-[0-9a-f]{4}", name)


def test_チャンネル名の乱数は登録ごとに変わる():
    names = {channel_name("claude", "demo") for _ in range(20)}

    assert len(names) > 1


def test_投稿する文字列のアンパサンドと山括弧をエスケープする():
    web = FakeWeb()

    asyncio.run(Slack(web, "U1").post("C1", "<@U999> & <!channel>"))

    assert web.posts[0]["text"] == "&lt;@U999&gt; &amp; &lt;!channel&gt;"
    assert web.posts[0]["channel"] == "C1"
    assert "thread_ts" not in web.posts[0]


def test_メンションはエスケープせず先頭に付け本文はエスケープする():
    web = FakeWeb()

    asyncio.run(Slack(web, "U1").post("C1", "<@U999> & <!channel>", mention=True))

    assert web.posts[0]["text"] == "<@U1> &lt;@U999&gt; &amp; &lt;!channel&gt;"


def test_本文は3500文字ごとに分けて同じチャンネルへ投稿し最初の1通だけにメンションを付ける():
    web = FakeWeb()
    text = "a" * 3500 + "b" * 3500 + "c"

    asyncio.run(Slack(web, "U1").post_final("C1", text))

    assert [p["text"] for p in web.posts] == ["<@U1> " + "a" * 3500, "b" * 3500, "c"]
    assert {p["channel"] for p in web.posts} == {"C1"}


def test_最終本文はMarkdownとして表示するブロックに原文のまま入れメンションは別のブロックに置く():
    web = FakeWeb()

    asyncio.run(Slack(web, "U1").post_final("C1", "## 結果\n| A | B |\n**a < b**"))

    assert web.posts[0]["blocks"] == [
        {"type": "section", "text": {"type": "mrkdwn", "text": "<@U1>"}},
        {"type": "markdown", "text": "## 結果\n| A | B |\n**a < b**"},
    ]


def test_Slackへの投稿が失敗しても例外を出さずに続ける():
    class FailingWeb(FakeWeb):
        def chat_postMessage(self, **kwargs):
            raise RuntimeError("network")

    assert asyncio.run(Slack(FailingWeb(), "U1").post("C1", "x")) is None


def test_画像を添えた投稿は添付の一覧と一緒に受け付ける():
    gate = OwnerGate(CONFIG)
    payload = message("これ直して", "C1", subtype="file_share", files=[PNG])

    assert gate.admit(payload, {"C1"}) == Message(
        "これ直して", "C1", payload["event"]["ts"], (PNG,)
    )


@pytest.mark.parametrize(
    "file",
    [
        {**PNG, "mimetype": "application/pdf"},
        {**PNG, "size": IMAGE_LIMIT + 1},
        {**PNG, "url_private_download": "https://example.com/a.png"},
        {**PNG, "url_private_download": "http://files.slack.com/a.png"},
        {**PNG, "url_private_download": "https://a:b@files.slack.com/a.png"},
        {**PNG, "url_private_download": "https://files.slack.com:8443/a.png"},
        {"mimetype": "image/png", "size": 4},
    ],
    ids=[
        "画像でない",
        "大きすぎる",
        "Slack 以外の場所",
        "https でない",
        "利用者名つきの場所",
        "別のポート",
        "場所が無い",
    ],
)
def test_受け取れない添付は取りに行かずに断る(monkeypatch, file):
    fetched = []
    monkeypatch.setattr(slack, "fetch_image", lambda *a: fetched.append(a))

    assert asyncio.run(Slack(FakeWeb(), "U1").download(file)) is None
    assert fetched == []


def test_画像はbotのトークンを添えてSlackから取りに行く(monkeypatch):
    fetched = []
    monkeypatch.setattr(
        slack, "fetch_image", lambda url, token: fetched.append((url, token)) or b"png!"
    )

    assert asyncio.run(Slack(FakeWeb(), "U1").download(PNG)) == b"png!"
    assert fetched == [(PNG["url_private_download"], "xoxb-dummy")]
