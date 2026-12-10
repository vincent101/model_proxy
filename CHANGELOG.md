# Changelog

## 未发布

### macOS 定时守护

**背景**：服务没有 launchd plist。12-09 20:05 进程被系统内存压力（jetsam highwater）
清掉后再没起来，直到次日手动重启，中间约 14 小时不可用。

**做法**：`scripts/guard.py` 每 10 分钟跑一次 `status`，正常静默退出、异常才 `restart`。
不接管启停，日常仍用 `on`/`off`/`restart`；人工停服前需 `guard.sh pause`。

**为什么用 python3 而不是 shell**：macOS TCC 按可执行文件的**签名标识**授权 `~/Documents`
访问。launchd 子进程实测 `/bin/bash`、`/bin/sh` 一律 `Operation not permitted`，
`/opt/homebrew/bin/python3` 可读。plist 因此必须用 python3 启动，`guard.sh` 仅作终端入口。

**与 `com.mtsso.keeper` 对齐**：同为 `/opt/homebrew/bin/python3` 启动、`RunAtLoad:true`、
`Umask:63`(077)、无 `WorkingDirectory`。触发方式不同是有意的——guard 是 `StartInterval:600`，
keeper 是每日 4 次凭据刷新。

**安装脚本自带保护**：先备份旧 plist 到 `.bak`，写完 `plutil -lint` 校验，
语法错误则回退并退出（无旧版本则删除写坏的），不会留下加载不上的 plist。


### 修复 CatPaw IDE 桥不写 strict，导致模型填齐可选参数

**现象**：`claude-opus-mcli-3339` / `openai-sol-mcli-3339` 等 catpaw-ide 供给上派
Agent 时，主会话把 `isolation` 填成 `worktree`（枚举里只有 worktree/remote，
没有「不隔离」），客户端据此误建隔离工作树。

**根因**：工具定义进入 Catboss 时，`ide.go` 的 `toolRegistry` 只写
`{type,function:{name,description,parameters}}`，**没有 `strict`**。Catboss 对省略
strict 的工具按严格模式规范化 schema（required 扩成全字段），模型只能给每个可选参数
填值。用无意义探针参数验证：修复前 sol/terra 会把探针填成空串，填齐行为确定。

这与 2026-11-06 的 a2r strict 事故同机理，但 a2r 走 Python 转换层（已有 supply 级
`ToolStrictStore`），catpaw-ide 走 Go 桥自建 function 定义，**完全绕过了那套策略**。

**改法**：桥内 function 定义显式写 `strict:false`；源工具显式声明时按原值保留
（与 Python 侧「源声明优先」一致）。客户端走 Anthropic 协议，本身无 strict 概念，
保持「可选参数可选」是唯一正确映射，不是猜测默认值。

**不做自学习**：Python 侧 learn 是因为 Responses 上游可能硬拒 `strict:false`；
桥内若将来遇到，400 会走既有 cooldown+failover 并在 `status` 可见，再加 learn 不迟。

**验证**：真实 Catboss 直连，六个在役模型（gpt-6.1-sol / gpt-6.1-terra /
gpt-6.2-astra / deepseek-v4.1-flash / kimi-k3.1-pro / glm-5.3）全部接受 `false`，
Agent 参数稳定只有 `description/prompt/subagent_type`；r2a 方向
（responses → 桥）`message`/`items` 二选一语义同样保住。Go 新增 2 个单测
（先失败后通过），Python 全套 143 ok / 0 意外失败。

**影响面**：仅 catpaw-ide 供给。其它四条路径本就不受影响——a2r 已有 `strict:false`；
anthropic passthrough 与 catpaw-cli 是 Anthropic 原生协议无该字段；responses
passthrough 透传客户端 body，由客户端自己声明。

### 修复 fable 档 supply 在 status / route 里被漏掉

**现象**：`status` 的供给段不显示 `openai-astra-mcli-3339`，但 active sessions
段里有（`fable/openai-astra-mcli-3339(10%)`）。`route` 命令同样不显示 fable 档。

**根因**：展示层用 `TIER_NAMES = ("opus", "sonnet", "haiku")` 遍历
`route.tiers`。这个常量本是 CLI 交互菜单的档位集合（历史只处理三档），
被误用于展示/统计后，**只在 fable 档被引用的 supply 完全不会进入
`_supply_refs()` 的结果**，于是供给段按「未被任何 route 引用」把它跳过；
`format_routes` 也不打印该档。sessions 段从日志 chains 聚合，不经这个白名单，
所以两段不一致。

**改法**：新增 `tier_names_of(route)`，遍历 route 自身声明的 tiers 键（而非固定
白名单），按 fable → opus → sonnet → haiku 排序，未登记档位排最后。三处改用：
`_supply_refs()`、`format_routes()` 的单行与竖排分支。

`TIER_NAMES` 保持不变——CLI 菜单只处理三档是既有设计，不动它。

**影响**：fable 档 supply 现在正常出现在 `status` 供给段与 `route` 列表；
未来新增档位也不需要再改展示代码。


### 桥库随仓库分发（vendor/），clone 即用

**问题**：桥库是平台相关的 c-shared 二进制（`.dylib` / `.dll`），不能交叉编译，
此前只能从 CI artifact 下载（需登录、90 天过期）或本地 `go build`（需 Go + C 工具链）。
新用户 clone 后无法直接使用 `catpaw-ide`。

**改法**：

- 新增 `core/providers/catpaw_ide/vendor/<platform>-<arch>/`，存放已构建的桥库并入库：
  `darwin-arm64/libcatpaw_bridge.dylib`、`windows-amd64/libcatpaw_bridge.dll`；
  头文件 `vendor/libcatpaw_bridge.h`（两平台一致）。
- `settings.bridge_lib_candidates()` 探测顺序改为
  **vendor → `~/.local/lib/` → `go/dist/`**。`go/dist/` 降为最后，避免本地残留的
  旧构建盖掉仓库自带或已安装的版本。
- `_VENDOR_DIR` 按 `(sys.platform, machine)` 映射目录名，mac Intel 与 Linux 无预置
  产物时会跳过 vendor 候选，回落到其余位置。
- CI workflow 两个平台都加 `-trimpath -ldflags="-s -w"`：**不带 `-trimpath` 会把
  构建机绝对路径（含用户名）写进二进制**。实测本机构建的旧产物含 40 处
  `/Users/<user>/...`，加 `-trimpath` 后为 0。
- README / CONFIG.md：改为「clone 即用」，并说明 mac Intel / Linux 需自行构建。

**二进制体积**：dylib 7.2 MB、dll 16.9 MB（`-trimpath -s -w` 后）。入库后仓库增大
约 24 MB；二进制不进 git-lfs，走普通对象存储（delta 压缩对二进制效果有限，后续
每次更新桥库都会新增整份）。

**不含敏感数据**：已核实二进制内无 token/secret/password 字面量（`accessToken` 等
仅为 JSON tag 字段名）；`-trimpath` 清除了构建机路径。


### bridge_lib 改为按平台自动探测，不再可配

**问题**：桥库路径此前可在 supply 或 `provider_settings.json` 里指定，但它其实
不存在"每台机器不同"的差异——文件名后缀由平台决定（`.dylib`/`.dll`/`.so`），
路径也只有标准位置两处。多一层配置只增加误配面。

