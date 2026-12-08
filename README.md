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
7. **防篡改审计账本 (`belt_receipt_log`)**
   - 维护 SHA-256 哈希链审计台账、验证链完整性并执行原子 JSON 导出。
8. **离线检索质量探测 (`conveyor_recall_probe`)**
   - 计算 MRR、NDCG@k、Recall@k，并对无相关正例的退化查询安全分桶与返回状态码。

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
| `POST` | `/api/lexicon/publish` | 乐观锁发布新耐热阻燃覆胶词典版本并广播缓存失效 |
| `POST` | `/api/lexicon/rollback` | 回滚至历史版本并刷新 `config_hash` |
| `POST` | `/api/belt/probe` | 离线评测 MRR / NDCG@k / Recall@k |
| `GET` | `/api/receipts/chain` | 检索 SHA-256 哈希链审计台账与完整性核验结果 |

## 目录结构

- `configs/`：`belt_safety_policy.json` 安全策略与 `cover_lexicon_seed.json` 初始词典配置
- `src/conveyor_belt_query/`：顶层存储、引擎、CLI、HTTP 服务与 8 个独立业务子包
- `sample_data/`：井下脏检索词、词典版本冲突样例与离线评测用例
- `docs/`：`DESIGN.md` 与 `SPEC.md`
- `tests/`：8 个模块独立单元测试与端到端回归测试
