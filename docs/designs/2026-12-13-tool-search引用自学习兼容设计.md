---
created: 2026-12-13
modified: 2026-12-13
type: design-decision
status: verified-isolated
target: tools/model_proxy
tags: [architect, model-proxy, tool-search, tool-reference, supply-adaptive, protocol-downgrade]
related:
  - "[[tools/model_proxy/docs/designs/2026-10-28-thinking空签名剥离与supply级自适应|thinking空签名剥离（同模式先例）]]"
  - "[[tools/model_proxy/docs/designs/2026-11-09-astra加密块间歇解密失败与学习式剥离预案|astra学习式剥离预案（学习判据参照）]]"
---

# ToolSearch tool_reference 引用自学习兼容设计（Python model_proxy）

> **2026-12-13 修订与实施基线**：用户批准按审阅意见实施，并授权真实 CC 走 `openai1` 验证。本节覆盖下文原草案中与之冲突的描述；已完成隔离实例的真实 CC 工具调用验收，未验证生产部署。
>
> 1. Go 桥并非全程字节透传：现有 `normalizeDeferredTools` 处理消息顶层的 deferred 块，`ideMessages` 的 `tool_result` 子块仍拒绝未知类型；不修改 Go。
> 2. 已观察到 400 `invalid_request_error` / `不支持的消息内容类型`。该签名只证明有不受支持的块，不特指引用。仅当消息级/工具结果内的块类型符合桥白名单（允许嵌套引用），同次请求至少一处引用，且每个引用的工具名均有匹配的有效工具定义（非空 name、对象型 input_schema，来自顶层 tools 或 Go 已支持的 tool_addition），且未被 tool_choice 排除时，允许一次转换试探；存在其他未知块、缺失定义或歧义时不试探。门控不验证每个已知块的完整 schema，因此触发不等于归因，转换成功后仍可能误学；TTL 限定为 48 小时并记录降级。
> 3. 重试只绑定触发供给及当前 route：重选前显式检查该供给仍在候选中、未被尝试且未冷却。若不可用，丢弃 pending 并走正常选择，绝不将临时转换泄漏到备供。同供给每个请求最多一次探测。
> 4. pending 在命中后的下一次同供给 attempt 消费，只有该 attempt 转换成功且响应完整写回时可学习；预算重试、其他重试、换供给均不延续 pending、不学习。已有学习缓存独立生效，但其他供给不受影响。
> 5. 非流式仅接受 HTTP 200、Anthropic message/assistant、合法 content 列表、终态 `end_turn`/`stop_sequence`/`tool_use`、无 error 及完整服务器端写入；流式要求合法完成终态、完整性 valid、未命中当前 attempt 正文错误、服务器写入与 flush 无错误。写回成功只表明服务器侧未观察到写入错误，**不证明客户端实际收到**。
> 6. 本兼容只把引用转成文本，不创建、扩充或授权工具，不保证模型会调用所引用工具；真实 CC 触发、引用、调用、执行成功四步未验收前不能宣称端到端问题已解决。已 learn 供给仍在每个请求检查引用及定义安全门；清理或换供给不能使原始引用丢失。
> 7. 本机制仅限 CatPaw IDE + Anthropic 透传请求；无配置开关、无凭据或工具名日志、无 Go 修改。流式写回标记与非流式标记均不改变原异常处理语义。
> 8. 本机 CC 2.1.311 可执行文件的构造与 schema 均显示引用字段为 `tool_name`；测试使用脱敏合成名称，不复制实际请求内容。

## 隔离真实链路验证（2026-12-13）

