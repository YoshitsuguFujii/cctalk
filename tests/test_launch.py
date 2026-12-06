import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from cctalk import config
from cctalk.__main__ import main

FAKE_CLAUDE = """#!/bin/sh
printf '%s\\n' "$@" > "$RECORD/argv"
printf '%s' "$CCTALK_SESSION" > "$RECORD/session_env"
cp "$2" "$RECORD/mcp.json"
cp "$4" "$RECORD/settings.json"
[ -d "$(dirname "$4")/inbox" ] && touch "$RECORD/inbox_exists"
exit 3
"""


@pytest.fixture
def record(home, tmp_path, monkeypatch):
    """実物の claude の代わりに、受け取った引数と設定ファイルを記録して終わる偽物を PATH の先頭に置く。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text(FAKE_CLAUDE)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("RECORD", str(tmp_path))
    return tmp_path


def launch(*args):
    with pytest.raises(SystemExit) as exited:
        main(["claude", *args])
    return exited.value.code


def test_cctalk_claudeはセッション専用の設定ファイルとchannelを指定し利用者の引数を後ろに付けてclaudeを起動する(
    record,
):
    launch("--resume", "abc")

    argv = (record / "argv").read_text().splitlines()
    session_id = argv[1].split("/")[-2]
    assert re.fullmatch(r"[0-9a-f]{8}", session_id)
    assert argv[0] == "--mcp-config"
    assert argv[2] == "--settings"
    assert argv[4:] == [
        "--dangerously-load-development-channels",
        "server:cctalk",
        "--resume",
        "abc",
    ]
    assert argv[1].endswith(f"/.cctalk/run/{session_id}/mcp.json")
    assert argv[3].endswith(f"/.cctalk/run/{session_id}/settings.json")


def test_cctalk_claudeはセッションの中のコマンドが読めるようセッションのIDを環境変数で渡す(
    record,
):
    launch()

    session_id = (record / "argv").read_text().splitlines()[1].split("/")[-2]
    assert (record / "session_env").read_text() == session_id


def test_mcp_jsonにはそのセッションのchannelだけを登録する(record):
    launch()

    session_id = (record / "argv").read_text().splitlines()[1].split("/")[-2]
    mcp = json.loads((record / "mcp.json").read_text())
    assert mcp == {
        "mcpServers": {
            "cctalk": {
                "command": sys.executable,
                "args": ["-I", "-m", "cctalk", "channel", session_id],
            },
        }
    }


def test_settings_jsonには質問とStopと自動要約のhookだけを足す(record):
    launch()

    session_id = (record / "argv").read_text().splitlines()[1].split("/")[-2]
    hooks = json.loads((record / "settings.json").read_text())["hooks"]
    assert set(hooks) == {"PreToolUse", "Stop", "PreCompact"}
    [ask_entry] = hooks["PreToolUse"]
    assert ask_entry["matcher"] == "AskUserQuestion"
    [ask] = ask_entry["hooks"]
    assert ask["timeout"] == 660
    assert shlex.split(ask["command"]) == [
        sys.executable,
        "-I",
        "-m",
        "cctalk",
        "hook",
        "ask",
        session_id,
    ]
    [stop_entry] = hooks["Stop"]
    [stop] = stop_entry["hooks"]
    assert shlex.split(stop["command"]) == [
        sys.executable,
        "-I",
        "-m",
        "cctalk",
        "hook",
        "stop",
        session_id,
    ]
    [compact_entry] = hooks["PreCompact"]
    assert compact_entry["matcher"] == "auto"
    [compact] = compact_entry["hooks"]
    assert shlex.split(compact["command"]) == [
        sys.executable,
        "-I",
        "-m",
        "cctalk",
        "hook",
        "compact",
        session_id,
    ]


def test_設定ファイルで端末の入力の投稿を有効にしていれば入力のhookも足す(record):
    config.config_path().write_text("post_terminal_input = true\n")

    launch()

    session_id = (record / "argv").read_text().splitlines()[1].split("/")[-2]
    hooks = json.loads((record / "settings.json").read_text())["hooks"]
    [prompt_entry] = hooks["UserPromptSubmit"]
    [prompt] = prompt_entry["hooks"]
    assert shlex.split(prompt["command"]) == [
        sys.executable,
        "-I",
        "-m",
        "cctalk",
        "hook",
        "prompt",
        session_id,
    ]


def test_設定ファイルで端末の入力の投稿を無効にしていれば入力のhookを足さない(record):
    config.config_path().write_text("post_terminal_input = false\n")

    launch()

    hooks = json.loads((record / "settings.json").read_text())["hooks"]
    assert "UserPromptSubmit" not in hooks


@pytest.mark.parametrize("written", [b"post_terminal_input = True\n", b"\xff\xfe"])
def test_設定ファイルをTOMLとして読めなければ入力のhookを足さず読めないことを標準エラーに案内する(
    record, capsys, written
):
    config.config_path().write_bytes(written)

    launch()

    hooks = json.loads((record / "settings.json").read_text())["hooks"]
    assert "UserPromptSubmit" not in hooks
    assert "設定ファイルを読めません" in capsys.readouterr().err


@pytest.mark.parametrize("value", ['"true"', "1"])
def test_端末の入力の投稿の設定が真偽値でなければ入力のhookを足さず書き方を標準エラーに案内する(
    record, capsys, value
):
    config.config_path().write_text(f"post_terminal_input = {value}\n")

    launch()

    hooks = json.loads((record / "settings.json").read_text())["hooks"]
    assert "UserPromptSubmit" not in hooks
    shown = capsys.readouterr().err
    assert "引用符を付けずに true か false で" in shown
    assert str(config.config_path()) in shown


def test_画像の受け取り用フォルダを作りそこだけをClaude_Codeが確認なしで読めるようにする(
    record,
):
    launch()

    run_dir = Path((record / "argv").read_text().splitlines()[3]).parent
    settings = json.loads((record / "settings.json").read_text())
    assert settings["permissions"] == {"allow": [f"Read(/{run_dir}/inbox/**)"]}
    assert (record / "inbox_exists").exists()


def status_line(record):
    return json.loads((record / "settings.json").read_text())["statusLine"]


def test_利用者のステータス行はそのコマンドを引き継いで包み表示の設定を保つ(
    record, home, tmp_path, monkeypatch
):
    user = {"type": "command", "command": "bash ~/.claude/status.sh", "padding": 2}
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text(json.dumps({"statusLine": user}))
    monkeypatch.chdir(tmp_path)

    launch()

    session_id = (record / "argv").read_text().splitlines()[1].split("/")[-2]
    wrapped = status_line(record)
    assert shlex.split(wrapped.pop("command")) == [
        sys.executable,
        "-I",
        "-m",
        "cctalk",
        "statusline",
        session_id,
        "bash ~/.claude/status.sh",
    ]
    assert wrapped == {"type": "command", "padding": 2}


def test_プロジェクトのステータス行はホームのものより優先して包む(
    record, home, tmp_path, monkeypatch
):
    for folder, command in ((home, "echo home"), (tmp_path, "echo project")):
        (folder / ".claude").mkdir()
        settings = {"statusLine": {"type": "command", "command": command}}
        (folder / ".claude" / "settings.json").write_text(json.dumps(settings))
    monkeypatch.chdir(tmp_path)

    launch()

    assert shlex.split(status_line(record)["command"])[-1] == "echo project"


def test_ステータス行のコマンドが文字列でない設定でも起動し元のコマンドは引き継がない(
    record, home, tmp_path, monkeypatch
):
    (home / ".claude").mkdir()
    broken = {"statusLine": {"type": "command", "command": ["echo", "x"]}}
    (home / ".claude" / "settings.json").write_text(json.dumps(broken))
    monkeypatch.chdir(tmp_path)

    assert launch() == 3

    session_id = (record / "argv").read_text().splitlines()[1].split("/")[-2]
    assert shlex.split(status_line(record)["command"])[-2:] == [
        "statusline",
        session_id,
    ]


def test_利用者にステータス行が無ければ使用率を受け取るコマンドだけを置く(
    record, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    launch()

    session_id = (record / "argv").read_text().splitlines()[1].split("/")[-2]
    wrapped = status_line(record)
    assert shlex.split(wrapped["command"])[-2:] == ["statusline", session_id]
    assert wrapped["type"] == "command"


def test_claudeが終わるとセッションの設定ファイルを消しclaudeの終了コードで終わる(
    record, home
):
    code = launch()

    assert code == 3
    assert list((home / ".cctalk" / "run").iterdir()) == []


# cctalk codex

CCTALK = [sys.executable, "-I", "-m", "cctalk"]
FAKE_CODEX = f"""#!{sys.executable} -I
import os, signal, socket, sys, time
from pathlib import Path

