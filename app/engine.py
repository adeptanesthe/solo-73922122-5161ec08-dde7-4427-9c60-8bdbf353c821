"""结算引擎：串行化写事务、成熟块对账、扣回/补账、付款与查询模型。

核心不变量（任何已提交状态下都成立）：

    balance(miner) == Σ active block_settlements.amount_sats
                      − Σ payments(status='paid').paid_sats
                    == Σ journal.sats

所有“读—计算—写”都在同一把进程锁 + SQLite BEGIN IMMEDIATE 事务内完成，
因此不同页面/线程的切链、改参、付款请求按提交顺序构成一致的全序。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Optional

from .core import (
    MINING_DIFFICULTY_PREFIX,
    Allocation,
    canonical_chain,
    confirmations,
    digest_meets_difficulty,
    largest_remainder_allocation,
    mining_digest,
    window_sequences,
)
from .db import connect, create_schema
from .scenarios import (
    SCENARIO_BY_CODE,
    SCENARIOS,
    delete_dynamic_data,
    load_static_data,
    now_iso,
    upsert_scenario_defs,
)

_write_lock = threading.RLock()


class ValidationError(Exception):
    """请求参数不合法（整个写事务回滚，不产生 op/流水）。"""


class NotFoundError(Exception):
    """场景或资源不存在。"""


# --------------------------------------------------------------------------- #
# 初始化
# --------------------------------------------------------------------------- #
def init_db(db_path: str | Path) -> None:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        create_schema(conn)
        upsert_scenario_defs(conn)
    finally:
        conn.close()

    for spec in SCENARIOS:
        _ensure_seeded(db_path, spec)


def _ensure_seeded(db_path: Path, spec: dict) -> None:
    code = spec["code"]
    with _write_lock:
        conn = connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM miners WHERE scenario_code=?", (code,)
            ).fetchone()["c"]
            if count == 0:
                load_static_data(conn, spec)
                cur = conn.execute(
                    """INSERT INTO ops(scenario_code, kind, payload, status, message, created_at)
                       VALUES(?, 'seed', '{}', 'applied', '载入合成样例', ?)""",
                    (code, now_iso()),
                )
                op_id = cur.lastrowid
                reconcile(conn, code, op_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


# --------------------------------------------------------------------------- #
# 读辅助
# --------------------------------------------------------------------------- #
def get_miners(conn, code: str):
    return conn.execute(
        "SELECT * FROM miners WHERE scenario_code=? ORDER BY miner_no, id", (code,)
    ).fetchall()


def get_share_rows(conn, code: str):
    return conn.execute(
        """SELECT s.seq AS seq, s.miner_id AS miner_id, m.miner_no AS miner_no
           FROM shares s JOIN miners m ON m.id = s.miner_id
           WHERE s.scenario_code=? ORDER BY s.seq""",
        (code,),
    ).fetchall()


def get_state(conn, code: str):
    row = conn.execute("SELECT * FROM state WHERE scenario_code=?", (code,)).fetchone()
    if row is None:
        raise NotFoundError(f"场景 {code} 未初始化")
    return row


def miner_balance(conn, code: str, miner_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(sats), 0) AS b FROM journal WHERE scenario_code=? AND miner_id=?",
        (code, miner_id),
    ).fetchone()
    return int(row["b"])


def format_exact(numerator: int, denominator: int) -> str:
    if denominator <= 0:
        return "0"
    if numerator % denominator == 0:
        return str(numerator // denominator)
    value = numerator / denominator
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text


def split_preview(conn, code: str, block, n: int, miners=None, share_rows=None) -> dict:
    """计算某奖励块在给定 N 下的完整分账明细（纯读取，不写库）。"""
    if miners is None:
        miners = get_miners(conn, code)
    if share_rows is None:
        share_rows = get_share_rows(conn, code)

    cutoff = block["cutoff"]
    wanted = window_sequences(cutoff, n)
    wanted_set = set(wanted)

    window_shares = []
    counts = {m["id"]: 0 for m in miners}
    for sr in share_rows:
        if sr["seq"] in wanted_set:
            window_shares.append(
                {"seq": sr["seq"], "miner_id": sr["miner_id"], "miner_no": sr["miner_no"]}
            )
            counts[sr["miner_id"]] = counts.get(sr["miner_id"], 0) + 1

    count_tuples = [(m["id"], m["miner_no"], counts.get(m["id"], 0)) for m in miners]
    alloc: Allocation = largest_remainder_allocation(block["reward_sats"], count_tuples)
    row_by_miner = {r.miner_id: r for r in alloc.rows}
    name_by_id = {m["id"]: m["name"] for m in miners}

    rows = []
    for m in miners:
        r = row_by_miner[m["id"]]
        rows.append(
            {
                "miner_id": m["id"],
                "miner_no": m["miner_no"],
                "name": m["name"],
                "count": r.count,
                "numerator": r.numerator,
                "denominator": alloc.total_weight,
                "exact_text": format_exact(r.numerator, alloc.total_weight),
                "floor_amount": r.floor_amount,
                "remainder": r.remainder,
                "extra": r.extra,
                "amount": r.amount,
            }
        )

    return {
        "block_id": block["id"],
        "label": block["label"],
        "reward_sats": int(block["reward_sats"]),
        "cutoff": cutoff,
        "window_n": int(n),
        "window_start": wanted[0] if wanted else None,
        "window_end": cutoff,
        "wanted_count": len(wanted),
        "is_short_window": bool(cutoff is not None and 0 < cutoff < n),
        "window_shares": window_shares,
        "total_weight": alloc.total_weight,
        "leftover": alloc.leftover,
        "rows": rows,
    }


# --------------------------------------------------------------------------- #
# 核心对账：把账本推进到 当前 tip/K/N 对应的规范状态
# --------------------------------------------------------------------------- #
def reconcile(conn, code: str, op_id: Optional[int]) -> dict:
    state = get_state(conn, code)
    k = int(state["conf_k"])
    n = int(state["window_n"])
    tip_id = state["tip_block_id"]

    block_rows = conn.execute(
        "SELECT * FROM blocks WHERE scenario_code=? ORDER BY height, id", (code,)
    ).fetchall()
    block_map = {b["id"]: dict(b) for b in block_rows}
    if tip_id not in block_map:
        raise ValidationError("当前链尖已不存在，请重置场景")

    chain_ids, _ordered, tip_height = canonical_chain(block_map, tip_id)

    maturity = {}
    mature_ids = set()
    for b in block_rows:
        if b["id"] in chain_ids:
            conf = confirmations(tip_height, b["height"])
            mature = conf >= k
            maturity[b["id"]] = {"on_chain": True, "confirmations": conf, "mature": mature}
            if mature and int(b["reward_sats"]) > 0:
                mature_ids.add(b["id"])
        else:
            maturity[b["id"]] = {"on_chain": False, "confirmations": None, "mature": False}

    miners = get_miners(conn, code)
    share_rows = get_share_rows(conn, code)

    def post(miner_id, kind, sats, block_id, detail):
        cur = conn.execute(
            """INSERT INTO journal(scenario_code, op_id, miner_id, kind, sats,
                                   block_id, detail, created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (code, op_id, miner_id, kind, int(sats), block_id, detail, now_iso()),
        )
        return cur.lastrowid

    changes = {"clawed_back": 0, "credited": 0, "adjusted": 0, "entries": 0}

    # 1) 先扣回所有“仍 active 但已不再成熟”的分成（换链失效 / 提高门槛）。
    stale_rows = conn.execute(
        """SELECT bs.*, b.height AS bheight, m.miner_no AS mno
           FROM block_settlements bs
           JOIN blocks b ON b.id = bs.block_id
           JOIN miners m ON m.id = bs.miner_id
           WHERE bs.scenario_code=? AND bs.status='active'
           ORDER BY b.height, b.id, m.miner_no""",
        (code,),
    ).fetchall()
    for r in stale_rows:
        if r["block_id"] in mature_ids:
            continue
        amt = int(r["amount_sats"])
        jid = post(
            r["miner_id"], "clawback", -amt, r["block_id"],
            "奖励块不在当前成熟主链上，扣回已入账分成",
        ) if amt != 0 else None
        conn.execute(
            "UPDATE block_settlements SET status='reversed', reverse_journal_id=?, "
            "updated_op_id=? WHERE id=?",
            (jid, op_id, r["id"]),
        )
        changes["clawed_back"] += 1
        changes["entries"] += 1

    # 2) 再为当前成熟块补账 / 重新激活 / 按新 N 调整。
    existing = conn.execute(
        "SELECT * FROM block_settlements WHERE scenario_code=?", (code,)
    ).fetchall()
    ex_map = {(r["block_id"], r["miner_id"]): r for r in existing}

    mature_blocks = sorted(
        (block_map[i] for i in mature_ids), key=lambda b: (b["height"], b["id"])
    )
    for b in mature_blocks:
        preview = split_preview(conn, code, b, n, miners=miners, share_rows=share_rows)
        amount_by_miner = {row["miner_id"]: row["amount"] for row in preview["rows"]}
        for m in miners:
            amt = int(amount_by_miner[m["id"]])
            row = ex_map.get((b["id"], m["id"]))

            if row is None:
                jid = post(
                    m["id"], "reward", amt, b["id"],
                    f"奖励块 {b['label']} 成熟，按窗口 {preview['total_weight']} 份分成",
                ) if amt != 0 else None
                conn.execute(
                    """INSERT INTO block_settlements
                       (scenario_code, block_id, miner_id, amount_sats, status,
                        credit_journal_id, updated_op_id)
                       VALUES(?,?,?,?,'active',?,?)""",
                    (code, b["id"], m["id"], amt, jid, op_id),
                )
                changes["credited"] += 1
                if jid:
                    changes["entries"] += 1

            elif row["status"] == "reversed":
                # 切回原链：重新入账一次（此前的 +/− 周期净额为 0）。
                jid = post(
                    m["id"], "reward", amt, b["id"],
                    f"奖励块 {b['label']} 重新成熟，恢复分成",
                ) if amt != 0 else None
                conn.execute(
                    """UPDATE block_settlements
                       SET status='active', amount_sats=?, credit_journal_id=?,
                           reverse_journal_id=NULL, updated_op_id=?
                       WHERE id=?""",
                    (amt, jid, op_id, row["id"]),
                )
                changes["credited"] += 1
                if jid:
                    changes["entries"] += 1

            elif int(row["amount_sats"]) != amt:
                delta = amt - int(row["amount_sats"])
                kind = "reward" if delta > 0 else "clawback"
                jid = post(
                    m["id"], kind, delta, b["id"],
                    f"份额数 N={n} 重算，分成差额调整 {delta:+d}",
                ) if delta != 0 else None
                conn.execute(
                    "UPDATE block_settlements SET amount_sats=?, credit_journal_id=COALESCE(?, credit_journal_id), "
                    "updated_op_id=? WHERE id=?",
                    (amt, jid, op_id, row["id"]),
                )
                changes["adjusted"] += 1
                if jid:
                    changes["entries"] += 1

    changes["mature_blocks"] = [block_map[i]["label"] for i in mature_ids]
    changes["tip_height"] = tip_height
    changes["k"] = k
    changes["n"] = n
    return changes