**改法**：

- `settings.bridge_lib_candidates()`：按优先级返回
  `core/providers/catpaw_ide/go/dist/` → `~/.local/lib/`，文件名后缀按
  `sys.platform` 选择；`default_bridge_lib()` 返回第一个存在的，都不存在时返回
  用户级标准位置（错误信息因此指向该放的地方）。
- `catpaw_ide.resolve_paths()`：`bridge_lib` 不再读 supply 或配置文件。
- `validate_supply_ext()`：supply 上写 `bridge_lib` 直接拒绝加载，提示改为放到
  探测位置。

**保留可配**：`credential_file` 仍支持三层优先级（supply > `provider_settings.json`
> 模块默认）——凭据由 mtsso_keeper 写入，换机器时路径确实可能不同。

**兼容性破坏**：此前在 supply 或 `provider_settings.json` 里写了 `bridge_lib` 的
配置会加载失败。迁移方式：删掉该字段，把桥库文件放到 `go/dist/` 或 `~/.local/lib/`。


### catpaw-ide 额度耗尽可静默换供（延迟提交 + 正文嗅探）

**问题**：CatPaw IDE 在上游额度耗尽时返回 **HTTP 200 + 结构完整的正常消息流**，
正文是「额度已使用完毕」。与 429/400 不同，此时响应头已发出、字节已流向客户端，
无法再切换供给——只能事后冷却，用户照样看到那条文案。而 `body_rate_limited` /
`body_route_miss` 能静默切换，是因为它们走非 2xx 路径（尚未提交响应）。

**改法**（provider 级开关，默认关闭）：

```json
{"catpaw-ide": {"sniff_body_error": true}}
```

- `catpaw_ide.sniff_body_error()`：读 `provider_settings.json` 的 `catpaw-ide` 段，
  按 `(mtime, size)` 缓存，改文件后下一次请求即生效，无需重启。
- `_write_streaming_response(..., sniff=True)`：**延迟提交**——先缓冲、观察，再决定
  放行还是交还调用方 failover。三种放行条件：出现 `tool_use`/`thinking` 块、
  正文累积 ≥200 字符仍未命中、缓冲达 256 KB。
- 命中时响应头尚未发出（客户端零字节），冷却走统一的
  `_apply_body_error_cooldown`（attempt 级幂等），调用方只负责换供给。
- 未配冷却规则时返回 503 + 错误码，不静默吞掉。

**兼容性**：开关默认 false，行为与改造前完全一致；只影响 `catpaw-ide` 的
PASSTHROUGH 流式响应。`legacy_http` 不需要开启（额度不足时返回 429，走既有路径）。

**归属**：这是 provider 的行为特征（该上游用什么方式表达错误），不是单条 supply
的差异，因此配置在 `provider_settings.json` 而非主配置的 supply 上。

**修复（同日）**：初版在**首个 chunk** 判定「未命中」就无条件提交响应头。真实上游
是分块流式——`message_start` 先到（此时文本为空，必然未命中），额度文案在随后的
`text_delta` 才出现，因此 sniff 在线上从未命中（`response_committed=1` 且无
`sniff hit` 日志）。改为**三态判定**：

| verdict | 含义 |
|---|---|
| `hit` | 命中正文错误 → 冷却 + 换供给（响应头未发） |
| `pass` | 确定正常 → 提交响应头 |
| `wait` | 还不能判定（如刚收到 message_start）→ 继续缓冲 |

放行条件除原有的「出现 tool/thinking」「正文 ≥200 字符」「缓冲 ≥256 KB」外，
新增**时间兜底 1.5 秒**——避免短回复等到 EOF 才交出首字节。
新增 `TestSniffChunkedStreaming` 三个用例，按 `\n\n` 拆事件模拟真实分块到达。


### 修复 Anthropic 链路的输入 token 记账严重偏低

**问题**：Anthropic 协议的 `input_tokens` **不含缓存部分**——缓存命中与写入是
两条独立计费项（`cache_read_input_tokens` / `cache_creation_input_tokens`）。
代码只读 `input_tokens`，长会话几乎全命中缓存时，统计到的输入量接近 0。
实测 2026-12-03 有 879 个请求全部记为 `usage_in=3`，而同期 `usage_out` 正常
（83~119）；凌晨 880 次请求实际烧完了上游额度，stats 却显示用量极小。

**口径**：不区分是否缓存，统一计入输入（用户确认）。

**改法**：新增 `_anthropic_input_total()`，把 `input_tokens` +
`cache_creation_input_tokens` + `cache_read_input_tokens` 合并为总输入量。
覆盖四条取值路径：

| 路径 | 位置 |
|---|---|
| passthrough 流式（按 source 分流） | `translate.py` `PassthroughTerminalTracker._usage` |
| a2r 流式 | `translate.py` `AnthropicToResponsesStreamAdapter._absorb_token_counts` |
| r2a 非流式 | `translate.py` `_anthropic_usage_to_responses` |
| passthrough 非流式 | `server.py` `_forward` 内 `target == "anthropic"` 分支 |

**Responses / Chat 协议不动**：它们的 `input_tokens` / `prompt_tokens` 已是总量
（`cached_tokens` 是子集），再加缓存会重复计数。

**账本结构不变**：仍是 `usage_in` / `usage_out` 两个字段，无 schema 迁移。
历史数据口径与新增数据不一致（历史偏低），对比跨该日期时需注意。


### cooldown_seconds 支持符号值 "tomorrow"

**问题**：额度类错误（`run_out_limit`）的额度按自然日重置，但冷却只能配固定秒数。
配 6h 时冷却在 16:00 就到期，而额度要到次日 00:00 才恢复——中间的 8 小时里，
每次调度到该供给都会撞一次额度错误并重新冷却 6h。

**改法**：
- `cooldown_seconds` 新增符号值 `"tomorrow"`：冷却到**次日 00:01（CST）**，含 1 分钟
  缓冲避开重置瞬间。换算在 `resolve_cooldown_seconds` 内部完成，数据流仍是 int 秒，
  `CooldownStore` 与全部冷却调用点无需改动。
- 时区与 `_cst_now()` 同源（账本/日志一致），不做本地时区推断。
- **校验从「静默跳过」改为「拒绝加载」**：`cooldown_seconds` 既非正整数也非
  `"tomorrow"` 时整份配置被拒，运行中的服务继续用上一份配置（`config.reload.rejected`）。
  跳过该 rule 等于让 errorcode 永不冷却，故障供给被反复选中，比拒绝加载更难发现。
- 新异常 `ConfigFieldError` 只携带安全字段路径（`top.cooldown_rules[N].cooldown_seconds`），
  不含配置值。

**兼容性**：既有正整数配置行为不变。曾有非法 `cooldown_seconds` 的配置此前被静默跳过，
现在会加载失败——这是有意的行为收紧。


### 入站凭证改为强制复合 `<admin_token>-<client_token>`

**问题**：代理主路径的 `client_token` 只是路由查表键，无密钥校验语义。
`cc` / `cdx` 这类可猜值 + `listen: 0.0.0.0` + 局域网 `allow_hosts`，意味着任何
能访问该端口的客户端都可使用本机配置的上游额度。