record = Path(os.environ["RECORD"])
args = sys.argv[1:]
if args[0] == "app-server":
    path = args[2].removeprefix("unix://")
    (record / "server-argv").write_text("\\n".join(args))
    (record / "server-session").write_text(os.environ.get("CCTALK_SESSION", ""))

    def stop(number, frame):
        os.unlink(path)
        (record / "server-stopped").write_text(signal.Signals(number).name)
        sys.exit(0)

    signal.signal(signal.SIGINT, stop)
    time.sleep(0.3)  # 起動してからソケットができるまでの間
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen()
    while True:
        signal.pause()
else:
    path = args[1].removeprefix("unix://")
    (record / "socket-ready").write_text(str(os.path.exists(path)))
    (record / "tui-session").write_text(os.environ.get("CCTALK_SESSION", ""))
    (record / "tui-argv").write_text("\\n".join(args))
    while not (record / "quit").exists():
        time.sleep(0.05)
    sys.exit(3)
"""


@dataclass
class CodexRun:
    process: subprocess.Popen
    bridge: socket.socket
    record: Path
    work: Path

    def accept_register(self) -> tuple[socket.socket, dict]:
        connection, _ = self.bridge.accept()
        connection.settimeout(10)
        with connection.makefile("rb") as stream:
            return connection, json.loads(stream.readline())

    def recorded(self, name: str) -> str:
        path = self.record / name
        deadline = time.monotonic() + 10
        while not path.exists():
            assert time.monotonic() < deadline, f"{name} が記録されませんでした"
            time.sleep(0.05)
        return path.read_text()


@pytest.fixture
def codex_run(home, tmp_path, monkeypatch):
    """実物の codex の代わりに、app-server と TUI のふりをして記録を残す偽物を PATH の先頭に置き、
    ブリッジの代わりに bridge.sock で待ち受けて、cctalk codex を子プロセスで起動する。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "codex"
    fake.write_text(FAKE_CODEX)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("RECORD", str(tmp_path))
    work = tmp_path / "work"
    work.mkdir()
    bridge = socket.socket(socket.AF_UNIX)
    bridge.bind(str(config.bridge_socket()))
    bridge.listen()
    bridge.settimeout(10)
    process = subprocess.Popen(
        [*CCTALK, "codex", "--model", "o3"], cwd=work, stdin=subprocess.DEVNULL
    )
    yield CodexRun(process, bridge, tmp_path, work)
    (tmp_path / "quit").write_text("")
    process.wait(10)
    bridge.close()


