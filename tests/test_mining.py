"""挖矿任务测试：领单绑定、摘要校验、登记奖励块、幂等、重置拒收、重启续算。"""
import hashlib
import threading

import pytest

from app import engine
from app.core import MINING_DIFFICULTY_PREFIX, mining_digest, mining_preimage
from app.db import connect


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "mining-test.db"
    engine.init_db(path)
    return str(path)


def solve(task_no, parent_label, reward, cutoff, start=0):
    """按文档规则独立计算一个有效 nonce（不经过 app.core，交叉验证格式）。"""
    n = start
    while True:
        pre = f"{task_no}|{parent_label}|{reward}|{cutoff}|{n}"
        d = hashlib.sha256(pre.encode("utf-8")).hexdigest()
        if d.startswith(MINING_DIFFICULTY_PREFIX):
            return n, d
        n += 1


def snap(db, code="reorg"):
    conn = connect(db)
    try:
        s = engine.build_snapshot(conn, code)
        assert s["invariant_ok"], "账本不变量被破坏"
        return s
    finally:
        conn.close()


def bals(s):
    return {m["miner_no"]: m["balance"] for m in s["miners"]}


def journal_stats(db, code="reorg"):
    conn = connect(db)
    try:
        return dict(conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(sats),0) AS s FROM journal "
            "WHERE scenario_code=?", (code,)).fetchone())
    finally:
        conn.close()


def block_count(db, code="reorg"):
    conn = connect(db)
    try:
        return conn.execute(
            "SELECT COUNT(*) AS c FROM blocks WHERE scenario_code=?", (code,)
        ).fetchone()["c"]
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 摘要规则
# --------------------------------------------------------------------------- #
def test_preimage_format_matches_documented_rule():
    assert mining_preimage(1, "A3", 500, 10, 12345) == "1|A3|500|10|12345"
    expected = hashlib.sha256(b"1|A3|500|10|12345").hexdigest()
    assert mining_digest(1, "A3", 500, 10, 12345) == expected


# --------------------------------------------------------------------------- #
# 领单
# --------------------------------------------------------------------------- #
def test_claim_binds_round_tip_and_latest_share_seq(db):
    r = engine.cmd_claim_task(db, "reorg", 500)
    assert r["task_no"] == 1
    assert r["round_no"] == 1
    assert r["parent_label"] == "A3"
    assert r["parent_height"] == 3
    assert r["cutoff"] == 10            # reorg 份额 seq 1..10
    assert r["difficulty"] == MINING_DIFFICULTY_PREFIX

    r2 = engine.cmd_claim_task(db, "reorg", 700)
    assert r2["task_no"] == 2         # 任务号场景内递增

    s = snap(db)
    tasks = {t["task_no"]: t for t in s["mining_tasks"]}
    assert tasks[1]["status"] == "open" and tasks[1]["progress_nonce"] == 0
    assert tasks[1]["parent_is_tip"] is True
    assert s["mining"]["round_no"] == 1
    assert s["mining"]["max_share_seq"] == 10
    assert s["mining"]["open_count"] == 2


def test_claim_validation(db):
    for bad in (0, -5, "abc", None, 10**10, 500.5, True):
        with pytest.raises(engine.ValidationError):
            engine.cmd_claim_task(db, "reorg", bad)
    r = engine.cmd_claim_task(db, "reorg", 500.0)   # 整数值浮点可接受
    assert r["reward_sats"] == 500
    with pytest.raises(engine.NotFoundError):
        engine.cmd_claim_task(db, "no-such-scenario", 100)