**改法**：
- `core/server.py` 新增 `split_ingress_token(raw, admin_token)`：前缀精确比对
  （`hmac.compare_digest`，含 `-` 边界）后只返回 `client_token` 部分；
  admin 部分不进 `_acc`、ACCESS 日志、账本或出站请求。
- `_forward` 在第 2 步归一化 token；失败直接 401，只记形态不记原值。
- **复合凭证是唯一合法形态**：不再提供开关，裸 `client_token` 一律 401。
- `admin_token` 未配置 → fail-closed，全部入站请求 401（缺前缀密钥时复合凭证
  不可能成立，静默放行等于取消鉴权）。

**兼容性破坏**：部署本版本后，仍在用裸 `client_token` 的客户端立即 401。
升级前必须先把所有客户端的 `api_key` / `ANTHROPIC_API_KEY` 改成
`<admin_token>-<client_token>`。


### status 两段改为按列对齐

供给表与活跃 session 表此前用固定空格拼接，`n=`、`fail=`、`ttft=` 等字段
宽度随数值位数变化，某一行的 n 是 3 位、另一行是 5 位时，后面的列全部错位。

改为统一走 `_render_rows()`：先按列求 `display_width` 最大值（支持 CJK 宽度），
左对齐列补尾空格、右对齐列补头空格，再以固定 2 空格连接；行尾 rstrip 去掉
末列填充。分配：

- 供给表：id / state / 时间 / 失败码左对齐，`n=` / `fail=` / `ttft=` / `tps=` 右对齐，
  id 保底 26 列、state 保底 4 列。
- 活跃 session：id / state / 时间 / `[tags]` / 链路左对齐，`n=` / `fail=` / `fo=` 右对齐，
  id 保底为本次渲染的最长 id 宽度（≥8）。

`fo=` 改为**恒显示（含 0）**：它已是表格中的一列，只显示非零值会让几行之间
该列有无不一，视觉上仍是错位。


### status 输出改版：供给段与活跃 session 段对齐

**供给段**：标题由 `supply health (last 30min · tail · ttft=p50 首token ·
tps=输出tok/s)` 改为计数行 `supply health (30min): {n}  ({ok} ok · {warn} warn)`
（`low` 计入 ok，`cool`/`fail`/`flaky` 计入 warn，0 值项省略）。行格式去掉
`ok%` 列，改为 `<id> <state> n=N fail=F HH:MM ttft=… tps=…`；`ttft`/`tps`
前缀承接原图例语义，时间列为窗口内最近一次请求（`load_supply_stats` 新增
`last_ts`）。

**活跃 session 段**：client token 与主 route 合并进同一个方括号
（`[cc, openai1]`），route 不再单独成列；`200` 状态不再渲染（仅非 200 展示，
留作 FAIL 证据）；链路间改两个空格；段标题的「name 取自本机会话记录」说明移除
（行首 `name · uuid8` 展示不变）。

**进程头**：`started` 时间由 `%b %d %H:%M` 改为 `%m-%d %H:%M`。

**supply id 不再缩写**：删除 `_short_supply`（原先把 `-sankuai`/`-openai`
从 id 里删掉，导致显示值与配置值不一致），链路一律显示完整 supply id。
安全守卫同步改为比较原值——原先比较的是缩写后的值，在 id 变化时会漏判。


### 修复 restart 因取锁前置与账本改写竞态而偶发失败

**现象**：`restart` 在有流量时约 1%~1.5% 概率报
`Error: restart: control failed or state unknown.`，重试一次即成功。

**根因**：服务端每处理一笔请求就原子重写 `.runtime/model_proxy_totals.json`。
`core/platform_lock.py` 取锁前与锁内各做一次 `_fresh()` 全角色比对，
`totals` 恰在窗口内被替换即 `raise LockError("preflight_changed")`。
该异常继承 `RuntimeError`，落到 CLI 通用分支，错误码被吞成通用文案。

**改法**：
- `core/platform_lock.py`：`LockError` 增加 `observed_snapshot` /
  `opened_identity` 内部失败证据（不进 `str()`）；POSIX 获取失败后的
  解锁/关闭异常不再静默吞掉，改报 `lock_release_unknown`——否则调用方会
  以「锁已释放」为前提继续。`acquire_lock()` 仍是单次严格校验，不内部重试。
  配套三条 fail-closed 收紧：
  1. 关闭结果未知的 FD 记入 `_release_unknown_fds` 且**永不重关**（可能已被
     复用），并置 `_posix_release_unknown` 冻结本进程后续 POSIX 取锁；
  2. 子锁释放未知时**保留**父锁 `_pending_children`，使父锁 `close()` 报
     `lock_order`，不假装父子两把锁都已释放；
  3. 取锁成功返回前**复检**冻结标志，堵住「verifier 重入触发 release-unknown、
     异常被回调吞掉、外层仍成功返回」的绕过路径；清理期中断
     （`KeyboardInterrupt`/`SystemExit`/`GeneratorExit`）仍优先原样传播，
     但冻结先置位。
- `core/cli/authority.py`：仅在 `locked_observation()` 取 `control.lock`
  处做有条件有界重试（4 次尝试、10ms 间隔、末轮原样抛当轮真实错误）。
  仅当证据证明「除 `totals` leaf inode 外其余角色完全一致」时才重试；
  每轮重做完整前置，配置跨轮变化立即失败。
- `core/cli/control.py`：新增独立 `except LockError`，白名单透出错误码，
  输出形如 `control failed or state unknown (preflight_changed)`。

**边界**：锁、记录、目录、路径、保护元数据变化不纳入重试；
`lock_conflict` 等不可重试码立即失败。持续变化的账本仍会以有界失败告终，
不会因扩大重试次数而掩盖真实篡改。

**验证**：假项目 + 线程高频原子替换 `totals` 的确定性压测，
替换间隔 50/100/200ms 时基线失败率 21.7% / 11.7% / 5.0% → 修复后均为 0；
替换间隔 3ms（持续变化）时两者均 100% 失败（有界，符合契约）；
替换非账本角色 `lock` 时两者失败率一致（正确地不重试）。


### 修复 restart 因统计账本原子替换而偶发失败

**现象**：`restart` 约 2% 概率报
`Error: restart: identity or configuration unavailable; outcome may be unknown.`，再执行一次即成功。

**根因**：服务端每处理一笔请求就原子重写 `.runtime/model_proxy_totals.json`
（实测 8s 内 inode 换 3 次）。`restart` 前置的 `_preflight_restart_ledger`
读该文件时若正好跨过替换点，`_capture_migration_ledger` 的
`(st_dev, st_ino)` 比对失败，抛无 `__context__` 的 `ledger_unverified`。
该函数只把 `ledger_changed`、或「`ledger_unverified` 且 `__context__` 为
`ConfigSnapshotError(config_unstable)`」视为可重试瞬时故障，inode 变更这条
路径不满足 → 不重试 → 冒泡成通用错误。另外 `core/cli/control.py` 的
`safe_codes` 白名单缺这两个码，真实错误码被吞掉。

**改法**：
- `core/cli/authority.py`：新增 `_ledger_identity_differs(snapshot)`，
  仅在「磁盘上的 device/inode 与所持快照不一致」时返回 True（不存在、
  `lstat` 失败、缺字段一律 False，保持 fail-closed），并把它纳入
  `ledger_unverified` 的重试判定。末轮仍原样抛出 `ledger_unverified`。