def test_cctalk_codexはセッション専用のapp_serverを起動しソケットができてから利用者の引数を付けてTUIを起動する(
    codex_run, home
):
    _, register = codex_run.accept_register()

    session_id = register["id"]
    socket_path = home / ".cctalk" / "codex" / f"{session_id}.sock"
    assert re.fullmatch(r"[0-9a-f]{8}", session_id)
    assert codex_run.recorded("server-argv").splitlines() == [
        "app-server",
        "--listen",
        f"unix://{socket_path}",
    ]
    assert codex_run.recorded("tui-argv").splitlines() == [
        "--remote",
        f"unix://{socket_path}",
        "--model",
        "o3",
    ]
    assert codex_run.recorded("socket-ready") == "True"


def test_cctalk_codexは作業ディレクトリとapp_serverのソケットを添えてブリッジに登録する(
    codex_run, home
):
    _, register = codex_run.accept_register()

    assert register == {
        "type": "register",
        "kind": "codex",
        "id": register["id"],
        "cwd": str(codex_run.work.resolve()),
        "socket": str(home / ".cctalk" / "codex" / f"{register['id']}.sock"),
    }


def test_cctalk_codexはセッションのIDをapp_serverとTUIの両方に環境変数で渡す(codex_run):
    _, register = codex_run.accept_register()

    assert codex_run.recorded("tui-session") == register["id"]
    assert codex_run.recorded("server-session") == register["id"]


def test_cctalk_renameで付けた名前はつなぎ直したときの登録に添える(codex_run):
    first, register = codex_run.accept_register()
    config.save_channel_name(register["id"], "釣り")

    first.close()
    _, again = codex_run.accept_register()

    assert "name" not in register
    assert again == {**register, "name": "釣り"}


def test_ブリッジとの接続が切れるとつなぎ直して登録し直す(codex_run):
    first, register = codex_run.accept_register()
    first.close()

    _, again = codex_run.accept_register()

    assert again == register


def test_cctalk_codexは画像の受け取り用フォルダを作りTUIが終わると消す(codex_run, home):
    _, register = codex_run.accept_register()
    codex_run.recorded("tui-argv")
    inbox = home / ".cctalk" / "run" / register["id"] / "inbox"
    existed = inbox.is_dir()

    (codex_run.record / "quit").write_text("")
    codex_run.process.wait(10)

    assert existed
    assert not inbox.parent.exists()


def test_TUIが終わるとapp_serverを終了させソケットを消しTUIの終了コードで終わる(
    codex_run,
):
    _, register = codex_run.accept_register()
    codex_run.recorded("tui-argv")

    (codex_run.record / "quit").write_text("")

    assert codex_run.process.wait(10) == 3
    assert codex_run.recorded("server-stopped") == "SIGINT"
    assert not Path(register["socket"]).exists()


@pytest.mark.parametrize("number", [signal.SIGHUP, signal.SIGTERM, signal.SIGINT])
def test_cctalk_codexがシグナルを受けるとapp_serverを終了させソケットを消す(
    codex_run, number
):
    _, register = codex_run.accept_register()
    codex_run.recorded("tui-argv")

    os.kill(codex_run.process.pid, number)

    assert codex_run.process.wait(10) == 128 + number
    assert codex_run.recorded("server-stopped") == "SIGINT"
    assert not Path(register["socket"]).exists()
