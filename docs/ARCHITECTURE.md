> 本文是 [README.md](../README.md) 的深入展开。日常配置与使用见 README。

# 架构与请求处理

## 1. 入站鉴权识别

分两步：先提取原始值，再归一化为 `client_token`。

**第一步 `extract_client_token`** 兼容两种生态各自的标准鉴权写法：

- `Authorization: Bearer <token>`（OpenAI Chat Completions/Responses API 标准方式）
- `x-api-key: <token>`（Anthropic 原生 API 标准方式，无 Bearer 前缀）

优先级：`Authorization: Bearer` 优先，缺失或非 Bearer 前缀（如 `Basic ...`）则回退
`x-api-key`；两者都提供且值不同时取 `Authorization`。`Bearer` scheme 大小写不敏感
（RFC 6750），两种写法取到的值都会 `strip` 首尾空白。

**第二步 `split_ingress_token`** 把原始值归一化为 `client_token`：

- 合法形态只有一种：`<admin_token>-<client_token>`，前缀取自本机配置的 `admin_token`。
- 用前缀精确比对（含 `-` 边界，`hmac.compare_digest`）剥离前缀，剩余部分即
  `client_token`；因此 `admin_token` 或 `client_token` 自身含 `-` 都不产生歧义。
- 前缀不匹配、值为空、`admin_token` 未配置 → 一律 401（fail-closed）。
- 剥离后的 `client_token` 才进入 `_acc`、ACCESS 日志与账本；admin 部分不落任何持久化位置。

裸 `client_token`（如 `cc`）不再被接受——它只是路由查表键，无密钥校验语义。

只支持这两种写法，不识别 Azure OpenAI 风格的 `api-key`（无 `x-` 前缀）等其他生态专属写法——
当前接入的客户端未见这类需求，避免为不存在的场景增加解析面。

## 2. 入站协议识别

`detect_source` 先去掉 query 和末尾斜杠，再按不区分大小写的 path 尾缀识别：
`/v1/messages` 或 `/v1/messages/count_tokens`→anthropic、`/v1/responses`→responses、
`/chat/completions`→chat。尾缀未命中才按 body 特征兜底：`input`→responses；
`messages` 且有 `max_tokens` 或 `system`→anthropic；其余含 `messages`→chat；否则为 unknown。
路径还用于识别具体 operation，不能认为任意 path 等价；控制接口也有独立处理。

识别出 chat 不代表支持 Chat 入站：生成请求仅支持 Anthropic→Anthropic/Chat/Responses
和 Responses→Anthropic/Responses 五种组合，其余组合返回 501。`count_tokens` 走独立处理，
仅支持 Anthropic 供给。普通生成请求的出站目标由配置的完整 `supply.url` 和净化后的 query 决定；
同协议分支也会改写部分字段，不等于字节透传。

## 3. 三阶段匹配（含跨 route 兜底）

请求进来后：

1. 用 `client_token` 查 strategies 拿到该 strategy 的 route 候选列表（`extract_route_candidates`）：
   - 旧写法 `route_id`（单值）：候选列表只有这一个 route（或该 id 不存在则候选为空）。
   - 新写法 `route_pool`（多值）：按 sidecar 的 session override 优先匹配、否则按
     session_key 一致性哈希，排出一个有序候选列表（详见 [CONFIG.md](CONFIG.md)「route_pool
     哈希分配」）。
   - 候选列表为空 → 401（no strategy/route matched）。
2. 把请求体 `model` 字段精确查表映射成 tier 名（`claude-fable`→fable / `claude-opus`→
   opus / `claude-sonnet`→sonnet / `claude-haiku`→haiku，仅这四个精确值，非子串猜测）。
   tier 解析只与 `model` 有关，
   与候选哪个 route 无关。
3. 按候选列表顺序逐个尝试 route：取该 route 的 `tiers[tier]` supplies 列表，交给同 route 内
   failover 逐个选未冷却的 supply；若该候选 route 缺 tier 配置或该 tier 下所有 supply 都不可用，
   换下一个候选 route 重试（记 `route_failover=1`），直到某候选可用或候选耗尽。

`model` 字段不是上述四个预设值之一时，选路直接 400 失败，不兜底。`settings.json` 里的
`ANTHROPIC_DEFAULT_FABLE_MODEL`/`_OPUS_MODEL`/`_SONNET_MODEL`/`_HAIKU_MODEL` 固定填
`claude-fable`/`claude-opus`/`claude-sonnet`/`claude-haiku`；切换单值写法的家族用 `switch`，不动 model 标签。