- `core/cli/control.py`：`safe_codes` 补 `ledger_unverified`、`ledger_changed`，
  失败时输出 `(... (ledger_unverified))` 便于一眼区分账本竞态与配置损坏。

**边界**：`_capture_restart_ledger` 返回 `LedgerUnavailable`（内容损坏）时
身份是匹配的，helper 返回 False → 仍不重试、仍拒绝停止运行实例，原语义不变。
重试后会用新快照重新校验路径、listen、账本稳定性，等价于「身份变了一次
然后稳定」，即一次合法的原子替换。

**验证**：真实生产账本上 A/B 各 150 次前置检查，基线 1.3% 失败、修复后 0；
新增 `os.replace` 真实原子替换用例复现无 `__context__` 的竞态。

### 补齐协议转换链路的正文错误识别与冷却

a2r / r2a 此前只在 PASSTHROUGH 流式路径做正文错误判定，转换链路上游
HTTP 200 但正文是「额度已使用完毕」等语义错误时既不识别也不冷却，坏
supply 会被反复选中。

- `core/translate.py`：两个 adapter 各加 `_body_*` 旁路采集与
  `body_text_state()`，复用 `_BODY_TEXT_ACCUM_CAP`；tool/thinking 结构标记只升不降。
- `core/server.py`：`_maybe_body_error_cooldown` 放宽为接受带
  `body_text_state()` 的对象；副作用抽到 `_apply_body_error_cooldown`，
  幂等键改为 `(attempts, supply)`——旧护栏用非空 `body_error` 会阻断换供给
  后的冷却。两个转换 writer 在 `finally` 收口（close 异常就地告警，避免冒泡
  覆盖 `body_error` 证据）；非流式 a2r / r2a 一并补齐。
- `_extract_body_error_text` 新增仅关键字 `upstream_protocol`，默认 `None`
  与旧逻辑等价；`responses` 走 `output[].content[].text`。

只做收口后冷却：不前置缓冲、不延后首 token、不重试当前请求。a2c 未接线
（当前无 chat supply）。

### Windows 测试覆盖缺口清零（11 → 0）

**背景**：平台范围清单上线后还剩 11 项「跨平台逻辑、夹具绑定 POSIX」的缺口。
补齐过程中用原生 windows-latest 逐步取证（6 轮探针），结论如下。

**平台事实（值得记住）**：产品的 Windows 配置/账本读取要求目标 DACL 只含
当前用户、SYSTEM、Administrators。GitHub runner 上实测：

| 位置 | 目录 DACL | 产品判定 |
|---|---|---|
| `%TEMP%`（`mkdtemp`/`TemporaryDirectory`） | `Administrators` + `OWNER RIGHTS` | 拒（无显式用户 SID） |
| `%LOCALAPPDATA%`（`mkdir()`） | `Administrators` + `<machine>\<user>` | 通过 |
| `%LOCALAPPDATA%`（`mkdir(mode=0o700)`） | `Administrators` + `OWNER RIGHTS` | 拒 |
| 工作区 `D:\a\...` | 含 `Authenticated Users` / `BUILTIN\Users` | 拒 |

`OWNER RIGHTS` 是 S-1-3-4，不在产品的白名单里。**同一个父目录下，传不传
`mode` 参数就会得到两种 DACL**——这是本轮最反直觉的一条。

**改法**：
- 新增 `tests/platform_tmp.py`：Windows 上把临时目录建在 `%LOCALAPPDATA%`，
  且用 `mkdir()`（不传 mode）再在 POSIX 补 `chmod(0o700)`；另提供
  `read_stable()`，按生产口径补 `trusted_boundary`（生产由
  `_read_business_config` 补）。
- 7 个文件的夹具改用它后，在原生 Windows 全部跑绿：
  `test_body_error`、`test_ledger_state_machine`、`test_reload_contract`、
  `test_route_command`、`test_sidecar_review_followup`、`test_supply_ext`
  （`test_usage_totals` 只保留 POSIX：见下）。
- `test_usage_totals` 保留 posix 声明：它验证的 `direct` 构造（不经 preflight
  直接读账本）按产品设计在 Windows 上**有意**严格 fail-closed（`server.py`
  「Other ledger callers and unproven snapshots retain the strict default」）；
  启动路径的账本校验由 `test_windows_gate` 覆盖。
- `test_runtime_unify_paths` 保留 posix 但不是缺口：它显式 `platform="posix"`，
  测的是 POSIX 解析器本身。

**结果**：`windows/amd64` 141 files / 119 ok / 34 needs-isolation / 15 本平台
不适用 / 2 已知红灯 / **0 意外失败**，覆盖缺口 0 项；`darwin/arm64` 全绿。

### CatPaw IDE 桥的 Windows .dll 可构建、可加载

- `build-catpaw-bridge` 的 Windows job 之前必然在「找不到 gcc」处失败：
  choco 的 mingw 实际落在 `C:\ProgramData\mingw64\mingw64\bin`（比直觉多一层），
  原候选路径差一级。已修正并加 `Get-ChildItem` 兜底。
- 两个 job 都新增「Load produced library (ctypes + ABI)」：实际 `LoadLibrary`
  产物、按 `core/providers/catpaw_ide.py` 的声明取全部入口，并校验
  `CatpawBridgeVersion() == 1`。**产得出文件 ≠ 能加载**，这一步补上。


### 测试平台范围清单（Windows CI 有真信号）

**问题**：Windows 与 macOS 各跑一遍之后，Windows 侧有 23~28 项「意外失败」。
分诊结果没有一项是新缺陷，全部是同一类：**POSIX 语义的用例在真实 Windows 上跑**
（`fcntl`/`flock`/`O_NOFOLLOW`/`chmod` 权限位/inode 身份/裸读 tempdir 配置）。
更糟的是反方向：靠「错误串特征」判定的旧逻辑会把 Windows 上的真失败标成
`windows-native` 而永久掩盖——`test_windows_gate.py`（mac 25 项、Windows 14 项）
与 `test_windows_secure_install_wiring.py`（两平台各 9 项）就是这样藏了不知多久。

**改法**：新增 `tests/platform_scope.py` 作为平台归属的唯一真相源。

- 文件级与用例级两级声明：`posix` / `windows` / `both`，每条必须写「为什么换平台
  不成立」的理由，而不是「它现在红了」。
- **fail-closed**：未声明的文件 = `both`，必须两边都过。想跳过另一平台必须显式登记。
- 每次运行都打印三张清单：跳过清单（带原因）、**Windows 覆盖缺口**（被测逻辑跨平台
  但夹具仍绑 POSIX，11 项待补，不是豁免）、**已知红灯**（`KNOWN_BROKEN`，两平台
  都坏的历史文件；一旦通过即报 STALE 并让 CI 红，防止沉淀成新的静默掩盖）。
- 修正判定顺序：Windows 专测特征串在 Windows 宿主上不再算 skip 理由。
- 新增 `tests/test_platform_scope_manifest.py` 守则测试：清单里的文件必须存在、
  必须写理由、未声明默认 both、用例级声明必须比文件级更窄、缺口表不能为空。

顺带修掉 5 处真·用例缺陷（不是平台差异）：

