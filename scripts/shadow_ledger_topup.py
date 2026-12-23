"""CLI entrypoint to top up cash and initial_capital on the paper shadow account."""

from __future__ import annotations

import argparse
import json
from datetime import date

import _bootstrap  # noqa: F401

from core.shadow_ledger import SHADOW_ACCOUNT_ID
from integrations.supabase_shadow import topup_shadow_cash
from utils.trading_clock import cn_today


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="影子账户幂等现金充值（同步增加 cash 与 initial_capital）")
    parser.add_argument("--amount", type=float, required=True, help="充值金额（元），例如 400000")
    parser.add_argument("--deposit-id", required=True, help="幂等充值单号，相同单号重复执行不会二次入账")
    parser.add_argument(
        "--as-of",
        default="",
        help="操作日 YYYY-MM-DD，默认北京时间今日；净值行落到该日及之前最近一个 A 股交易日",
    )
    parser.add_argument("--account-id", default=SHADOW_ACCOUNT_ID, help="目标 USER_SHADOW 账户 ID")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    as_of = date.fromisoformat(args.as_of.strip()) if args.as_of.strip() else cn_today()
    result = topup_shadow_cash(
        args.amount,
        deposit_id=args.deposit_id,
        as_of=as_of,
        account_id=args.account_id,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
