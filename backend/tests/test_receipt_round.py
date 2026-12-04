# S11 回归测试：回执确认凭据与租约轮次结案围栏。
# 场景口径来自任务验收描述：
#  1) 关联 L30 不存在时确认 C30 -> 未确认；
#  2) 建 L31 正常轮次并确认 C31 -> 可按回执编号读到正确轮次；
#  3) L31 同号改派后旧 C31 不得误办新轮；已有清理确认时原 C31 显示实际采用结果；
#  4) 新一轮真实新回执 C32 独立结案，原轮补报不更改新轮结果；
#  5) 重复提交迟到回执只认原轮处理结果，凭据可追查当时轮次。
import pytest

from app.services import SERVICES
from app.store import store


@pytest.fixture()
def fresh_store(tmp_path):
    """把全局仓库切到临时库（在同一单例上重新初始化），结束恢复原路径。"""
    original_path = store.path
    store.__init__(tmp_path / "receipt_round.sqlite3")
    try:
        yield store
    finally:
        store.__init__(original_path)


def create(module, values):
    entry, missing = SERVICES[module].create_entry(values)
    assert entry is not None, missing
    return entry


def act(module, entry_id, action="回执确认"):
    return SERVICES[module].run_action(entry_id, action)


def test_c30_confirm_with_missing_l30_stays_unconfirmed(fresh_store):
    cb = SERVICES["callback"]
    c30 = create("callback", {
        "回执编号": "C30", "关联租约": "L30", "回执状态": "已完成",
        "回执时间": "2026-12-04 09:00", "负责人": "EXEC-1",
    })
    entry, message = act("callback", c30["id"])
    assert entry is None
    assert "轮次" in message
    row = cb.get_entry(c30["id"])
    assert row["status"] != "已确认"
    assert not row.get("确认凭据")

    items, total = cb.list_entries(filters={"回执编号": "C30"})
    assert total == 1 and items[0]["id"] == c30["id"]
    _, keyword_total = cb.list_entries(keyword="C30")
    assert keyword_total == 1


def test_l31_c31_normal_round_readable_by_receipt_no(fresh_store):
    cb = SERVICES["callback"]
    lease = SERVICES["lease"]
    l31 = create("lease", {
        "租约编号": "L31", "任务类型": "TASK-A", "分配时间": "2026-12-04 09:05",
        "过期时间": "2026-12-04 10:05", "负责人": "EXEC-1",
    })
    assert l31["租约轮次"] == 1 and l31["轮次标识"] == "L31#R1"

    c31 = create("callback", {
        "回执编号": "C31", "关联租约": "L31", "回执状态": "已完成",
        "回执时间": "2026-12-04 09:10", "负责人": "EXEC-1",
    })
    entry, message = act("callback", c31["id"])
    assert entry is not None, message
    assert entry["status"] == "已确认"

    credential = entry["确认凭据"]
    assert credential["回执编号"] == "C31"
    assert credential["租约编号"] == "L31"
    assert credential["租约轮次"] == 1
    assert credential["租约记录id"] == l31["id"]
    assert credential["凭据编号"]

    by_no = cb.find_by_receipt_no("C31")
    assert by_no["id"] == c31["id"]
    assert by_no["租约轮次"] == 1
    assert by_no["轮次标识"] == "L31#R1"
    assert by_no["结案结果"] == "回执结案"

    lease_row = lease.get_entry(l31["id"])
    assert lease_row["结案状态"] == "已结案"
    assert lease_row["结案回执"] == "C31"
    assert lease_row["status"] == "已确认"