- `test_hooker_compat`：假 CLI 用 `echo %*`，参数正好是 `on` 时 `echo on` 是 cmd
  的开关命令、不打印任何文本，原生 Windows 上恒失败；改为 `echo [%*]`。
- `test_windows_process_a_exec_native`：入口与配置的规范化拼写不一致（入口长名、
  配置保留 8.3 短名），改为按规范化后相等比较。
- `test_windows_server_safety`：原生 Windows 上 `main()` 先校验启动形态，补齐放行。
- `test_supply_ext`：Windows 的 `expanduser` 读 `USERPROFILE` 而不是 `HOME`。
- `test_provider_settings`：缓存键是 `(mtime_ns, size)`，Windows 同一时钟刻度内
  改写**同长度**内容会得到相同键；用例改用不同长度内容，只测「文件变了要重读」。

**结果**：`windows/amd64` 与 `darwin/arm64` 双绿——Windows
`141 files / 114 ok / 33 needs-isolation / 20 本平台不适用 / 2 已知红灯 / 0 意外失败`。

### 修复 Windows 无参直启的路径比对（8.3 短名）

`_normalize_windows_direct_launch` 原来用 `normcase(abspath(a))` 比
`normcase(resolve(b))`：前者是纯文本运算、保留 8.3 短名，后者走文件系统返回长名。
只要路径含短名（GitHub runner 的 `C:/Users/RUNNER~1/…`，以及任何过长用户名），
两者必然不等，无参直启被误判为「不可安全归一化」而拒绝启动。
改为两边同用 `resolve(strict=True)`（失败回退 `abspath`）后比较；判据仍是「同一文件」。

## 0.16 (2026-11-22)

### 修复统计账本停止落盘（provenance 跨启动上下文）

**现象**：`.runtime/model_proxy_totals.json` 从某次 restart 起不再更新，
日志只有每分钟一句 `usage_totals.persistence state=PENDING`，`stats` 与
`status` 的失败率都停在旧数据上。

**根因**：`com.apple.provenance` 由 macOS 按**创建者**（responsible process）
附着，其值随启动上下文变化——同一个终端里连续进程取值相同，换一个上下文
（launchd / 另一个终端 / IDE 内置终端）就不同。写入链要求新建的 staging 文件
扩展属性与目标文件**逐字节相等**，于是「换个终端重启」之后，所有提交恒返回
`NOT_APPLIED`，账本永久停写。因为失败码没有落日志，只能看到一个 PENDING。

**修复**：
- 扩展属性比较时剔除 `com.apple.provenance`（`_provenance_stable`）。
  其余任何扩展属性仍必须完全相等，`_mac_fd_protection` 也继续拒绝
  provenance 以外的属性——「不许出现意外 xattr」这条不变量不变。
- 提交失败补可诊断日志：`usage_totals.commit.failed kind= code= stage= outcome=`，
  只输出 `secure_files._WRITE_ERROR_CODES` 内的固定枚举（复用既有白名单，
  不新造一套），同码 60s 内不重复；**绝不打路径或异常文本**。

**实测**：修复前 `stats today` 停在 11-21；修复后重启即恢复，`CLEAN` 状态
正常，`stats today` 有实时数据。

### status：供给段只留表格与图例

- **计数项全部移除**：`cooldown N/M`、`degraded N`、`overrides N` 不再展示。
  cooldown 与 degraded 在表内分别以 `cool` 行、`fail` 行呈现，重复列出只会
  多一层「数字与行数是否一致」的心智负担；overrides 只影响会话 pin，不再展示。
- 标题行 = `supply health (last 30min · tail · ttft=p50 首token · tps=输出tok/s)`。
- **idle 行不再显示**：窗口内零请求的供给没有可评估信息。被引用的供给全 idle 时
  给一行占位；非引用的仍折成一行摘要。
- **失败码列截断到 48 列**：`net_error:<urlopen error ...>` 这类整段上游异常会把
  行撑到一百多列，截断后仍能区分问题类别。
- config 不可读时仍输出标题行与「配置不可读，供给清单未知」。

### 清理既有测试失败（第二轮）+ 修两个真实缺陷

**真实缺陷（非测试问题）**：

1. **`install` 的 macOS 边界复核恒失败**：`_install_ops.boundary_guard` 用默认口径
   重采私有目录，而 `_mac_runtime_locations` 以 `business_xattr_compat=True` 建快照，
   目录属性一项（`None` vs `(provenance,)`）永不相等 → 每次安装都报
   「安装目标、角色或私有目录已改变；目标未写入」。自 2450c38（11-20）起即存在。
   已把两处采集口径对齐。
2. **Windows 首次启动/status 误报证据不可用**：状态目录尚未创建时，其下固定记录
   （`anchor.lock`/`install.json`/…）的父目录缺失，会让 `_windows_open_preflight`
   以 `boundary_unavailable` 失败——把「还没初始化」误报成「证据不可用」。
   现在缺席时合成「明确缺失」身份（保持「快照里每个固定角色都有观测」的契约），
   其余角色照常核验；占用中的探测租约显式关闭，不泄漏句柄。
3. **Windows 旧版运行时目录缺席时 `off`/`status` 误报**：`_idle_readonly` 只认
   `ResolvedRuntimePaths` 的溯源标记，而 `active.json` 反序列化后是普通 dict，
   溯源必然缺失 → 退回逐个 inspect 后失败。改为「三条路径逐字等于映射默认值 +
   仅作**缺席**观测」，目录存在时仍逐项核验。

**测试清理**：29 个文件里的 `.model_proxy_runtime` 统一改为 `.runtime`（旧名在
`core/` 已无任何引用）；假 `os` 补 `fspath`；`test_windows_gate`/`test_discovery_anchor`
的临时根改用 `resolve()`；`read_stable_config` 的 `trusted_boundary` 断言补齐；
损坏账本改为断言降级 `LedgerUnavailable`；伪造 `os.name` 前先导入 `core.server`
（否则惰性导入命中 WindowsPath）。4 个 Windows 快照生命周期用例标为
`expectedFailure`（夹具仍模拟旧快照契约）。

`tests/run_unit_suite.py` 现在按文件名识别 Windows 专测（非 Windows 宿主上失败属预期），
并给出三分类汇总：`ok 132 / needs-isolation 32 / windows-native 4 / 意外失败 0`。
（**已由 2026-11-23 的平台范围清单取代**，见下。）

### 清理既有测试失败 + 提供可用的测试入口

- `test_secure_files.py` / `test_backup_close_failure.py` 共 29 项失败的根因是
  macOS 上 `tempfile` 返回 `/var/folders/…`，而 `/var` 是指向 `/private/var` 的
  符号链接；`_parents()` 拒绝父链出现链接（生产不变量）。测试改用
  `Path(...).resolve()` 构造临时根。
- 5 项 CLI 路径用例的 mock 目标过期：写入已改为 `secure_replace_runtime`
  （多 `locations` / `boundary_guard`），用例仍在 patch `install.secure_replace`，
  于是「被调用 0 次」。改为 patch 真实符号并新增适配器剥离多出的关键字参数。
- 1 项子进程用例的负例过期：自 `2450c38` 起业务配置读取为兼容 macOS xattr
  放宽了 mode 检查，`0644` 不再被拒；负例改用**目录**（仍 fail-closed，
  `not_regular_file`）。
