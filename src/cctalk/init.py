import getpass
import re
import sys
from collections.abc import Callable

from cctalk import config

# (設定のキー, 入力の案内, 値の形, 入力を画面に出さないか)
FIELDS = (
    ("slack_bot_token", "Bot User OAuth Token (xoxb-...)", r"xoxb-[A-Za-z0-9-]+", True),
    ("slack_app_token", "App-Level Token (xapp-...)", r"xapp-[A-Za-z0-9-]+", True),
    ("team_id", "ワークスペース ID (T...)", r"T[A-Z0-9]+", False),
    ("user_id", "自分のユーザー ID (U...)", r"[UW][A-Z0-9]+", False),
)


def init_main() -> None:
    path = config.config_path()
    if path.exists():
        sys.exit(f"cctalk: 設定ファイルがすでにあります。上書きしません: {path}")
    try:
        values = {
            key: _ask(label, pattern, getpass.getpass if secret else input)
            for key, label, pattern, secret in FIELDS
        }
    except (EOFError, KeyboardInterrupt):
        sys.exit("\ncctalk: 中止しました。設定ファイルは作っていません")
    config.ensure_home()
    config.write_config(path, values)
    print(f"cctalk: {path} を作りました。cctalk bridge で起動できます")


def _ask(label: str, pattern: str, read: Callable[[str], str]) -> str:
    while True:
        value = read(f"{label}: ").strip()
        if re.fullmatch(pattern, value):
            return value
        print("形が合いません。もう一度入力してください")
