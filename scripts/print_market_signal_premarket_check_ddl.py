"""打印 market_signal_daily.premarket_regime CHECK 扩容 DDL，供人工在 Supabase 执行一次。

``judge_regime`` 在 A50/VIX 取数失败时写入 ``DATA_GAP``（与「看不清」的 ``UNKNOWN``
区分），但历史 CHECK 只允许 NORMAL/CAUTION/RISK_OFF/BLACK_SWAN/UNKNOWN。生产实测
整行 upsert 被 23514 拒绝，已取到的 A50 一并丢失，而任务仍因飞书成功而绿灯。

本项目不保留 .sql 迁移文件；SDK 走 REST 不能跑 DDL。执行本脚本输出后，在
Supabase SQL Editor 跑一遍，盘前任务才能把 ``DATA_GAP`` 原样落库。

用法::

    python scripts/print_market_signal_premarket_check_ddl.py
"""

from __future__ import annotations

DDL = """
-- Allow DATA_GAP on market_signal_daily.premarket_regime (fetch-gap ≠ unknown judgment).
alter table public.market_signal_daily
  drop constraint if exists market_signal_daily_premarket_regime_check;

alter table public.market_signal_daily
  add constraint market_signal_daily_premarket_regime_check
  check (
    premarket_regime is null
    or premarket_regime = any (
      array[
        'NORMAL'::text,
        'CAUTION'::text,
        'RISK_OFF'::text,
        'BLACK_SWAN'::text,
        'UNKNOWN'::text,
        'DATA_GAP'::text
      ]
    )
  );
""".strip()


def main() -> int:
    print(DDL)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
