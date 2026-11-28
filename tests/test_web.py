"""HTTP 层测试：页面可渲染、API 语义、并发请求不破坏一致性。"""
import hashlib
import threading

import pytest

from app.db import connect
from app.routes import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(tmp_path / "web.db")
    app.config["TESTING"] = True
    return app.test_client()


def solve(task_no, parent_label, reward, cutoff):
    n = 0
    while True:
        pre = f"{task_no}|{parent_label}|{reward}|{cutoff}|{n}"
        if hashlib.sha256(pre.encode()).hexdigest().startswith("0000"):
            return n
        n += 1


def test_all_pages_render(client):
    for path in [
        "/", "/scenario/reorg", "/scenario/reorg/blocks",
        "/scenario/reorg/balances", "/scenario/reorg/payments",
        "/scenario/reorg/journal", "/scenario/reorg/ops",
        "/scenario/reorg/mining",
        "/scenario/math/blocks", "/scenario/triple",
    ]:
        r = client.get(path)
        assert r.status_code == 200, path


def test_api_lifecycle_and_rejection(client):
    r = client.get("/api/scenario/reorg")
    assert r.status_code == 200
    assert r.get_json()["invariant_ok"] is True

    r = client.post("/api/scenario/reorg/pay-all")
    assert r.status_code == 200 and r.get_json()["paid_sats"] == 1000

    r = client.post("/api/scenario/reorg/pay", json={"miner_no": 2})
    assert r.status_code == 409
    assert r.get_json()["rejected"] is True

    r = client.post("/api/scenario/reorg/tip", json={"label": "C5"})
    assert r.status_code == 200

    snap = client.get("/api/scenario/reorg").get_json()
    bal = {m["miner_no"]: m["balance"] for m in snap["miners"]}
    assert bal == {1: -107, 2: -85, 3: -125}


def test_form_post_redirects_and_flashes(client):
    r = client.post("/ui/scenario/reorg/tip",
                    data={"label": "C3"}, follow_redirects=True)
    assert r.status_code == 200
    assert "已选定链尖".encode() in r.data or "已选定链尖" in r.text


def test_mining_page_and_api_lifecycle(client):
    # 领单（表单 PRG）
    r = client.post("/ui/scenario/reorg/mining/claim",
                    data={"reward_sats": "500"}, follow_redirects=True)
    assert r.status_code == 200 and "挖矿任务 #1" in r.text

    page = client.get("/scenario/reorg/mining")
    assert page.status_code == 200
    for token in ("领取挖矿任务", "验证规则", "miner", "任务清单", "mining.js"):
        assert token in page.text

    # 非法领单
    r = client.post("/api/scenario/reorg/mining/claim", json={"reward_sats": 0})
    assert r.status_code == 400

    # 进度保存
    r = client.post("/api/scenario/reorg/mining/1/progress", json={"nonce": 777})
    assert r.status_code == 200 and r.get_json()["progress_nonce"] == 777
    tasks = client.get("/api/scenario/reorg/mining").get_json()["tasks"]
    assert tasks[0]["progress_nonce"] == 777

    # 无效 nonce -> 409，任务仍在寻找中
    bad = 0
    while hashlib.sha256(f"1|A3|500|10|{bad}".encode()).hexdigest().startswith("0000"):
        bad += 1
    r = client.post("/api/scenario/reorg/mining/1/submit", json={"nonce": bad})
    assert r.status_code == 409 and r.get_json()["rejected"] is True

    # 有效 nonce -> 出块并推进链尖
    nonce = solve(1, "A3", 500, 10)
    r = client.post("/api/scenario/reorg/mining/1/submit", json={"nonce": nonce})
    body = r.get_json()
    assert r.status_code == 200 and body["tip_advanced"] is True
    assert body["block_label"] == "⛏1"

    # 原样重交 -> 返回原区块
    r = client.post("/api/scenario/reorg/mining/1/submit", json={"nonce": nonce})
    assert r.status_code == 200
    assert r.get_json()["already_registered"] is True

    snap = client.get("/api/scenario/reorg").get_json()
    assert snap["state"]["tip_label"] == "⛏1"
    assert snap["invariant_ok"] is True

    # 重置后旧任务的解 -> 404 拒收
    client.post("/api/scenario/reorg/reset")
    r = client.post("/api/scenario/reorg/mining/1/submit", json={"nonce": nonce})
    assert r.status_code == 404


def test_concurrent_http_requests(tmp_path):
    app = create_app(tmp_path / "conc.db")
    errors = []

    def hit(seed):
        try:
            c = app.test_client()
            for i in range(10):
                if (seed + i) % 3 == 0:
                    c.post("/api/scenario/reorg/tip", json={"label": "C5"})
                elif (seed + i) % 3 == 1:
                    c.post("/api/scenario/reorg/tip", json={"label": "A3"})
                else:
                    c.post("/api/scenario/reorg/pay", json={"miner_no": (i % 3) + 1})
                r = c.get("/api/scenario/reorg")
                assert r.status_code == 200
        except Exception as e:  # pragma: no cover
            errors.append(e)

    ts = [threading.Thread(target=hit, args=(s,)) for s in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert errors == []

    conn = connect(tmp_path / "conc.db")
    try:
        from app import engine
        snap = engine.build_snapshot(conn, "reorg")
        assert snap["invariant_ok"] is True
    finally:
        conn.close()
