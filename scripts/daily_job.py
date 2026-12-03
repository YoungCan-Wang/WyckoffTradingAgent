"""CLI entrypoint for the daily Wyckoff job."""

from __future__ import annotations

import argparse
import logging

import _bootstrap  # noqa: F401

from workflows.daily_job import run_daily_job

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(name)s: %(message)s")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="每日定时任务：Wyckoff Funnel -> 批量研报")
    parser.add_argument("--dry-run", action="store_true", help="仅校验配置，不执行任务")
    parser.add_argument("--backstop", action="store_true", help="幂等保护：目标交易日漏斗已完整落库则直接退出")
    parser.add_argument("--logs", default=None, help="日志文件路径，默认 logs/daily_job_YYYYMMDD_HHMMSS.log")
    return parser.parse_args()


def main() -> int:
    return run_daily_job(parse_args())


def _exit_cli(code: int) -> None:
    import os
    import sys
    import threading

    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    # Prevent dangling HTTP/2 keep-alive or timed-out ThreadPoolExecutor workers from blocking Py_FinalizeEx forever.
    watchdog = threading.Timer(10.0, os._exit, args=(code,))
    watchdog.daemon = True
    watchdog.start()
    raise SystemExit(code)


if __name__ == "__main__":
    _exit_cli(main())
