"""回执确认凭据与租约轮次领域逻辑。

修复要点：

1. 回执确认不再无条件把回执置为「已确认」，而是先按「关联租约」解析出
   当时存在的租约执行轮次；找不到轮次一律拒绝确认。
2. 确认成功时签发**确认凭据**，把回执编号、租约编号、租约轮次和精确的
   租约记录 id 快照绑定在一起——即使同号租约之后被重新分配（产生新一轮），
   旧凭据仍可追查当时的轮次，旧回执也不会误办新一轮。
3. 租约分配凭确认凭据受理结案（``accept_credential_closure``），结案结果
   原子回写回执清单；重复提交迟到回执只回放原轮的处理结果。
4. 超时回收/撤回等清理确认落到具体轮次后，同样把实际采用的结果回写到
   原回执，保证从原 Cxx 能看出原轮最终结果。

所有跨模块写回都通过 ``Store.save_module`` 复用动作链外层事务，避免
「改了别的模块的内存对象但没有落库」的问题。
"""
from __future__ import annotations

from typing import Any

from app.store import store


# 回执/租约上用于记录轮次与结案结果的字段名集中在此，便于服务层复用。
F_CREDENTIAL = "确认凭据"
F_CREDENTIAL_NO = "凭据编号"
F_ROUND_NO = "租约轮次"
F_ROUND_ALIAS = "轮次"
F_ROUND_LABEL = "轮次标识"
F_CLOSE_STATE = "结案状态"
F_CLOSE_RESULT = "结案结果"
F_CLOSE_TIME = "结案时间"
F_CLOSE_RECEIPT = "结案回执"
F_EVENTS = "处理记录"


def now_text() -> str:
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def norm_ref(value: Any) -> str:
    return str(value if value is not None else "").strip()


def to_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def append_event(record: dict[str, Any], event: str, **extra: Any) -> None:
    events = record.setdefault(F_EVENTS, [])
    if not isinstance(events, list):
        events = []
        record[F_EVENTS] = events
    item: dict[str, Any] = {"时间": now_text(), "事件": event}
    item.update({k: v for k, v in extra.items() if v is not None})
    events.append(item)


# ---------------------------------------------------------------------------
# 租约轮次解析
# ---------------------------------------------------------------------------

def lease_matches_ref(lease_row: dict[str, Any], ref: str) -> bool:
    """租约引用匹配：先按租约编号精确（忽略大小写/空白），再按记录 id。"""
    ref = norm_ref(ref)
    if not ref:
        return False
    lease_no = norm_ref(lease_row.get("租约编号"))
    if lease_no and lease_no.casefold() == ref.casefold():
        return True
    if str(lease_row.get("id", "")) == ref:
        return True
    return False


def lease_rounds(ref: str) -> list[dict[str, Any]]:
    """返回某个租约编号（或 id）下的全部轮次记录，按分配先后（id）排序。"""
    rows = [row for row in store.rows("lease") if lease_matches_ref(row, ref)]
    rows.sort(key=lambda row: to_int(row.get("id")))
    return rows


def round_ordinal(lease_row: dict[str, Any], siblings: list[dict[str, Any]] | None = None) -> int:
    """轮次号：优先使用分配时写入的 ``租约轮次``，否则按同号租约中的次序推算。"""
    stored = lease_row.get(F_ROUND_NO, lease_row.get(F_ROUND_ALIAS))
    if stored not in (None, ""):
        value = to_int(stored, 0)
        if value > 0:
            return value
    if siblings is None:
        siblings = lease_rounds(lease_row.get("租约编号", ""))
    try:
        return siblings.index(lease_row) + 1
    except ValueError:
        # 不同次读取得到的是不同 dict 对象，按记录 id 定位次序。
        target_id = lease_row.get("id")
        for index, row in enumerate(siblings):
            if row.get("id") == target_id:
                return index + 1
        return 1


def next_round_number(lease_no: str, new_entry: dict[str, Any] | None = None) -> int:
    """同号租约再次分配时，轮次号递增。"""
    siblings = [
        row for row in store.rows("lease")
        if norm_ref(row.get("租约编号")).casefold() == norm_ref(lease_no).casefold()
    ]
    existing = [row for row in siblings if new_entry is None or row is not new_entry]
    numbers = [
        to_int(row.get(F_ROUND_NO, row.get(F_ROUND_ALIAS)), 0)
        for row in existing
    ]
    numbers = [n for n in numbers if n > 0]
    return max(numbers + [len(existing)], default=0) + 1


