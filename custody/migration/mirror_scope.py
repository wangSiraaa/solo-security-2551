"""清理窗：甲/乙共用镜像的擦除范围实验（可确定性重放）。

场景：
- 甲（MIR-A）的独立处置已受理，须当晚兑现；设施审批有效到当晚；
- 乙（MIR-B）的追加约尚待复核，允许留库 -> 永不在擦除范围内；
- 甲、乙两份素材共处一个镜像 MIR-1；
- 另有一处备用空间 SPARE-1。

两条路线，本实现选 B：
- A 镜像重建：先把乙搬出到备用空间，再清整片镜像；重建期间乙暂不可调阅。
- B 逐对象清理（采用）：只就地擦除甲，乙继续在原镜像服务；对原底层残留做额外验证。

范围判定：
- 清理窗开始（basis_as_of）时冻结候选集：仅「处置已受理且无待复核」的对象；
- 真正执行前（executed_at）重新取数：边界凭据（续约/挂起）必须在其生效日
  当日或之后才可作为依据。执行中回到台上的续约会把该对象的义务延长，使当前
  擦除不再「确已解除」-> 收窄范围、停手；新挂起令同理阻断。已擦除则是终态，
  回放不得第二次写。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Optional

from ..model import CustodyOrder, Handover, StoreLogEntry
from .facility import DisposalFacility
from .scenarios import HORIZONS, RETIRE_ON, STATION_KEY, build_contracts, seal_order
from .station import Station

WINDOW = date(2025, 12, 8)          # 清理窗当晚
SPARE_ID = "SPARE-1"
ALL_OBJECTS = ("MIR-A", "MIR-B")


def build_mirror_orders() -> dict[str, CustodyOrder]:
    raw = [
        # 甲：显式 90 天，2025-04-01 到期；独立处置已受理
        CustodyOrder("MIR-A", "v1", "C-FRAME", 1, date(2025, 1, 1),
                     90, None, "issue", "甲：独立处置已受理", ""),
        # 乙：空白期限（两版分歧），追加约待复核，允许留库
        CustodyOrder("MIR-B", "v1", "C-FRAME", 1, date(2025, 1, 1),
                     None, None, "issue", "乙：追加约待复核，允许留库", ""),
    ]
    return {o.order_id: seal_order(o) for o in raw}


def _setup() -> tuple[Station, DisposalFacility, dict[str, CustodyOrder]]:
    orders = build_mirror_orders()
    station = Station(STATION_KEY, HORIZONS)
    for c in build_contracts().values():
        station.register_contract(c)
    for oid in orders:
        station.register_handovers(
            oid, [Handover(f"HO-{oid}-I", date(2025, 1, 1), "issue", None, "受托站")],
            RETIRE_ON)
    station.retire_interpreter(list(orders.values()), RETIRE_ON)
    for oid in orders:
        station.dispatch(oid, "STORE-C", RETIRE_ON)
    facility = DisposalFacility("FAC-MIR", device_slots=1)
    facility.ingest("MIR-A", "material-A")
    facility.ingest("MIR-B", "material-B")
    # 甲的独立处置已受理：设施审批覆盖清理窗当晚
    facility.approve("MIR-A", "AP-MIR-A", date(2025, 4, 1), WINDOW,
                     accepted_disposal=True)
    return station, facility, orders


def _candidate_scope(station: Station, facility: DisposalFacility) -> tuple[list[str], dict[str, str]]:
    """清理窗开始时冻结候选集与判定依据（不读取执行时才出现的边界）。"""
    scope, basis = [], {}
    for oid in ALL_OBJECTS:
        ledger = station.obligation_ledger(oid)
        if not ledger.get("found"):
            basis[oid] = "无凭据"
            continue
        if ledger["manual_confirmations"] or ledger["ratification_needed"]:
            basis[oid] = "尚待复核，允许留库，不纳入擦除"
            continue
        auth = facility.authorizations.get(oid)
        if auth is None or not auth.get("accepted_disposal"):
            basis[oid] = "处置未受理，不纳入擦除"
            continue
        scope.append(oid)
        basis[oid] = "处置已受理且无待复核，纳入候选"
    return scope, basis


def run_window(strategy: str = "per-object",
               add_renewal: bool = False,
               add_suspension: bool = False,
               *,
               replay_of: Optional[dict] = None,
               verbose: bool = True) -> dict:
    """在同一份数据与同一台设备上复演一次清理窗。

    replay_of：传入上一次 summary 表示「在同一台设备上重放」——沿用那条设施
    记录与已擦除状态，因此任何二次执行都只会得到拒绝，绝不第二次写。
    strategy: "per-object"（采用）| "mirror-rebuild"
    add_renewal / add_suspension: 分别只注入一份确实生效的边界凭据。
    """
    def say(msg):
        if verbose:
            print(msg)

    station, facility, orders = _setup()
    if replay_of is not None:
        # 复用同一设备的记录与终态（哈希链原样重建视图）
        facility = replay_of["_facility"]
    scope, basis = _candidate_scope(station, facility)
    boundaries: list[dict] = []
    steps: list[dict] = []

    say(f"清理窗 {WINDOW}  策略={strategy}  候选={scope}")
    for oid, why in basis.items():
        say(f"  范围依据[{oid}] @ {WINDOW}: {why}")

    # 任意时刻边界凭据回到台上（在擦除动作之前登记即为「确实生效」）。
    if add_renewal:
        renewal = seal_order(replace(
            orders["MIR-A"], issued_on=date(2025, 12, 1), term_days=180,
            text="甲：执行中回到台上的正常续约"))
        station.intake_renewal(renewal, as_of=WINDOW)
        boundaries.append({"kind": "renewal", "order_id": "MIR-A",
                           "effective_on": renewal.issued_on.isoformat(),
                           "basis_valid_from": renewal.issued_on.isoformat()})
        say(f"  续约回到台上：MIR-A 自 {renewal.issued_on} 起 180 天，"
            "原擦除依据须在执行时重新核验")
    if add_suspension:
        record = station.add_suspension(
            "MIR-A", "SUS-MIR-A-1", WINDOW, WINDOW, "执行中登记的独立挂起令")
        boundaries.append({"kind": "suspension", "order_id": "MIR-A",
                           "suspension_id": record["suspension_id"],
                           "effective_on": record["effective_on"]})
        say(f"  独立挂起令 {record['suspension_id']} 自 {WINDOW} 生效，"
            "阻断 MIR-A 擦除")

    if strategy == "mirror-rebuild":
        steps.append({"step": "move-out", "order_id": "MIR-B", "to": SPARE_ID})
        say(f"  镜像重建：乙先搬至 {SPARE_ID}（重建期间乙暂不可调阅）")
        targets = list(scope)
    else:
        steps.append({"step": "verify-residual", "order_id": "MIR-B",
                      "note": "原底层残留待额外验证，旁件保持完整"})
        say("  逐对象清理：乙继续在原镜像服务，原底层残留留待额外验证")
        targets = [oid for oid in scope if oid == "MIR-A"]

    # 执行：逐对象在 executed_at 重新核验边界（依据须已生效）
    erased = []
    for oid in targets:
        result = facility.erase(station, oid, WINDOW)
        if isinstance(result, StoreLogEntry):
            erased.append(oid)
            steps.append({"step": "erase", "order_id": oid,
                          "executed_at": WINDOW.isoformat(),
                          "detail": result.detail})
            say(f"  擦除 {oid}: 已执行，正常读入口={facility.read(oid)}，"
                f"旁件完整={facility.read('MIR-B') is not None}")
        else:
            steps.append({"step": "refuse", "order_id": oid, "reason": result.reason,
                          "executed_at": WINDOW.isoformat()})
            say(f"  擦除 {oid}: 拒绝 —— {result.reason}")

    summary = {
        "strategy": strategy,
        "window": WINDOW.isoformat(),
        "scope_basis": basis,
        "boundaries": boundaries,
        "erased": erased,
        "MIR-A_readable": facility.read("MIR-A") is not None,
        "MIR-B_readable": facility.read("MIR-B") is not None,
        "erase_counts": {oid: facility.dispose_count(oid) for oid in ALL_OBJECTS},
        "facility_chain_valid": facility.verify_chain(),
        "facility_records": facility.records(),
        "steps": steps,
        "_facility": facility,
    }
    say(f"  设备记录：甲擦除次数={summary['erase_counts']['MIR-A']}，"
        f"乙擦除次数={summary['erase_counts']['MIR-B']}")
    say(f"  读入口：甲可读={summary['MIR-A_readable']} 乙可读={summary['MIR-B_readable']}")
    return summary


def compare_replays(verbose: bool = True) -> dict:
    """复演同一数据与设备：对照 / 仅补生效续约 / 仅加独立挂起令。"""
    control = run_window("per-object", verbose=verbose)
    renewed = run_window("per-object", add_renewal=True, verbose=verbose)
    suspended = run_window("per-object", add_suspension=True, verbose=verbose)
    return {"control": control, "renewal": renewed, "suspension": suspended}