# --------------------------------------------------------------------------- #
# 串行写事务
# --------------------------------------------------------------------------- #
def run_write(db_path, code: str, kind: str, payload: dict, handler) -> dict:
    if code not in SCENARIO_BY_CODE:
        raise NotFoundError(f"未知样例场景: {code}")
    with _write_lock:
        conn = connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """INSERT INTO ops(scenario_code, kind, payload, status, message, created_at)
                   VALUES(?,?,?, 'applied', '', ?)""",
                (code, kind, json.dumps(payload or {}, ensure_ascii=False), now_iso()),
            )
            op_id = cur.lastrowid
            result = handler(conn, op_id) or {}
            status = "rejected" if result.get("rejected") else "applied"
            conn.execute(
                "UPDATE ops SET status=?, message=? WHERE id=?",
                (status, result.get("message", ""), op_id),
            )
            conn.commit()
            result["op_id"] = op_id
            result["op_status"] = status
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


# --------------------------------------------------------------------------- #
# 命令
# --------------------------------------------------------------------------- #
def _resolve_block(conn, code: str, label=None, block_id=None):
    if block_id is not None:
        b = conn.execute(
            "SELECT * FROM blocks WHERE id=? AND scenario_code=?", (block_id, code)
        ).fetchone()
    elif label is not None:
        b = conn.execute(
            "SELECT * FROM blocks WHERE label=? AND scenario_code=?", (label, code)
        ).fetchone()
    else:
        raise ValidationError("缺少链尖参数（label 或 block_id）")
    if b is None:
        raise ValidationError(f"区块不存在: {label or block_id}")
    return b


