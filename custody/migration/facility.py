"""处置设施：自有授权审批、挂起清单与可执行设备位。

设施消费上游（受托站 / 保管台）的许可与连续义务凭据，但另有一套独立记录：

- authorization：每个对象一条授权审批，写明 approval_id、effective_on、
  valid_until；只有执行日落在 [effective_on, valid_until] 内才有效；
- suspension：对象级独立挂起令，未解除即阻断擦除，即便已有续约；
- device_slots：一个清理窗内可并行执行的设备位数量；
- device：设施自己的只追加哈希链记录（擦除/拒绝都落在这里）。

擦除后可用「设施记录 + 正常读入口」确认：目标已不可读、旁件保持完整。
擦除是一次性终态：已擦除对象再请求（包括重放）只会得到拒绝，绝不第二次写。
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from ..model import PortablePermit, Refusal, StoreLogEntry
from .stores import ReceivingStore


class DisposalFacility:
    def __init__(self, facility_id: str = "FAC-1", device_slots: int = 1):
        self.facility_id = facility_id
        self.device_slots = device_slots
        self.device = ReceivingStore(facility_id, None)
        self.authorizations: dict[str, dict] = {}
        self.suspensions: dict[str, dict] = {}
        # 合成对象（镜像）中的素材内容；用于「正常读入口」核验不可读/旁件完整。
        self.materials: dict[str, str] = {}
        self._active_on: Optional[date] = None
        self._active_count = 0
        self._erased: set[str] = set()

    # ---------------------------------------------------------- 设施登记
    def ingest(self, order_id: str, payload: str):
        self.materials[order_id] = payload

    def approve(self, order_id: str, approval_id: str, effective_on: date,
                valid_until: date, accepted_disposal: bool = True):
        """登记设施授权审批；accepted_disposal 表示该对象处置已被正式受理。"""
        self.authorizations[order_id] = {
            "approval_id": approval_id,
            "order_id": order_id,
            "effective_on": effective_on.isoformat(),
            "valid_until": valid_until.isoformat(),
            "accepted_disposal": accepted_disposal,
        }

    def suspend(self, order_id: str, suspension_id: str, effective_on: date,
                reason: str, on: Optional[date] = None):
        """登记对象级独立挂起令；未解除前阻断擦除。"""
        record = {
            "suspension_id": suspension_id,
            "order_id": order_id,
            "effective_on": effective_on.isoformat(),
            "reason": reason,
            "lifted": False,
        }
        self.suspensions.setdefault(order_id, []).append(record)
        return record

    def lift(self, order_id: str, suspension_id: str):
        """人工确认解除某挂起令（解除后才可能纳入擦除范围）。"""
        for r in self.suspensions.get(order_id, []):
            if r["suspension_id"] == suspension_id:
                r["lifted"] = True
                return r
        raise KeyError(f"未登记挂起令 {suspension_id} / {order_id}")

    def active_suspension(self, order_id: str, on: date) -> Optional[dict]:
        for r in self.suspensions.get(order_id, []):
            if not r["lifted"] and on >= date.fromisoformat(r["effective_on"]):
                return r
        return None

    # ---------------------------------------------------------- 依据核验
    @staticmethod
    def _earliest_dispose(permit: PortablePermit) -> Optional[date]:
        op = next((o for o in permit.operations if o.op == "dispose-after"), None)
        if op is None:
            return None
        try:
            return date.fromisoformat(op.arg)
        except (TypeError, ValueError):
            return None

    def _approval(self, order_id: str, on: date) -> tuple[Optional[dict], str]:
        auth = self.authorizations.get(order_id)
        if auth is None:
            return None, "缺设施授权审批，禁止擦除"
        if on < date.fromisoformat(auth["effective_on"]):
            return None, f"设施审批 {auth['approval_id']} 尚未生效"
        if on > date.fromisoformat(auth["valid_until"]):
            return None, f"设施审批 {auth['approval_id']} 已过期（{auth['valid_until']}）"
        if not auth.get("accepted_disposal", True):
            return None, f"设施审批 {auth['approval_id']} 未受理处置"
        return auth, ""

    # ---------------------------------------------------------- 擦除
    def erase(self, station, order_id: str, on: date) -> StoreLogEntry | Refusal:
        """对确已解除且未挂起的对象执行擦除；任一依据缺失即拒绝而不写。"""
        if order_id in self._erased:
            return self.device.refuse_only(
                on, order_id, "该对象已擦除，擦除为一次性终态，禁止第二次写操作")
        # 1) 设施自己的挂起清单：未解除即阻断（优先于续约）
        sus = self.active_suspension(order_id, on)
        if sus is not None:
            return self.device.refuse_only(
                on, order_id,
                f"设施挂起令 {sus['suspension_id']} 有效，禁止擦除，须人工确认解除")
        # 2) 上游边界（执行时重新取数）：执行中回到台上的续约/挂起令
        permit, upstream_suspend = station.permit_for(order_id, on)
        if upstream_suspend is not None:
            return self.device.refuse_only(
                on, order_id,
                f"上游挂起令 {upstream_suspend['suspension_id']} 有效，禁止擦除")
        # 3) 设施授权审批：缺、未生效、过期、未受理均拒绝
        approval, why = self._approval(order_id, on)
        if approval is None:
            return self.device.refuse_only(on, order_id, why)
        # 4) 确已解除：不得仍有待人工确认的停办事项
        ledger = station.obligation_ledger(order_id)
        if not ledger.get("found"):
            return self.device.refuse_only(on, order_id, "保管台无该对象凭据，禁止擦除")
        if ledger["manual_confirmations"] or ledger["ratification_needed"]:
            return self.device.refuse_only(
                on, order_id,
                "对象仍有待人工确认的停办事项（未解除），禁止擦除")
        # 5) 期限证据：必须存在已到期的明示处置日；缺期限证据不得擦除
        earliest = self._earliest_dispose(permit)
        if earliest is None:
            return self.device.refuse_only(
                on, order_id, "缺期限证据（许可无可执行的明示处置日），禁止擦除")
        if on < earliest:
            return self.device.refuse_only(on, order_id, f"未到最早处置日 {earliest}")
        # 6) 设备位：同一清理窗内的并行位有限
        if self._active_on != on:
            self._active_on, self._active_count = on, 0
        if self._active_count >= self.device_slots:
            return self.device.refuse_only(on, order_id, "设备位已被占满，本次不执行")
        # 7) 执行：设备日志与设施授权一并落记录
        order = station.orders[order_id]
        result = self.device.erase(
            on, order_id, permit.order_seal, permit, station.station_key,
            approval_valid=True, suspended=False)
        if isinstance(result, StoreLogEntry):
            self._active_count += 1
            self._erased.add(order_id)
            self.materials.pop(order_id, None)
        return result

    # ---------------------------------------------------------- 设施记录核验
    def read(self, order_id: str) -> Optional[str]:
        """正常读入口：返回素材内容，已擦除返回 None。"""
        return self.materials.get(order_id)

    def erased(self, order_id: str) -> bool:
        return order_id in self._erased

    def records(self) -> list[dict]:
        return [
            {"seq": e.seq, "on": e.on.isoformat(), "action": e.action,
             "order_id": e.order_id, "detail": e.detail}
            for e in self.device.log]

    def verify_chain(self) -> bool:
        return self.device.verify_chain()

    def dispose_count(self, order_id: str) -> int:
        return sum(1 for e in self.device.log
                   if e.order_id == order_id and e.action == "dispose")