- Claude Code 2.1.311，独立临时配置和非 18889 回环端口；读取工作区 Python 实现，凭据与 Go 桥真实，MCP 工具为仅返回固定标记的本地夹具。
- 路由依据真实 `openai1` 的 sonnet 首选供给，隔离配置只保留 `openai-terra-mcli-3339`，无 Friday 备供；测试进程将 CC 的 `claude-sonnet-4-6` 临时映射到 sonnet tier，不修改生产映射或配置。
- `ToolSearch` 被实际调用并返回 1 个 `tool_reference`；下一次请求先触发已知 400，同供给转换重试 200，流式响应 completed、学习成功；之后的请求主动转换并成功。
- CC 随后实际调用该引用的本地 MCP 工具 1 次，最终返回预期固定标记；总耗时约 17 秒，退出码 0。此为真实 CC + CatPaw 上游的隔离链路验证，不等于生产部署验证，也不证明所有 deferred 工具均有效。
- 首次尝试因 CC 用户配置覆盖环境误连生产 18889，已停止该测试进程；随后用独立配置目录和连接监控执行上述隔离验证，未重启生产服务。

## 0. 状态与授权边界

> **实施范围**：仅改 Python model_proxy，不修改 Go 桥或客户端；接受引用文本化的可观察降级。用户已授权按顶部修订内容实施，并授权本次真实 CC 调用验证。下文保留原草案作为审阅记录，遇冲突以顶部修订为准。

## 1. 问题与证据 / 已知未知

### 1.1 已确认（实测）

| 事实 | 来源 |
|---|---|
| CC 2.1.311 开启 ToolSearch 后，`user` 消息 `tool_result.content` 列表内嵌入 `type:"tool_reference"` 结构化引用块 | 真实脱敏请求结构对照 |
| catpaw-ide 供给上，携带该结构的真实请求返回 400；同结构请求在 Friday 供给返回 200 | 真实请求对照 |
| 其他机器无备供（Friday）时，catpaw 400 走完 failover 链最终 503 | 生产现象 |
| 400 报文未直接点名 tool_reference 块，归因靠请求对照 + CC 源码证据 | 日志审计 |

### 1.2 原草案的代码层证据（历史记录；现以顶部修订为准）

工作区基线：repo HEAD `e7ebf2b1eb2cb620a7f57e90c67c56040bc43b01`，`core/server.py` 等存在他人预先未提交改动。以下引用基于当前工作区文件，SHA256 存证：

- `core/server.py` = `01adaf15…545e1f2c`（**含未提交改动**）：400 自适应重试先例（thinking strip / tool strict / reasoning 变体，约 L3191–3233）；PASSTHROUGH 出站段（约 L2983–3042）；流式写回 `_write_streaming_response`（约 L3992–4151，sniff 延迟提交 + `_commit` + 客户端断开分支）；非流式写回 `_write_buffered_response`（约 L4231–4245，**BrokenPipeError 被静默吞掉**）；store 实例化点（约 L6024–6045）；`_acc` 观测字段（约 L2360–2385）。
- `core/thinking_guard.py` = `6c75e2c4…2cc2d5512ae1`（未改动文件，即 HEAD 状态）：`ThinkingStripStore` 等 supply 级 48h TTL 学习存储先例。
- `core/providers/catpaw_ide/go/bridge/bridge.go` = `d06ac1b2…fddeb2`：桥只做凭据注入 + `/messages` 字节转发，不触碰任何 tool 块——**改桥不必要也不在桥内解决**。
- `core/translate.py` = `d9972a6b…76b6a15c8`：a2c 转换器对 tool_result 内非 text/image 块静默丢弃（约 L977–996）；a2r 对 tool_result inner 非文本块落入整体 JSON 序列化或丢弃（约 L2769–2786）。本方案不改这些转换器。

### 1.3 已知未知（不冒充已确认）

1. catpaw 上游 400 错误报文的**精确文本签名**未锚定（实施时从既有日志脱敏提取，本方案不杜撰报文原文）。
2. Go 桥/上游对 `tools` 数组**顶层** deferred 形态（与 tool_result 内层引用的区别）在 catpaw 上是否可接受——未实测，本方案不触碰顶层形态。
3. 转换后的请求经代理发给 catpaw 能否成功、搜索工具（ToolSearch 本体）能否被正常调用——未实测，是验收核心待验项。
4. 引用转文本后模型行为是否退化（丢引用信息对多轮工具编排的影响）——用户已接受降级，程度未知。