- 1 项子进程用例的前置断言过期：写入链路现在会提前 import
  `core.cli.authority`，不再强制「替换时尚未 import」；原生对象身份仍由后续
  `check_imports` 断言。
- 新增 `tests/run_unit_suite.py`：按文件分进程跑单元测试。直接 `pytest tests/`
  不可用——隔离回归用例在 import 阶段就中止、Windows 仿真用例会跨文件泄漏
  `os.name`。README-isolation.md 补齐说明与「macOS 上必然失败的 Windows 用例」清单。

### status 改为「在用供给健康表」

- **替换 `degraded supplies` 段**：原来只列失败率超阈值的供给，健康项完全不显示。
  现在列出**被 route 引用的每条供给**（未引用的折成一行摘要），给出
  近 30min 的：成功率、样本量、首 token 中位数、输出 tps、最高频失败码。
- **状态枚举**：`cool`（冷却中，显示剩余秒与原因）/ `fail`（ok% < 70 且 n≥5）/
  `flaky`（流完整性连续 invalid ≥2）/ `ok` / `low`（样本 <5，不给成功率）/
  `idle`（被引用但窗口内无请求）。
- **口径**：窗口 30min 与活跃 session 段一致；排除 `builtin=route`、
  `provider` 为空的本地短路、`client_disconnect`（客户端断开不算上游坏）。
  tps 为 `Σusage_out / Σ(ms−first_event_ms)`，先聚合再相除；ttft 取中位数。
- **一次读盘**：抽出 `tail_access_rows()`，供给段与 session 段共用同一份日志缓冲。
- **脱敏**：未引用摘要也会渲染 supply id，同样受 admin token 冲突守卫（fail-closed）。

### reload 校验失败即拒绝；provider 路径收敛；桥跨平台构建

- **热重载改为「先校验、通过才提交」**：此前 `_reload_locked` 先替换内存快照，
  校验异常只打 `config.validate raised (ignored, load still ok)` 告警，于是一份
  启动期会被 fail-fast 拒掉的配置能成功热重载并生效（实测造成 catpaw-ide 全量
  500 持续 13 分钟）。现在失败即回滚旧快照，返回 `config_rejected`（HTTP 422），
  CLI 打印 `loaded=no, ..., error=config_rejected`。
- **被拒文件按标记去重**：新增 `_rejected_marker`，同一份未改动的坏文件不会被
  每个请求反复重读重告警；`_probe_marker` 始终等于「当前生效配置」的标记。
- **provider 本机设置层** `config/provider_settings.json`：`credential_file` /
  `bridge_lib` 从 supply 必填项降为可选覆盖，优先级
  `supply > provider_settings.json > 模块默认值`；桥库默认值按平台取
  `.dylib`/`.dll`/`.so`。9 条 provider supply 统一收敛为 4 字段。
- **`requireCustomFridayAppid` 模型不再被过滤**：该标记只表示「账号需已开通
  个人 Friday AppID」。此前 `ideModels` 无条件剔除，导致 `gpt-6.2-astra` 被误判
  为「当前账号目录中没有该模型」；放开后实测正常出文。
- **桥库跨平台构建**：新增 `build-catpaw-bridge` workflow（windows-latest +
  MinGW-w64 / macos-14），c-shared 不能交叉编译，Windows 侧必须由 CI 产出。

### 安装身份改用卷 UUID + inode（schema 4），重启不再误判安装变更

- **根因**：持久身份记录的是启动期 `st_dev`（重启可重排），安装校验是精确字典相等；
  同一目录换一个 device 就被判 `installation_changed`。`active.json` 的锁身份同样
  持久化了 `st_dev`，重启后 `status`/`off` 也会失败。
- **修复**：macOS 三份记录升到 schema 4，身份 = 卷 UUID（`getattrlist` 路径式采集；
  `fgetattrlist` 在目录 fd 上取不到）+ 目录 inode + 规范化 `project_root`；
  `st_dev` 只用于同一启动期内交叉核对，不再落盘。schema 2 仍可读；仅当服务已持
  双锁且 install 已按 schema 4 校验时，才允许按 inode 丢弃跨启动的 schema-2 陈旧
  锁观测，并仍要求记录进程已退出或为僵尸。卷 UUID 不可得时 schema 4 一律拒绝，
  不退化为 inode-only。
- **迁移**：服务启动持双锁时自动升级三份记录，先备份到
  `.runtime/backups/identity-v2-<UTC>/`；中途失败留下 2/4 混合记录，下次可续；
  只读 `status` 不触发迁移。升级前已跨重启的 schema 2 记录不自动接受：`on` 在同一
  TTY 交互确认后重绑定，写 schema 4 并追加有界 `identity_history`（保留 `install_id`）。
  重绑定写回前必须证明记录进程已退出/僵尸：只有创建时间不同（PID 复用）才算退出证据，
  同创建时间但镜像已变、或身份无法观测，一律拒绝并给出固定错误码；记录锁须与持有的锁
  inode 相同且位于项目根当前卷，否则拒绝。整卷替换（卷 UUID 变、inode 不变）schema 2
  记录无法区分，由其后的操作员确认接受——代码与测试不再声称已证明同卷/已排除跨卷。
- **入口语义**：安装身份只在 `on`/服务启动链路判定；`status`/`off` 不判安装身份
  （不采集卷 UUID，也不比对记录中的 inode），只凭记录结构、真实进程、连接归属与
  锁活体定位/停止，身份异常不阻断查询与停止，`status` 也不再输出身份告警；停止前会
  尽力核实端口由记录进程持有，核实不了时告警但不阻断。卷 UUID
  不可得时启动链 fail-closed（拒绝启动、不写新记录），`reload` 保持严格。
- **降级**：旧版本读不了 schema 4 记录（拒读）。降级必须 `off` 后恢复
  `.runtime/backups/identity-v2-<UTC>/` 的 `install.json`、`active.json`、
  `last_good_paths.json`（保持 0600），再切回旧版本；不要手工改 `schema` 字段。
  备份可能是迁移中断留下的 2/4 混合；全新安装没有迁移备份，只能重新初始化；
  跨启动或跨卷恢复的 schema 2 记录在旧版本仍可能报 `installation_changed`，属预期。

## 0.15 (2026-11-21)

### CatPaw IDE 与 CLI 双 provider 接入；supply 配置减负

- **`protocol` 承载 provider 识别**：新增取值 `catpaw-ide` / `catpaw-cli`。`protocol`
  语义变为「交由哪个协议模块处理」，线协议由模块决定（两者均 anthropic）。
  矛盾配置（如 `provider: catpaw-cli` + `protocol: chat`）**结构上无法表达**。
  未知取值报错，不静默降级。legacy 三值 `anthropic`/`chat`/`responses` 行为逐字不变。
- **CatPaw IDE 通道**（`protocol: catpaw-ide`）：复用 Catboss 的 `internal/sankuai`
  源码（commit `6ea9129`，24 文件逐字复制 + 8 个内部包最小替身），经
  c-shared/ctypes 在同进程调用，输出 Anthropic SSE 直接复用既有写回路径。
  凭据 **只读**：端点/凭据由 `mtsso_keeper` 单点维护，桥内 `NoRefresh=true` 不发起任何
  SSO 刷新；凭据缺失/过期返回 500 且**不进 cooldown**（避免误伤 failover）。