# --------------------------------------------------------------------------- #
# 提交：父块仍是链尖 → 推进链尖并按现行参数分账
# --------------------------------------------------------------------------- #
def test_submit_advances_tip_and_splits_with_current_params(db):
    engine.cmd_claim_task(db, "reorg", 500)
    nonce, digest = solve(1, "A3", 500, 10)

    r = engine.cmd_submit_solution(db, "reorg", 1, nonce)
    assert r["tip_advanced"] is True
    assert r["block_label"] == "⛏1"
    assert r["digest"] == digest

    s = snap(db)
    assert s["state"]["tip_label"] == "⛏1"
    new_block = [b for b in s["blocks"] if b["label"] == "⛏1"][0]
    assert new_block["height"] == 4 and new_block["reward_sats"] == 500
    assert new_block["cutoff"] == 10 and new_block["on_chain"] is True
    # K=2：新块只有 1 个确认，尚未成熟，余额仍只是 A2 的分成。
    assert new_block["mature"] is False
    assert bals(s) == {1: 400, 2: 300, 3: 300}

    # 调低门槛到 K=1：新块按现行参数成熟分账（500 → 200/150/150）。
    engine.cmd_update_settings(db, "reorg", k=1, n=10)
    s = snap(db)
    assert bals(s) == {1: 600, 2: 450, 3: 450}
    t = [t for t in s["mining_tasks"] if t["task_no"] == 1][0]
    assert t["status"] == "solved" and t["best_nonce"] == nonce
    assert t["best_digest"] == digest and t["block_label"] == "⛏1"
    assert t["block_is_tip"] is True


def test_submit_with_k1_splits_immediately(db):
    engine.cmd_update_settings(db, "reorg", k=1, n=10)
    engine.cmd_claim_task(db, "reorg", 1000)
    nonce, _ = solve(1, "A3", 1000, 10)
    r = engine.cmd_submit_solution(db, "reorg", 1, nonce)
    assert r["tip_advanced"] is True
    s = snap(db)
    # A2(1000→400/300/300) + ⛏1(1000→400/300/300)
    assert bals(s) == {1: 800, 2: 600, 3: 600}


# --------------------------------------------------------------------------- #
# 提交：父块已不是链尖 → 留在树上，链尖与账本照旧，可手动切入
# --------------------------------------------------------------------------- #
def test_submit_after_chain_switch_leaves_block_on_tree(db):
    engine.cmd_claim_task(db, "reorg", 250)
    engine.cmd_select_tip(db, "reorg", label="C5")   # 搜索期间照常换链
    nonce, _ = solve(1, "A3", 250, 10)

    before = journal_stats(db)
    r = engine.cmd_submit_solution(db, "reorg", 1, nonce)
    assert r["tip_advanced"] is False

    s = snap(db)
    assert s["state"]["tip_label"] == "C5"           # 链尖不动
    assert journal_stats(db) == before               # 账本照旧（无新流水）
    blk = [b for b in s["blocks"] if b["label"] == "⛏1"][0]
    assert blk["on_chain"] is False                  # 新块留在树上
    t = [t for t in s["mining_tasks"] if t["task_no"] == 1][0]
    assert t["block_label"] == "⛏1" and t["block_on_chain"] is False

    # 值班员手动切入：⛏1 成为链尖，按现行参数对账。
    engine.cmd_select_tip(db, "reorg", label="⛏1")
    s = snap(db)
    assert s["state"]["tip_label"] == "⛏1"
    assert [b for b in s["blocks"] if b["label"] == "⛏1"][0]["on_chain"] is True


# --------------------------------------------------------------------------- #
# 幂等：同一任务只登记一个块
# --------------------------------------------------------------------------- #
def test_resubmit_returns_original_block(db):
    engine.cmd_claim_task(db, "reorg", 500)
    nonce, _ = solve(1, "A3", 500, 10)
    r1 = engine.cmd_submit_solution(db, "reorg", 1, nonce)
    blocks_after_first = block_count(db)
    journal_after_first = journal_stats(db)

    r2 = engine.cmd_submit_solution(db, "reorg", 1, nonce)   # 原样重交
    assert r2["already_registered"] is True
    assert r2["block_id"] == r1["block_id"]
    assert r2["block_label"] == "⛏1"

    other, _ = solve(1, "A3", 500, 10, start=nonce + 1)      # 另一个有效 nonce
    r3 = engine.cmd_submit_solution(db, "reorg", 1, other)
    assert r3["already_registered"] is True
    assert r3["block_id"] == r1["block_id"]
    assert r3["best_nonce"] == nonce                          # 仍是最初的解

    assert block_count(db) == blocks_after_first              # 没有第二个块
    assert journal_stats(db) == journal_after_first           # 账本照旧


