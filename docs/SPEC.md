# 输送带查询改写与词典发布系统规格契约 (`SPEC`)

## 1. 数据结构与单位契约

### 1.1 词法偏移对齐 (`BeltToken`)
- `char_start: int`, `char_end: int`：严格满足 `0 <= char_start < char_end <= len(raw_query)`。
- `byte_start: int`, `byte_end: int`：严格满足 `raw_query.encode("utf-8")[byte_start:byte_end].decode("utf-8") == raw_query[char_start:char_end]`。
- Unicode `Cf`（如 `\ufeff`, `\u200b`, `\u200c`, `\u200d`）与除空白外的控制字符被剥离并记录到 `removed_controls`，若位于分词内部则原始切片跨度保留该范围以维持字节与字符一一对应。

### 1.2 强力层与覆胶规范 (`NormalizedBeltSpec`)
- 纵向拉伸强度统一换算为 `N/mm`：
  - 钢丝绳芯 `ST1600`/`ST2500`：`ply_count = 1`，`tensile_strength_n_mm = single_ply_n_mm`。
  - 织物芯多层帆布（`NN`/`EP`/`CC`）：`tensile_strength_n_mm = ply_count * single_ply_n_mm`。
  - 整芯阻燃带（`PVG`/`PVC`）：`ply_count = 1`，纵向强度取整芯标号值。
- 覆胶厚度 `top_mm + bottom_mm` 以毫米（`mm`）为基准单位，未显式声明时按骨架类型填充默认参考厚度并置 `cover_inferred = true`。
- 井下安全等级合法集合：`{"MT668", "MT914", "PVG", "PVC"}`；普通非阻燃（`GB_ORDINARY`）与未标注阻燃性的纯耐热覆胶（`HEAT_T1..T4`）禁止进入 `underground_gassy`、`underground_main_haulage` 与 `coal_prep_plant`。

## 2. 核心数学定义与数值容限

### 2.1 长度归一化束搜索评分
对于包含 $L$ 个输出词元的改写候选序列，采用 Wu 长度惩罚因子：
$$LP(L) = \left(\frac{5 + \max(1, L)}{6}\right)^{\alpha}, \quad \alpha = 0.65$$
候选归一化得分为：
$$S_{\text{norm}} = \frac{\sum_{t=1}^{L} \log P(w_t \mid w_{<t})}{LP(L)}$$
同时强制执行词元去重与 $n=2$ 的 n-gram 重复阻断。

### 2.2 数值稳定 LogSumExp、Softmax 与 Helmholtz 自由能
设原始打分向量为 $z \in \mathbb{R}^K$，温度系数 $T > 0$，令 $s_i = z_i / T$、$m = \max_i s_i$：
$$\text{LSE}(z/T) = m + \log \sum_{i=1}^{K} \exp(s_i - m)$$
$$p_i = \exp(s_i - \text{LSE}(z/T))$$
$$E(x; T) = -T \cdot \text{LSE}(z/T)$$
- **数值容限**：在 `±500` 量级 logits 及 $T \in [0.25, 8.0]$ 下，相对 60 位精度 `Decimal` 参考基线的最大绝对误差 `< 1e-6`。
- **OOD 拒识规则**：当 $E(x; T) > \tau_{\text{OOD}}$（默认 `-1.2`）时判定为分布外无关查询（`is_ood = true`，原因码 `OOD_HELMHOLTZ_FREE_ENERGY_EXCEEDED`）。

### 2.3 策略生效窗口判定
- 所有策略时间统一归算至 `UTC`，按严格半开区间 $[t_{\text{start}}, t_{\text{end}})$ 生效。
- 同域两窗口 $A, B$ 满足 $\max(t_{\text{start}}^A, t_{\text{start}}^B) < \min(t_{\text{end}}^A, t_{\text{end}}^B)$ 时判为时间窗重叠冲突，按 `(priority DESC, edition_version DESC, window_id ASC)` 裁决胜出规则并记录 `WindowConflict`。