## 2. 用户决策与非目标

**已确认决策**：
- 仅设计/实施 Python model_proxy；Go 桥、客户端不动。
- 接受协议降级：tool_reference → 文本，是可观察行为变化，不宣称语义无损。
- 借鉴既有"按供给记忆"模式（thinking strip 三要素），但学习判据比先例**严格**：先例在 400 时即 learn，本方案只在**转换重试完整成功**后才 learn。
- 作用域限定：400 触发学习、主动转换等状态机仅限 **catpaw-ide 供给 + Anthropic PASSTHROUGH**；其他供给（如 Friday）不被本规则自动学习或转换。

**非目标（明确不做）**：
- 不让客户端关闭 ToolSearch。
- 不发新测试请求（实施与验收中的真实链路请求另行授权）。
- 不自动剥离未知块类型；缺证据不改其他工具相关协议（a2c/a2r 转换器、顶层 tools 形态、redacted_thinking 等均不动）。
- 不重构预算重试、其他学习存储、fallback 既有语义。
- 不做负向学习（转换重试再失败不撤销/不禁用任何东西）。

## 3. 机制设计

### 3.1 识别与变换（纯函数层）

新文件 `core/toolref_guard.py`（镜像 `thinking_guard.py` 结构，零 server 依赖）：

**识别** `count_toolref_blocks(body_json) -> int`：扫描 `messages` 中 `role=="user"` 的 content 块，命中条件（三条同时）：
- 块 `type == "tool_result"` 且 `content` 为 list；
- inner 块 `type == "tool_reference"`。

仅此形态。顶层 `tools` 数组、assistant 消息、`content` 为 str 的 tool_result、其他未知块**一律不碰**。

**变换** `convert_toolref_blocks(body_json) -> (converted_copy, int)`：
- 有命中时对 `body_json` **deep copy** 后变换，返回副本与块数；**绝不原地改 `body_json`**（`body_json` 跨 attempt/跨 supply 共享，原地改会泄漏到备供——与 thinking strip 原地剥离的关键差异，见 3.4）。
- 每个 tool_reference 块替换为 `{"type":"text","text":"[tool_reference] " + json.dumps(原块全字段, ensure_ascii=False)}`。原块全部字段逐字保留在 JSON 字符串内；前缀文案实施时定稿，本方案只固定"文本含原块完整 JSON"这一契约。
- 幂等：转换产物是 text 块，重复调用命中 0 块。
- 无命中时返回 `(body_json, 0)`，调用方走原 `send_body` 逻辑，零行为变化。

**分类器** `is_toolref_rejection(resp_body) -> bool`：
- 锚定**实施时从既有日志提取的脱敏 400 报文签名**（精确文本 contains 匹配，形态对齐 `is_invalid_signature_rejection`）。本方案不预设报文原文。
- 误宽边界：400 文案不精确，分类器误宽（匹配了非本因的 400）时，真实原因可能是偶发或其他条件，命中本身不构成归因。同供给每请求最多一次试探仍有界，但转换重试若"完整成功"仍会 learn——清理后成功本身不能证明因果，误 learn 的后果是该供给在 TTL 内出站采用降级转换；未成功时后续请求可再次试探。learn 门在完整成功只保证"成功才学"，不构成对命中原因的因果证明。

**存储** `ToolRefConvertStore`：逐字段照抄 `ThinkingStripStore`（`supply_id → {"at": float}`，48h TTL，Lock 线程安全，内存态，重启丢失自愈）。无配置项，无续期。

### 3.2 状态机（每请求局部变量，不进 store）

