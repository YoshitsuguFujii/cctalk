import asyncio

import pytest
from helpers import CONFIG, FakeWeb

from cctalk.claude_side import answerable_from_slack
from cctalk.codex_side import command_body, file_change_body
from cctalk.slack import Slack

COMMAND = {
    "threadId": "t",
    "itemId": "i",
    "kind": "command",
    "command": "ls",
    "cwd": "/w",
}
CHANGE = {"path": "/w/a.txt", "kind": {"type": "add"}, "diff": "one\n"}


@pytest.mark.parametrize(
    "preview",
    [
        '{ "command": "echo \u202eevil" }',
        '{ "command": "cat /etc/pass\u200bwd" }',
        '{ "command": "echo a\rb" }',
        '{ "command": "echo \ufe0f" }',
        '{ "command": "echo ·quoted·" }',
    ],
)
def test_見た目と中身がずれる文字を含むBashの承認はSlackから答えられない(preview):
    assert not answerable_from_slack("Bash", preview)


def test_改行とタブを含むBashの承認はSlackから答えられる():
    assert answerable_from_slack("Bash", '{ "command": "a\n\tb" }')


@pytest.mark.parametrize(
    "extra",
    [
        {"networkApprovalContext": {"host": "example.com"}},
        {"additionalPermissions": {"fileSystem": {}}},
        {"someFutureField": True},
        {"availableDecisions": ["decline"]},
        {"command": "echo \u202eevil"},
        {"command": "`id`"},
    ],
)
def test_知らない項目や見た目がずれる文字を含むCodexのコマンド承認はボタンを出せない(
    extra,
):
    assert command_body({**COMMAND, **extra}) is None


def test_知っている項目だけのCodexのコマンド承認は作業ディレクトリとコマンドを出す():
    known = {"environmentId": "local", "someFutureField": None, "startedAtMs": 1}

    assert command_body({**COMMAND, **known}) == "cwd: /w\nls"


@pytest.mark.parametrize(
    "change",
    [
        {**CHANGE, "mode": "0777"},
        {**CHANGE, "kind": {"type": "add", "executable": True}},
        {**CHANGE, "diff": "a\u2066b\n"},
    ],
)
def test_知らない項目や見た目がずれる文字を含むCodexのファイル変更はボタンを出せない(
    change,
):
    assert file_change_body({"threadId": "t", "itemId": "i"}, [change]) is None


def test_Slackへの投稿ではリンクのプレビューを取りに行かせない():
    web = FakeWeb()
    slack = Slack(web, "U1")

    asyncio.run(slack.post("C1", "https://example.com/a"))
    asyncio.run(slack.post_final("C1", "https://example.com/b"))

    assert [(p["unfurl_links"], p["unfurl_media"]) for p in web.posts] == [
        (False, False),
        (False, False),
    ]


def test_設定の表示にトークンが出ない():
    assert "xoxb-dummy" not in repr(CONFIG)
    assert "xapp-dummy" not in repr(CONFIG)
