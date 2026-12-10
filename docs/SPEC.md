# 接口与数据契约规范 · timber-select

## 1. 输入记录契约（TimberLogEntry）

| 字段名 | 类型 | 说明 | 边界处理 |
| --- | --- | --- | --- |
| `log_code` | `str` | 原材唯一编号（如 `FIR-HN-001`） | 为空时按空槽掩码跳过 |
| `yard_code` | `str` | 料场编号（如 `YD-HUINAN`） | 为空或属于已撤回料场时掩码跳过 |
| `species` | `str` | 树种标识（杉木 / 柏木等） | 缺省记为 `unknown` |
| `logged_epoch` | `int` | 检尺入库 Unix 时间戳（秒） | 超过规则 `cutoff_epoch` 或低于 `min_epoch` 时截断 |
| `moisture_pct` | `float \| None` | 木材含水率（%） | 命中哨兵值（`-999.0` / `-9999.0`）或非有限数时跳过统计并居中填充 |
| `grain_mpa` | `float \| None` | 顺纹抗压强度（MPa） | 同上，支持极大/极小尺度缩放 |
| `shrink_ratio` | `float \| None` | 径弦收缩比 | 同上 |
| `ring_density` | `float \| None` | 年轮密度（轮/厘米） | 零方差维度输出精确 `0.0` |
| `diameter_cm` | `float` | 原材小头径级（cm） | 达到珍稀大径阈值且心腐达标时受长尾保护 |
| `rot_index` | `float` | 虫蛀与心腐评估指数 `[0, 1]` | 参与料场离群判定与单材隔离 |
| `target_fit` | `float` | 历史榫卯修缮适配目标分 | 参与权重梯度更新 |
| `is_empty_slot` | `bool` | 显式空槽填充标记 | 为 `true` 时对统计分母与梯度贡献严格为 `0` |

## 2. SQLite WAL 持久化表结构（`archive_db`）

- `timber_rule_editions`：`edition_tag (PK)`, `rev_no`, `cutoff_epoch`, `weights_json`, `policy_json`, `is_active`
- `timber_checkpoints`：`checkpoint_id (PK)`, `edition_tag (FK)`, `rev_no`, `active_log_count`, `weights_json`, `numerator_json`, `status`（`COMMITTED` / `RETRACTED` / `ROLLED_BACK`）
- `timber_commit_receipts`：`commit_token (PK)`, `checkpoint_id`, `edition_tag`, `batch_digest`
- `timber_quarantine_lots`：`id (PK)`, `yard_code`, `edition_tag`, `reason_code`, `mean_rot_index`, `log_count`, `preserved_json`
- `timber_retractions`：`retraction_id (PK)`, `edition_tag`, `yard_code`, `superseded_checkpoint_id`, `reason`
- `timber_audit_trail`：`event_id (PK)`, `edition_tag`, `category`, `subject_key`, `detail_json`

## 3. HTTP API 契约

| 方法 | 路径 | 请求体 / 返回摘要 | 状态码 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 返回服务健康状态与当前激活 `edition_tag` | `200` |
| `GET` | `/routes` | 返回已注册 HTTP 路由清单 | `200` |
| `GET` | `/v1/timber/ledger` | 返回 WAL 模式、最新检查点、隔离数、审计数与已撤回料场 | `200` |
| `POST` | `/v1/timber/select` | `{"records": [...], "micro_size": 3, "commit_token": "...", "expected_rev": 0}`，返回排序候选、权重更新与对账摘要 | `200` / `400` / `409` |
| `POST` | `/v1/timber/retract` | `{"yard_code": "YD-SWAMP", "reason": "...", "records": [...]}`，登记撤回并返回干净重算结果 | `200` / `400` |
| `POST` | `/v1/timber/parity-check` | `{"records": [...], "micro_size": 3}`，返回五态等价对拍报告 | `200` / `400` |
| `POST` | `/v1/timber/edition` | `{"edition_tag": "timber-v2.0"}`，切换规则版本并重置挂起累积态 | `200` / `400` |
| `POST` | `/v1/timber/dispatch-plan` | `{"queue": [{"batch_id": "...", "status": "READY|WAITING_MATERIAL", "entry_deadline_epoch": 0, "submitted_epoch": 0}]}`，返回先办批次、排序与策略依据 | `200` / `400` |

### 3.1 并发提报与幂等拒收语义

1. **被拒提报零副作用**：乐观锁冲突（`409 edition_conflict`）发生时，内存累积器恢复到最近一次已提交检查点（无检查点时回到版本基线权重、`rev_no=0`），被拒批次不改变后续任何排名与权重。所有写操作在管道级可重入锁内串行执行。
2. **同号换料 / 换版拒收**：`commit_token` 与 `(edition_tag, batch_digest)` 强绑定。同一 token 携带不同摘要（换料）或不同版本（换版）时返回 `400 commit_token_conflict`，绝不静默回放旧快照；同 token 同摘要的合法重放仍返回原回执且 `replayed=true`，并跳过乐观锁校验。
3. **回滚后换号重跑**：回滚产生的 `ROLLED_BACK` 确定性检查点槽位允许以**新 token** 复活为 `COMMITTED`；重跑的排名、均分与更新权重与被回滚的整批提报逐值一致。已处于 `COMMITTED` 的检查点标识被其他 token 撞用时返回 `400 commit_token_conflict`。
4. **批次调度依据**：`WAITING_MATERIAL`（等待补料）批次一律让位于 `READY` 批次；可办批次按进场截止时间最早优先（earliest-deadline-first），截止时间相同再按提报时间、`batch_id` 升序裁决；全部等料时 `selected_batch_id=null` 并返回原因码。

## 4. CLI 命令契约

- `python3 -m timber_select.cli demo [--micro-size N] [--edition TAG]`
- `python3 -m timber_select.cli bench [--items N] [--batches M]`（输出吞吐量 `items_per_sec`、批 P95 耗时 `p95_batch_ms` 与 `tracemalloc` 峰值内存 `peak_mem_kb`）
- `python3 -m timber_select.cli fault-replay [--edition TAG]`（输出五态等价、极端尺度偏移、乐观锁冲突拦截与回滚一致性结果）
- `python3 -m timber_select.cli serve [--host 0.0.0.0] [--port 8000]`

## 5. 数值不变量验收标准

1. 五态模式（`single_item`、`micro_batch`、`full_batch`、`shuffled`、`padded_slots`）的候选排名序列完全一致，全局均分漂移与更新权重漂移均 `<= 1e-12`。
2. 相同分值的候选原材严格按 `(yard_code ASC, log_code ASC)` 确定性裁决。
3. 任意空槽填充、未来时间戳或已撤回料场记录，对均值、方差、总分及梯度分母的贡献均为 `0`。
