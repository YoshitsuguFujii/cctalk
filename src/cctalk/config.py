import contextlib
import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

KEYS = ("slack_bot_token", "slack_app_token", "team_id", "user_id")
POST_TERMINAL_INPUT = "post_terminal_input"
KEEP_AWAKE_SECONDS = "keep_awake_seconds"
KEEP_AWAKE_ENV = "CCTALK_KEEP_AWAKE_SECONDS"
SESSION_ID = re.compile(r"[0-9a-f]{8}")
# セッションの中で打った cctalk のコマンドが、どのセッションのものかを知るために渡す
SESSION_ENV = "CCTALK_SESSION"
# 使用率は自動要約の位置に対する割合なので、100 を超えることがある
CONTEXT_PERCENTS = range(1000)


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    slack_bot_token: str = field(repr=False)
    slack_app_token: str = field(repr=False)
    team_id: str
    user_id: str
    keep_awake_seconds: int = 0


def home() -> Path:
    return Path.home() / ".cctalk"


def config_path() -> Path:
    return home() / "config.toml"


def bridge_socket() -> Path:
    return home() / "bridge.sock"


def run_dir(session_id: str) -> Path:
    return home() / "run" / session_id


def inbox_dir(session_id: str) -> Path:
    return run_dir(session_id) / "inbox"


def context_file(session_id: str) -> Path:
    return run_dir(session_id) / "context"


def channel_name_file(session_id: str) -> Path:
    return run_dir(session_id) / "channel_name"


def saved_channel_name(session_id: str) -> str | None:
    try:
        return channel_name_file(session_id).read_text() or None
    except OSError:
        return None


def save_channel_name(session_id: str, name: str) -> None:
    # 控えられなくても名前は変わっている。ブリッジを起動し直したときに元の名前へ戻るだけ
    with contextlib.suppress(OSError):
        channel_name_file(session_id).write_text(name)


def codex_socket(session_id: str) -> Path:
    return home() / "codex" / f"{session_id}.sock"


def ensure_home() -> Path:
    home().mkdir(mode=0o700, exist_ok=True)
    return home()


def load_config(path: Path) -> Config:
    if not path.is_file():
        raise ConfigError(f"設定ファイルがありません: {path}")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode != 0o600:
        raise ConfigError(
            f"設定ファイルの権限を 0600 にしてください（いまは {mode:04o}）: {path}"
        )
    data = _read(path)
    missing = [key for key in KEYS if not data.get(key)]
    if missing:
        raise ConfigError(f"設定ファイルにキーが足りません: {', '.join(missing)}")
    return Config(
        **{key: data[key] for key in KEYS},
        keep_awake_seconds=_keep_awake_seconds(data, path),
    )


def _keep_awake_seconds(data: dict, path: Path) -> int:
    if KEEP_AWAKE_ENV in os.environ:
        text = os.environ[KEEP_AWAKE_ENV]
        if not re.fullmatch(r"[0-9]+", text):
            raise ConfigError(
                f"環境変数 {KEEP_AWAKE_ENV} は、0 以上の整数（秒）で指定してください"
            )
        return int(text)
    value = data.get(KEEP_AWAKE_SECONDS, 0)
    # TOML の true は Python では int の一種なので、型だけでは 1 と区別できない
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigError(
            f"設定ファイルの {KEEP_AWAKE_SECONDS} は、"
            f"引用符を付けずに 0 以上の整数（秒）で書いてください: {path}"
        )
    return value


def posts_terminal_input(path: Path) -> bool:
    try:
        value = _read(path).get(POST_TERMINAL_INPUT, False)
    except OSError:
        # 設定ファイルが無い・開けないときの案内は、ブリッジが起動時に出す
        return False
    if not isinstance(value, bool):
        raise ConfigError(
            f"設定ファイルの {POST_TERMINAL_INPUT} は、"
            f"引用符を付けずに true か false で書いてください: {path}"
        )
    return value


def _read(path: Path) -> dict:
    with path.open("rb") as f:
        try:
            return tomllib.load(f)
        except ValueError as error:
            raise ConfigError(f"設定ファイルを読めません（{error}）: {path}") from error


def write_config(
    path: Path,
    values: dict[str, str],
    post_terminal_input: bool,
    keep_awake_seconds: int,
) -> None:
    text = "".join(f'{key} = "{values[key]}"\n' for key in KEYS)
    text += f"{POST_TERMINAL_INPUT} = {str(post_terminal_input).lower()}\n"
    text += f"{KEEP_AWAKE_SECONDS} = {keep_awake_seconds}\n"
    # 作ってから権限を絞ると、その間はほかの利用者にも読める。すでにあるファイルは上書きしない
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as f:
        f.write(text)
