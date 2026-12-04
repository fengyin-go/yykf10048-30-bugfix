"""超时回收领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

「回收确认」是租约轮次的清理结案路径：确认后按超时记录上的租约编号
（可选轮次）定位被回收的租约轮次，把清理结果回写到凭确认凭据绑定该轮
的原回执，使迟到回执重复提交时只能读到原轮实际采用的结果。
"""
from __future__ import annotations

from app.services import rounds
from app.services.base import BaseModuleService


class TimeoutService(BaseModuleService):
    MODULE = "timeout"
    ENTITY = "超时回收"
    OPERATION_TERM = "回收确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "租约编号", "超时时长", "回收时间", "回收原因", "负责人", "附注",
        rounds.F_ROUND_NO, "租约记录id",
    ]
    REQUIRED_FIELDS = ["租约编号", "超时时长", "回收时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"回收确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def after_action(self, entry, action):
        if action == "回收确认":
            rounds.cleanup_for_lease_ref(
                entry.get("租约编号", ""),
                source="超时回收",
                detail=str(entry.get("回收原因") or entry.get("附注") or "超时回收确认"),
                round_no=entry.get(rounds.F_ROUND_NO),
                lease_id=entry.get("租约记录id"),
            )
