import stat

import pytest

from cctalk import config, init
from cctalk.config import Config, load_config

ANSWERS = {
    "Bot User OAuth Token": "xoxb-1-abc",
    "App-Level Token": "xapp-1-A1-def",
    "ワークスペース ID": "T0AB12",
    "自分のユーザー ID": "U0CD34",
    "Claude Code の端末で打った入力": "",
    "Slack とやりとりしたあと": "",
}


def answer_with(monkeypatch, *replies_by_label):
    """案内の文ごとに、決めた入力を順に返す。使い切ったら入力の打ち切り（EOF）にする。"""
    replies = {label: list(values) for label, values in replies_by_label}

    def read(prompt: str) -> str:
        label = next(label for label in replies if prompt.startswith(label))
        if not replies[label]:
            raise EOFError
        return replies[label].pop(0)

    monkeypatch.setattr(init.getpass, "getpass", read)
    monkeypatch.setattr("builtins.input", read)


def test_initは入力した4つの値でブリッジが読める設定ファイルを0600で作る(
    home, monkeypatch, capsys
):
    answer_with(monkeypatch, *((label, [value]) for label, value in ANSWERS.items()))

    init.init_main()

    path = config.config_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_config(path) == Config(
        "xoxb-1-abc", "xapp-1-A1-def", "T0AB12", "U0CD34"
    )
    assert "xoxb" not in capsys.readouterr().out


def test_initは形の合わない値を受け付けず同じ項目を聞き直す(home, monkeypatch, capsys):
    replies = {label: [value] for label, value in ANSWERS.items()}
    replies["Bot User OAuth Token"] = ["xapp-1-A1-def", " xoxb-1-abc\n"]
    replies["ワークスペース ID"] = ["U0CD34", "T0AB12"]
    answer_with(monkeypatch, *replies.items())

    init.init_main()

    loaded = load_config(config.config_path())
    assert (loaded.slack_bot_token, loaded.team_id) == ("xoxb-1-abc", "T0AB12")
    assert capsys.readouterr().out.count("形が合いません") == 2


def test_initは設定ファイルがすでにあれば何も聞かず上書きしない(home, monkeypatch):
    path = config.config_path()
    path.write_text("既存の内容")
    answer_with(monkeypatch)

    with pytest.raises(SystemExit, match="すでにあります"):
        init.init_main()

    assert path.read_text() == "既存の内容"


def test_initは入力の途中で打ち切られたら設定ファイルを作らない(home, monkeypatch):
    answer_with(
        monkeypatch, ("Bot User OAuth Token", ["xoxb-1-abc"]), ("App-Level", [])
    )

    with pytest.raises(SystemExit, match="中止しました"):
        init.init_main()

    assert not config.config_path().exists()


@pytest.mark.parametrize(
    ("replies", "posts"),
    [(["y"], True), ([" Yes "], True), (["n"], False), ([""], False)],
)
def test_initは端末の入力をSlackに投稿するかを聞きyと答えたときだけ有効にする(
    home, monkeypatch, replies, posts
):
    answers = {**ANSWERS, "Claude Code の端末で打った入力": replies}
    answer_with(
        monkeypatch,
        *((k, v if isinstance(v, list) else [v]) for k, v in answers.items()),
    )

    init.init_main()

    assert config.posts_terminal_input(config.config_path()) is posts


def test_initは端末の入力の投稿にyでもnでもない答えを受け付けず聞き直す(
    home, monkeypatch, capsys
):
    replies = {label: [value] for label, value in ANSWERS.items()}
    replies["Claude Code の端末で打った入力"] = ["はい", "y"]
    answer_with(monkeypatch, *replies.items())

    init.init_main()

    assert config.posts_terminal_input(config.config_path()) is True
    assert capsys.readouterr().out.count("y か n で答えてください") == 1


@pytest.mark.parametrize(("replies", "seconds"), [(["1800"], 1800), ([""], 0)])
def test_initはSlackとやりとりしたあとMacのスリープを止める秒数を聞き空なら0にする(
    home, monkeypatch, replies, seconds
):
    replies_by_label = {label: [value] for label, value in ANSWERS.items()}
    replies_by_label["Slack とやりとりしたあと"] = replies
    answer_with(monkeypatch, *replies_by_label.items())

    init.init_main()

    assert load_config(config.config_path()).keep_awake_seconds == seconds


def test_initはスリープを止める秒数に0以上の整数でない答えを受け付けず聞き直す(
    home, monkeypatch, capsys
):
    replies = {label: [value] for label, value in ANSWERS.items()}
    replies["Slack とやりとりしたあと"] = ["30分", "-5", "1800"]
    answer_with(monkeypatch, *replies.items())

    init.init_main()

    assert load_config(config.config_path()).keep_awake_seconds == 1800
    assert capsys.readouterr().out.count("形が合いません") == 2
