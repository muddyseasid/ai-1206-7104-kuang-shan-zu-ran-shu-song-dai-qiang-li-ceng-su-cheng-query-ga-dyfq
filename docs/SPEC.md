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
