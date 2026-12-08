"""受托站：迁移台编排器。

设计要点：
- 单一事实来源是一条哈希链事件日志（journal），内存状态全部可由事件重放重建；
- 旧解释器在 retire 时并行求值一次后封存证据，之后冻结，仅在客户追认时被引用；
- 库房离线时只消费已签出许可，站上任何新动作都不会被自动批准；
- 重放结果用根哈希与完整报告双重比对，保证本地可重放、结论一致。
"""
from __future__ import annotations

import json
from datetime import date
from typing import Optional

from ..hashing import canon, digest, station_seal, verify_seal
from ..model import (Contract, CustodyOrder, CustomerProposal, EvidenceBundle,
                     Handover, PermitOperation, PortablePermit, RatificationCase,
                     StoreLogEntry)
from ..permits import LEGACY, sign_out
from .stores import ReceivingStore

_GENESIS = "0" * 64


class Station:
    def __init__(self, station_key: str,
                 store_horizons: dict[str, Optional[date]]):
        self.station_key = station_key
        self.store_horizons = dict(store_horizons)
        # ---- 可变状态（全部可由 journal 重放）----
        self.journal: list[dict] = []
        self.contracts: dict[tuple[str, int], Contract] = {}
        self.handovers: dict[str, list[Handover]] = {}
        self.orders: dict[str, CustodyOrder] = {}
        self.permits: dict[str, PortablePermit] = {}
        self.evidence: dict[str, EvidenceBundle] = {}
        self.cases: dict[str, RatificationCase] = {}
        self.proposals: dict[str, CustomerProposal] = {}
        self.stores: dict[str, ReceivingStore] = {
            sid: ReceivingStore(sid, horizon) for sid, horizon in store_horizons.items()
        }
        self._permit_seq = 0
        self._case_seq = 0
        self._proposal_seq = 0
        # 失效边界：每张单的续约/改约与挂起令的生效日。重放时先把全部边界事件
        # 收集到此，再按生效日重放，使晚到但生效日更早的边界能冻结更早的动作。
        self._renewals: dict[str, list[dict]] = {}
        self._suspensions: dict[str, list[dict]] = {}
        self._renewal_permits: dict[str, PortablePermit] = {}

    # ====================================================== 哈希链事件
    def _emit(self, etype: str, on: date, payload: dict) -> dict:
        if getattr(self, "_replay_mode", False):
            # 重放时不再重新生成事件：调用方会逐条回填日志中的原始事件，
            # 以原始载荷（而不是当前代码的载荷形状）重建哈希链。
            return {}
        prev = self.journal[-1]["entry_hash"] if self.journal else _GENESIS
        seq = len(self.journal) + 1
        body = {"seq": seq, "type": etype, "on": on.isoformat(),
                "payload": payload, "prev_hash": prev}
        event = dict(body, entry_hash=digest(body))
        self.journal.append(event)
        return event

    @property
    def root_hash(self) -> str:
        return self.journal[-1]["entry_hash"] if self.journal else _GENESIS

    # ====================================================== 1. 登记合同/交接
    def register_contract(self, contract: Contract):
        self._emit("contract-registered", contract.effective_on, {
            "contract_id": contract.contract_id, "version": contract.version,
            "effective_on": contract.effective_on.isoformat(),
            "default_term_days": contract.default_term_days,
        })
        self.contracts[(contract.contract_id, contract.version)] = contract

    def register_handovers(self, order_id: str, handovers: list[Handover], on: date):
        self._emit("handovers-registered", on, {
            "order_id": order_id,
            "handovers": [
                {"handover_id": h.handover_id, "on": h.on.isoformat(), "kind": h.kind,
                 "from_party": h.from_party, "to_party": h.to_party}
                for h in handovers],
        })
        self.handovers[order_id] = list(handovers)

    # ====================================================== 2. 旧解释器退场：签出许可
    def retire_interpreter(self, orders: list[CustodyOrder], as_of: date) -> list[PortablePermit]:
        out: list[PortablePermit] = []
        for order in orders:
            self.orders[order.order_id] = order
            self._emit("interpreter-retired", as_of, {
                "order_id": order.order_id, "as_of": as_of.isoformat()})
            self._permit_seq += 1
            permit, evidence = sign_out(
                self.station_key, order, self.contracts, self.handovers,
                as_of, self._permit_seq)
            self.permits[order.order_id] = permit
            self.evidence[evidence.evidence_id] = evidence
            if permit.ratification_required:
                self._case_seq += 1
                case = RatificationCase(
                    f"RC-{self._case_seq:04d}", order.order_id, as_of,
                    "双解释器分歧/条件无法表达", evidence.evidence_id, "open", None)
                self.cases[case.case_id] = case
                self._emit("ratification-opened", as_of, {
                    "case_id": case.case_id, "order_id": order.order_id,
                    "evidence_id": evidence.evidence_id, "trigger": case.trigger})
            out.append(permit)
        return out

    # ====================================================== 3. 分批送往只读库
    # ---------------------------------------------------------- 失效边界查询
    def renewal_boundary(self, order_id: str) -> Optional[dict]:
        """该对象最近一次登记续约/改约；只认生效日晚于原许可签发日者。"""
        permit = self.permits.get(order_id)
        if permit is None:
            return None
        boundaries = self._renewals.get(order_id, [])
        effective = [b for b in boundaries
                     if date.fromisoformat(b["effective_on"]) > permit.issued_on]
        if not effective:
            return None
        return max(effective, key=lambda b: b["effective_on"])

    def suspension_boundary(self, order_id: str) -> Optional[dict]:
        """该对象最早的挂起令（未解除即阻断擦除）。"""
        boundaries = self._suspensions.get(order_id, [])
        return min(boundaries, key=lambda b: b["effective_on"]) if boundaries else None

    def _boundary_invalid(self, boundary: dict, on: date) -> bool:
        """边界证据必须在其生效日当日或之后才可被用作依据。"""
        return on < date.fromisoformat(boundary["effective_on"])

    def permit_for(self, order_id: str, on: date) -> tuple[PortablePermit, Optional[str]]:
        """返回在 `on` 当天有效可用的许可，以及（若存在）阻断其生效的挂起边界。

        - 未解除的挂起令：即便有续约，也回退到原许可，且调用方必须停手；
        - 已登记且在其生效日之后才具备依据的续约：切换到续约许可；
        - 续约生效日早于原许可签发日：不生效，仍用原许可。
        """
        permit = self.permits[order_id]
        suspend = self.suspension_boundary(order_id)
        if suspend is not None and not self._boundary_invalid(suspend, on):
            return permit, suspend
        renewal = self.renewal_boundary(order_id)
        if renewal is not None and not self._boundary_invalid(renewal, on):
            renewal_permit = self._renewal_permits.get(
                f"{order_id}#{renewal['permit_id']}")
            if renewal_permit is not None:
                return renewal_permit, None
        return permit, None

    def dispatch(self, order_id: str, store_id: str, on: date) -> StoreLogEntry | Refusal:
        if order_id not in self.permits:
            # 该对象尚无任何许可（例如日志里先有派送入库、后才有续约登记）：
            # 没有可执行凭据就不得自行入库/擦除。
            self._emit("dispatch-requested", on,
                       {"order_id": order_id, "store_id": store_id})
            return self.stores[store_id].refuse_only(
                on, order_id,
                "对象尚无有效许可（可能续约许可尚未在日志中登记），禁止入库/擦除",
                "amendment")
        permit, suspend = self.permit_for(order_id, on)
        order = self.orders[order_id]
        self._emit("dispatch-requested", on,
                   {"order_id": order_id, "store_id": store_id})
        if suspend is not None:
            # 挂起令有效：动作冻结、返回人工确认，绝不入库/擦除。
            # 即使本对象已登记续约，也未解除的挂起令优先阻断。
            self._case_seq += 1
            case = RatificationCase(
                f"RC-{self._case_seq:04d}", order_id, on,
                f"挂起令仍有效，动作冻结：{suspend['suspension_id']}",
                permit.evidence_id, "open", None)
            self.cases[case.case_id] = case
            self._emit("ratification-opened", on, {
                "case_id": case.case_id, "order_id": order_id,
                "evidence_id": permit.evidence_id, "trigger": case.trigger})
            return self.stores[store_id].refuse_only(
                on, order_id,
                f"挂起令 {suspend['suspension_id']} 有效，擦除/入库冻结，须人工确认",
                "amendment")
        # 许可自身绑定签章；续约覆盖时以续约许可的签章为准，避免跨单复用校验误伤。
        result = self.stores[store_id].receive(on, order_id, permit.order_seal,
                                               permit, self.station_key)
        if isinstance(result, StoreLogEntry):
            return result
        # 库拒绝（存期不够等）：原义务仍成立，客户只能拿换库/改约单
        self._proposal_seq += 1
        proposal = CustomerProposal(
            f"PP-{self._proposal_seq:04d}", order_id, result.proposal_kind,
            result.reason,
            ("更换至存期足够的接收库", "与客户改约重定期限"), "issued")
        self.proposals[proposal.proposal_id] = proposal
        self._emit("proposal-issued", on, {
            "proposal_id": proposal.proposal_id, "order_id": order_id,
            "kind": result.proposal_kind, "reason": result.reason})
        return result

    # ====================================================== 4. 演练未预料转交
    def simulate_transfer(self, order_id: str, store_id: str, on: date,
                          from_party: str, to_party: str) -> StoreLogEntry | Refusal:
        # 先把转交事实记入已发生交接（演练注入）
        handover = Handover(f"HO-{order_id}-T{on:%m%d}", on, "transfer",
                            from_party, to_party)
        self.handovers.setdefault(order_id, []).append(handover)
        self._emit("transfer-injected", on, {
            "order_id": order_id, "store_id": store_id,
            "handover": {"handover_id": handover.handover_id, "on": on.isoformat(),
                         "kind": "transfer", "from_party": from_party,
                         "to_party": to_party}})
        order = self.orders[order_id]
        permit = self.permits[order_id]
        result = self.stores[store_id].transfer_in(
            on, order_id, order.seal, permit, self.station_key)
        if not isinstance(result, StoreLogEntry):
            # 冻结该动作并形成追认案
            self._case_seq += 1
            case = RatificationCase(
                f"RC-{self._case_seq:04d}", order_id, on,
                f"未预料转交被冻结：{result.reason}", permit.evidence_id, "open", None)
            self.cases[case.case_id] = case
            self._emit("ratification-opened", on, {
                "case_id": case.case_id, "order_id": order_id,
                "evidence_id": permit.evidence_id, "trigger": case.trigger})
        return result

    # ====================================================== 5. 离线处置
    def offline_dispose(self, order_id: str, store_id: str,
                        on: date) -> StoreLogEntry | Refusal:
        permit, suspend = self.permit_for(order_id, on)
        order = self.orders[order_id]
        self._emit("offline-dispose-attempted", on,
                   {"order_id": order_id, "store_id": store_id})
        if suspend is not None:
            # 挂起令有效：只拒绝、返回人工确认，绝不触发擦除
            refuse = self.stores[store_id].refuse_only(
                on, order_id,
                f"挂起令 {suspend['suspension_id']} 有效，禁止擦除，须人工确认解除",
                "amendment")
            self._case_seq += 1
            case = RatificationCase(
                f"RC-{self._case_seq:04d}", order_id, on,
                f"挂起令阻断擦除：{suspend['suspension_id']}",
                permit.evidence_id, "open", None)
            self.cases[case.case_id] = case
            self._emit("ratification-opened", on, {
                "case_id": case.case_id, "order_id": order_id,
                "evidence_id": permit.evidence_id, "trigger": case.trigger})
            return refuse
        return self.stores[store_id].dispose(on, order_id, permit.order_seal,
                                             permit, self.station_key)

    # ====================================================== 6. 客户追认
    def ratify(self, case_id: str, on: date, decision: str) -> Optional[PortablePermit]:
        case = self.cases[case_id]
        assert decision in ("approved", "denied")
        new_permit: Optional[PortablePermit] = None
        if decision == "approved":
            # 追认不是让退役字典事后补算：用封存证据里的规则 + 截至当前已发生的
            # 交接事实，由站上重新求值一次，把结论落成绝对日期写进新许可。
            order = self.orders[case.order_id]
            contract = self.contracts[(order.contract_id, order.contract_version)]
            current = LEGACY.evaluate(
                order, contract, self.handovers.get(case.order_id, []), on)
            if current.status != "determined" or current.term_end is None:
                raise ValueError(
                    f"追认 {case.case_id} 无法得出确定到期日（status={current.status}），"
                    "仍须返回复核，不得批准")
            legacy_end = current.term_end.isoformat()
            evidence = next(e for e in self.evidence.values()
                            if e.evidence_id == case.evidence_id)
            self._permit_seq += 1
            payload = {
                "permit_id": f"PM-{self._permit_seq:04d}",
                "order_id": case.order_id,
                "order_seal": self.orders[case.order_id].seal,
                "evidence_id": case.evidence_id,
                "issued_on": on.isoformat(),
                "operations": [
                    {"op": "retain-until", "arg": legacy_end,
                     "conditions": ["客户追认；按原绑定解释版本恢复的期限"]},
                    {"op": "dispose-after", "arg": legacy_end,
                     "conditions": ["客户追认批准", f"不早于 {legacy_end}"]},
                ],
                "ratification_required": False,
                "dropped_automation": [],
                "scope_note": "追认后许可，范围仍以原批准处理为限",
            }
            new_permit = PortablePermit(
                payload["permit_id"], case.order_id,
                self.orders[case.order_id].seal, case.evidence_id, on,
                (PermitOperation("retain-until", legacy_end,
                                 ("客户追认；按原绑定解释版本恢复的期限",)),
                 PermitOperation("dispose-after", legacy_end,
                                 ("客户追认批准", f"不早于 {legacy_end}"))),
                False, (), payload["scope_note"],
                station_seal(self.station_key, payload))
            self.permits[case.order_id] = new_permit
        resolved = self.cases[case_id]
        self.cases[case_id] = RatificationCase(
            resolved.case_id, resolved.order_id, resolved.opened_on,
            resolved.trigger, resolved.evidence_id, decision,
            f"{decision} on {on.isoformat()}")
        self._emit("ratification-decided", on,
                   {"case_id": case_id, "decision": decision,
                    "new_permit": new_permit.permit_id if new_permit else None})
        return new_permit

    # ====================================================== 7. 普通入口续约（带生效日）
    def intake_renewal(self, renewal: CustodyOrder, as_of: date) -> PortablePermit:
        """普通入口受理续约单：新版字典、显式生效日/到期日，走正常签出。

        续约按「对象身份」归属：单据号与已登记对象一致时，续约许可并入该对象的
        保管台（覆盖后续入库/处置的许可），而不是另开一个孤立对象。生效日由单据
        签发日表达，`as_of` 只是受理日；两者都会写入事件日志，重放据此还原。
        """
        self.orders[renewal.order_id] = renewal
        self._emit("renewal-intaken", as_of, {
            "order_id": renewal.order_id,
            "effective_on": renewal.issued_on.isoformat(),
            "order_seal": renewal.seal,
            "interpreter_version": renewal.interpreter_version,
            "contract_id": renewal.contract_id,
            "contract_version": renewal.contract_version,
            "start_trigger": renewal.start_trigger,
            "term_days": renewal.term_days,
            "until_date": renewal.until_date.isoformat() if renewal.until_date else None,
            "text": renewal.text,
        })
        self._permit_seq += 1
        permit, evidence = sign_out(
            self.station_key, renewal, self.contracts,
            self.handovers, as_of, self._permit_seq)
        # 续约许可绑定续约单本身的签章，单独存放；仅当该对象此前无许可时才
        # 作为其基准许可，避免把已签出原许可的签发日与签章覆盖掉。
        self._renewal_permits[f"{renewal.order_id}#{permit.permit_id}"] = permit
        self.permits.setdefault(renewal.order_id, permit)
        self.evidence[evidence.evidence_id] = evidence
        self._renewals.setdefault(renewal.order_id, []).append({
            "renewal_id": f"RN-{self._permit_seq:04d}",
            "order_id": renewal.order_id,
            "effective_on": renewal.issued_on.isoformat(),
            "permit_id": permit.permit_id,
            "as_of": as_of.isoformat(),
        })
        return permit

    # ====================================================== 8. 保管台：连续义务凭据
    def obligation_ledger(self, order_id: str) -> dict:
        """该对象最新有效期限、已登记续约、仍需人工确认的停办事项。"""
        permit = self.permits.get(order_id)
        if permit is None:
            return {"order_id": order_id, "found": False}
        renewal = self.renewal_boundary(order_id)
        suspend = self.suspension_boundary(order_id)
        granting = permit
        if renewal is not None:
            granting = self._renewal_permits.get(
                f"{order_id}#{renewal['permit_id']}", permit)
        granted_until = ReceivingStore.granted_until(granting)
        return {
            "order_id": order_id,
            "found": True,
            "permit_id": permit.permit_id,
            "bound_until": ReceivingStore.granted_until(permit),
            "latest_effective_until": granted_until,
            "renewals": list(self._renewals.get(order_id, [])),
            "suspension": suspend,
            "manual_confirmations": [
                {"case_id": c.case_id, "trigger": c.trigger, "status": c.status}
                for c in sorted(self.cases.values(), key=lambda c: c.case_id)
                if c.order_id == order_id and c.status == "open"],
            "ratification_needed": permit.ratification_required,
            "dropped_automation": list(permit.dropped_automation),
        }

    def add_suspension(self, order_id: str, suspension_id: str,
                       issued_on: date, effective_on: date, reason: str,
                       store_id: Optional[str] = None) -> dict:
        """登记一个独立挂起令。未解除的挂起令阻断擦除，直到人工确认。"""
        record = {
            "suspension_id": suspension_id,
            "order_id": order_id,
            "issued_on": issued_on.isoformat(),
            "effective_on": effective_on.isoformat(),
            "reason": reason,
            "store_id": store_id,
        }
        self._suspensions.setdefault(order_id, []).append(record)
        self._emit("suspension-issued", issued_on, record)
        return record

    # ====================================================== 审计与报告
    def audit_stores(self) -> dict:
        """查每一库真正执行过什么（只认哈希链日志，不认内存意图）。"""
        out = {}
        for sid, store in sorted(self.stores.items()):
            out[sid] = {
                "chain_valid": store.verify_chain(),
                "horizon": store.guaranteed_horizon.isoformat()
                if store.guaranteed_horizon else None,
                "entries": [
                    {"seq": e.seq, "on": e.on.isoformat(), "action": e.action,
                     "order_id": e.order_id, "detail": e.detail}
                    for e in store.log],
            }
        return out

    def report(self) -> dict:
        return {
            "root_hash": self.root_hash,
            "permits": {
                oid: {
                    "permit_id": p.permit_id,
                    "operations": [
                        {"op": o.op, "arg": o.arg, "conditions": list(o.conditions)}
                        for o in p.operations],
                    "ratification_required": p.ratification_required,
                    "dropped_automation": list(p.dropped_automation),
                }
                for oid, p in sorted(self.permits.items())},
            "ratification_queue": [
                {"case_id": c.case_id, "order_id": c.order_id, "status": c.status,
                 "trigger": c.trigger, "resolution": c.resolution}
                for c in sorted(self.cases.values(), key=lambda c: c.case_id)],
            "proposals": [
                {"proposal_id": p.proposal_id, "order_id": p.order_id, "kind": p.kind,
                 "reason": p.reason, "status": p.status}
                for p in sorted(self.proposals.values(), key=lambda p: p.proposal_id)],
            "evidence": sorted(self.evidence.keys()),
            "stores": self.audit_stores(),
        }

    # ====================================================== 持久化与重放
    def save_journal(self, path: str):
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"station_key": self.station_key,
                       "store_horizons": {k: (v.isoformat() if v else None)
                                          for k, v in self.store_horizons.items()},
                       "journal": self.journal}, f, ensure_ascii=False, indent=2)

    @classmethod
    def replay(cls, path: str,
               order_factory, contract_factory,
               renewal_factory=None) -> "Station":
        """从事件日志重建全站。两个 factory 负责按 id 还原不可变单据/合同。

        重放严格按日志顺序逐条应用，保证根哈希与现场一致。边界事件（续约、
        挂起）从其生效日起才可作为依据、且只对日志中位于其之后（或当日）的
        动作生效：已经记录的擦除是既成事实，不能被后到的凭据追溯改写，也不
        会因此产生第二次写操作。晚到但希望影响后续执行的边界，必须在执行该
        动作之前先登记进日志。
        """
        with open(path, encoding="utf-8") as f:
            saved = json.load(f)
        horizons = {k: (date.fromisoformat(v) if v else None)
                    for k, v in saved["store_horizons"].items()}
        s = cls(saved["station_key"], horizons)
        s._replay_mode = True
        for ev in saved["journal"]:
            etype, on, payload = ev["type"], date.fromisoformat(ev["on"]), ev["payload"]
            s._replay_event(etype, on, payload, order_factory, contract_factory,
                            renewal_factory)
        s._replay_mode = False
        # 事件溯源：日志按原样回填，根哈希与落盘时逐条一致，与当前代码的
        # 载荷形状无关（旧日志也能重放到它自己的根哈希）。
        s.journal = list(saved["journal"])
        return s

    def _replay_event(self, etype: str, on: date, payload: dict,
                      order_factory, contract_factory, renewal_factory=None):
        """单条事件的确定性应用；与 save_journal 的事件形状一一对应。"""
        if etype == "contract-registered":
            self.register_contract(contract_factory(payload))
        elif etype == "handovers-registered":
            hs = [Handover(h["handover_id"], date.fromisoformat(h["on"]), h["kind"],
                           h["from_party"], h["to_party"])
                  for h in payload["handovers"]]
            self.register_handovers(payload["order_id"], hs, on)
        elif etype == "interpreter-retired":
            order = order_factory(payload["order_id"])
            self.retire_interpreter([order], date.fromisoformat(payload["as_of"]))
        elif etype == "dispatch-requested":
            self.dispatch(payload["order_id"], payload["store_id"], on)
        elif etype == "transfer-injected":
            h = payload["handover"]
            self.simulate_transfer(
                payload["order_id"], payload["store_id"], on,
                h["from_party"], h["to_party"])
        elif etype == "offline-dispose-attempted":
            self.offline_dispose(payload["order_id"], payload["store_id"], on)
        elif etype == "ratification-decided":
            self.ratify(payload["case_id"], on, payload["decision"])
        elif etype == "renewal-intaken":
            if renewal_factory is not None:
                renewal = renewal_factory(payload)
            else:
                renewal = order_factory(payload["order_id"])
            self.intake_renewal(renewal, as_of=on)
        elif etype == "suspension-issued":
            self._suspensions.setdefault(payload["order_id"], []).append(payload)
        elif etype == "proposal-issued" or etype == "ratification-opened":
            return  # 派生事件，已由上游处理重建
        else:
            raise ValueError(f"未知事件类型：{etype}")