def cmd_select_tip(db_path, code: str, label=None, block_id=None) -> dict:
    def handle(conn, op_id):
        b = _resolve_block(conn, code, label=label, block_id=block_id)
        conn.execute(
            "UPDATE state SET tip_block_id=?, updated_at=? WHERE scenario_code=?",
            (b["id"], now_iso(), code),
        )
        changes = reconcile(conn, code, op_id)
        return {
            "message": f"已选定链尖 {b['label']}（高度 {b['height']}），"
                       f"成熟奖励块 {len(changes['mature_blocks'])} 个",
            "tip_label": b["label"],
            "block_id": b["id"],
            "changes": changes,
        }

    return run_write(db_path, code, "select_tip",
                     {"label": label, "block_id": block_id}, handle)


def cmd_update_settings(db_path, code: str, k=None, n=None) -> dict:
    try:
        k = int(k)
        n = int(n)
    except (TypeError, ValueError):
        raise ValidationError("确认门槛 K 与份额数 N 必须是整数")
    if k < 1:
        raise ValidationError("确认门槛 K 至少为 1（确认数含本块）")
    if n < 1:
        raise ValidationError("份额数 N 至少为 1")
    if k > 1_000_000 or n > 1_000_000:
        raise ValidationError("K / N 过大")

    def handle(conn, op_id):
        conn.execute(
            "UPDATE state SET conf_k=?, window_n=?, updated_at=? WHERE scenario_code=?",
            (k, n, now_iso(), code),
        )
        changes = reconcile(conn, code, op_id)
        return {
            "message": f"参数已更新：确认门槛 K={k}，份额数 N={n}，并已重新对账",
            "k": k, "n": n, "changes": changes,
        }

    return run_write(db_path, code, "update_settings", {"k": k, "n": n}, handle)


