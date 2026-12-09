import shutil
import tempfile
from pathlib import Path

import pytest

from cctalk import claude_side, config


@pytest.fixture
def home(monkeypatch):
    """Unix ソケットのパスの長さの上限に収めるため、pytest の tmp_path ではなく /tmp 直下を使う。"""
    path = Path(tempfile.mkdtemp(prefix="cct-", dir="/tmp"))
    monkeypatch.setenv("HOME", str(path))
    config.ensure_home()
    yield path
    shutil.rmtree(path)


@pytest.fixture
def socket_path(home):
    return config.bridge_socket()


@pytest.fixture(autouse=True)
def quick_reconnect(monkeypatch):
    monkeypatch.setattr(claude_side, "RECONNECT_SECONDS", 0.05)


@pytest.fixture(autouse=True)
def keep_awake_from_config_file_only(monkeypatch):
    """開発者の環境変数で、設定ファイルから読んだ秒数が置き換わらないようにする。"""
    monkeypatch.delenv(config.KEEP_AWAKE_ENV, raising=False)