## 3. 版本发布与错误返回契约
- `publish` 与 `rollback` 在 SQLite `BEGIN IMMEDIATE` 事务内执行版本比对；若 `expected_version != active_version`，返回 HTTP `409`（CLI 退出码 `1`）。
- 请求体字段缺失、类型错误、非法时间戳、非正温度或非法截断参数 `k <= 0`，统一返回 HTTP `400` JSON，携带 `error` 与 `reason_code`。
- 离线评测中无相关正例的查询标记为 `NO_RELEVANT_GROUND_TRUTH`，不参与有效查询分母除法运算。

## 4. 覆胶词典回滚单、安全窗恢复与暂缓推荐契约

### 4.1 安全窗按版本快照与回滚恢复
- 每个词典版本生效时，其完整安全窗集合（含 `window_kind`：`regular` 常规窗 / `temporary` 临时禁令窗）同时写入现行 `safety_windows` 表与按版本主键的 `lexicon_edition_windows(version_num, window_id)` 快照表。
- `rollback` 不再沿用当前现行窗口，而是读取目标版本的 `lexicon_edition_windows` 快照，**原样恢复目标版常规安全窗**：`window_id`、`mine_domain`、`allowed_grades`、`priority` 与原始 `start_utc/end_utc` 文本/时段均不变，仍按 UTC 严格半开区间 `[start, end)` 参与拦截；回滚生成的新版本号（单调递增的回滚存档版）其 `config_hash` 覆盖 `(new_version_num, target_payload, restored_windows)`，且对全部历史版本均可由其 payload 与窗口快照重算复现。

### 4.2 发布时常规窗口校验（拒绝而非仅告警）
- `POST /api/lexicon/publish` 携带显式 `safety_windows` 时，在写事务前执行 `validate_publish_windows`；违例返回 HTTP `400`，且不推进激活版本：
  - `SAFETY_WINDOW_BOUNDS_INVERTED`：任一窗口 `end_utc <= start_utc`（起止倒挂或空区间）。
  - `SAFETY_WINDOW_REGULAR_OVERLAP`：两个 `window_kind=regular` 且同 `mine_domain` 的窗口在严格半开区间下存在非空重叠（相邻端点 `[a,b)` 与 `[b,c)` 放行；跨矿区放行）。
  - `SAFETY_WINDOW_TIMESTAMP_INVALID` / `SAFETY_WINDOW_MISSING_FIELD` / `SAFETY_WINDOW_INVALID_PAYLOAD` / `SAFETY_WINDOW_DUPLICATE_ID` / `SAFETY_WINDOW_INVALID_KIND` / `SAFETY_WINDOW_INVALID_GRADES` / `SAFETY_WINDOW_INVALID_NUMBER`：载荷结构与时间戳非法。
- `temporary` 临时禁令窗允许与同域常规窗时间层叠；层叠冲突仍由 `antistatic_gate` 按 `(priority DESC, edition_version DESC, window_id ASC)` 裁决并输出 `WindowConflict`。

### 4.3 回滚单 (`RollbackTicket`)
- `POST /api/lexicon/rollback` 成功响应在原有版本迁移字段之外携带 `rollback_ticket`（同义键 `rollback_order`），并在 `LEXICON_ROLLBACK` 审计回执 payload 中记录 `ticket_id`、`hold_count` 与 `suspended_search_terms`。回滚单持久化于 `rollback_tickets` 表，可经 `GET /api/lexicon/state` 的 `rollback_tickets` 与引擎 `list_rollback_tickets/get_rollback_ticket` 读取。
- 回滚单字段契约：
  - 版本与哈希：`ticket_id`、`issued_utc`、`assessment_utc`、`author`、`note`、`from_version`、`target_version`、`active_version`（回滚存档新版本）、`from_config_hash`、`config_hash`。
  - `effective_safety_windows`：回滚后实际生效的目标版窗口快照（即 4.1 恢复集）。
  - `window_changes[]`：逐窗 `change ∈ {RESTORED, REMOVED, CHANGED, UNCHANGED}`，含 `window_id`、`mine_domain`、`window_kind`、人类可读 `detail` 与窗口内容；被移除的临时禁令窗在此显式说明其原时段。
  - `alias_changes`：`added/dropped/modified` 三类别名差异及计数与 `explanation`；每条 `dropped` 别名带 `risk_level`（`HIGH/NONE`）、`risk_reason_code` 与 `linked_hold_id`。安全风险判定：别名 `safety_class` 或其 `dst` 对应 `cover_compounds[*].flame_grade` 不属于井下合法集 `{MT668, MT914, PVG, PVC}`（即 `GB_ORDINARY`/`HEAT_T1..T4`/`UNSPECIFIED` 或未知）。
  - `recommendation_holds[]` 与 `suspended_search_terms[]`、`summary`（含 `hold_count`、`term_hold_count`、`window_hold_count`、`removed_temporary_window_count`、`mine_wide_suspension=false`、`recommendation_policy="TARGETED_HOLDS_ONLY"`）。

