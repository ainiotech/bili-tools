"""下载模块的命令行入口（``python -m bili_tools.download``）。"""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