## 4. effort 映射链路

链路：`decode(source) → remap(source_cap, target_cap) → abstract_encode → syntax_adapt(target)`。

核心思想：客户端的档位选择是相对自己表面模型的排名，会按比例映射到真实上游的档位排名，而不是
把档名钉死在全局绝对值上。

完整公式、边界条件与单调性详见 [REASONING.md](REASONING.md)「effort 跨模型映射算法」。

## 5. 出站转换与转发

一个客户端请求进入代理到发往真实上游，经过下面这条链路。

```
客户端请求
  │  Authorization: Bearer <token>  或  x-api-key: <token>
  │  POST /v1/messages   body: {"model": "claude-sonnet", ...}
  ▼
┌────────────────────────────────────────────────────────────────────┐
│ ① 入站鉴权识别                               （见「入站鉴权识别」） │
│     extract_client_token: Bearer 优先→回退 x-api-key               │
│     split_ingress_token:  剥离 <admin_token>- 前缀 → 失败即 401    │
│     → client_token（admin 部分不落日志/账本）                       │
├────────────────────────────────────────────────────────────────────┤
│ ② 入站协议识别 detect_source                （见「入站协议识别」） │
│     path 尾缀（大小写不敏感）→ body 特征兜底 → unknown             │
│     → source ∈ {anthropic, responses, chat, unknown}               │
├────────────────────────────────────────────────────────────────────┤
│ ③ 三阶段匹配                                  （见「三阶段匹配」） │
│     a. client_token ──查 strategies──▶ route_id 直选                │
│        或 route_pool ──session_hash/override──▶ route 候选列表    │
│     b. body.model ──精确查表──▶ tier(fable/opus/sonnet/haiku)      │
│     c. 候选 route 逐个：route.tiers[tier] ──▶ supplies 列表         │
│        ──同route内failover──▶ supply；该候选全挂──▶ 换下一候选     │
│        route（route_failover）                                     │
│     （查不到 strategy→401 / tier 非预设→400 / 候选耗尽仍无可用     │
│     supply→503）                                                    │
├────────────────────────────────────────────────────────────────────┤
│ ④ effort 映射                          （见「effort 映射链路」）   │
│     decode(source) → remap(source_cap, target_cap)                 │
│       → abstract_encode → syntax_adapt(target)                     │
│     supply.protocol 决定 target 协议（见「protocol 推断规则」）    │
├────────────────────────────────────────────────────────────────────┤
│ ⑤ 出站转换 / 转发                                                  │
│     (source,target) 组合 → PASSTHROUGH 或 转换（core/translate）   │
│     出站 URL = supply.url + 净化 query（丢客户端 path、剔 beta）   │
│     出站头双发 Authorization: Bearer <appkey> + x-api-key          │
│     失败命中 cooldown_rules 且 failover=on → 冷却并尝试下一供给    │
└────────────────────────────────────────────────────────────────────┘
  ▼
真实上游（supply.url / supply.target_model）
```

关键点：入站 path 和 body 共同影响协议与 operation 的识别；普通生成出站目标则使用
配置的 `supply.url`。同 route 的切换还须有可用供给；未匹配冷却规则不自动切换。

### 跨协议字段处理（历史记录）

以下记录部分转换机制和当时观察，不代表跨协议语义完全等价或所有功能组合均已验收：

- **messages 内 system 消息**：a2r 把 `role="system"` 的消息按位置转为 Responses
  input 的 `role:"system"` message item（上游实测内容可达、mid-conversation 生效）；
  r2a 反向同理（含 developer role）。此前静默丢弃导致 "Today's date" 类注入失效。
- **encrypted reasoning 回传**：a2r 出站请求带 `include:["reasoning.encrypted_content"]`；
  响应侧把 reasoning item 的 `encrypted_content` 藏入 thinking block 的 `signature`
  （`resp:` 前缀），客户端历史回显时代理还原为 reasoning item（闭环实测：上游能基于
  回传推理继续计算）。passthrough（anthropic 上游）出站前剥离 `resp:` 伪签名块防泄漏。