```text
toolref_retried_supplies: set[str]     # 本请求已给过临时转换重试的供给；同供给每请求最多一次
toolref_pending: None | {supply, trigger_attempt}
toolref_converted: None | {supply, attempt, n}   # 本 attempt 出站是否带了转换副本
```

状态迁移（适用范围：仅 catpaw-ide 供给 + Anthropic PASSTHROUGH；非 catpaw-ide 供给不设 pending、不学习、不主动转换，出站与 400 均走原路径零变化）：

```text
[出站·PASSTHROUGH anthropic，supply ∈ catpaw-ide 供给]
  n = count_toolref_blocks(body_json)
  convert_needed = store.learned(supply) or (pending and pending.supply == supply)
  convert_needed and n > 0:
      send_body = convert_toolref_blocks(...) 的副本序列化
      toolref_converted = {supply, attempts, n}
  否则: 走原 send_body（原样/既有改写路径，零变化）

[上游 400·HTTPError 分支，mode==PASSTHROUGH and target=="anthropic" and supply ∈ catpaw-ide 供给]
  前置: thinking strip / tool strict / reasoning 既有分类器先判（各自命中各自重试，
        互不消耗；本分类器排在其后，新增时核一次报文签名互斥性）
  is_toolref_rejection(body) and n>0 (按当前 body_json 复数)
  and supply ∉ toolref_retried_supplies:
      pending = {supply, attempts}; toolref_retried_supplies += supply
      continue   # 不进 tried_set、不 cooldown（照抄 thinking strip 三要素）
  否则: 落入既有 400 处理（body_error/冷却/failover/透传），零变化
  已 learn 的供给再 400 且分类器命中: 不重 learn、不撤销，落入既有路径（TTL 自然过期）

[learn 判定点·成功写回后，见 §5]
  完整成功 and converted.supply==supply and attempt==pending.trigger_attempt+1:
      store.learn(supply)
  否则（任何失败/断开/换供给/attempt 不吻合）: 不 learn
  pending 无论 learn 与否，离开该 attempt 即作废（消费一次）
```

### 3.3 跨供给完整时序（对照原草案两处误设计）

场景表（A=catpaw-ide 触发 400 的供给，B=备供；本状态机仅限 catpaw-ide 供给）：

| # | 时序 | 出站 body | 结果 | 学习 |
|---|---|---|---|---|
| 1 | A 400→转换重试 A 完整成功 | A 第 2 次带转换副本 | 客户端拿到成功响应 | **learn A** |
| 2 | A 400→转换重试 A 仍 400→failover B（原样 body）成功 | B **零转换泄漏**（pending.supply≠B） | 成功 | **不 learn A、不 learn B** |
| 3 | A 400 但 body 无引用块（n=0）→ 直接既有 400 路径 | — | 冷却/failover | 不设 pending，不重试 |
| 4 | A 转换重试 200 但流断/终态 failed/客户端断开/写回失败 | — | 失败按原路径 | 不 learn，下一请求重新探测 |
| 5 | A 转换重试 200 sniff 命中正文错误→换 B | — | failover | 不 learn |
| 6 | 已 learn 的 A 正常出站（store 命中，主动转换）| 转换副本 | 成功 | 无动作（不续期） |

**原草案误设计对照（不得复现）**：
- ❌ request-level pending：场景 2 中 B 成功被记到 A 头上。本方案 pending 绑定 supply，且 B 出站条件不含 A 的 pending。
- ❌ "格式转换无损"：本方案全文按可观察降级表述，不出现"无损/等价"。

### 3.4 与既有机制的隔离（不变量）