def round_label(lease_no: str, ordinal: int) -> str:
    return f"{norm_ref(lease_no)}#R{ordinal}"


def set_round_number(record: dict[str, Any], ordinal: int, lease_no: str | None = None) -> None:
    """同时写入规范字段「租约轮次」与兼容别名「轮次」及轮次标识。"""
    record[F_ROUND_NO] = ordinal
    record[F_ROUND_ALIAS] = ordinal
    if lease_no is None:
        lease_no = norm_ref(record.get("租约编号"))
    record[F_ROUND_LABEL] = round_label(lease_no, ordinal)


def resolve_current_round(ref: str) -> tuple[dict[str, Any], int] | None:
    """首次确认新回执时，回执属于该租约当前（最新一次分配）轮次。"""
    rounds = lease_rounds(ref)
    if not rounds:
        return None
    current = rounds[-1]
    return current, round_ordinal(current, rounds)


def find_lease_row_by_id(lease_id: Any) -> dict[str, Any] | None:
    if lease_id is None:
        return None
    return store.find("lease", to_int(lease_id))


def resolve_round_by_credential(credential: dict[str, Any]) -> tuple[dict[str, Any], int] | None:
    """按凭据快照精确定位当时的租约轮次（优先租约记录 id 围栏）。"""
    lease_row = find_lease_row_by_id(credential.get("租约记录id"))
    ordinal = to_int(credential.get(F_ROUND_NO), 0)
    if lease_row is not None:
        siblings = lease_rounds(lease_row.get("租约编号", ""))
        if ordinal <= 0:
            ordinal = round_ordinal(lease_row, siblings)
        return lease_row, ordinal
    lease_no = norm_ref(credential.get("租约编号") or credential.get("关联租约"))
    if lease_no:
        rounds = lease_rounds(lease_no)
        for row in rounds:
            if ordinal and round_ordinal(row, rounds) == ordinal:
                return row, ordinal
        if rounds:
            return rounds[-1], round_ordinal(rounds[-1], rounds)
    return None


def round_snapshot(lease_row: dict[str, Any], ordinal: int | None = None) -> dict[str, Any]:
    if ordinal is None:
        ordinal = round_ordinal(lease_row)
    return {
        "租约记录id": lease_row.get("id"),
        "租约编号": lease_row.get("租约编号"),
        F_ROUND_NO: ordinal,
        F_ROUND_LABEL: round_label(lease_row.get("租约编号", ""), ordinal),
        F_CLOSE_STATE: lease_row.get(F_CLOSE_STATE),
        F_CLOSE_RESULT: lease_row.get(F_CLOSE_RESULT),
        F_CLOSE_RECEIPT: lease_row.get(F_CLOSE_RECEIPT),
        "status": lease_row.get("status"),
    }


# ---------------------------------------------------------------------------
# 确认凭据
# ---------------------------------------------------------------------------

def build_credential(receipt: dict[str, Any], lease_row: dict[str, Any], ordinal: int) -> dict[str, Any]:
    """为「回执 × 当时租约轮次」签发可追查的确认凭据快照。"""
    receipt_no = norm_ref(receipt.get("回执编号"))
    lease_no = norm_ref(lease_row.get("租约编号"))
    credential_no = f"CRD-{receipt_no}-{lease_no}-R{ordinal}-L{lease_row.get('id')}"
    return {
        F_CREDENTIAL_NO: credential_no,
        "凭据类型": "回执确认结案凭据",
        "回执编号": receipt_no,
        "关联租约": lease_no,
        "租约编号": lease_no,
        F_ROUND_NO: ordinal,
        F_ROUND_LABEL: round_label(lease_no, ordinal),
        "租约记录id": lease_row.get("id"),
        "签发时间": now_text(),
        "状态": "已签发",
        "受理方式": "回执确认调用链",
    }


def find_credentialed_receipt(receipt_no: str, exclude_id: Any = None) -> dict[str, Any] | None:
    """按回执编号找已带凭据的原回执（用于同号重复提交认原轮）。"""
    receipt_no = norm_ref(receipt_no)
    for row in store.rows("callback"):
        if exclude_id is not None and row.get("id") == exclude_id:
            continue
        if norm_ref(row.get("回执编号")) == receipt_no and isinstance(row.get(F_CREDENTIAL), dict):
            return row
    return None