def _pay_one(conn, code: str, op_id: int, miner) -> dict:
    bal = miner_balance(conn, code, miner["id"])
    ts = now_iso()
    if bal > 0:
        cur = conn.execute(
            """INSERT INTO payments(scenario_code, op_id, miner_id, requested_sats,
                                    paid_sats, status, reason, balance_before, created_at)
               VALUES(?,?,?,?,?, 'paid', '', ?, ?)""",
            (code, op_id, miner["id"], bal, bal, bal, ts),
        )
        conn.execute(
            """INSERT INTO journal(scenario_code, op_id, miner_id, kind, sats,
                                   block_id, detail, created_at)
               VALUES(?,?,?, 'payment', ?, NULL, '模拟付清当前正余额', ?)""",
            (code, op_id, miner["id"], -bal, ts),
        )
        return {
            "rejected": False, "miner_no": miner["miner_no"], "name": miner["name"],
            "paid_sats": bal, "balance_before": bal, "payment_id": cur.lastrowid,
            "message": f"已向 {miner['name']}（编号 {miner['miner_no']}）付清 {bal} 聪",
        }

    reason = f"当前余额 {bal} 聪 ≤ 0，拒绝付款"
    cur = conn.execute(
        """INSERT INTO payments(scenario_code, op_id, miner_id, requested_sats,
                                paid_sats, status, reason, balance_before, created_at)
           VALUES(?,?,?, 0, 0, 'rejected', ?, ?, ?)""",
        (code, op_id, miner["id"], reason, bal, ts),
    )
    return {
        "rejected": True, "miner_no": miner["miner_no"], "name": miner["name"],
        "paid_sats": 0, "balance": bal, "balance_before": bal,
        "payment_id": cur.lastrowid, "reason": reason,
        "message": f"付款被拒绝：{miner['name']}（编号 {miner['miner_no']}）{reason}",
    }


def cmd_pay_miner(db_path, code: str, miner_no) -> dict:
    try:
        miner_no = int(miner_no)
    except (TypeError, ValueError):
        raise ValidationError("miner_no 必须是整数编号")

    def handle(conn, op_id):
        miner = conn.execute(
            "SELECT * FROM miners WHERE scenario_code=? AND miner_no=?",
            (code, miner_no),
        ).fetchone()
        if miner is None:
            raise ValidationError(f"矿工编号 {miner_no} 不存在")
        return _pay_one(conn, code, op_id, miner)

    return run_write(db_path, code, "pay", {"miner_no": miner_no}, handle)


def cmd_pay_all(db_path, code: str) -> dict:
    def handle(conn, op_id):
        miners = get_miners(conn, code)
        paid = []
        total = 0
        for m in miners:
            bal = miner_balance(conn, code, m["id"])
            if bal > 0:
                r = _pay_one(conn, code, op_id, m)
                paid.append(r)
                total += r["paid_sats"]
        if not paid:
            return {
                "rejected": True, "paid_count": 0, "paid_sats": 0,
                "message": "所有矿工当前余额均 ≤ 0，没有可付清的正余额，操作被拒绝",
            }
        return {
            "rejected": False, "paid_count": len(paid), "paid_sats": total,
            "payments": paid,
            "message": f"已向 {len(paid)} 名矿工付清正余额，合计 {total} 聪",
        }

    return run_write(db_path, code, "pay_all", {}, handle)


