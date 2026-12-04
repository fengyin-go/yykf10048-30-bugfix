"""租约分配领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

同号租约每次登记分配都视为一个新的执行轮次（``轮次`` 递增）。回执核验
签发的确认凭据精确围栏到某一轮；租约分配通过 :meth:`accept_closure`
凭凭据受理结案，并把结案结果保留在本轮记录上供回执清单回写与追查。
"""
from __future__ import annotations

from typing import Any

from app.services import rounds
from app.services.base import BaseModuleService
from app.store import store


class LeaseService(BaseModuleService):
    MODULE = "lease"
    ENTITY = "租约"
    OPERATION_TERM = "租约确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "租约编号", "任务类型", "分配时间", "过期时间", "负责人", "附注",
        rounds.F_ROUND_NO, rounds.F_ROUND_LABEL, rounds.F_CLOSE_STATE,
        rounds.F_CLOSE_RESULT, rounds.F_CLOSE_RECEIPT, rounds.F_CREDENTIAL_NO,
    ]
    REQUIRED_FIELDS = ["租约编号", "任务类型", "分配时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"租约确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def after_create(self, entry):
        # 同号租约再次分配 = 新的执行轮次，轮次号在登记时固化，
        # 之后即使同号旧轮被改派，凭据仍能追到当时轮次。
        lease_no = entry.get("租约编号", "")
        if lease_no:
            ordinal = rounds.next_round_number(lease_no, new_entry=entry)
            rounds.set_round_number(entry, ordinal, lease_no)
        # 基类登记时会为所有 LIST_FIELDS 预填 None，这里无条件初始化轮次状态。
        entry[rounds.F_CLOSE_STATE] = "进行中"

        # 配额扣减属于跨模块写回，必须显式落库（动作链外层只提交本模块记录）。
        quota_rows = store.rows("quota")
        ttype = entry.get("任务类型", "")
        for row in quota_rows:
            if row.get("配额名称", "") == ttype:
                rem = rounds.to_int(row.get("剩余额度", 0))
                if rem <= 0:
                    entry["abnormal"] = True
                    entry["附注"] = "配额已用完"
                else:
                    row["剩余额度"] = str(rem - 1)
                break
        store.save_module("quota", quota_rows)

    def after_action(self, entry, action):
        if action == "撤回记录" or entry.get("status") == "已撤回":
            # 租约撤回（含执行端断线后的撤回）落轮次处置并回写原凭据回执。
            rounds.withdraw_round(
                entry,
                source="租约撤回",
                detail=f"租约 {entry.get('租约编号', '')} 被撤回",
            )
            self._append_deadletter(entry, "租约超时未确认")

        if action == "回收确认":
            # 兼容直接在租约模块发起的回收确认：按租约编号清理对应轮次。
            rounds.cleanup_for_lease_ref(
                entry.get("租约编号", ""),
                source="回收确认",
                detail=entry.get("附注", "") or "租约回收确认",
                round_no=entry.get(rounds.F_ROUND_NO),
                lease_id=entry.get("id"),
            )
            self._append_deadletter(entry, "租约超时未确认")

    def _append_deadletter(self, entry: dict[str, Any], reason: str) -> None:
        dead_rows = store.rows("deadletter")
        did = max((rounds.to_int(r.get("id")) for r in dead_rows), default=0) + 1
        dead_rows.append({
            "id": did,
            "死信编号": f"DL-{entry['id']}",
            "原始队列": entry.get("任务类型", ""),
            "失败原因": reason,
            "重投次数": 0,
            "负责人": entry.get("负责人", ""),
            "附注": "",
            "status": "草稿",
            "pending": True,
            "abnormal": True,
        })
        store.save_module("deadletter", dead_rows)

    # ------------------------------------------------------------------
    # 租约分配用确认凭据受理结案请求（回执确认调用链的租约侧入口）。
    # ------------------------------------------------------------------
    def accept_closure(self, credential: dict[str, Any]) -> dict[str, Any]:
        active = store.active.get()
        if active is not None:
            # 已在回执确认的事务链中：复用同一事务与连接做跨模块回写。
            return rounds.accept_credential_closure(credential)
        with store.edit(self.MODULE):
            return rounds.accept_credential_closure(credential)
