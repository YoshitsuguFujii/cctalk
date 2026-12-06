import pytest

from cctalk.config import Config, ConfigError, load_config

VALID = {
    "slack_bot_token": "xoxb-dummy",
    "slack_app_token": "xapp-dummy",
    "team_id": "T1",
    "user_id": "U1",
}


def write_config(path, values, mode=0o600):
    path.write_text("".join(f'{key} = "{value}"\n' for key, value in values.items()))
    path.chmod(mode)
    return path


def test_権限が0600で4つのキーがそろった設定ファイルを読み込む(tmp_path):
    path = write_config(tmp_path / "config.toml", VALID)

    assert load_config(path) == Config("xoxb-dummy", "xapp-dummy", "T1", "U1")


def test_設定ファイルに余分なキーがあっても読み込む(tmp_path):
    path = write_config(tmp_path / "config.toml", {**VALID, "channel_id": "D1"})

    assert load_config(path) == Config("xoxb-dummy", "xapp-dummy", "T1", "U1")


@pytest.mark.parametrize("missing", list(VALID))
def test_キーが1つでも足りない設定ファイルは足りないキーを示して拒否する(
    tmp_path, missing
):
    values = {key: value for key, value in VALID.items() if key != missing}
    path = write_config(tmp_path / "config.toml", values)

    with pytest.raises(ConfigError, match=missing):
        load_config(path)


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o400, 0o700])
def test_権限が0600でない設定ファイルは拒否する(tmp_path, mode):
    path = write_config(tmp_path / "config.toml", VALID, mode)

    with pytest.raises(ConfigError, match="0600"):
        load_config(path)


def test_設定ファイルが無ければ拒否する(tmp_path):
    with pytest.raises(ConfigError, match="ありません"):
        load_config(tmp_path / "config.toml")


@pytest.mark.parametrize("written", [b"post_terminal_input = True\n", b"\xff\xfe"])
def test_TOMLとして読めない設定ファイルは読めないことを示して拒否する(
    tmp_path, written
):
    path = tmp_path / "config.toml"
    path.write_bytes(written)
    path.chmod(0o600)

    with pytest.raises(ConfigError, match="設定ファイルを読めません"):
        load_config(path)