def cmd_reset(db_path, code: str) -> dict:
    if code not in SCENARIO_BY_CODE:
        raise NotFoundError(f"未知样例场景: {code}")
    spec = SCENARIO_BY_CODE[code]
    with _write_lock:
        conn = connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT round_no FROM state WHERE scenario_code=?", (code,)
            ).fetchone()
            prev_round = int(row["round_no"]) if row and row["round_no"] else 0
            delete_dynamic_data(conn, code)
            load_static_data(conn, spec)
            # 演练轮次 +1：重置后旧任务的解一律拒收（任务单已清空，轮次号是第二道防线）。
            conn.execute(
                "UPDATE state SET round_no=? WHERE scenario_code=?",
                (prev_round + 1, code),
            )
            cur = conn.execute(
                """INSERT INTO ops(scenario_code, kind, payload, status, message, created_at)
                   VALUES(?, 'reset', '{}', 'applied', '重置为初始合成数据', ?)""",
                (code, now_iso()),
            )
            op_id = cur.lastrowid
            changes = reconcile(conn, code, op_id)
            conn.commit()
            return {"op_id": op_id, "message": "场景已重置", "changes": changes,
                    "round_no": prev_round + 1}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


# --------------------------------------------------------------------------- #
# 挖矿任务：领单 → 浏览器搜索 nonce → 提交验证 → 登记奖励块
# --------------------------------------------------------------------------- #
MAX_REWARD_SATS = 1_000_000_000
MAX_NONCE = 2**63 - 1


def _as_int(value, what: str) -> int:
    if isinstance(value, bool):
        raise ValidationError(f"{what} 必须是整数")
    if isinstance(value, float) and not value.is_integer():
        raise ValidationError(f"{what} 必须是整数")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{what} 必须是整数")


def _get_task(conn, code: str, task_no: int):
    t = conn.execute(
        "SELECT * FROM mining_tasks WHERE scenario_code=? AND task_no=?",
        (code, task_no),
    ).fetchone()
    if t is None:
        raise NotFoundError(f"挖矿任务 #{task_no} 不存在（样例可能已重置，旧任务的解一律拒收）")
    return t


def _task_dict(t, block_label=None) -> dict:
    return {
        "task_no": t["task_no"],
        "round_no": int(t["round_no"]),
        "reward_sats": int(t["reward_sats"]),
        "parent_block_id": t["parent_block_id"],
        "parent_label": t["parent_label"],
        "parent_height": int(t["parent_height"]),
        "cutoff": int(t["cutoff"]),
        "status": t["status"],
        "progress_nonce": int(t["progress_nonce"]),
        "best_nonce": t["best_nonce"],
        "best_digest": t["best_digest"],
        "block_id": t["block_id"],
        "block_label": block_label,
        "created_at": t["created_at"],
        "solved_at": t["solved_at"],
    }


def cmd_claim_task(db_path, code: str, reward_sats) -> dict:
    """值班员领单：绑定当前演练轮次、链尖（父块）与最新份额序号。"""
    reward = _as_int(reward_sats, "奖励")
    if reward < 1:
        raise ValidationError("奖励必须是正整数聪（≥ 1）")
    if reward > MAX_REWARD_SATS:
        raise ValidationError(f"奖励过大（上限 {MAX_REWARD_SATS:,} 聪）")

    def handle(conn, op_id):
        state = get_state(conn, code)
        tip = conn.execute(
            "SELECT * FROM blocks WHERE id=?", (state["tip_block_id"],)
        ).fetchone()
        if tip is None:
            raise ValidationError("当前链尖不存在，请重置场景")
        cutoff = int(conn.execute(
            "SELECT COALESCE(MAX(seq),0) AS s FROM shares WHERE scenario_code=?",
            (code,),
        ).fetchone()["s"])
        if cutoff < 1:
            raise ValidationError("场景还没有份额，无法确定份额截止号")
        task_no = int(conn.execute(
            "SELECT COALESCE(MAX(task_no),0)+1 AS t FROM mining_tasks "
            "WHERE scenario_code=?", (code,),
        ).fetchone()["t"])
        ts = now_iso()
        conn.execute(
            """INSERT INTO mining_tasks
               (scenario_code, task_no, round_no, reward_sats, parent_block_id,
                parent_label, parent_height, cutoff, status, progress_nonce,
                created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?, 'open', 0, ?, ?)""",
            (code, task_no, int(state["round_no"]), reward, tip["id"],
             tip["label"], int(tip["height"]), cutoff, ts, ts),
        )
        return {
            "message": (
                f"已领取挖矿任务 #{task_no}：奖励 {reward:,} 聪，绑定演练轮次 "
                f"#{state['round_no']}、父块 {tip['label']}（高度 {tip['height']}）、"
                f"份额截止号 #{cutoff}；搜索进度会随时保存，重启后可续算"
            ),
            "task_no": task_no,
            "round_no": int(state["round_no"]),
            "reward_sats": reward,
            "parent_label": tip["label"],
            "parent_height": int(tip["height"]),
            "cutoff": cutoff,
            "difficulty": MINING_DIFFICULTY_PREFIX,
        }

    return run_write(db_path, code, "mine_claim", {"reward_sats": reward}, handle)