1. **共享 body 不变量**：`body_json` 永不被本机制原地修改。转换只存在于 attempt 局部的 `send_body` 副本。对比：thinking strip 是原地改 `body_json`（其设计记录风险 R7 已知且判良性，因全供给都受益于剥离）；本机制降级有真实语义代价，不具备该豁免，故必须副本化。
2. **预算重试正交**：`_maybe_budget_retry` 的 continue 不消耗、不触发、不清除本机制状态；转换 attempt 若 200 截断进预算爬升，后续 attempt 仍带转换（pending.supply 仍匹配）但 **attempt 窗口已过 trigger_attempt+1，不 learn**——保守代价是下一请求重新探测一次，接受。
3. **响应已提交不变量**：400 发生在提交前（既有架构：HTTPError 分支全部先于 2xx 提交）；提交后架构本身无重试/换供路径，本机制不新增任何提交后动作。
4. **store 不变量**：`ToolRefConvertStore` 与既有四个 store 无共享状态；不加配置项、不进 tried_set、不触发 cooldown，对齐先例三要素。

### 3.5 方案推演

**跨步骤衔接走查**（acc/attempts 机械核）：`_acc["attempts"]` 在每次 while 重选供给时 +1（server.py 约 L2905）。场景 1 中 pending.trigger_attempt=N、转换 attempt=N+1，learn 条件 `attempt==trigger+1` 成立；任何插入的 continue（thinking strip 重试、预算爬升）使后续 attempt ≥ N+2，learn 被 attempt 窗口挡住——走查成立。红判据：若 attempt 窗口缺失，场景"400→预算重试先于转换重试"会把非转换成功误学。

**批量数值/分布实证不在本层做**：分类器签名提取需真实日志（移交实施层，见 §8 F 层）。

## 4. 变换准确范围及不可保证语义

**准确范围**：且仅且 `role:user → content[].type=="tool_result" → content[]（list）内 type=="tool_reference"` 的 inner 块。转换动作仅为"替换为含原块 JSON 的 text 块"。

**不可保证、明确放弃的语义**：
1. 上游/模型不再收到结构化引用，只收到文本；deferred 工具是否被正确加载由客户端 ToolSearch 协议与上游共同决定，**文本化的名字不构成工具加载指令**，真实工具调用与授权仍在客户端执行。本方案不假定、不宣称"转文本即可让工具可用"。
2. 多轮历史中早先轮次的引用被文本化后，模型对"曾加载过哪些工具"的推理可能退化。用户已接受此降级。
3. 转换文本会把 deferred 工具名以明文送入上游（此前仅以结构化形态存在）。已向用户如实标注。
4. 转换文本进入上游上下文计费（多几个 token）。量级小，不做优化。

## 5. 学习判据（流式与非流式一致）

learn 门 = 以下全部同时成立（缺一不学）：

| 条件 | 流式（PASSTHROUGH） | 非流式（PASSTHROUGH） |
|---|---|---|
| 同一供给、同一重试 attempt | `converted.supply==supply and attempt==pending.trigger_attempt+1` | 同左 |
| 响应终态成功 | `terminal_status=="completed"` | HTTP 200 且响应 JSON 可解析、无 `error` 键 |
| 完整流有效 | `stream_integrity=="valid"` | （无流语义，豁免） |
| body 无错误 | `body_error` 为空（sniff hit 已在 failover 分支排除） | 写回前 body_error 检查已通过（既有代码保证） |
| 客户端写回完成 | `client_writeback=="ok"`（新增信号） | `client_writeback=="ok"`（新增信号） |
| 响应已提交 | `response_committed==1`（隐含于成功路径） | 隐含 |

**新增可验证信号**（唯一允许触碰既有公共路径的改动）：
- `_write_streaming_response` 成功终写（`wfile.write(b"0\r\n\r\n")` + flush）后置 `_acc["client_writeback"]="ok"`；客户端断开分支置 `"client_disconnect"`；上游读错分支置 `"upstream_read_error"`。
- `_write_buffered_response` 现状吞掉 BrokenPipeError（约 L4244）：改为记录结果不吞语义——写入成功置 `_acc["client_writeback"]="ok"`，BrokenPipe/ConnectionReset 置 `"client_disconnect"`。**行为不变（仍不向上抛），只补观测**；该函数被所有路径共用，改动限于两处赋值。

