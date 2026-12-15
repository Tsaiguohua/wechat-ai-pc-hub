"""MusePcAgent 后台安全启动入口（兼容 pythonw.exe 无控制台模式）。"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import uvicorn

BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "data" / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "agent_service.log"


def main() -> None:
    if sys.stdout is None:
        sys.stdout = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    if sys.stderr is None:
        sys.stderr = open(LOG_FILE, "a", encoding="utf-8", buffering=1)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8")],
    )
    uvicorn.run(
        "app:app",
        host="0.0.0.0",
        port=8765,
        app_dir=str(BASE_DIR),
        log_level="info",
        log_config=None,
    )


if __name__ == "__main__":
    main()