- **工具 strict 语义**：Responses 上游对省略 strict 的工具做严格化规范化（实测会把
  optional 字段扩进 required，模型填齐 Agent isolation 等可选参数）。a2r 出站默认
  `strict:false`；源工具显式声明优先；`ToolStrictStore` 支持从 strict 类 400 学习
  升级到 `strict:true`（48h TTL，同 ThinkingStripStore 模式）。
  catpaw-ide 桥（`ide.go` 的 `toolRegistry`）自建 function 定义、不经 Python 转换层，
  同样恒写 `strict:false`（源显式声明优先）；桥无学习态，若上游硬拒 false 会 400
  走既有 cooldown+failover 并在 `status` 可见。
- **r2a item ID 前缀**：生成 function_call item id 用 `fc_` 前缀（Responses 上游校验前缀）。
- **passthrough responses 出站剥离 input item id（2026-11-11）**：上游除前缀外还校验
  「id 是否存在 / `encrypted_content` 内部 item_id 是否与声明 id 一致」，改名过不了第二条；
  代理生成的 id 与密文内部 id 永不匹配，故出站剥离有负载 item 的 `id`
  （`item_reference` 等引用形态豁免）。与 a2r 的「无 id」形态对齐。
- **流式首事件（Phase D）**：`HTTPResponse.read(amt)` 在 chunked 流上跨块累积到 amt
  才返回，首事件被压到流近结束；四个流式 writer 改用 `read1`（`_read_stream_chunk`）
  单次读取。fake/mock response 无 read1 属性时回退 read；read1 返回非 bytes 时回退
  （MagicMock 防护）。

## 6. 启动与停止

在选定的 model_proxy 项目根目录操作。Mac：

```bash
./model_proxy_cli.sh on
./model_proxy_cli.sh off
```

Windows CMD（仅测试，尚未原生验收）：

```cmd
model_proxy_cli.bat on
model_proxy_cli.bat off
```

未配置 `listen` 时，端口使用合法的 `MODEL_PROXY_PORT`，否则默认 18889；显式 `listen` 须包含合法的 host 和 port，其 port 优先于环境变量。非法 `MODEL_PROXY_PORT` 即使有显式 `listen` 也会导致失败。六个运行文件默认全部落在
项目根 `.runtime/`：`model_proxy.log`（启动时自动截断保留最后 5000 行）、
`model_proxy_totals.json`、`model_proxy.lock`（单实例锁）、`model_proxy.pid`、
`model_proxy_ensure.log`、`model_proxy_start.lock`；另有 CLI 独占的 `tmp/` 与
`backups/`。路径配置见 `config/runtime_paths.json`，`.runtime/` 由 CLI 独占创建并校验
私有权（0700/属主/扩展属性），不写 `/tmp` 或盘根。显式选择的外部配置目标及其
派生的 sidecar 仍按原路径写入，仅在其与项目暂存跨卷时才使用该目标父目录的私有短期暂存。

首次初始化须在交互终端确认安装来源和旧启动者等前提。`hooker/ensure_model_proxy.sh`
只委托同一 CLI 执行 `on`；非交互 hook 不能代替首次确认。`install` 仅在识别到标准
vault 布局时维护 SessionStart hook，不在独立目录或 worktree 中向上猜测。

上述 `off` 命令会核验安装路径、服务入口、PID 和进程启动身份后
停止；不按端口或文件名宽泛杀进程。身份检查与信号并非原子操作，不承诺消除 PID
竞争或同用户仿冒风险。`status`/`reload` 发送管理 token 前还会核验同一连接的对端。
Windows 的锁、ACL 与控制链路共用同一份 Python 实现（`.bat` 只做解释器选择与转调），
已在虚拟 Win32 后端回归，但尚无原生 Windows 验收，不应视为可用。

### HTTP 协议层行为（2026-08-20 起）

`ModelProxyHandler.protocol_version = "HTTP/1.1"` + `timeout = 30`——修复此前 HTTP/1.0 响应
头 + chunked 传输体的非标组合导致的 codex（Rust hyper）流式读取断连；HTTP/1.1 要求响应具备
`Content-Length` 或 chunked 终止符，全部响应路径已满足。另：三个转换流式方法的
`except BrokenPipeError` 分支均补调 `adapter.finalize()`（幂等收尾），客户端断连时上游
适配器状态机正常收口。

> 日志级别、ACCESS 字段、translate 限流、token 统计等运维内容见
> `docs/designs/2026-07-22-access-log-and-latency.md`、
> `docs/designs/2026-07-23-usage-totals-ledger.md`、
> `docs/designs/2026-08-08-log-optimization-plan.md`。