判据落点：流式在 `_write_streaming_response` 返回 None 后的透传分支（约 L3324–3328 附近）调 `_maybe_learn_toolref(supply_id)`；非流式在 `_write_buffered_response` 调用后（约 L3392–3395）同调。仅 200 或仅 valid 都不足以 learn。

## 6. 配置、生命周期、隐私与观测

- **配置**：零新增配置项（对齐 thinking strip 先例）。TTL 常量 48h。
- **生命周期**：未 learn → 每次首撞 400 后临时转换重试一次；完整成功才 learn；learn 后该供给出站主动转换，**普通请求不续期 TTL**；过期或重启后自然回到"吃一次 400 再自愈"。（全周期仅限 catpaw-ide 供给，见 §3.2 适用范围。）
- **并发**：多请求并发各自 400→各自重试一次（有界）；`store.learn` 幂等（覆盖时间戳）；Lock 保护与先例相同。
- **隐私**：日志只记 supply、块数、attempt、learn 事件，**不打工具名与报文原文**（转换文本会进上游但不进代理日志）。
- **观测**：`_acc` 新增 `toolref_convert`（块数）、`toolref_retry`（0/1）、`toolref_learn`（0/1），对齐 `thinking_strip` 字段先例；ACCESS 行可回放完整决策链。

## 7. 实现修改边界与交付物规范

**交付物规范（完整四项）**：

① 目标目录树（新增部分，根 = `/Users/vincentwang/Documents/NoteVault/tools/model_proxy/`）：

```text
core/toolref_guard.py                          # 识别/变换/分类器/存储（纯函数层）
tests/test_toolref_guard.py                    # 单元测试（纯函数 + store）
tests/test_toolref_server_flow.py              # 状态机/学习判据（离线 mock server 流）
docs/designs/2026-12-13-tool-search引用自学习兼容设计.md   # 本设计记录（唯一本轮产物）
```

② 命名规则：`toolref_` 前缀统一（文件、store、acc 字段、日志 tag）。不登记 repo README——README 不在本方案冻结写集内（见下方实施修改边界），本设计记录即产物索引。

③ 产物清单：

| 路径 | 用途 | 消费者 |
|---|---|---|
| `core/toolref_guard.py` | 纯函数层：count/convert/classifier/store | `core/server.py` 出站段、400 分支、learn 判定点 |
| `tests/test_toolref_guard.py` | 纯函数与 store 单元测试 | CI / 实施验收 |
| `tests/test_toolref_server_flow.py` | 端到端离线状态机测试 | CI / 实施验收 |
| 本设计文档 | 方案审阅与实施依据 | 用户、实施 implementer |

④ 归属引用：设计文档落 `tools/model_proxy/docs/designs/`，遵循该目录既有 frontmatter 惯例（对齐 2026-11-09 预案文档格式）；代码落 `core/`、测试落 `tests/`，与 repo 既有布局一致，无偏离。

**实施修改边界（给实施单的冻结写集，本轮不动）**：
- 允许写：`core/toolref_guard.py`（新建）、`tests/test_toolref_*.py`（新建）、`core/server.py`（限 6 个插入点：import、store 实例化、acc 字段、出站段、400 分支、两处 learn 判定）、`_write_streaming_response`/`_write_buffered_response` 内的 client_writeback 信号赋值。
- 禁止写：Go 桥全部、`core/translate.py`、其他 provider、配置 schema、既有 store、既有测试的行为语义。

## 8. 可执行分层验收与发布停点