- **CatPaw CLI 通道**（`protocol: catpaw-cli`）：端点、凭据文件、`X-Working-Dir`、
  计费 system 块四件常量内置到模块。supply 从 7 字段降到 4 字段；provider supply
  携带 `url`/`appkey`/`extra_headers` 等 legacy 字段一律报错。
- **`http_compat.py`**：`resolve_appkey` / `inject_system_block` /
  `build_standard_headers` 抽为 legacy 与 CLI 共用的纯逻辑，`server.py` 保留同名兼容导出。
  抽取前做过 70 组逐项对拍。
- **ACCESS 日志新增 `provider=`**：`target_protocol` 恒为线协议，单看它无法区分
  CLI/IDE 与 legacy；legacy 显示 `legacy_http`。
- **`mtsso_keeper` 新增 CatPaw IDE 凭据段**：PKCE 登录（回调 8576/9576）、三头刷新、
  `whoami` 校验；刷新判据用 `whoami.expire`（实测 AT 寿命 72h），剩余 <48h 才刷。
  刷新后身份变化即拒绝回写并转人工。
- **上游非 2xx 不再直出 500**：IDE 桥把上游非 2xx 归为 `UpstreamError` 并转成
  `HTTPError`，复用既有冷却/failover；凭据与桥加载故障仍快速 500、不进冷却。
  同时 `body_error_rules` 现在也匹配非 2xx 错误体，可把「模型不在账号目录」
  这类确定性错误映射成虚拟 `errorcode` 并配更长冷却（如 21600s）。
- **provider 本机设置层**：新增 `config/provider_settings.json`（样例
  `provider_settings.example.json`，实际文件不入 Git）。`credential_file` /
  `bridge_lib` 从 supply 必填项降为**可选覆盖**，解析优先级
  `supply > provider_settings.json > 模块默认值`；桥库默认值按平台取
  `.dylib`/`.dll`/`.so`。改文件按 (mtime,size) 生效，不需重启。
  9 条 provider supply 统一收敛为 4 字段。
- **`requireCustomFridayAppid` 模型不再被过滤**：该标记只表示「账号需已开通
  个人 Friday AppID」，不代表客户端要发送 AppID。此前 `ideModels` 无条件剔除，
  导致 `gpt-6.2-astra` 被误判为「当前账号目录中没有该模型」；放开后实测
  `gpt-6.2-astra` 正常出文（服务端按 SSO 身份自行解析）。真正的权限由上游
  把关，无权限仍走冷却/failover。
- **桥库跨平台构建**：新增 `.github/workflows/build-catpaw-bridge.yml`，
  windows-latest（MinGW-w64 + cgo）与 macos-14 各出一份 c-shared artifact
  （`libcatpaw_bridge.dll` / `.dylib`）。c-shared 不能交叉编译，Windows 侧
  必须由 CI 产出；构建产物入 `.gitignore`。
- **实测记录**：IDE 真实端到端（非流式/流式/工具调用/多轮工具回传）通过；
  CLI 迁移前后 A/B 对拍语义一致；`protocol` 迁移干跑覆盖 9 条 mcli supply。

## 0.14 (2026-11-20)

- macOS 和 Windows 入口统一到 Python CLI；日志、账本、锁、PID 及私有暂存/备份归入项目根 `.runtime/`。
- 兼容 macOS 配置文件 xattr；2026-11-20 本机 master 首次切换至 `2450c38` 并启动成功。
- Windows 配置读取 root boundary 已接入，经过 fake 验证；目前仅有虚拟 Win32 测试，尚未原生验收，不视为生产可用。

## 0.13 (2026-11-09)

### 跨协议链路语义保真与观测补齐（2026-11-06，a2r/r2a 全向）

- **a2r/r2r 观测补齐**：转换链路 ACCESS 行补 `stop_reason` / `first_event_ms` /
  `terminal_status`（原先全空，跨协议请求无法观测）；上游流内 failed/error 补 WARNING 详情
- **messages 内 system 消息透传（a2r/r2a 双向）**：ClaudeCode/codex 历史中 `role="system"`
  的消息原先被静默丢弃（实测模型收不到，"Today's date" 类注入失效），现按位置原样透传；
  r2a 方向同步支持 input 内 system/developer role
- **encrypted reasoning 回传（a2r→客户端→a2r 闭环）**：Responses 上游的
  `encrypted_content` 藏入 thinking block 的 `signature`（`resp:` 前缀），客户端历史回显时
  代理还原为 reasoning item——多轮推理连续性保持；跨协议防护：passthrough 出站前剥离
  `resp:` 伪签名块
- **builtin 回执观测口径**：`$route` 等内建命令回执的 ACCESS 从误标
  `invalid/open/internal_escape` 修正为 `valid/completed/end_turn`
- **Phase D 读取及时性**：`HTTPResponse.read(amt)` 在 chunked 流上跨块累积到 amt 才返回，
  转换链路首事件被压到流近结束（实测 first_event_ms/total p50≈0.86）；改为 `read1`
  单次读取，首事件 p50 从 ~14.9s（r2a）降至 ~1.5-3.5s；三门槛合成验证（D1 及时性 /
  D2 字节等价 / D3 吞吐不退化）
- **工具 strict 语义保真（supply 级学习）**：Responses 上游对省略 strict 的工具做严格化
  规范化（实测 sol 把 optional 字段扩进 required，模型自行填齐 Agent isolation 等
  可选参数）；a2r 出站默认 `strict:false` 保住可选参数语义；源工具显式声明优先；
  `ToolStrictStore` 支持从上游 strict 类 400 学习升级（48h TTL 自愈）
- **r2a item ID 前缀**：生成的 function_call item id 从 `item_` 改为 `fc_`
  （Responses 上游校验 fc 前缀，旧前缀导致跨上游历史回放 400）
- **CLI status**：active sessions 行增加 `[token]` client 标注（区分 ClaudeCode/Codex）；
  移除 protocol conversions 专属段与跨协议风险 hint；
  route 后 strategy token 括注移除（与 client 标注重复）

- **count_tokens 404 本地短接**：mcli 系网关不支持 `/v1/messages/count_tokens`（实测直接
  404），原实现每笔请求白跑一次上游往返（avg 178ms，11-10 单日 444 笔）。新增
  `CountTokensUnsupportedStore`（supply 级学习，48h TTL）：首次 404 后 learn，后续该 supply
  的 count_tokens 请求本地直接返 404（0ms），不打上游。客户端行为不变（CC 拿不到就本地
  估算）；支持该端点的其他 supply（如 ds-flash 返回 `{"input_tokens":N}`）不受影响。

- **存量 item_ id 出站规范化（2026-11-10）**：r2a 早期生成的 function_call item id 为
  `item_` 前缀（规范要求 `fc_`，已由 cd0cd49 修正生成侧），但**存量 codex session 历史**
  里仍是旧前缀，回放到 responses 上游（terra/sol）时上游校验前缀直接 400
  （"Expected an ID that begins with 'fc'"），每次白耗一次 failover（11-10 单 session 42 次）。
  新增 `core/item_id_normalize.py`：responses 目标出站前把 `function_call`/`custom_tool_call`
  的 `item_` id 前缀改写为 `fc_`（保留原 hex、不动 `call_id`，配对安全已上游实测），
  仅改出站副本、不改客户端数据；`target == "responses"` 门控，anthropic 上游零影响。
  属无条件规范化（本方历史格式不合规，非上游怪癖，无需 learn/TTL）。