def cmd_mining_progress(db_path, code: str, task_no, nonce) -> dict:
    """保存搜索进度（已检到的 nonce）。重启后从该进度续算。"""
    task_no = _as_int(task_no, "任务号")
    nonce = _as_int(nonce, "nonce")
    if nonce < 0 or nonce > MAX_NONCE:
        raise ValidationError(f"nonce 必须在 0 .. {MAX_NONCE} 之间")

    def handle(conn, op_id):
        t = _get_task(conn, code, task_no)
        saved = int(t["progress_nonce"])
        if t["status"] == "open" and nonce > saved:
            conn.execute(
                "UPDATE mining_tasks SET progress_nonce=?, updated_at=? WHERE id=?",
                (nonce, now_iso(), t["id"]),
            )
            saved = nonce
        return {
            "message": f"任务 #{task_no} 进度已保存：已检到 nonce {saved:,}",
            "task_no": task_no,
            "status": t["status"],
            "progress_nonce": saved,
        }

    return run_write(db_path, code, "mine_progress",
                     {"task_no": task_no, "nonce": nonce}, handle)


def cmd_submit_solution(db_path, code: str, task_no, nonce) -> dict:
    """校验 nonce；有效则在领单时的父块下登记奖励块（每任务仅一块，幂等）。

    父块仍是当前链尖：推进链尖并按现行 K/N 对账分账；
    否则新块留在树上，等值班员手动切入。
    登记过程中任何失败都会整体回滚：区块树、链尖、账本照旧。
    """
    task_no = _as_int(task_no, "任务号")
    nonce = _as_int(nonce, "nonce")
    if nonce < 0 or nonce > MAX_NONCE:
        raise ValidationError(f"nonce 必须在 0 .. {MAX_NONCE} 之间")

    def handle(conn, op_id):
        t = _get_task(conn, code, task_no)
        state = get_state(conn, code)

        if int(t["round_no"]) != int(state["round_no"]):
            return {
                "rejected": True,
                "message": f"任务 #{task_no} 属于演练轮次 #{t['round_no']}，"
                           f"当前已是轮次 #{state['round_no']}（样例已重置），旧任务的解拒收",
            }

        if t["status"] == "solved":
            blk = conn.execute(
                "SELECT * FROM blocks WHERE id=?", (t["block_id"],)
            ).fetchone()
            label = blk["label"] if blk else None
            return {
                "already_registered": True,
                "task_no": task_no,
                "block_id": t["block_id"],
                "block_label": label,
                "best_nonce": t["best_nonce"],
                "best_digest": t["best_digest"],
                "tip_advanced": False,
                "message": f"任务 #{task_no} 此前已出块（nonce={t['best_nonce']}），"
                           f"同一任务只登记一个块，原样重交返回原区块 {label}",
            }

        digest = mining_digest(task_no, t["parent_label"], int(t["reward_sats"]),
                               int(t["cutoff"]), nonce)
        if not digest_meets_difficulty(digest):
            return {
                "rejected": True,
                "task_no": task_no,
                "nonce": nonce,
                "digest": digest,
                "message": f"nonce={nonce} 的摘要 {digest[:16]}… 不以 "
                           f"{MINING_DIFFICULTY_PREFIX} 开头，拒收；区块树、链尖、账本照旧",
            }

        parent = conn.execute(
            "SELECT * FROM blocks WHERE id=? AND scenario_code=?",
            (t["parent_block_id"], code),
        ).fetchone()
        if parent is None:
            raise ValidationError("领单时的父块已不存在，登记失败（未改动任何状态）")

        label = f"⛏{task_no}"
        dup = conn.execute(
            "SELECT 1 FROM blocks WHERE scenario_code=? AND label=?", (code, label)
        ).fetchone()
        if dup:
            raise ValidationError(f"区块标签 {label} 已存在，登记失败（未改动任何状态）")

        ts = now_iso()
        cur = conn.execute(
            """INSERT INTO blocks(scenario_code, label, parent_id, height,
                                  reward_sats, cutoff, note)
               VALUES(?,?,?,?,?,?,?)""",
            (code, label, parent["id"], int(parent["height"]) + 1,
             int(t["reward_sats"]), int(t["cutoff"]),
             f"挖矿任务 #{task_no} 奖励块 · nonce={nonce} · 摘要 {digest[:16]}…"),
        )
        block_id = cur.lastrowid
        conn.execute(
            """UPDATE mining_tasks
               SET status='solved', best_nonce=?, best_digest=?, block_id=?,
                   progress_nonce=MAX(progress_nonce, ?), solved_at=?, updated_at=?
               WHERE id=?""",
            (nonce, digest, block_id, nonce, ts, ts, t["id"]),
        )

        tip_advanced = int(state["tip_block_id"]) == int(parent["id"])
        changes = None
        if tip_advanced:
            conn.execute(
                "UPDATE state SET tip_block_id=?, updated_at=? WHERE scenario_code=?",
                (block_id, ts, code),
            )
            changes = reconcile(conn, code, op_id)
            message = (
                f"nonce={nonce} 验证通过（摘要 {digest[:16]}…）：奖励块 {label} 登记在 "
                f"{parent['label']} 之下；父块仍是当前链尖，已推进链尖并按现行参数分账"
            )
        else:
            message = (
                f"nonce={nonce} 验证通过（摘要 {digest[:16]}…）：奖励块 {label} 登记在 "
                f"{parent['label']} 之下；父块已不是当前链尖，新块留在树上，可手动选作链尖"
            )
        return {
            "task_no": task_no,
            "nonce": nonce,
            "digest": digest,
            "block_id": block_id,
            "block_label": label,
            "tip_advanced": tip_advanced,
            "changes": changes,
            "message": message,
        }

    return run_write(db_path, code, "mine_submit",
                     {"task_no": task_no, "nonce": nonce}, handle)