def test_reassignment_fencing_cleanup_writeback_and_new_round(fresh_store):
    cb = SERVICES["callback"]
    lease = SERVICES["lease"]
    timeout = SERVICES["timeout"]

    l31_r1 = create("lease", {
        "租约编号": "L31", "任务类型": "TASK-A", "分配时间": "2026-12-04 09:05",
        "过期时间": "2026-12-04 10:05", "负责人": "EXEC-1",
    })
    c31 = create("callback", {
        "回执编号": "C31", "关联租约": "L31", "回执状态": "已完成",
        "回执时间": "2026-12-04 09:10", "负责人": "EXEC-1",
    })
    entry, _ = act("callback", c31["id"])
    assert entry["确认凭据"]["租约记录id"] == l31_r1["id"]

    # 执行端收到原答复后断线、L31 同号改派为 R2。
    l31_r2 = create("lease", {
        "租约编号": "L31", "任务类型": "TASK-A", "分配时间": "2026-12-04 11:00",
        "过期时间": "2026-12-04 12:00", "负责人": "EXEC-1",
    })
    assert l31_r2["租约轮次"] == 2
    assert lease.get_entry(l31_r2["id"])["结案状态"] == "进行中"

    # 旧 C31 迟到重复提交：只回放原轮 R1，不碰新轮 R2。
    replay, message = act("callback", c31["id"])
    assert replay is not None
    assert replay["租约轮次"] == 1
    assert replay["确认凭据"]["租约记录id"] == l31_r1["id"]
    assert "原轮" in message
    assert lease.get_entry(l31_r2["id"]).get("结案回执") is None

    # 已有清理确认（超时回收 L31，多轮时落到被改派的旧轮 R1）。
    t1 = create("timeout", {
        "租约编号": "L31", "超时时长": "60分钟", "回收时间": "2026-12-04 11:30",
        "回收原因": "旧轮超时未续期", "负责人": "SYS",
    })
    cleaned, msg = act("timeout", t1["id"], "回收确认")
    assert cleaned is not None, msg

    r1 = lease.get_entry(l31_r1["id"])
    assert r1["结案状态"] == "已清理"
    assert r1["结案回执"] == "C31"  # 原凭据结论仍可追查
    c31_row = cb.get_entry(c31["id"])
    assert c31_row["结案状态"] == "已清理"
    assert "清理" in c31_row["结案结果"]
    assert c31_row["确认凭据"]["租约记录id"] == l31_r1["id"]
    assert lease.get_entry(l31_r2["id"])["结案状态"] == "进行中"

    # 再次补报原轮：仍只认原轮清理结果。
    replay2, _ = act("callback", c31["id"])
    assert replay2["租约轮次"] == 1
    assert "清理" in replay2["结案结果"]

    # 新一轮送来真实新回执 C32，独立完成 R2 结案。
    c32 = create("callback", {
        "回执编号": "C32", "关联租约": "L31", "回执状态": "已完成",
        "回执时间": "2026-12-04 12:05", "负责人": "EXEC-1",
    })
    c32_entry, msg = act("callback", c32["id"])
    assert c32_entry is not None, msg
    assert c32_entry["租约轮次"] == 2
    assert c32_entry["确认凭据"]["租约记录id"] == l31_r2["id"]
    r2 = lease.get_entry(l31_r2["id"])
    assert r2["结案状态"] == "已结案"
    assert r2["结案回执"] == "C32"

    # 执行端重连补报原轮 C31：新轮已办结果不得更改。
    act("callback", c31["id"])
    r2_final = lease.get_entry(l31_r2["id"])
    assert r2_final["结案回执"] == "C32"
    assert r2_final["确认凭据"] != cb.get_entry(c31["id"])["凭据编号"]
    c31_final = cb.get_entry(c31["id"])
    assert c31_final["租约轮次"] == 1
    assert c31_final["确认凭据"]["租约记录id"] == l31_r1["id"]


def test_duplicate_receipt_number_uses_original_round(fresh_store):
    cb = SERVICES["callback"]
    lease = SERVICES["lease"]
    l31 = create("lease", {
        "租约编号": "L31", "任务类型": "TASK-A", "分配时间": "2026-12-04 09:05",
        "过期时间": "2026-12-04 10:05", "负责人": "EXEC-1",
    })
    c31 = create("callback", {
        "回执编号": "C31", "关联租约": "L31", "回执状态": "已完成",
        "回执时间": "2026-12-04 09:10", "负责人": "EXEC-1",
    })
    act("callback", c31["id"])
    # 同号租约改派 R2
    l31_r2 = create("lease", {
        "租约编号": "L31", "任务类型": "TASK-A", "分配时间": "2026-12-04 11:00",
        "过期时间": "2026-12-04 12:00", "负责人": "EXEC-1",
    })
    # 另一条同号 C31 回执行重复送达
    dup = create("callback", {
        "回执编号": "C31", "关联租约": "L31", "回执状态": "已完成",
        "回执时间": "2026-12-04 11:40", "负责人": "EXEC-1",
    })
    entry, message = act("callback", dup["id"])
    assert entry is not None, message
    assert entry["租约轮次"] == 1
    assert entry["确认凭据"]["租约记录id"] == l31["id"]
    assert entry.get("重复提交") is True
    assert lease.get_entry(l31_r2["id"]).get("结案回执") is None


def test_other_lease_still_accepts_after_failure(fresh_store):
    # C30/L30 失败后，另一份租约 L32 的正常回执仍可受理。
    create("callback", {
        "回执编号": "C30", "关联租约": "L30", "回执状态": "已完成",
        "回执时间": "2026-12-04 09:00", "负责人": "E1",
    })
    c30 = SERVICES["callback"].list_entries(filters={"回执编号": "C30"})[0][0]
    failed, _ = act("callback", c30["id"])
    assert failed is None

    l32 = create("lease", {
        "租约编号": "L32", "任务类型": "TASK-B", "分配时间": "2026-12-04 09:20",
        "过期时间": "2026-12-04 10:20", "负责人": "EXEC-2",
    })
    c40 = create("callback", {
        "回执编号": "C40", "关联租约": "L32", "回执状态": "已完成",
        "回执时间": "2026-12-04 09:25", "负责人": "EXEC-2",
    })
    entry, message = act("callback", c40["id"])
    assert entry is not None, message
    assert entry["租约轮次"] == 1
    assert entry["确认凭据"]["租约记录id"] == l32["id"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
