"""回执核验领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

「回执确认」不再无条件成功：必须沿现有动作调用链先校验确认凭据对应的
租约执行轮次，找不到轮次一律返回失败且回执保持未确认；确认成功后签发
绑定当时租约轮次的凭据，并由租约分配凭凭据受理结案、把结果回写本清单。
"""
from __future__ import annotations

from typing import Any

from app.services import rounds
from app.services.base import BaseModuleService
from app.store import store


class CallbackService(BaseModuleService):
    MODULE = "callback"
    ENTITY = "回执"
    OPERATION_TERM = "回执确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "回执编号", "关联租约", "回执状态", "回执时间", "负责人", "附注",
        rounds.F_ROUND_NO, rounds.F_ROUND_ALIAS, rounds.F_ROUND_LABEL,
        rounds.F_CLOSE_STATE, rounds.F_CLOSE_RESULT, rounds.F_CREDENTIAL_NO,
    ]
    REQUIRED_FIELDS = ["回执编号", "关联租约", "回执状态"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"回执确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ------------------------------------------------------------------
    # 按回执编号查询：兼容已有客户端的关键字/过滤查询，并返回正确轮次。
    # ------------------------------------------------------------------
    def find_by_receipt_no(self, receipt_no: str) -> dict[str, Any] | None:
        wanted = rounds.norm_ref(receipt_no)
        matches = [
            row for row in store.rows(self.MODULE)
            if rounds.norm_ref(row.get("回执编号")) == wanted
        ]
        if not matches:
            return None
        credentialed = [row for row in matches if isinstance(row.get(rounds.F_CREDENTIAL), dict)]
        # 同号多次提交时，优先返回带原轮凭据的记录，其次最新一条。
        return sorted(credentialed or matches, key=lambda row: rounds.to_int(row.get("id")))[-1]

    def find_by_business_no(self, business_no: str) -> dict[str, Any] | None:
        # 回执模块的首个业务字段就是回执编号；同号重复时回到原轮凭据记录。
        return self.find_by_receipt_no(business_no)

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action == "回执确认":
            return self._confirm_receipt(entry)
        return super()._run_action(entry_id, action)

    # ------------------------------------------------------------------
    # 回执确认调用链：资格校验 → 凭据签发 → 租约受理结案 → 结果回写。
    # ------------------------------------------------------------------
    def _confirm_receipt(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        receipt_no = rounds.norm_ref(entry.get("回执编号"))
        lease_ref = rounds.norm_ref(entry.get("关联租约"))
        if not receipt_no:
            return None, "回执缺少回执编号，无法签发确认凭据"
        if not lease_ref:
            return None, f"回执 {receipt_no} 缺少关联租约，找不到对应执行轮次，不能确认成功"

        credential = entry.get(rounds.F_CREDENTIAL)
        if isinstance(credential, dict) and credential.get(rounds.F_CREDENTIAL_NO):
            # 已签发过凭据：迟到答复/重复提交，只回放原轮处理结果。
            return self._replay_original_round(entry, credential)

        # 同号回执已在另一条记录上凭据结案：重复提交只认原轮。
        original = rounds.find_credentialed_receipt(receipt_no, exclude_id=entry.get("id"))
        if original is not None:
            return self._adopt_original_credential(entry, original)

        # 首次确认：关联租约必须存在对应的执行轮次，否则不得确认成功。
        resolution = rounds.resolve_current_round(lease_ref)
        if resolution is None:
            return None, (
                f"关联租约「{lease_ref}」不存在对应的执行轮次，"
                f"回执 {receipt_no} 找不到结案轮次，回执确认不予通过（保持未确认）"
            )
        lease_row, ordinal = resolution

        credential = rounds.build_credential(entry, lease_row, ordinal)
        closure = rounds.accept_credential_closure(credential)
        if not closure.get("ok"):
            return None, closure.get("message") or "确认凭据受理结案失败"

        rounds.apply_round_fields(entry, credential)
        rounds.sync_receipt_from_round(entry, closure["lease_row"], ordinal)
        entry[rounds.F_CREDENTIAL] = credential
        entry["status"] = self.ACTION_RULES["回执确认"]
        entry["pending"] = False
        entry["abnormal"] = False
        rounds.append_event(
            entry,
            "回执确认成功并签发确认凭据",
            凭据编号=credential[rounds.F_CREDENTIAL_NO],
            租约轮次=rounds.round_label(lease_row.get("租约编号", lease_ref), ordinal),
        )

        adopted = closure.get("adopted") or entry.get(rounds.F_CLOSE_RESULT) or "回执结案"
        if closure.get("late_adoption"):
            message = (
                f"回执 {receipt_no} 对应租约 {lease_ref} 第{ordinal}轮此前已按「{adopted}」结案，"
                f"确认凭据已登记该轮实际采用结果，未重复结案"
            )
        elif closure.get("idempotent"):
            message = f"回执 {receipt_no} 的确认凭据已受理，原轮结果为「{adopted}」"
        else:
            message = (
                f"回执 {receipt_no} 确认成功：已签发凭据 {credential[rounds.F_CREDENTIAL_NO]}，"
                f"租约 {lease_ref} 第{ordinal}轮按该轮回执结案（{adopted}）"
            )
        return entry, message

    def _replay_original_round(
        self, entry: dict[str, Any], credential: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        """带凭据的回执再次提交（迟到补报/重复点击）：锁定原轮回放。"""
        resolution = rounds.resolve_round_by_credential(credential)
        if resolution is None:
            return None, (
                f"回执 {entry.get('回执编号')} 的确认凭据 {credential.get(rounds.F_CREDENTIAL_NO)} "
                f"指向的租约轮次已缺失，无法追查原轮处理结果，不能确认成功"
            )
        lease_row, ordinal = resolution
        closure = rounds.accept_credential_closure(credential)
        if not closure.get("ok"):
            return None, closure.get("message") or "原轮凭据回放失败"

        rounds.apply_round_fields(entry, credential)
        rounds.sync_receipt_from_round(entry, lease_row, ordinal)
        entry["status"] = self.ACTION_RULES["回执确认"]
        entry["pending"] = False
        entry["abnormal"] = False
        rounds.append_event(
            entry,
            "迟到回执重复提交，按原轮处理结果回放",
            凭据编号=credential.get(rounds.F_CREDENTIAL_NO),
            实际结果=entry.get(rounds.F_CLOSE_RESULT),
        )
        lease_no = credential.get("租约编号") or entry.get("关联租约")
        return entry, (
            f"回执 {entry.get('回执编号')} 为迟到/重复提交，只认原轮 "
            f"{rounds.round_label(lease_no, ordinal)} 的处理结果：{entry.get(rounds.F_CLOSE_RESULT)}"
        )

    def _adopt_original_credential(
        self, entry: dict[str, Any], original: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        """同号新回执行重复送达：沿用原回执的凭据与原轮结果，不触碰当前新轮。"""
        credential = dict(original.get(rounds.F_CREDENTIAL))
        resolution = rounds.resolve_round_by_credential(credential)
        if resolution is None:
            return None, f"同号原回执 {original.get('回执编号')} 的租约轮次已缺失，无法认定重复提交"
        lease_row, ordinal = resolution
        rounds.accept_credential_closure(credential)

        entry[rounds.F_CREDENTIAL] = credential
        rounds.apply_round_fields(entry, credential)
        rounds.sync_receipt_from_round(entry, lease_row, ordinal)
        entry["status"] = self.ACTION_RULES["回执确认"]
        entry["pending"] = False
        entry["abnormal"] = False
        entry["重复提交"] = True
        entry["原回执id"] = original.get("id")
        rounds.append_event(
            entry,
            "同号回执重复提交，沿用原轮确认凭据结果",
            原回执id=original.get("id"),
            凭据编号=credential.get(rounds.F_CREDENTIAL_NO),
        )
        return entry, (
            f"回执 {entry.get('回执编号')} 与原回执（id={original.get('id')}）同号，"
            f"重复提交只认原轮 {rounds.round_label(credential.get('租约编号', ''), ordinal)} "
            f"结果：{entry.get(rounds.F_CLOSE_RESULT)}"
        )

    def after_action(self, entry: dict[str, Any], action: str) -> None:
        # 回执侧撤回/清理若带确认凭据，同步把凭据所绑定的原轮置为撤回并回写，
        # 保证从原回执能看到该轮实际采用的结果。
        if action == "撤回记录":
            credential = entry.get(rounds.F_CREDENTIAL)
            if isinstance(credential, dict) and credential.get("租约记录id") is not None:
                resolution = rounds.resolve_round_by_credential(credential)
                if resolution is not None:
                    lease_row, _ordinal = resolution
                    updated = rounds.withdraw_round(
                        lease_row,
                        source="回执撤回",
                        detail=f"回执 {entry.get('回执编号')} 被撤回记录",
                    )
                    rounds.sync_receipt_from_round(entry, updated)
