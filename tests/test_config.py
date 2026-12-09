import pytest

from cctalk.config import KEEP_AWAKE_ENV, Config, ConfigError, load_config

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


@pytest.mark.parametrize(
    ("written", "seconds"),
    [("", 0), ("keep_awake_seconds = 0\n", 0), ("keep_awake_seconds = 1800\n", 1800)],
    ids=["キーが無い", "0と書いた", "1800と書いた"],
)
def test_スリープを止める秒数は設定ファイルに書いた整数でキーが無ければ0である(
    tmp_path, written, seconds
):
    path = write_config(tmp_path / "config.toml", VALID)
    path.write_text(path.read_text() + written)

    assert load_config(path).keep_awake_seconds == seconds


@pytest.mark.parametrize(
    "written",
    ["true", '"1800"', "-1", "1.5"],
    ids=["真偽値", "引用符付き", "負の数", "小数"],
)
def test_スリープを止める秒数が0以上の整数でなければ書き方と設定ファイルの場所を示して拒否する(
    tmp_path, written
):
    path = write_config(tmp_path / "config.toml", VALID)
    path.write_text(path.read_text() + f"keep_awake_seconds = {written}\n")

    with pytest.raises(ConfigError, match="引用符を付けずに 0 以上の整数") as error:
        load_config(path)

    assert str(path) in str(error.value)


@pytest.mark.parametrize("written", ["", "keep_awake_seconds = 1800\n"])
def test_スリープを止める秒数は環境変数があれば設定ファイルより優先する(
    tmp_path, monkeypatch, written
):
    path = write_config(tmp_path / "config.toml", VALID)
    path.write_text(path.read_text() + written)
    monkeypatch.setenv(KEEP_AWAKE_ENV, "60")

    assert load_config(path).keep_awake_seconds == 60


@pytest.mark.parametrize("value", ["true", "-1", "30m", ""])
def test_スリープを止める秒数の環境変数が0以上の整数でなければ環境変数の名前と書き方を示して拒否する(
    tmp_path, monkeypatch, value
):
    path = write_config(tmp_path / "config.toml", VALID)
    monkeypatch.setenv(KEEP_AWAKE_ENV, value)

    with pytest.raises(ConfigError, match=f"{KEEP_AWAKE_ENV} は、0 以上の整数"):
        load_config(path)