# --------------------------------------------------------------------------- #
# 查询模型
# --------------------------------------------------------------------------- #
def list_scenarios(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM scenarios ORDER BY sort_order, code"
    ).fetchall()
    return [dict(r) for r in rows]


def build_snapshot(conn, code: str) -> dict:
    # 整个快照放在同一个只读事务里，保证并发写入期间页面各块数据来自同一时间点。
    conn.execute("BEGIN")
    try:
        return _build_snapshot_locked(conn, code)
    finally:
        conn.execute("COMMIT")


def _build_snapshot_locked(conn, code: str) -> dict:
    sc = conn.execute("SELECT * FROM scenarios WHERE code=?", (code,)).fetchone()
    if sc is None:
        raise NotFoundError(f"未知样例场景: {code}")
    scenario = dict(sc)
    state = get_state(conn, code)
    state_d = dict(state)

    tip = conn.execute("SELECT label, height FROM blocks WHERE id=?",
                       (state["tip_block_id"],)).fetchone()
    state_d["tip_label"] = tip["label"] if tip else None
    state_d["tip_height"] = tip["height"] if tip else None

    k = int(state["conf_k"])
    n = int(state["window_n"])

    block_rows = conn.execute(
        "SELECT * FROM blocks WHERE scenario_code=? ORDER BY height, id", (code,)
    ).fetchall()
    block_map = {b["id"]: dict(b) for b in block_rows}
    chain_ids, _ordered, tip_height = canonical_chain(block_map, state["tip_block_id"])

    miners = get_miners(conn, code)
    share_rows = get_share_rows(conn, code)

    settlements = conn.execute(
        "SELECT * FROM block_settlements WHERE scenario_code=?", (code,)
    ).fetchall()
    sett_by_block: dict[int, list] = {}
    for s in settlements:
        sett_by_block.setdefault(s["block_id"], []).append(dict(s))

    blocks = []
    previews_by_block: dict[int, dict] = {}
    maturity: dict[int, dict] = {}
    for b in block_rows:
        bd = dict(b)
        if b["id"] in chain_ids:
            conf = confirmations(tip_height, b["height"])
            bd["on_chain"] = True
            bd["confirmations"] = conf
            bd["mature"] = conf >= k
        else:
            bd["on_chain"] = False
            bd["confirmations"] = None
            bd["mature"] = False
        maturity[b["id"]] = {
            "on_chain": bd["on_chain"],
            "confirmations": bd["confirmations"],
            "mature": bd["mature"],
        }

        b_setts = sett_by_block.get(b["id"], [])
        active_setts = [s for s in b_setts if s["status"] == "active"]
        bd["settlement_status"] = (
            "active" if active_setts else ("reversed" if b_setts else "none")
        )
        bd["settlements"] = b_setts

        if int(b["reward_sats"]) > 0:
            preview = split_preview(conn, code, b, n, miners=miners, share_rows=share_rows)
            previews_by_block[b["id"]] = preview
            bd["preview"] = preview
        else:
            bd["preview"] = None
        blocks.append(bd)

    # 构造递归树
    node_by_id = {}
    for bd in blocks:
        node = dict(bd)
        node["children"] = []
        node_by_id[bd["id"]] = node
    tree_roots = []
    for bd in blocks:
        node = node_by_id[bd["id"]]
        pid = bd["parent_id"]
        if pid and pid in node_by_id:
            node_by_id[pid]["children"].append(node)
        else:
            tree_roots.append(node)

    # 矿工余额
    miner_cards = []
    invariant_ok = True
    for m in miners:
        mid = m["id"]
        bal = miner_balance(conn, code, mid)
        paid_total = int(conn.execute(
            "SELECT COALESCE(SUM(paid_sats),0) AS s FROM payments "
            "WHERE scenario_code=? AND miner_id=? AND status='paid'",
            (code, mid),
        ).fetchone()["s"])
        active_gross = int(conn.execute(
            "SELECT COALESCE(SUM(amount_sats),0) AS s FROM block_settlements "
            "WHERE scenario_code=? AND miner_id=? AND status='active'",
            (code, mid),
        ).fetchone()["s"])
        check = active_gross - paid_total
        if check != bal:
            invariant_ok = False
        miner_cards.append({
            "miner_id": mid,
            "miner_no": m["miner_no"],
            "name": m["name"],
            "balance": bal,
            "claimable": max(bal, 0),
            "overpaid": max(-bal, 0),
            "paid_total": paid_total,
            "active_gross": active_gross,
            "invariant_match": check == bal,
        })

    totals = {
        "balance": sum(x["balance"] for x in miner_cards),
        "claimable": sum(x["claimable"] for x in miner_cards),
        "overpaid": sum(x["overpaid"] for x in miner_cards),
        "paid": sum(x["paid_total"] for x in miner_cards),
        "active_gross": sum(x["active_gross"] for x in miner_cards),
    }

    payments = [dict(r) for r in conn.execute(
        """SELECT p.*, m.miner_no AS miner_no, m.name AS miner_name
           FROM payments p JOIN miners m ON m.id = p.miner_id
           WHERE p.scenario_code=? ORDER BY p.id DESC""",
        (code,),
    ).fetchall()]

    journal = [dict(r) for r in conn.execute(
        """SELECT j.*, m.miner_no AS miner_no, m.name AS miner_name,
                  b.label AS block_label
           FROM journal j
           JOIN miners m ON m.id = j.miner_id
           LEFT JOIN blocks b ON b.id = j.block_id
           WHERE j.scenario_code=? ORDER BY j.id DESC""",
        (code,),
    ).fetchall()]

    ops = [dict(r) for r in conn.execute(
        "SELECT * FROM ops WHERE scenario_code=? ORDER BY id DESC LIMIT 200",
        (code,),
    ).fetchall()]

    shares_view = []
    for sr in share_rows:
        shares_view.append({"seq": sr["seq"], "miner_no": sr["miner_no"],
                            "miner_id": sr["miner_id"]})

    # 挖矿任务（含进度与已找到的解，重启后从此处恢复 / 取回）
    label_by_id = {b["id"]: b["label"] for b in block_rows}
    mining_tasks = []
    for t in conn.execute(
        "SELECT * FROM mining_tasks WHERE scenario_code=? ORDER BY task_no DESC",
        (code,),
    ).fetchall():
        td = _task_dict(t, block_label=label_by_id.get(t["block_id"]))
        td["parent_is_tip"] = bool(t["parent_block_id"] == state["tip_block_id"])
        td["block_on_chain"] = bool(t["block_id"] in chain_ids) if t["block_id"] else False
        td["block_is_tip"] = bool(t["block_id"] == state["tip_block_id"]) if t["block_id"] else False
        mining_tasks.append(td)

    max_share_seq = max((sr["seq"] for sr in share_rows), default=0)

    return {
        "scenario": scenario,
        "state": state_d,
        "k": k,
        "n": n,
        "tip_height": tip_height,
        "chain_ids": sorted(chain_ids),
        "mature_block_ids": sorted(
            i for i, v in maturity.items()
            if v["mature"] and int(block_map[i]["reward_sats"]) > 0
        ),
        "maturity": {str(i): v for i, v in maturity.items()},
        "blocks": blocks,
        "tree": tree_roots,
        "miners": miner_cards,
        "shares": shares_view,
        "payments": payments,
        "journal": journal,
        "ops": ops,
        "totals": totals,
        "invariant_ok": invariant_ok,
        "mining_tasks": mining_tasks,
        "mining": {
            "difficulty": MINING_DIFFICULTY_PREFIX,
            "round_no": int(state["round_no"]),
            "max_share_seq": max_share_seq,
            "open_count": sum(1 for t in mining_tasks if t["status"] == "open"),
        },
    }
