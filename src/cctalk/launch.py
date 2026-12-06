import contextlib
import json
import os
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from cctalk import config
from cctalk.claude_side import RECONNECT_SECONDS, SERVER_NAME, encode_line

ASK_HOOK_TIMEOUT_SECONDS = 660
SOCKET_POLL_SECONDS = 0.05
STOP_SIGNALS = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)


def run_claude(args: list[str]) -> int:
    session_id = secrets.token_hex(4)
    run_dir = config.run_dir(session_id)
    config.ensure_home()
    run_dir.mkdir(mode=0o700, parents=True)
    config.inbox_dir(session_id).mkdir(mode=0o700)
    try:
        mcp, settings = _write_claude_files(run_dir, session_id)
        command = ["claude", "--mcp-config", str(mcp), "--settings", str(settings)]
        command += [
            "--dangerously-load-development-channels",
            f"server:{SERVER_NAME}",
            *args,
        ]
        return _run_foreground(command, _session_env(session_id))
    finally:
        shutil.rmtree(run_dir)


def run_codex(args: list[str]) -> int:
    session_id = secrets.token_hex(4)
    socket_path = config.codex_socket(session_id)
    run_dir = config.run_dir(session_id)
    config.ensure_home()
    socket_path.parent.mkdir(mode=0o700, exist_ok=True)
    run_dir.mkdir(mode=0o700, parents=True)
    config.inbox_dir(session_id).mkdir(mode=0o700)
    for number in STOP_SIGNALS:
        signal.signal(number, _exit_on_signal)
    url = f"unix://{socket_path}"
    # 端末の入力を TUI と取り合わないよう、app-server には標準入力を渡さない
    env = _session_env(session_id)
    # ! で打ったコマンドは app-server が実行するので、app-server にも渡す
    server = subprocess.Popen(
        ["codex", "app-server", "--listen", url], stdin=subprocess.DEVNULL, env=env
    )
    try:
        if not _wait_for_socket(socket_path, server):
            print("cctalk: codex app-server が起動しませんでした", file=sys.stderr)
            return 1
        tui = subprocess.Popen(["codex", "--remote", url, *args], env=env)
        register = _codex_register(session_id, socket_path)
        threading.Thread(target=_keep_registered, args=(register,), daemon=True).start()
        return tui.wait()
    finally:
        _stop_server(server)
        socket_path.unlink(missing_ok=True)
        shutil.rmtree(run_dir)


def _codex_register(session_id: str, socket_path: Path) -> dict:
    return {
        "type": "register",
        "kind": "codex",
        "id": session_id,
        "cwd": os.getcwd(),
        "socket": str(socket_path),
    }


def _session_env(session_id: str) -> dict:
    return {**os.environ, config.SESSION_ENV: session_id}


def _exit_on_signal(number: int, frame) -> None:
    raise SystemExit(128 + number)


def _wait_for_socket(socket_path: Path, server: subprocess.Popen) -> bool:
    while not socket_path.exists():
        if server.poll() is not None:
            return False
        time.sleep(SOCKET_POLL_SECONDS)
    return True


def _keep_registered(register: dict) -> None:
    """ブリッジの一覧に載るのは、この接続がある間だけ。"""
    while True:
        with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX) as bridge:
            bridge.connect(str(config.bridge_socket()))
            name = config.saved_channel_name(register["id"])
            bridge.sendall(
                encode_line({**register, "name": name} if name else register)
            )
            while bridge.recv(4096):
                pass
        time.sleep(RECONNECT_SECONDS)


def _stop_server(server: subprocess.Popen) -> None:
    # 後始末の途中で次のシグナルを受けて抜けると、app-server が残る
    for number in STOP_SIGNALS:
        signal.signal(number, signal.SIG_IGN)
    server.send_signal(signal.SIGINT)
    server.wait()


def _cctalk(*args: str) -> list[str]:
    """-I: 作業ディレクトリにある同名のモジュールを読み込まないため。"""
    return [sys.executable, "-I", "-m", "cctalk", *args]


def _hook_command(mode: str, session_id: str) -> dict:
    return {"type": "command", "command": shlex.join(_cctalk("hook", mode, session_id))}


def _write_claude_files(run_dir: Path, session_id: str) -> tuple[Path, Path]:
    channel = _cctalk("channel", session_id)
    mcp = {"mcpServers": {SERVER_NAME: {"command": channel[0], "args": channel[1:]}}}
    ask = _hook_command("ask", session_id) | {"timeout": ASK_HOOK_TIMEOUT_SECONDS}
    stop = _hook_command("stop", session_id)
    compact = _hook_command("compact", session_id)
    hooks = {
        "PreToolUse": [{"matcher": "AskUserQuestion", "hooks": [ask]}],
        "Stop": [{"hooks": [stop]}],
        "PreCompact": [{"matcher": "auto", "hooks": [compact]}],
    }
    if _posts_terminal_input():
        prompt = _hook_command("prompt", session_id)
        hooks["UserPromptSubmit"] = [{"hooks": [prompt]}]
    # Slack から届いた画像は作業フォルダの外に置く。読むたびの承認は Slack から答えられないので、そこだけ許可する
    inbox = f"Read(/{config.inbox_dir(session_id)}/**)"
    settings = {
        "hooks": hooks,
        "statusLine": _status_line(session_id),
        "permissions": {"allow": [inbox]},
    }
    mcp_path, settings_path = run_dir / "mcp.json", run_dir / "settings.json"
    mcp_path.write_text(json.dumps(mcp, ensure_ascii=False))
    settings_path.write_text(json.dumps(settings, ensure_ascii=False))
    return mcp_path, settings_path


def _posts_terminal_input() -> bool:
    try:
        return config.posts_terminal_input(config.config_path())
    except config.ConfigError as error:
        # 黙って無効にすると、有効にしたつもりの利用者が、投稿されない理由を知る手段が無い
        # 文面はパスで終わる。同じ行に続けると、句点までパスに見える
        print(f"cctalk: {error}\ncctalk: 端末の入力は投稿しません", file=sys.stderr)
        return False


def _status_line(session_id: str) -> dict:
    user = _user_status_line() or {"type": "command"}
    original = [user["command"]] if isinstance(user.get("command"), str) else []
    command = shlex.join(_cctalk("statusline", session_id, *original))
    return {**user, "command": command}


def _user_status_line() -> dict | None:
    """--settings のステータス行は利用者のものを置き換えるので、置き換えられる側を Claude Code と同じ優先順位で探す。"""
    claude_home = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    project = Path.cwd() / ".claude"
    files = (project / "settings.local.json", project / "settings.json")
    for path in (*files, Path(claude_home) / "settings.json"):
        with contextlib.suppress(OSError, ValueError, AttributeError):
            status = json.loads(path.read_text()).get("statusLine")
            if isinstance(status, dict):
                return status
    return None


def _run_foreground(command: list[str], env: dict) -> int:
    child = subprocess.Popen(command, env=env)
    # Ctrl-C で親だけが先に終わり、動いている子の設定ファイルを消してしまわないよう、待つ間は無視する
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        return child.wait()
    finally:
        signal.signal(signal.SIGINT, previous)
