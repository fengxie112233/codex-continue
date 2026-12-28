"""Codex 续航助手入口。双击启动脚本即可打开界面。"""

import os
import sys

from codex_continue.ui import run


if __name__ == "__main__":
    run(auto_start=("--autostart" in sys.argv[1:]) or os.environ.get("CODEX_CONTINUE_AUTOSTART") == "1")
