import re
import unicodedata

import pytest

from cctalk.__main__ import main


def run(*args):
    with pytest.raises(SystemExit) as exited:
        main(list(args))
    return exited.value.code


def test_打ち間違えたコマンドには近いコマンドを候補として示す():
    message = run("claude-b")

    assert "claude-b" in message
    assert "cctalk claude" in message.splitlines()[1]


def test_近いコマンドが無いときは候補を示さず使い方だけを示す():
    message = run("xyz")

    assert "もしかして" not in message
    assert "cctalk init" in message


def test_使い方には利用者が打つコマンドを1行ずつ示しcctalk自身が呼ぶコマンドは示さない():
    message = run("xyz")

    for command in ("init", "bridge", "claude", "codex", "rename"):
        assert any(line.strip().startswith(f"cctalk {command}") for line in message.splitlines())
    for internal in ("channel", "hook", "statusline"):
        assert f"cctalk {internal}" not in message


def test_使い方の説明は全角文字を含むコマンドの行でも端末上の同じ桁から始まる():
    message = run("xyz")

    usage_lines = message.splitlines()[2:]
    description_columns = {
        terminal_width(line[: line.rindex(re.split(r" {2,}", line.strip())[1])])
        for line in usage_lines
    }
    assert len(description_columns) == 1


def terminal_width(text):
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


@pytest.mark.parametrize("flag",["-h", "--help", "help"])
def test_helpを付けると使い方を標準出力に出して正常終了する(flag, capsys):
    code = run(flag)

    assert code == 0
    assert "cctalk claude" in capsys.readouterr().out


def test_引数が無いときは使い方を示して異常終了する():
    message = run()

    assert "cctalk init" in message