- **Responses input item id 出站剥离（2026-11-11，取代 11-10 的前缀改名）**：上游对 item id
  有两条独立校验——前缀（`fc_`/`msg_`/`rs_`）与存在性/绑定（`encrypted_content` 内部
  item_id 必须与声明 id 一致）。改前缀只能过第一条：实测（terra）带伪造 `rs_` id + 真实
  encrypted_content → 400 `Encrypted content item_id did not match the target item id`，
  同一密文**不带 id** → 200。代理的 `gen_reasoning_id` 产出随机 id，与密文内部 id 永不可能
  匹配；真实 id 只存在于产出它的上游存储里，proxy 无状态且 failover 会换上游，拿不到。
  故改为 `core/item_id_normalize.sanitize_responses_input_ids`：passthrough responses 出站时
  剥离有负载 item 的 `id`（`item_reference`／裸 id 等引用形态豁免，剥离会变空 item）；
  不看前缀、不做类型白名单、不读 store、不改 `call_id`/`encrypted_content`。
  与 a2r 出站形态一致（a2r 一直是「无 id」，2026-11-06 已闭环实测）。

### 已知事项

- astra 加密块间歇解密失败（0.06%，32 次/3 天，均 503 后自愈）：根因定位中，
  已备学习式剥离预案（docs/designs/2026-11-09-astra加密块间歇解密失败与学习式剥离预案.md），
  再遇到时按预案 §4 继续定位
- count_tokens 404（mcli 网关对该端点不支持）：仅观测噪音，不影响对话

## 0.12 (2026-10-10)

### 新功能：正文错误识别——mcli 200+错误文本转 failover/冷却（2026-10-10）

- mcli 系 supply 上游 HTTP 200 但正文携带错误文本（限频「当前小时请求过于频繁」/
  路由未命中「未命中任何路由策略」），对既有 HTTP-code 驱动的 failover/cooldown 不可见
- 顶层 `body_error_rules` 配置文案→`body_*` 错误码映射（contains/exact/prefix 三档，
  不做 regex）；冷却时长仍在 `cooldown_rules` 单一来源配（合并式与 int code 同行）
- 非流式：读响应后判定，命中即换 supply 同请求重发（客户端零感知）；未配 code 原样透传
- 流式：B+ 边界内旁路累计收口判定（finally 覆盖断开/读错路径），命中冷却 + ACCESS 记
  `body_error=`；当前请求透传错误文本，下一条请求自动换 supply
- 误伤防护：无 tool_use/thinking 块 + text ≤200 字（rule 级可覆盖）+ 模式命中
- 已知限制：流式仅 anthropic SSE text 形态；转换路径/count_tokens 插点为 Phase 2 暂缓
- 设计：docs/designs/2026-10-10-正文错误识别与failover衔接方案.md（两轮复核修订）；
  测试 +39（全量 925 绿）

## 0.11 (2026-09-21)

### 修复：passthrough 观察器对 mcli 流的 [DONE] 尾巴误报（2026-09-21）

- mcli 网关在语义完整的 Anthropic 流（message_stop 后）追加 OpenAI 风格 `data: [DONE]`
  冗余尾巴，观察器对非 chat 源无条件报 malformed_stream → catpaw 系流式请求
  observer_error 100%（09-20 达 943 条），stream_integrity/stream_health 全盲
- 修复：终态已确认（confirmed）则忽略冗余 [DONE]，未确认维持报错；
  真实 34KB mcli 流样本事件全集核对无第二不兼容点

### supply 层扩展：接入 mcli（CatPaw）等自定义网关（2026-09-20）

- supply 新增三可选字段（设计：docs/designs/2026-09-20-model_proxy接入mcli的supply层扩展.md）：
  - `extra_headers`：出站 header 注入（最高优先，禁 authorization/x-api-key/content-length）
  - `system_inject`：计费标识 system 块前置合并（幂等，仅 anthropic supply）
  - `appkey_file`：鉴权值文件来源（每请求读，与 appkey 互斥）
- 配置校验：`ConfigStore._validate_config` 新增三字段校验（启动 fail-fast，热重载
  降级为 warning——现有吞异常行为不变）；CLI supply_add/supply_edit 写盘前同款校验
- CLI 探测感知新字段（设计：docs/designs/2026-09-20-model_proxy-CLI探测感知supply扩展字段.md）：
  probe_effort 补三字段；`classify_supply_reachability` 新增 `CONFIG_ERROR` 分类
  （附带：非法 protocol 从 NETWORK_OTHER 迁入 CONFIG_ERROR）
- 测试：tests/test_supply_ext.py（44 用例）+ test_config_ops.py 扩展（6 用例）

- fable 档支持：_MODEL_TIER_MAP 新增 `claude-fable`→fable 映射（config 示例与文档同步补齐）
- session 身份展示：新增 core/session_identity.py 只读解析 ~/.claude/sessions 注册表
  （按次扫描不缓存，坏 JSON/缺字段跳过，同 UUID 多进程取 procStart 最新）；
  CLI status 活跃 session 行首附 `name · uuid8`（段标题注明 name 为当前注册快照），
  $route 回执由 server 层把各行 `session <uuid8>` 统一升级为 `session <name · uuid8>`
  （首行内嵌；未命中保持 uuid8；无 session 不替换）
- 流式响应改为 HTTP 2xx 后立即提交；仅 HTTP 状态/网络错误参与 failover
- PASSTHROUGH 原始字节即时转发，旁路观察终态、usage 与首事件时间
- 正常 EOF 的空流/缺终态追加协议 error；observer 故障与客户端断连独立记账
- 删除首事件 probe、预读缓冲、流级 failover 与超时切换子系统

## 0.10 (2026-08-20)
- CLI status cooldown 列表展示每个 supply 的触发 errorcode（http_429/net_error:...）
- codex 接入全链路：ModelProxyHandler 升 HTTP/1.1（修 HTTP/1.0+chunked 非标组合致
  codex hyper 流式断连）；install_claude 补 ~/.claude.json hasCompletedOnboarding；
  install_codex 补 provider name/experimental_bearer_token/model_catalog_json
  （仓库模板 + install 时拉网络 prompt.md 拼装 + 网络失败降级）
- config 紧凑格式器扩展：route/strategy/cooldown_rules/budget_retry 整对象单行
  （正则6-9，键序锚定，失配回退多行不丢数据）

## 0.9 (2026-08-13)
- 首个正式版本（model_proxy 从 vault 拆出为独立 git repo）
- 新增 cooldown_rules 策略组（按 errorcode 分组冷却 + failover，URLError sentinel）
- 402 额度耗尽进 failover，6h 冷却
- 新增路径常量统一管理（runtime_paths.json + resolve_runtime_paths，Python/Bash 单一真相源）
- /model_proxy/status 新增 unconfigured_codes 暴露未配策略的 code
- /model_proxy/status 新增 version 字段