def apply_round_fields(receipt: dict[str, Any], credential: dict[str, Any]) -> None:
    """把凭据中的轮次快照平铺到回执清单行，便于按回执编号直接读到正确轮次。"""
    ordinal = to_int(credential.get(F_ROUND_NO), 0)
    lease_no = norm_ref(credential.get("租约编号") or credential.get("关联租约"))
    receipt[F_CREDENTIAL_NO] = credential.get(F_CREDENTIAL_NO)
    receipt[F_ROUND_NO] = ordinal
    receipt[F_ROUND_ALIAS] = ordinal
    receipt[F_ROUND_LABEL] = credential.get(F_ROUND_LABEL) or round_label(lease_no, ordinal)
    receipt["租约记录id"] = credential.get("租约记录id")


def sync_receipt_from_round(receipt: dict[str, Any], lease_row: dict[str, Any], ordinal: int | None = None) -> None:
    """把租约轮次的实际结案结果回写到原回执（结果回写回执清单）。"""
    if ordinal is None:
        ordinal = round_ordinal(lease_row)
    lease_no = norm_ref(lease_row.get("租约编号"))
    receipt[F_ROUND_NO] = ordinal
    receipt[F_ROUND_ALIAS] = ordinal
    receipt[F_ROUND_LABEL] = lease_row.get(F_ROUND_LABEL) or round_label(lease_no, ordinal)
    receipt["租约记录id"] = lease_row.get("id")
    state = lease_row.get(F_CLOSE_STATE)
    result = norm_ref(lease_row.get(F_CLOSE_RESULT))
    if state == "已结案":
        receipt[F_CLOSE_STATE] = "已结案"
        receipt[F_CLOSE_RESULT] = result or "回执结案"
    elif state == "已清理":
        receipt[F_CLOSE_STATE] = "已清理"
        receipt[F_CLOSE_RESULT] = result or "超时回收清理"
    elif state == "已撤回":
        receipt[F_CLOSE_STATE] = "已撤回"
        receipt[F_CLOSE_RESULT] = result or "租约撤回"
    if lease_row.get(F_CLOSE_TIME):
        receipt[F_CLOSE_TIME] = lease_row.get(F_CLOSE_TIME)


# ---------------------------------------------------------------------------
# 租约分配凭凭据受理结案
# ---------------------------------------------------------------------------

def record_audit(event_type: str, lease_no: str, detail: str) -> None:
    """留一条审计轨迹，让凭据/轮次的每次关键处理可追查。"""
    try:
        rows = store.rows("audit")
        next_id = max((to_int(row.get("id")) for row in rows), default=0) + 1
        rows.append({
            "id": next_id,
            "status": "已确认",
            "pending": False,
            "abnormal": False,
            "事件时间": now_text(),
            "事件类型": event_type,
            "租约编号": lease_no,
            "操作详情": detail,
            "负责人": "",
            "附注": "回执确认凭据链",
        })
        store.save_module("audit", rows)
    except Exception:  # 审计留痕失败不应阻断结案主链
        pass


