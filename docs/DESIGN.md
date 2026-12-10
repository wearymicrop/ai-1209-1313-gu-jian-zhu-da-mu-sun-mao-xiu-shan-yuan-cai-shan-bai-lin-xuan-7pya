# 系统设计文档 · timber-select

## 1. 设计目标与架构原则

`timber-select` 面向古建筑大木榫卯修缮中的杉柏原材遴选任务，解决多料场微批数据异步到达、样本乱序、缺材空槽填充、规则版本迭代及腐朽离群分片干扰下的确定性排序与权重更新问题。

核心工程原则：
1. **零第三方依赖**：全部计算、持久化（SQLite WAL）、CLI 工具与多线程 HTTP 服务均基于 Python 3.11 标准库实现。
2. **严格单向依赖（DAG）**：底层持久化 `archive_db` 不依赖任何业务模块，上层沿 `archive_db -> beam_catalog -> grain_norm -> yard_fold -> fit_accum -> rot_fence -> selection_audit` 逐层演进。
3. **计算路径批不变性**：特征统计、评分归约与权重梯度累积均以精确有理数表示与锚点重定标方式结合，使结果不随微批大小、记录顺序或掩码填充位置漂移。

## 2. 模块职责与数据流

```text
Raw Yard Manifests (JSON / API)
        │
        ▼
[beam_catalog] ── 空槽掩码 / 时间窗截断 / 确定性去重 ──► MaskedTimberBatch
        │
        ▼
[grain_norm]   ── 版本化锚点矩估计 / 哨兵跳过 / 零方差保护 ──► NormBatchEnvelope
        │
        ▼
[yard_fold]    ── 精确有理数点积 / 分片结合律归并 / 料场键平局裁决 ──► YardFoldResult
        │
        ├──► [rot_fence] ── 离群腐朽料场降权隔离 / 珍稀大径材长尾保护 ──► FencedSelectionResult
        │                                                                      │
        ▼                                                                      ▼
[fit_accum]    ── 微批梯度精确累加 / L2 裁剪 / 版本隔离 ──► [archive_db (SQLite WAL)]
        │
        ▼
[selection_audit] ── 排序对账 / 五态等价回放 / O(N) 吞吐与内存基准

[batch_dispatch] ── 等料让位 / 进场截止最早优先 / 确定性裁决与原因码 ──► DispatchDecision（仅依赖自身契约，独立于计算 DAG）
```

## 3. 持久化状态机与版本传播

规则版本标识 `edition_tag` 与修订号 `rev_no` 从 `archive_db` 下发并贯穿 `beam_catalog`、`grain_norm`、`yard_fold`、`fit_accum` 与 `rot_fence`：
- **规则版本切换**：`MortiseFitAccumulator.switch_edition` 会强制清空未刷盘的挂起梯度分子，拒绝将旧版本批次累积到新版本权重中（触发 `EditionMismatchError`）。
- **幂等提交与乐观锁**：`ArchiveVault.commit_checkpoint` 先检验 `commit_token` 幂等回执表，重复提交直接返回已有快照而不重复更新权重；若提供 `expected_latest_rev` 且与当前最新已提交修订号不一致，则抛出 `EditionConflictError`。
- **迟到撤回与回滚**：料场质检延迟上报虫蛀风险时，`record_retraction` 将原检查点标记为 `RETRACTED` 并记录撤回原因，流水线基于剔除该料场后的干净窗口重新计算并提交新检查点；`rollback_to_revision` 将高于目标修订号的检查点标记为 `ROLLED_BACK` 并同步恢复内存累积器状态。管道层 `TimberSelectionPipeline.rollback_to_revision` 在同一把可重入状态锁内完成持久化回滚与内存恢复，回滚后以**新 commit_token** 重跑时，确定性检查点槽位（`ckpt-{edition}-r{rev}-{digest8}`）由 `ArchiveVault.commit_checkpoint` 从 `ROLLED_BACK` 复活为 `COMMITTED`，排名与权重与被回滚提报逐值一致。
- **并发提报隔离与 token 指纹绑定**：`TimberSelectionPipeline` 以可重入锁串行化全部写操作；乐观锁在任何内存累积发生**之前**预检，提报被拒（`EditionConflictError` / `CommitTokenConflictError`）时累积器恢复到最近已提交检查点，被拒批次对后续结果零影响。`commit_token` 与 `(edition_tag, batch_digest)` 强绑定，同号换料或换版直接拒收，防止拿回旧快照。
- **批次调度仲裁（`batch_dispatch`）**：纯函数、无副作用的 `BatchDispatchArbiter` 在单一遴选工作槽位上裁决先办批次——等待补料的 `WAITING_MATERIAL` 批次恒让位于可立即开工的 `READY` 批次，可办批次按进场截止时间最早优先、再按提报时间与 `batch_id` 确定性裁决，并输出完整原因码供审计。

## 4. 二阶段演进边界

为支持后续在不破坏现有契约的前提下扩展生产能力，系统在以下三处保留了清晰边界：

1. **存储后端替换边界（`archive_db`）**：当前由 `ArchiveVault` 封装全部 SQLite WAL 读写与事务控制，上层模块仅依赖 `RuleEdition`、`CheckpointEntry` 等不可变数据契约；二阶段可无侵入替换为分布式键值或关系型元数据存储。
2. **多树种特征集扩展边界（`grain_norm` / `yard_fold`）**：归一化维度与评分权重通过 `RuleEdition.policy_json` 动态下发，二阶段新增楠木、柏木应力松弛或超声波检测特征时，仅需扩展维度配置与新版本规则，不影响历史版本检查点复算。
3. **异步分片调度与流式接入边界（`pipeline` / `http_api` / `batch_dispatch`）**：`TimberApiApp.dispatch` 与底层传输协议解耦，二阶段可接入消息队列消费器或并行分片归约工作池，利用 `YardRationalFolder.merge_fold_results` 的结合律实现跨进程归并；`batch_dispatch` 的纯函数仲裁器可无侵入替换为基于实时库存与进场窗口的多工作槽调度器，`/v1/timber/dispatch-plan` 路由与 `BatchWorkItem` 契约保持稳定。
