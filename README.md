> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# timber-select · 古建筑大木榫卯修缮原材杉柏遴选微批分片聚合与数值对齐引擎

面向古建筑大木作修缮场景的杉柏原材候选遴选与微批聚合服务（Python 3.11 纯标准库实现）。系统覆盖多料场原材微批接入、缺材空槽掩码、物理指标版本化归一化、精确有理数分片归约、权重微批累积、虫蛀心腐离群料场隔离与珍稀大径材保留，以及 SQLite WAL 持久化检查点与五态等价对拍验证。

## 快速开始（本机 Python 3.11 直跑）

无需安装任何第三方依赖，直接使用本机 Python 3.11+ 运行全量测试与命令行探测：

```bash
# 1. 运行全量单元测试（unittest）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. 使用 pytest 运行全量测试
PYTHONPATH=src pytest -q

# 3. 执行微批遴选演示、性能基准与故障回放
PYTHONPATH=src python3 -m timber_select.cli demo --micro-size 3
PYTHONPATH=src python3 -m timber_select.cli bench --items 400 --batches 8
PYTHONPATH=src python3 -m timber_select.cli fault-replay
```

## 系统模块与依赖拓扑

工程采用严格单向无环（DAG）的七模块物理隔离架构，所有跨模块协作均通过公开 `contracts` / `service` 门面衔接：

- `archive_db`：SQLite WAL 材质规则版本表、检查点快照、幂等提交回执、料场撤回与审计日志。
- `beam_catalog`：多料场杉柏候选微批接入、空槽填充掩码、截止时间窗过滤与确定性去重。
- `grain_norm`：含水率、顺纹抗压强度、径弦收缩比与年轮密度的版本化锚点缩放、缺失哨兵隔离与零方差保护。
- `yard_fold`：基于精确 `Fraction` 有理数点积与料场键确定性平局裁决的多料场分片归约。
- `fit_accum`：大木榫卯修缮遴选权重微批梯度累积、L2 范数裁剪步进与版本代次严格隔离。
- `rot_fence`：虫蛀/心腐离群料场降权与隔离，同时保留珍稀大径材长尾原材不受误杀。
- `selection_audit`：分值对账、五态数值等价验证（单条 / 微批 / 全批 / 乱序 / 含空槽填充）与 `O(N)` 吞吐内存基准。

## 核心数值对齐与状态一致性特性

- **五态等价保证**：单条流式输入、微批切分、整批计算、任意乱序重排与插入空槽填充记录，在候选排序与更新权重上保持一致。
- **极端数值与退化维度稳健性**：在大偏移特征（如 `1e9 + delta`）、极大/极小尺度（`1e120` / `1e-120`）以及全常量零方差维度下无溢出、无精度坍塌、无除零异常。
- **版本隔离与撤回恢复**：切换规则版本自动清空挂起累积缓冲；重复提交批次受幂等回执保护；迟到料场撤回与乐观锁回滚可恢复到干净检查点。
- **详细规范文档**：架构演进边界与接口契约见 `docs/DESIGN.md` 与 `docs/SPEC.md`。

## HTTP 诊断接口与本地服务

本地可直接拉起标准库 `ThreadingHTTPServer` 服务：

```bash
PYTHONPATH=src python3 -m timber_select.cli serve --host 127.0.0.1 --port 8000
```

核心端点：`GET /healthz`、`GET /routes`、`GET /v1/timber/ledger`、`POST /v1/timber/select`、`POST /v1/timber/retract`、`POST /v1/timber/parity-check`、`POST /v1/timber/edition`、`POST /v1/timber/dispatch-plan`。

并发提报保证：乐观锁冲突的被拒提报在锁内回滚内存累积态，不影响后续批次；`commit_token` 与版本/批次摘要强绑定，同号换料或换版返回 `400 commit_token_conflict`；回滚后以新 token 重跑会复活原检查点槽位，排名与权重与整批基准逐值一致。

## 可选容器部署

如需通过容器运行单服务实例（宿主机端口映射 `18522:8000`）：

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18522/healthz
docker compose down --remove-orphans
```
