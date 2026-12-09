import os
import shutil
import subprocess

COMMAND = "caffeinate"


class KeepAwake:
    """決めた秒数のあいだ、Mac がアイドルでスリープしないようにしておく。秒数が 0 なら何もしない。"""

    def __init__(self, seconds: int) -> None:
        self._seconds = seconds
        self._process: subprocess.Popen | None = None

    def cannot_launch(self) -> bool:
        return self._seconds > 0 and shutil.which(COMMAND) is None

    def extend(self) -> None:
        """スリープを止める時間を、いまから決めた秒数に数え直す。"""
        if not self._seconds:
            return
        try:
            # -w を付けると、ブリッジが close せずに終わっても caffeinate は一緒に終わる
            process = subprocess.Popen(
                [COMMAND, "-i", "-t", str(self._seconds), "-w", str(os.getpid())],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            # 前の caffeinate は止めない。残りの秒数のあいだは、それがスリープを止める
            return
        self.close()
        self._process = process

    def close(self) -> None:
        if self._process is not None:
            self._process.terminate()
            self._process.wait()
            self._process = None