def accept_credential_closure(credential: dict[str, Any]) -> dict[str, Any]:
    """租约分配用确认凭据受理结案请求。

    返回 ``{"ok", "adopted", "idempotent", "late_adoption", "round", "lease_row"}``。
    凭据精确围栏到签发时的租约记录 id；同凭据重复受理只回放原结果；
    原轮已被清理/撤回时不被迟到凭据覆盖，只回写实际采用结果。
    """
    receipt_no = norm_ref(credential.get("回执编号"))
    lease_no = norm_ref(credential.get("租约编号") or credential.get("关联租约"))
    ordinal = to_int(credential.get(F_ROUND_NO), 0)

    lease_rows = store.rows("lease")
    lease_row = None
    lease_id = credential.get("租约记录id")
    if lease_id is not None:
        lease_row = next((row for row in lease_rows if row.get("id") == lease_id), None)
    if lease_row is None and lease_no:
        siblings = [row for row in lease_rows if lease_matches_ref(row, lease_no)]
        if ordinal:
            for row in siblings:
                if round_ordinal(row, siblings) == ordinal:
                    lease_row = row
                    break
        if lease_row is None and siblings:
            lease_row = siblings[-1]

    if lease_row is None:
        return {
            "ok": False,
            "message": f"确认凭据 {credential.get(F_CREDENTIAL_NO, '')} 指向的租约轮次 {lease_no}#R{ordinal} 不存在",
            "round": None,
            "lease_row": None,
        }

    if ordinal <= 0:
        ordinal = round_ordinal(lease_row)
    cred_no = norm_ref(credential.get(F_CREDENTIAL_NO))
    state = lease_row.get(F_CLOSE_STATE)

    # 同一凭据/同一回执重复受理：幂等返回原轮处理结果。
    if state == "已结案" and (
        lease_row.get(F_CLOSE_RECEIPT) == receipt_no
        or lease_row.get(F_CREDENTIAL_NO) == cred_no
        or lease_row.get(F_CREDENTIAL) == cred_no
    ):
        return {
            "ok": True,
            "idempotent": True,
            "adopted": lease_row.get(F_CLOSE_RESULT) or "回执结案",
            "round": round_snapshot(lease_row, ordinal),
            "lease_row": lease_row,
        }

    # 原轮已由清理/撤回等路径结案：迟到凭据不得改写实际采用的结果。
    if state in ("已清理", "已撤回"):
        append_event(
            lease_row,
            "迟到确认凭据到达，原轮已按其他结果结案",
            回执编号=receipt_no,
            凭据编号=cred_no,
            实际结果=lease_row.get(F_CLOSE_RESULT),
        )
        store.save_module("lease", lease_rows)
        record_audit(
            "回执凭据迟到回放",
            norm_ref(lease_row.get("租约编号")),
            f"回执 {receipt_no} 凭据 {cred_no} 命中原轮 {ordinal}，实际采用：{lease_row.get(F_CLOSE_RESULT)}",
        )
        return {
            "ok": True,
            "idempotent": True,
            "late_adoption": True,
            "adopted": lease_row.get(F_CLOSE_RESULT) or state,
            "round": round_snapshot(lease_row, ordinal),
            "lease_row": lease_row,
        }

    # 轮次仍在执行：凭凭据按该轮回执结案。
    lease_row[F_CLOSE_STATE] = "已结案"
    lease_row[F_CLOSE_RESULT] = "回执结案"
    lease_row[F_CLOSE_RECEIPT] = receipt_no
    lease_row[F_CREDENTIAL_NO] = cred_no
    lease_row[F_CREDENTIAL] = cred_no
    lease_row[F_CLOSE_TIME] = credential.get("签发时间") or now_text()
    lease_row["status"] = "已确认"
    lease_row["pending"] = False
    lease_row["abnormal"] = False
    set_round_number(lease_row, ordinal, norm_ref(lease_row.get("租约编号", lease_no)))
    append_event(
        lease_row,
        "确认凭据受理结案",
        回执编号=receipt_no,
        凭据编号=cred_no,
    )
    store.save_module("lease", lease_rows)
    record_audit(
        "回执凭据结案",
        norm_ref(lease_row.get("租约编号")),
        f"回执 {receipt_no} 凭 {cred_no} 受理租约 {lease_row.get('租约编号')} 第{ordinal}轮结案",
    )
    return {
        "ok": True,
        "idempotent": False,
        "adopted": "回执结案",
        "round": round_snapshot(lease_row, ordinal),
        "lease_row": lease_row,
    }


# ---------------------------------------------------------------------------
# 清理/撤回确认 → 轮次处置 → 原回执回写
# ---------------------------------------------------------------------------

