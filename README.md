# ⛏️ 矿池结算演练台（Flask + SQLite）

换链之后，每位矿工**还能领多少**、已经**多付多少**？这是一个可交互的结算演练页：
载入合成区块树与带序号的等权矿工份额，设定确认门槛 `K` 与份额窗口 `N`，选择链尖后按
“最大余数法”分账；换链导致奖励失效时自动扣回，付款记录保留，负余额抵扣后续分成。

另附**挖矿任务**演练：值班员填奖励领单（绑定当前演练轮次、链尖与最新份额序号），
网页本地搜索 nonce（`SHA256(任务号|父块|奖励|截止号|nonce)` 十六进制须以 `0000` 开头），
进度落库、重启续算；有效解在领单时的父块下登记奖励块——父块仍是链尖则推进链尖并按
现行参数分账，否则留在树上供手动切入。

## 🚀 Docker Compose 启动（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- SQLite 账本位于容器内 `/data/settlement.db`，由命名卷 `settle-data` 持久化。
- 容器以 `gunicorn --workers 1 --threads 16` 运行 `wsgi:app`。
- 健康检查：`GET /api/health`。

## 🧑‍💻 本地直接运行

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python wsgi.py                # 默认 http://0.0.0.0:8000，可用 PORT 改端口
# 或：gunicorn -w 1 --threads 16 -b 0.0.0.0:8000 wsgi:app
```

不设置 `SETTLE_DB` 时，数据库文件默认创建在 `./data/settlement.db`；
Compose 中通过环境变量固定为 `/data/settlement.db`。首次启动自动建表并载入样例。

## 🧮 结算规则（与需求逐条对应）

1. **确认数含本块**：`confirmations = tip_height - block_height + 1`，
   只有主链上 `confirmations >= K` 的**奖励块**参与分账。
2. **份额窗口**：每个奖励块记录整数聪奖励 `R` 与出块时的份额截止号 `cutoff`；
   取序号 `[max(1, cutoff-N+1), cutoff]` 内实际存在的份额——从截止号倒数 `N` 份（含截止号），
   不足 `N` 份则全取。每份等权。
3. **最大余数法**：窗口权重 `W = Σ 份额数`，矿工 `i` 先得
   `floor(R·c_i/W)`，剩余 `R − Σfloor` 聪按余数 `(R·c_i) mod W` **从大到小**补齐，
   余数相同按**矿工编号升序**，每人至多补 1 聪。
4. **余额**：`余额 = Σ 账本流水 = 当前 active 分成 − 已成功付款`。
   正数为“还能领”，负数绝对值为“已多付”。
5. **付款**：按当前正余额全额模拟付清；余额 `≤ 0` 时拒绝付款、余额不变，
   但该次尝试以 `rejected` 状态记入付款流水（“流水照旧”）。
6. **换链/改门槛**：不再成熟的奖励块按原分成全额做负向 `clawback` 流水并置为 `reversed`；
   已付款记录绝不删除，因此会出现负余额，后续新成熟分成自动抵扣。
7. **切回原链**：对账器只对“新变为成熟 / 新变为失效”的 `(块,矿工)` 结算行增量过账，
   且 `(scenario, block, miner)` 有唯一约束，因此每个当前成熟块在余额中**只计一次**，
   重复点同一链尖不产生新流水。
8. **并发顺序**：所有写操作在进程内 `RLock` + SQLite `BEGIN IMMEDIATE` 事务内完成
   “读状态→计算→写账本”，`ops` 表记录单调递增的操作号；多页面/多线程同时切链、付款
   等价于按操作号串行生效。即使扩展为多 gunicorn worker，SQLite 写锁仍保证该串行性。

## ⛏️ 挖矿任务规则

1. **领单**：值班员在“挖矿任务”页填写奖励（正整数聪，上限 10 亿）。任务单即刻绑定
   **当前演练轮次**（每次重置 +1）、**当前链尖**（作为新块父块）与**最新份额序号**
   （作为份额截止号）；此后换链、调参、付款均不影响该绑定。
2. **搜索**：对每个非负整数 nonce 计算
   `SHA256("任务号|父块|奖励|份额截止号|nonce")` 的十六进制摘要，须以 **`0000`** 开头。
   搜索在浏览器本地进行（纯 JS SHA-256，页面自检 `sha256("abc")`），可用
   `printf '1|A3|500|10|12345' | sha256sum` 离线复核；也支持手动提交 nonce。
3. **进度与重启**：搜索进度（已检到的 nonce）每约 5 秒、暂停与离开页面时保存到
   SQLite；服务重启后从已保存进度续算，已找到的解（nonce 与摘要）持久保存、随时取回。
4. **出块**：服务端在串行写事务内复核摘要。有效则在**领单时的父块**下登记奖励块
   `⛏任务号`（高度=父块+1，奖励与截止号取自任务单）：
   - 父块**仍是当前链尖** → 一并推进链尖到新块，并按**现行 K/N** 对账分账；
   - 父块**已不是链尖** → 新块留在树上（不参与分账），值班员可在总览页手动选作链尖。
5. **幂等与拒收**：同一任务只登记一个块，原样重交返回原区块；摘要不符返回 409，
   区块树/链尖/账本照旧（尝试记入“操作顺序”）；样例重置后旧任务单一律清空，
   旧任务的解返回 404 拒收；登记过程任何失败整体回滚，树、链尖、账本均不变。

## 🗂️ 页面

| 路径 | 内容 |
| --- | --- |
| `/` | 一组可切换的样例分叉（场景卡片） |
| `/scenario/<code>` | 总览：指标卡、K/N 设定、区块树选尖、余额与快捷付款 |
| `/scenario/<code>/mining` | 挖矿任务：领单、浏览器搜索 nonce、进度/解、任务清单 |
| `/scenario/<code>/blocks` | 逐块分成：窗口、精确占比、取整、余数、补齐、最终额、入账状态 |
| `/scenario/<code>/balances` | 余额 / 可领 / 多付、单笔与一键付清、份额登记 |
| `/scenario/<code>/payments` | 付款流水（含被拒绝的尝试与原因） |
| `/scenario/<code>/journal` | 账本流水（分成 / 扣回 / 付款，带符号） |
| `/scenario/<code>/ops` | 一致操作顺序日志 |

样例：

- **`reorg` 深度重组·多付与追回**：400/300/300 成熟→付清→切竞争链→负余额→
  后续分成抵扣（-107/-85/-125，多付合计 317）→切回后归 0。
- **`math` 余数补齐·窗口边界**：不足 N 全取、同余数编号决胜的两个精确向量 `4/3/3`、`4/3/7`。
- **`triple` 三叉竞争·确认门槛**：三个链尖与复杂余数向量 `21/20/20/20`、`26/25/13/13`。

## 🔌 JSON API（摘要）

```text
GET  /api/health
GET  /api/scenarios
GET  /api/scenario/<code>                 # 完整只读快照（含 invariant_ok 自检与挖矿任务）
POST /api/scenario/<code>/tip             # {"label":"C5"} 或 {"block_id":7}
POST /api/scenario/<code>/settings        # {"k":2,"n":10}
POST /api/scenario/<code>/pay             # {"miner_no":1}；余额≤0 返回 409
POST /api/scenario/<code>/pay-all
POST /api/scenario/<code>/reset
GET  /api/scenario/<code>/mining                      # 任务清单（含进度与已找到的解）
POST /api/scenario/<code>/mining/claim                # {"reward_sats":500} 领单
POST /api/scenario/<code>/mining/<task_no>/progress   # {"nonce":12345} 保存搜索进度
POST /api/scenario/<code>/mining/<task_no>/submit     # {"nonce":...} 提交验证/出块
```

## ✅ 测试与试跑

```bash
pip install pytest requests
python3 -m pytest                         # 41 个用例（含挖矿全流程与 10 线程并发一致性）

# 另开终端启动服务后：
BASE_URL=http://127.0.0.1:8000 python3 scripts/trial_run.py   # 41 项在线检查
```

交付前的完整核对与试跑结果见 **[交付说明.md](./交付说明.md)**。

## 📁 目录

```text
app/core.py       纯领域逻辑（窗口 / 最大余数法 / 主链与确认数 / 挖矿摘要规则）
app/db.py         SQLite schema 与连接
app/scenarios.py  合成样例区块树与份额
app/engine.py     串行写事务、对账/扣回/付款、挖矿任务（领单/进度/出块）、快照模型
app/routes.py     Flask 页面与 JSON API
app/templates/    Jinja2 页面（含 mining.html 挖矿页）
app/static/       mining.js（纯 JS SHA-256 + 搜索/进度/提交）、样式
tests/            pytest 用例
scripts/          在线端到端试跑脚本
Dockerfile / docker-compose.yml
```
