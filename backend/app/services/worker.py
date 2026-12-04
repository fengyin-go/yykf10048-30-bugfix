"""执行器状态领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.services import rounds
from app.services.base import BaseModuleService
from app.store import store


class WorkerService(BaseModuleService):
    def after_create(self, entry):
        try:
            last = datetime.strptime(entry.get("上次心跳", ""), "%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            return
        if datetime.now() - last <= timedelta(seconds=30):
            return
        entry["abnormal"] = True
        # 执行器断线：其名下租约轮次按撤回处置，并把结果回写到原凭据回执。
        for lease_row in store.rows("lease"):
            if lease_row.get("负责人") == entry.get("执行器编号"):
                rounds.withdraw_round(
                    lease_row,
                    source="执行器断线",
                    detail=f"执行器 {entry.get('执行器编号', '')} 心跳超时断线",
                )

    MODULE = "worker"
    ENTITY = "执行器"
    OPERATION_TERM = "状态确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["执行器编号", "运行状态", "当前任务", "上次心跳", "负责人", "附注"]
    REQUIRED_FIELDS = ["执行器编号", "运行状态", "当前任务"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"状态确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