def apply_round_cleanup(
    lease_row: dict[str, Any],
    *,
    source: str,
    detail: str = "",
    cleanup_result: str | None = None,
    lease_rows: list[dict[str, Any]] | None = None,
) -> None:
    """把超时回收/清理确认落到一个租约轮次，并回写该轮凭据回执。"""
    if lease_rows is None:
        lease_rows = store.rows("lease")
        lease_row = next((row for row in lease_rows if row.get("id") == lease_row.get("id")), lease_row)
    ordinal = round_ordinal(lease_row, lease_rows)
    lease_no = norm_ref(lease_row.get("租约编号"))
    prior_result = lease_row.get(F_CLOSE_RESULT)
    if lease_row.get(F_CLOSE_STATE) == "已结案" and prior_result == "回执结案":
        # 此前凭回执凭据正常结案；清理确认是更晚的正式处置，记录原凭据结论
        # 以便追查，但轮次「实际采用结果」以本次清理确认为准并回写原回执。
        lease_row["凭据结案结果"] = prior_result
        append_event(lease_row, f"{source}确认覆盖为清理结案（原回执凭据结论：{prior_result}）", 详情=detail)
    else:
        append_event(lease_row, f"{source}确认，轮次清理结案", 详情=detail)
    lease_row[F_CLOSE_STATE] = "已清理"
    lease_row[F_CLOSE_RESULT] = cleanup_result or f"{source}清理结案"
    lease_row[F_CLOSE_TIME] = now_text()
    lease_row["status"] = "已确认"
    lease_row["pending"] = False

    # 回写所有凭据精确指向该轮的回执清单行。
    callback_rows = store.rows("callback")
    changed = False
    for receipt in callback_rows:
        credential = receipt.get(F_CREDENTIAL)
        pinned = isinstance(credential, dict) and credential.get("租约记录id") == lease_row.get("id")
        if not pinned:
            continue
        sync_receipt_from_round(receipt, lease_row, ordinal)
        append_event(receipt, f"{source}确认回写原轮结果", 详情=detail)
        changed = True
    if changed:
        store.save_module("callback", callback_rows)
    store.save_module("lease", lease_rows)  # 确保轮次处置随外层事务落库
    record_audit(
        f"{source}确认",
        lease_no,
        f"租约 {lease_no} 第{ordinal}轮：{detail or lease_row.get(F_CLOSE_RESULT)}",
    )


def cleanup_for_lease_ref(
    lease_ref: str,
    *,
    source: str,
    detail: str = "",
    round_no: Any = None,
    lease_id: Any = None,
) -> list[dict[str, Any]]:
    """按租约编号（可选轮次/id）执行清理确认；同号多轮且未指定时清理被改派的旧轮。"""
    lease_rows = store.rows("lease")
    targets: list[dict[str, Any]] = []
    if lease_id is not None:
        row = next((r for r in lease_rows if r.get("id") == lease_id), None)
        if row is not None:
            targets.append(row)
    if not targets and norm_ref(lease_ref):
        rounds = [row for row in lease_rows if lease_matches_ref(row, lease_ref)]
        rounds.sort(key=lambda row: to_int(row.get("id")))
        wanted = to_int(round_no, 0)
        if wanted > 0:
            targets = [row for row in rounds if round_ordinal(row, rounds) == wanted]
        elif len(rounds) == 1:
            targets = rounds
        elif len(rounds) > 1:
            # 同号租约已改派：最新一条是当前轮，其余为已被替换的旧轮，
            # 超时/清理确认针对旧轮回收。
            targets = rounds[:-1]
    for row in targets:
        apply_round_cleanup(row, source=source, detail=detail, lease_rows=lease_rows)
    return targets


def withdraw_round(lease_row: dict[str, Any], *, source: str, detail: str = "") -> dict[str, Any]:
    """租约撤回/执行器断线导致的轮次撤回，并回写原凭据回执。返回落库的轮次行。"""
    lease_rows = store.rows("lease")
    target = next((row for row in lease_rows if row.get("id") == lease_row.get("id")), lease_row)
    ordinal = round_ordinal(target, lease_rows)
    target["status"] = "已撤回"
    target["pending"] = False
    target["abnormal"] = True
    if target.get(F_CLOSE_RESULT) == "回执结案":
        target["凭据结案结果"] = "回执结案"
    target[F_CLOSE_STATE] = "已撤回"
    target[F_CLOSE_RESULT] = "租约撤回"
    target[F_CLOSE_TIME] = now_text()
    append_event(target, f"{source}，轮次撤回（实际采用结果：租约撤回）", 详情=detail)

    callback_rows = store.rows("callback")
    changed = False
    for receipt in callback_rows:
        credential = receipt.get(F_CREDENTIAL)
        if isinstance(credential, dict) and credential.get("租约记录id") == target.get("id"):
            sync_receipt_from_round(receipt, target, ordinal)
            append_event(receipt, f"{source}回写原轮撤回结果", 详情=detail)
            changed = True
    if changed:
        store.save_module("callback", callback_rows)
    store.save_module("lease", lease_rows)
    record_audit(source, norm_ref(target.get("租约编号")), f"租约第{ordinal}轮撤回：{detail}")
    return target