def test_concurrent_submits_register_exactly_one_block(db):
    engine.cmd_claim_task(db, "reorg", 500)
    nonce, _ = solve(1, "A3", 500, 10)
    results, errors = [], []

    def worker():
        try:
            results.append(engine.cmd_submit_solution(db, "reorg", 1, nonce))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    assert len(results) == 6
    assert sum(1 for r in results if r.get("already_registered")) == 5
    assert len({r["block_id"] for r in results}) == 1
    assert block_count(db) == 9                               # 8 个种子块 + ⛏1
    assert snap(db)["invariant_ok"]


# --------------------------------------------------------------------------- #
# 拒收：无效 nonce / 旧轮次任务；状态一律照旧
# --------------------------------------------------------------------------- #
def test_invalid_digest_rejected_without_state_change(db):
    engine.cmd_claim_task(db, "reorg", 500)
    good, _ = solve(1, "A3", 500, 10)
    bad = good + 1 if not mining_digest(1, "A3", 500, 10, good + 1).startswith("0000") else good + 2
    assert not mining_digest(1, "A3", 500, 10, bad).startswith("0000")

    before_blocks, before_journal = block_count(db), journal_stats(db)
    tip_before = snap(db)["state"]["tip_label"]

    r = engine.cmd_submit_solution(db, "reorg", 1, bad)
    assert r["rejected"] is True
    assert block_count(db) == before_blocks                   # 区块树照旧
    assert journal_stats(db) == before_journal                # 账本照旧
    assert snap(db)["state"]["tip_label"] == tip_before       # 链尖照旧
    t = [t for t in snap(db)["mining_tasks"] if t["task_no"] == 1][0]
    assert t["status"] == "open"                              # 任务仍在寻找中

    # 被拒的尝试记入操作顺序（rejected），便于追查。
    conn = connect(db)
    try:
        row = conn.execute(
            "SELECT status FROM ops WHERE scenario_code='reorg' AND kind='mine_submit' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        assert row["status"] == "rejected"
    finally:
        conn.close()


def test_submit_validation_errors(db):
    engine.cmd_claim_task(db, "reorg", 500)
    for bad in (-1, "xyz", None):
        with pytest.raises(engine.ValidationError):
            engine.cmd_submit_solution(db, "reorg", 1, bad)
    with pytest.raises(engine.NotFoundError):
        engine.cmd_submit_solution(db, "reorg", 99, 0)


def test_reset_rejects_old_task_solution(db):
    engine.cmd_claim_task(db, "reorg", 500)
    nonce, _ = solve(1, "A3", 500, 10)

    r = engine.cmd_reset(db, "reorg")
    assert r["round_no"] == 2

    with pytest.raises(engine.NotFoundError):                 # 旧任务的解拒收
        engine.cmd_submit_solution(db, "reorg", 1, nonce)

    s = snap(db)
    assert s["mining"]["round_no"] == 2
    assert s["mining_tasks"] == []                            # 任务单已清空
    assert bals(s) == {1: 400, 2: 300, 3: 300}                # 账本回到初始


def test_stale_round_task_rejected(db):
    engine.cmd_claim_task(db, "reorg", 500)
    nonce, _ = solve(1, "A3", 500, 10)
    conn = connect(db)                                        # 模拟轮次已变
    try:
        conn.execute(
            "UPDATE mining_tasks SET round_no=99 WHERE scenario_code='reorg'")
    finally:
        conn.close()
    r = engine.cmd_submit_solution(db, "reorg", 1, nonce)
    assert r["rejected"] is True
    assert block_count(db) == 8                               # 照旧


# --------------------------------------------------------------------------- #
# 进度保存 / 重启续算 / 解可取回
# --------------------------------------------------------------------------- #
def test_progress_saved_and_solution_retrievable_across_reopen(db):
    engine.cmd_claim_task(db, "reorg", 500)

    r = engine.cmd_mining_progress(db, "reorg", 1, 12345)
    assert r["progress_nonce"] == 12345
    r = engine.cmd_mining_progress(db, "reorg", 1, 12000)     # 回退的进度不覆盖
    assert r["progress_nonce"] == 12345

    # “重启”：关掉所有连接，重新 init + 新连接读取（同一库文件）。
    engine.init_db(db)
    t = [t for t in snap(db)["mining_tasks"] if t["task_no"] == 1][0]
    assert t["progress_nonce"] == 12345                       # 从已保存进度续算
    assert t["status"] == "open"

    nonce, digest = solve(1, "A3", 500, 10, start=12346)      # 从断点接着找
    engine.cmd_submit_solution(db, "reorg", 1, nonce)

    engine.init_db(db)                                        # 再次“重启”
    t = [t for t in snap(db)["mining_tasks"] if t["task_no"] == 1][0]
    assert t["status"] == "solved"
    assert t["best_nonce"] == nonce and t["best_digest"] == digest
    assert t["block_label"] == "⛏1"                           # 已找到的解可取回


def test_progress_rejects_bad_input(db):
    engine.cmd_claim_task(db, "reorg", 500)
    with pytest.raises(engine.ValidationError):
        engine.cmd_mining_progress(db, "reorg", 1, -3)
    with pytest.raises(engine.NotFoundError):
        engine.cmd_mining_progress(db, "reorg", 42, 10)


# --------------------------------------------------------------------------- #
# 登记失败：区块树、链尖、账本均照旧（整体回滚）
# --------------------------------------------------------------------------- #
def test_registration_failure_rolls_back_everything(db, monkeypatch):
    engine.cmd_claim_task(db, "reorg", 500)
    nonce, _ = solve(1, "A3", 500, 10)

    def boom(conn, code, op_id):
        raise RuntimeError("模拟对账失败")

    monkeypatch.setattr(engine, "reconcile", boom)
    before = (block_count(db), journal_stats(db), snap(db)["state"]["tip_label"])
    with pytest.raises(RuntimeError):
        engine.cmd_submit_solution(db, "reorg", 1, nonce)
    monkeypatch.undo()

    after = (block_count(db), journal_stats(db), snap(db)["state"]["tip_label"])
    assert before == after                                    # 树 / 账本 / 链尖照旧
    t = [t for t in snap(db)["mining_tasks"] if t["task_no"] == 1][0]
    assert t["status"] == "open" and t["block_id"] is None    # 任务未出块

    r = engine.cmd_submit_solution(db, "reorg", 1, nonce)     # 修复后可重试
    assert r["tip_advanced"] is True


# --------------------------------------------------------------------------- #
# 搜索期间照常换链 / 调参不影响任务绑定
# --------------------------------------------------------------------------- #
def test_chain_switch_and_settings_during_search_keep_binding(db):
    engine.cmd_claim_task(db, "reorg", 500)
    engine.cmd_select_tip(db, "reorg", label="C5")
    engine.cmd_update_settings(db, "reorg", k=3, n=4)
    engine.cmd_pay_all(db, "reorg")

    t = [t for t in snap(db)["mining_tasks"] if t["task_no"] == 1][0]
    assert t["parent_label"] == "A3" and t["cutoff"] == 10    # 绑定不变

    nonce, _ = solve(1, "A3", 500, 10)
    r = engine.cmd_submit_solution(db, "reorg", 1, nonce)
    assert r["tip_advanced"] is False                         # 父块已不是链尖
    blk = [b for b in snap(db)["blocks"] if b["label"] == "⛏1"][0]
    assert blk["cutoff"] == 10 and blk["reward_sats"] == 500
