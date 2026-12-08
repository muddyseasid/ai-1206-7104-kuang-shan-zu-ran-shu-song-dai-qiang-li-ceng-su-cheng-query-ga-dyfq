# 矿山阻燃输送带强力层俗称查询改写与耐热覆胶词典生效系统设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：面向煤矿井下与选煤厂输送带备件检索场景的纯标准库后端服务，负责将现场机电员输入的非规范强力层/覆胶俗称改写为符合安全标准的工程规范词，并以 SQLite WAL 事务驱动耐热阻燃词典版本的原子切换与下游缓存同步失效。
- 目标场景：选煤厂机电员、矿用设备集采审核员及搜索算法工程师验证查询改写精度、井下静电阻燃隔离合规性与词典换版一致性。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `belt_term_lexer` | 清理 BOM、`Cf` 零宽控制符与全半角字符并维持字符/字节偏移对齐 | `POST /api/belt/normalize` / `CLI rewrite` | `src/conveyor_belt_query/belt_term_lexer/service.py` | `tests/test_belt_term_lexer.py` |
| `ply_strength_norm` | 解析钢丝绳芯、多层帆布与整芯规格，换算带强、覆胶厚度与阻燃标准 | `POST /api/belt/normalize` | `src/conveyor_belt_query/ply_strength_norm/service.py` | `tests/test_ply_strength_norm.py` |
| `rubber_alias_tree` | Tarjan SCC 消环折叠同义图并执行长度归一化束搜索生成改写树 | `POST /api/belt/rewrite` / `CLI rewrite` | `src/conveyor_belt_query/rubber_alias_tree/service.py` | `tests/test_rubber_alias_tree.py` |
| `antistatic_gate` | 拦截非阻燃与高电阻胶带推荐至瓦斯巷道，按 UTC 半开窗检出策略冲突 | `POST /api/belt/antistatic-check` | `src/conveyor_belt_query/antistatic_gate/service.py` | `tests/test_antistatic_gate.py` |
| `belt_rank_cal` | 平移 LogSumExp 与温度缩放 Softmax 校准，结合 Helmholtz 自由能拒识 OOD 噪声 | `POST /api/belt/rewrite` | `src/conveyor_belt_query/belt_rank_cal/service.py` | `tests/test_belt_rank_cal.py` |
| `cover_lexicon_hub` | SQLite WAL 乐观锁发布/回滚耐热阻燃词典并广播失效下游缓存 | `POST /api/lexicon/publish` / `CLI lexicon` | `src/conveyor_belt_query/cover_lexicon_hub/service.py` | `tests/test_cover_lexicon_hub.py` |
| `belt_receipt_log` | 维护 SHA-256 哈希链审计台账、验证链完整性与原子 JSON 导出 | `GET /api/receipts/chain` | `src/conveyor_belt_query/belt_receipt_log/service.py` | `tests/test_belt_receipt_log.py` |
| `conveyor_recall_probe` | 离线计算 MRR、NDCG@k、Recall@k 并安全隔离无相关正例查询 | `POST /api/belt/probe` / `CLI probe` | `src/conveyor_belt_query/conveyor_recall_probe/service.py` | `tests/test_conveyor_recall_probe.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 含 BOM、零宽控制符与 4 字节 Emoji 的混合查询 | NFKC 归一化后字符长度改变导致高亮或实体切片错位 | 构建原始字符簇与 UTF-8 字节前缀映射表，同步输出 `[char_start, char_end)` 与 `[byte_start, byte_end)` | `src/conveyor_belt_query/belt_term_lexer/service.py` | `tests/test_belt_term_lexer.py::TestBeltTermLexer::test_bom_cf_and_emoji_byte_alignment` |
| 词典同义词存在互指环或自环 | 递归或普通搜索陷入死循环并输出重复词序列 | 迭代式 Tarjan SCC 折叠强连通环为有向无环图，束搜索引入 Wu 长度惩罚与 2-gram 阻断 | `src/conveyor_belt_query/rubber_alias_tree/service.py` | `tests/test_rubber_alias_tree.py::TestRubberAliasTree::test_tarjan_collapses_cycles_and_blocks_repeats` |
| 跨时区策略时间窗端点归属与同域重叠 | `Z` 与 `+08:00` 混写造成端点重复命中或覆盖胜出方不明 | 全部时间统一转 UTC，严格按 `[start, end)` 半开区间判定并显式检出重叠区间冲突 | `src/conveyor_belt_query/antistatic_gate/service.py` | `tests/test_antistatic_gate.py::TestAntistaticGate::test_half_open_utc_and_overlap_conflict_detection` |
| 极端大尺度 logits 与分布外无关检索词 | 指数上溢为 Inf/NaN 或将无关词以高置信放行 | 局部极值平移 LogSumExp（与 60 位 Decimal 参考对比）+ Helmholtz 自由能 OOD 拒识门限 | `src/conveyor_belt_query/belt_rank_cal/service.py` | `tests/test_belt_rank_cal.py::TestBeltRankCal::test_extreme_logits_parity_and_ood_rejection` |
| 多客户端并发提交过期词典版本 | 后发陈旧提交静默覆盖线上最新阻燃词典且下游缓存滞留旧值 | `BEGIN IMMEDIATE` 校验 `expected_version == active_version`，变更提交后广播新 `config_hash` 失效三处下游缓存 | `src/conveyor_belt_query/cover_lexicon_hub/service.py` | `tests/test_cover_lexicon_hub.py::TestCoverLexiconHub::test_stale_publish_rejected_and_broadcast_invalidates` |
| 检索离线评测遇到无相关正例查询 | 计算 Recall 或 IDCG 时发生除零异常或拉低宏观均值 | 显式标注 `NO_RELEVANT_GROUND_TRUTH`，单列空正例计数并在有效查询集合上统计均值 | `src/conveyor_belt_query/conveyor_recall_probe/service.py` | `tests/test_conveyor_recall_probe.py::TestConveyorRecallProbe::test_empty_positive_queries_isolated_without_zero_division` |

## 4. 核心一致性与工程不变式
- **版本单调与传播一致性**：`lexicon_editions.version_num` 严格单调递增；任何 `publish` 或 `rollback` 事务提交均会生成确定性 `config_hash`，并立即广播失效 `rubber_alias_tree`、`antistatic_gate` 与 `belt_receipt_log` 三个下游模块缓存。
- **审计防篡改与原子导出**：`receipt_chain` 每条记录均链接前序 SHA-256 摘要，导出一律先通过链完整性校验再以临时文件 `fsync` + `os.replace` 原子落盘。
- **模块依赖有向无环**：顶层 `belt_engine.py` 串联各模块，子包间仅通过 `contracts.py` 与 `__init__.py` 交互，无循环依赖。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线自足运行，不依赖第三方包、外网词库或外部数据库服务。
- 当前版本覆盖煤矿井下与选煤厂输送带强力层规格解析、改写树与安全策略门控，不包含三维皮带张力有限元仿真。