| 层 | 内容 | 性质 |
|---|---|---|
| A 结构识别/变换 | 真实脱敏请求结构 fixture（实施时从既有日志提取，不杜撰）；单块/多块/混合 text+image/多历史轮次/幂等二跑 0 命中；`body_json` 深度不变断言；未知形态（顶层 tools、assistant 内、str content）零触碰 | 离线 mock |
| B 分类器 | 锚定签名命中；近似文本不命中；签名命中但 n=0 → 不设 pending 不重试 | 离线 mock |
| C 状态机/供给隔离 | §3.3 场景表 1–6 逐条对拍；B 出站字节与原 body 一致（防泄漏断言）；attempt 窗口（预算爬升插入后不 learn）；同供给重复 400 只重试一次；非 catpaw-ide 供给出站与 400 路径零变化（不设 pending、不学习、不转换） | 离线 mock server 流 |
| D 学习判据 | §5 表逐格：valid 但 terminal failed 不学；committed 后断开不学；非流式写回断开不学；sniff hit 换供不学；TTL 过期重探测；并发双 learn 幂等；重启空 store | 离线 mock |
| E 回归 | 既有全量测试套件通过（thinking strip / strict / reasoning pref / count_tokens / budget / cooldown / route failover / `_write_buffered_response` 既有用例） | 离线 |
| F 真实端到端（硬验收） | 真实 catpaw-ide 供给 + 真实 CC ToolSearch 流：ToolSearch 触发 → tool_result 携 tool_reference → 代理转换 → catpaw 200 → **CC 真实调用被引用的用户工具并成功返回**。不看 200 就算过、不靠 Friday 备供；分类器签名从真实 400 日志脱敏提取 | 真实链路 |

**发布停点**：A–E 通过只允许灰度观察（toolref_retry/toolref_learn 观测），F 是放行硬验收；F 失败即停，如实上报，不降验收、不以离线 mock 冒充端到端。F 所需真实请求（含可能的付费供给调用）须用户对实施单逐项授权，本方案的 status 不构成该授权。

## 9. 原草案剩余风险与未批准项（历史记录；以顶部修订为准）

| # | 风险/未决 | 处置 |
|---|---|---|
| R1 | 400 报文签名未锚定，可能随上游版本漂移；签名过宽时浪费一次重试 | 实施时从日志提取并写死 + 注释来源；误宽危害有界（同供给每请求最多一次试探），但误宽命中且重试完整成功仍可能误 learn（TTL 内该供给采用降级转换，非本因成功不能证明因果），未成功时后续请求可再次试探 |
| R2 | 顶层 deferred 形态与内层的关系未实测；若上游对顶层同样 400，本方案不覆盖 | 明示不做；若 F 层暴露再回炉 |
| R3 | 引用转文本后模型编排能力退化程度未知 | 用户已接受降级；F 层硬验收兜底 |
| R4 | 已 learn 供给再 400（签名命中）不做负向学习，48h 内持续转换 | 接受（TTL 自愈）；若 F 层发现该场景，回炉加失效逻辑，须用户裁决 |
| R5 | 转换重试与 thinking strip 重试在同一 400 上的先后与互斥未实证 | 实施单须核签名互斥并出用例（B/C 层） |
| R6 | 本方案基于工作区（含他人未提交改动）的 server.py；实施时若他人改动落库，插入点行号漂移 | 实施单按冻结写集以符号（函数名/分支）定位，不按行号 |

**待用户裁决项**：① 本方案整体批准与否；② F 层真实链路请求的授权范围（catpaw-ide 供给调用、是否有费用）；③ §3.2 中"learn 的 attempt 窗口严格性"取舍已按保守取默认，如用户希望预算爬升续接的成功也可 learn，须明示。

## 关联

- [[tools/model_proxy/docs/designs/2026-10-28-thinking空签名剥离与supply级自适应]]（store 与三要素先例；本方案学习门更严）
- [[tools/model_proxy/docs/designs/2026-10-10-正文错误识别与failover衔接方案]]（body_error/sniff 语义，learn 判据依赖其观测字段）
- [[tools/model_proxy/docs/designs/2026-11-05-modelproxy-protocol-and-stream-quality]]（terminal/valid 观测语义）