### 4.4 回滚后暂缓推荐判定（精确到检索类，不整矿停推）
回滚单由 `RollbackTicketPlanner`（`rollback_ticket.service.build_rollback_ticket`）生成两类可执行 `RecommendationHold`，并持久化于 `recommendation_holds` 表、载入 `RecommendationHoldRegistry`：
1. `ALIAS_TERM` / `NEW_COMMON_NAME_ALIAS_LOST`：仅存在于被回滚版、映射到非井下安全等级的新版俗称（如 `抢修黑胶 → SBR普通非阻燃覆胶`）。命中条件为查询经 NFKC/Cf 清理后的文本包含该俗称 `match_terms`；`mine_domains` 限定井下三域 `underground_gassy/underground_main_haulage/coal_prep_plant`（地面焦化域仍按其自身窗口评估）；无时间下限，直至重新登记或人工解除。
2. `WINDOW_GRADE_DELTA` / `TEMPORARY_PROHIBITION_WINDOW_REMOVED`：被移除临时窗与目标版同域重叠常规窗的允许等级差 `restored_allowed − temporary_allowed` 记入 `affected_grades`，有效期严格取临时窗原时段 `[valid_start_utc, valid_end_utc)`；检索在该域、该时段且规范化 `flame_grade ∈ affected_grades` 时命中。临时窗仍允许的抢修等级（如 `MT668/PVG`）不在差集内，正常推荐，避免耽误抢修。
3. 覆盖真空（`POLICY_COVERAGE_VACUUM`）仅用于回滚后某地面域在原临时时段内无任何恢复窗的边界情形；井下无窗时安全闸门本就 fail-closed `NO_ACTIVE_POLICY_WINDOW_FAIL_CLOSED`。
- `POST /api/belt/rewrite` 对每个查询执行 hold 匹配，响应新增顶层 `recommendation_suspended: bool` 与 `recommendation_hold`（同义键 `recommendation`）判定块（`held/status/reason_codes/matched_hold_ids/holds/message`）；命中时 HTTP 仍为 `200`（业务上暂缓推荐，而非请求错误），完整改写树、校准与审计回执照常产出，回执 payload 记录 `recommendation_suspended` 与 `matched_hold_ids`。`GET /api/lexicon/state` 返回 `active_recommendation_holds`。

### 4.5 回滚与检索并发的同版配置不变式
- 检索管线通过 `CoverLexiconHub.load_active_config_snapshot()` 在单个 deferred 只读事务内一次性读取激活指针、激活版本 payload 与该版本窗口快照，得到不可变 `ActiveConfigSnapshot(version_num, config_hash, payload, windows)`；别名边、安全窗、闸门 `config_hash`、改写树缓存键与 `BELT_QUERY_REWRITE` 回执的 `config_hash/edition_version` 全部取自同一快照。
- 引擎以 `threading.RLock` 串行化 `rewrite_query/check_antistatic` 与 `publish_lexicon/rollback_lexicon` 整段流程；SQLite 层 `BEGIN IMMEDIATE` 乐观锁保证跨进程/跨连接的版本切换原子性。因此并发回滚不会让一次改写混用两版配置，且响应中的 `config_hash`、`safety_decision.config_hash` 与回执链中该 `receipt_seq` 记录的 `config_hash` 三者必然一致；任一历史版本的 `config_hash` 均可由其 payload 与窗口快照按 `compute_lexicon_config_hash` 重算复现。
