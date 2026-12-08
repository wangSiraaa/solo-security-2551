"""命令行入口：本地重放迁移台。

用法：
  python -m custody.cli demo [--journal out/journal.json]   跑完整演练并落事件日志
  python -m custody.cli replay --journal out/journal.json   仅从日志重放并比对
  python -m custody.cli guards                               签章绑定/防篡改隔离检查
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .hashing import canon
from .migration.scenarios import (STATION_KEY, build_contracts, build_handovers,
                                  build_orders, extra_guards, run_demo)
from .migration.station import Station


def _factories():
    contracts, orders = build_contracts(), build_orders()

    def order_factory(order_id: str):
        if order_id in orders:
            return orders[order_id]
        raise KeyError(
            f"order {order_id!r} 不在静态清单：请在 Station.replay(...) 传入 "
            "renewal_factory，按日志中的 renewal-intaken 载荷还原续约单")

    def contract_factory(payload: dict):
        return contracts[(payload["contract_id"], payload["version"])]

    def renewal_factory(payload: dict):
        """按日志中登记的续约载荷还原不可变单据，无需静态清单。

        兼容早先只登记 order_id 的旧日志：此时回退到静态清单里的同一单据。
        """
        from datetime import date as _date
        from .model import CustodyOrder
        from .migration.scenarios import seal_order
        if "interpreter_version" not in payload:
            return orders[payload["order_id"]]
        renewal = CustodyOrder(
            payload["order_id"], payload["interpreter_version"],
            payload["contract_id"], payload["contract_version"],
            _date.fromisoformat(payload["effective_on"]), payload["term_days"],
            _date.fromisoformat(payload["until_date"]) if payload["until_date"] else None,
            payload["start_trigger"], payload["text"], "")
        return seal_order(renewal)

    return order_factory, contract_factory, renewal_factory


def cmd_demo(args) -> int:
    station = run_demo()
    if args.journal:
        os.makedirs(os.path.dirname(args.journal) or ".", exist_ok=True)
        station.save_journal(args.journal)
        print(f"\n事件日志已写入 {args.journal}")
    guards = extra_guards()
    assert all(guards.values()), "隔离检查未通过"
    print(f"隔离检查通过：跨单复用={guards['cross_order_blocked']}，"
          f"篡改拦截={guards['tamper_blocked']}")
    if args.journal:
        print(f"根哈希 {station.root_hash} 可用 `replay` 子命令复核")
    return 0


def cmd_replay(args) -> int:
    order_factory, contract_factory, renewal_factory = _factories()
    replayed = Station.replay(args.journal, order_factory, contract_factory,
                              renewal_factory)
    # 主判据：日志自身可重放且与落盘时的根哈希一致（旧日志单独重放即等价）。
    with open(args.journal, encoding="utf-8") as f:
        saved = json.load(f)
    saved_root = saved["journal"][-1]["entry_hash"] if saved["journal"] else None
    # 与现场重跑同一故事线做对照（仅当没有额外登记事件时才应一致）。
    live = run_demo(verbose=False)
    ok_hash = replayed.root_hash == saved_root
    ok_report = canon(replayed.report()) == canon(live.report())
    print(f"重放根哈希一致 : {ok_hash}  ({replayed.root_hash})")
    print(f"对照现场故事线一致: {ok_report}")
    if not ok_hash:
        print("重放结果与落盘日志不一致！", file=sys.stderr)
        return 1
    print("\n各库执行审计（重放结果）：")
    print(json.dumps(replayed.audit_stores(), ensure_ascii=False, indent=2))
    return 0


def cmd_guards(args) -> int:
    result = extra_guards()
    return 0 if all(result.values()) else 1


def cmd_ledger(args) -> int:
    station = run_demo(verbose=False)
    ledger = station.obligation_ledger(args.order_id)
    print(json.dumps(ledger, ensure_ascii=False, indent=2))
    return 0


def _jsonable(summary):
    return {k: v for k, v in summary.items() if not k.startswith("_")}


def cmd_window(args) -> int:
    from .migration.mirror_scope import run_window
    summary = run_window(args.strategy, add_renewal=args.renewal,
                         add_suspension=args.suspension)
    print(json.dumps(_jsonable(summary), ensure_ascii=False, indent=2))
    return 0


def cmd_compare(args) -> int:
    from .migration.mirror_scope import compare_replays
    result = compare_replays(verbose=args.verbose)
    print(json.dumps({k: _jsonable(v) for k, v in result.items()},
                     ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="资料保管单迁移台（本地可重放）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_demo = sub.add_parser("demo", help="运行完整迁移演练")
    p_demo.add_argument("--journal", default="out/journal.json")
    p_demo.set_defaults(func=cmd_demo)

    p_replay = sub.add_parser("replay", help="从事件日志重放并与现场运行比对")
    p_replay.add_argument("--journal", default="out/journal.json")
    p_replay.set_defaults(func=cmd_replay)

    p_guards = sub.add_parser("guards", help="签章绑定与防篡改隔离检查")
    p_guards.set_defaults(func=cmd_guards)

    p_ledger = sub.add_parser("ledger", help="查看对象连续义务凭据")
    p_ledger.add_argument("order_id")
    p_ledger.set_defaults(func=cmd_ledger)

    p_window = sub.add_parser("window", help="复演一次清理窗并打印真实擦除范围")
    p_window.add_argument("--strategy", choices=("per-object", "mirror-rebuild"),
                          default="per-object")
    p_window.add_argument("--renewal", action="store_true",
                          help="只补一份确实生效的续约")
    p_window.add_argument("--suspension", action="store_true",
                          help="只加一个独立的挂起令")
    p_window.set_defaults(func=cmd_window)

    p_compare = sub.add_parser(
        "compare", help="对照 / 仅续约 / 仅挂起 三次复演的擦除范围")
    p_compare.add_argument("-q", "--quiet", action="store_false", dest="verbose")
    p_compare.set_defaults(func=cmd_compare, verbose=True)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
