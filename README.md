> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 矿山阻燃输送带强力层俗称查询改写与耐热覆胶词典生效引擎 (`conveyor_belt_query`)

面向煤矿井下巷道、选煤厂及地面焦化配煤场景的输送带检索查询理解与安全拦截后端服务（Python 3.11 纯标准库实现，零第三方依赖）。

## 核心能力

1. **井下检索词清洗与精确偏移映射 (`belt_term_lexer`)**
   - 清理 UTF-8 BOM、零宽控制符（Unicode `Cf`）与全半角/兼容字符，执行 NFKC 归一化并维持每个分词到原始文本的 `[char_start, char_end)` 及 UTF-8 `[byte_start, byte_end)` 精确映射。
2. **强力层与覆胶规格规范化 (`ply_strength_norm`)**
   - 解析钢丝绳芯（`ST1600`/`ST2500`）、织物芯多层帆布（`6层NN200`/`5层EP300聚酯帆布`）与整芯带（`PVG1000`/`PVC1250`）俗称，换算纵向拉伸强度（N/mm）、层数、上下覆胶厚度（mm）与井下阻燃标准（`MT914`/`MT668`）。
3. **别名环消解与受限束搜索改写树 (`rubber_alias_tree`)**
   - 基于 Tarjan 强连通分量（SCC）将存在互指或自环的骨架/覆胶同义图折叠为有向无环图（DAG），通过长度归一化 + n-gram 重复阻断束搜索生成候选改写树，并绑定 `config_hash` 缓存。
4. **井下抗静电与阻燃安全闸门 (`antistatic_gate`)**
   - 拦截将普通非阻燃胶带或表面电阻超标（`> 3.0e8 Ω`）胶带错代推荐至瓦斯矿井下巷道；策略生效时间统一转 UTC 按严格半开区间 `[start, end)` 判定并显式检出同域重叠窗口冲突。
5. **数值稳定排序校准与 OOD 拒识 (`belt_rank_cal`)**
   - 采用局部极值平移 LogSumExp 与温度缩放 Softmax 稳定处理 `±500` 量级 logits（相对高精度 `Decimal` 基线最大误差 `< 1e-6`），并利用 Helmholtz 自由能阈值拒识分布外无关检索词。
6. **耐热覆胶词典事务发布与级联失效 (`cover_lexicon_hub`)**
   - 基于 SQLite WAL（`BEGIN IMMEDIATE`）乐观锁版本号校验发布与回滚词典版本，拒绝陈旧提交，生成确定性 `config_hash` 并广播失效下游模块缓存。
   - 每个词典版本持久化自己的安全窗快照；发布时拒绝同矿区常规窗重叠或起止倒挂（HTTP `400` + 稳定 `reason_code`），回滚时原样恢复目标版常规安全窗并按原时段参与拦截。
7. **防篡改审计账本 (`belt_receipt_log`)**
   - 维护 SHA-256 哈希链审计台账、验证链完整性并执行原子 JSON 导出。
8. **离线检索质量探测 (`conveyor_recall_probe`)**
   - 计算 MRR、NDCG@k、Recall@k，并对无相关正例的退化查询安全分桶与返回状态码。
9. **回滚单与暂缓推荐判定 (`rollback_ticket`)**
   - 每次回滚生成一张回滚单（`rollback_ticket`/`rollback_order`），列明生效安全窗、窗口与别名差异（解释检索结果为何变化），并精确判定回滚后哪些检索需暂缓推荐：丢失的新版俗称按词项+井下域命中，被移除临时禁令的等级增量按原时段+等级命中，不做整矿停推，抢修所需 MT668/PVG 检索照常推荐。
   - 回滚与检索并发时，单次检索在一个只读事务内钉住同一版配置快照，改写结果、安全拦截回执与审计回执共用同一 `config_hash`。

## 快速运行

### 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行 CLI 子命令

```bash
PYTHONPATH=src python3 -m conveyor_belt_query.cli demo
PYTHONPATH=src python3 -m conveyor_belt_query.cli degraded
PYTHONPATH=src python3 -m conveyor_belt_query.cli rewrite --query "６层ＮＮ２００阻燃输送带 6+4" --zone underground_gassy
PYTHONPATH=src python3 -m conveyor_belt_query.cli lexicon state
PYTHONPATH=src python3 -m conveyor_belt_query.cli probe --k 5
```

### 启动 HTTP 服务与 Docker Compose

```bash
PYTHONPATH=src python3 -m conveyor_belt_query.server
# 或使用 Docker Compose（映射宿主机 19604 -> 容器 8000）
docker compose up --build -d
curl -s http://127.0.0.1:19604/healthz
curl -s http://127.0.0.1:19604/routes
```

## HTTP API 路由

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 服务存活与当前激活词典版本检查 |
| `GET` | `/routes` | 全部可用 HTTP 路由清单 |
| `POST` | `/api/belt/rewrite` | 查询清洗、规格解析、改写树生成、安全校验与校准排序 |
| `POST` | `/api/belt/normalize` | 输送带强力层与覆胶规格规范化 |
| `POST` | `/api/belt/antistatic-check` | 井下抗静电/阻燃安全闸门与策略时间窗冲突检查 |
| `GET` | `/api/lexicon/state` | 查询当前激活词典版本、`config_hash` 与历史版本 |
| `POST` | `/api/lexicon/publish` | 乐观锁发布新耐热阻燃覆胶词典版本；校验并拒绝同矿区常规窗重叠/起止倒挂，广播缓存失效 |
| `POST` | `/api/lexicon/rollback` | 回滚至历史版本、恢复目标版常规安全窗，并返回回滚单（生效窗、结果变化解释、暂缓推荐清单） |
| `GET` | `/api/belt/probe` | 离线评测 MRR / NDCG@k / Recall@k |
| `GET` | `/api/receipts/chain` | 检索 SHA-256 哈希链审计台账与完整性核验结果 |

> `POST /api/belt/rewrite` 响应新增 `recommendation_suspended` 与 `recommendation_hold`（同义 `recommendation`）：命中回滚暂缓清单的检索仍返回完整改写/拦截/回执，但业务侧应暂缓推荐；`GET /api/lexicon/state` 额外返回 `rollback_tickets` 与 `active_recommendation_holds`。CLI 提供 `lexicon tickets` 与 `lexicon holds` 子命令。

## 目录结构

- `configs/`：`belt_safety_policy.json` 安全策略与 `cover_lexicon_seed.json` 初始词典配置
- `src/conveyor_belt_query/`：顶层存储、引擎、CLI、HTTP 服务与 9 个独立业务子包（含 `rollback_ticket` 回滚单与暂缓推荐判定）
- `sample_data/`：井下脏检索词、词典版本冲突样例、回滚抢修场景与离线评测用例
- `docs/`：`DESIGN.md` 与 `SPEC.md`
- `tests/`：9 个模块独立单元测试与端到端回归测试（含 `test_rollback_ticket.py` 回滚单/并发一致性）
