# GitHub 同类项目研究笔记

> 调研时间：2026-12-11。只记录能验证的事实，star 数、社区活跃度等不确定指标一律不写。
> 每节结尾给一句"能抄什么 / 不该抄什么"。

---

## 零、先说最要紧的一个发现

**claude-code-router 3.1.6（2026-11-21 发布）的适配范围里已经出现了 WorkBuddy 和 ZCode。**

它的 README 描述是"本地模型网关和控制器，为一个 AI 代理提供稳定本地端，管理代理、提供商、模型、路由规则，支持重试、重试池、密钥轮换，以及 Fusion 视觉、Web 搜索、MCP 工具、ToolHub 等能力"；支持的代理/提供商列表里明确列出 Claude Code、Claude Design、Codex、Grok CLI、Kimi CLI、Kilo Code、OpenCode、Pi、ZCode、WorkBuddy。

（注：该页面抓取时把"代理"和"提供商"两类列表混在一起了，所以不能据此断定它已经深度支持 WB 的登录态管理。但"WorkBuddy 这个词出现在这个项目的适配清单里"这件事本身成立。）

### 这改变了什么

如果连它都在往 WB 这个方向伸手，那么 **"把 WB 反代成 OpenAI 兼容接口"这件事已经不再是壁垒**。它天生就干这个，而且干得比 workmom 全面（多 provider、多协议、多 Agent profile、MCP、可观测面板）。

### workmom 的护城河到底在哪

不在"转发"，在**上游的登录态编排**。这个区别要说透：

| 维度 | litellm / one-api / new-api / Portkey / CCR | workmom |
| --- | --- | --- |
| 它们假设的 key | **静态存在**，你填进去就能用 | key 不存在，得自己去桌面应用里**换出来** |
| 它们的核心问题 | 怎么把请求分给已知的 key | 怎么**安全地把有效 key 弄到手**并写进应用 |
| 失效后怎么办 | 标记这个 key 坏了，换下一个 | 得**操作 GUI、改配置文件、重启应用**才能恢复 |
| 谁能抄谁 | 它们抄不了 workmom——因为它们不管桌面应用 | workmom 可以大量抄它们的调度/观测/降级 |

**结论：workmom 是这些网关的上游。它们在 key 池这一层卷，workmom 在 key 从哪来这一层。所以正确策略不是"跟它们比协议覆盖"，而是"把登录态编排做到别人不可能做，同时把它们的调度和观测长处抄过来"。**

---

## 一、BerriAI/litellm

**地址**：https://github.com/BerriAI/litellm
**文档**：https://docs.litellm.ai/docs/routing

### 核心机制（从官方路由文档实读）

**冷却（Cooldown）——每个部署独立状态**

- 参数：`allowed_fails`（默认 **1**）、`cooldown_time`（默认 **100 秒**）、`cooldown_duration`
- 触发条件三条：
  1. **429 限流** → 只冷却 **5 秒**（默认），不是常规冷却时长
  2. **失败率 >50%** → 触发冷却（不是"连续失败 N 次"）
  3. **非重试错误 401/404/408** → 直接进冷却，不浪费重试
- 冷却中该部署从可用池移除，其他健康部署继续服务；冷却到期自动恢复

**降级（Fallback）**

- 按 `order` 值降级（越小优先级越高）；无序的按路由策略选，再按 `fallbacks` 配置
- 上下文窗口错误、内容政策错误有独立降级规则

**七种路由策略**：Weighted Pick、Rate-Limit Aware v2（异步 Redis）、Latency-Based、Rate-Limit Aware、Least-Busy、Custom Routing Strategy、Lowest Cost Routing（异步）；默认 `simple-shuffle`
- 官方明确警告：**usage-based 路由不推荐用于生产**，因为 Redis 计数会带来明显延迟，高流量场景用 `simple-shuffle`

**会话粘性（Session Affinity）**

- `deployment_affinity_ttl_seconds` 默认 **3600 秒**
- 只在 `/v1/chat/completions`、`/v1/responses`、`/v1/embeddings` 等前向路由上生效
- 静态绑定，**不随重试更新**
- `session_affinity_repin_on_failover`（默认 false）：失败切换后是否把会话重新 pin 到新部署

**流量镜像（Traffic Mirroring）**：用于评估新策略，不影响主请求性能

**批量请求**：并发限制 + 批量降级

### 能抄什么

1. **冷却按错误码分档**（本仓库最值得抄的一条）：429 只等 5 秒这条，直接解决 workmom 现在"限流也要按常规退避等"的浪费
2. **失败率 >50% 触发降级**，比"连续失败 N 次"更能反映真实健康度
3. **会话粘性**：`affinity_ttl` + `repin_on_failover` 两个参数就够了，不用复杂化
4. **`order` 优于 `weight`** 的两层结构：先按档位，再按档内权重

### 不该抄什么

- **usage-based 策略**：官方自己说生产不推荐，靠 Redis 计数换延迟不划算。workmom 单机场景更不需要
- **100 秒固定冷却**：workmom 现在的指数退避 + 抖动（`cb_open_sec=45` → `cb_open_max_sec=900`，`cb_jitter=0.2`）比它先进，别倒退回去
- 多实例 Redis 共享状态那一整套：单机不需要

### 一句话对比

litellm 的冷却机制**比 workmom 简单**（固定时长 vs 指数退避），但它的**触发条件分级比 workmom 细**。抄触发条件，别抄冷却时长。

---

## 二、musistudio/claude-code-router（CCR）

**地址**：https://github.com/musistudio/claude-code-router
**版本**：3.1.6（2026-11-21）
**管理 UI**：http://127.0.0.1:3458 ｜ **模型网关**：http://127.0.0.1:3456
**安装**：`npm install -g @musistudio/claude-code-router`（需 Node.js 22+），启动 Claude Code 用 `ccr code`

### 核心机制

**场景路由（这是它最核心的设计）**

配置文件里 `Router` 段按场景指定模型：

```json
"Router": {
  "background": "ollama,qwen2.5-coder:latest",
  "think": "deepseek,deepseek-reasoner",
  "longContext": "openrouter,google/gemini-2.5-pro-preview"
}
```

- `background`：背景任务（如生成标题、后台 token 消耗类），**不需要高智能**，作者自己用 MacBook Pro M1 上跑的 qwen-coder-2.5:7b
- `think`：需要推理时启用
- `longContext`：长上下文场景
- 还有 `default`、`web search` 两档

**协议翻译**：把 Claude Code 的 Anthropic 格式请求翻译成各 provider 期望的格式。支持 OpenAI Chat / OpenAI Responses / Anthropic Messages / Gemini / OpenRouter / DeepSeek / SiliconFlow / Moonshot / Mistral / Z.AI / Bailian / 自定义兼容端点

**Agent Config profiles**：`ccr` 一条命令启动 Claude Code、Codex 等不同代理，各自独立配置

**可观测面板（Logs 页）**：每条请求显示解析后的 provider、model、status、tokens、latency、errors——**能看出是哪条路由规则或 fallback 被触发**

**其他**：重试、重试池、密钥轮换、Fusion 视觉、Web 搜索、MCP 工具、ToolHub、成本估算、账户状态

### 能抄什么

1. **`background` 场景用本地小模型**——这是最狠的省法。workmom 完全可以在 `Background` 类请求（无 tool、单轮、短提示）上直接甩给 Ollama 或最便宜的号
2. **Logs 页的信息密度**：provider / model / status / tokens / latency / errors 六列，且能追溯到"哪条规则命中"。workmom 面板应该整页照搬这个思路
3. **Agent Config profiles**：`ccr` 一条命令启动不同代理并带各自配置——这正是 workmom 现在"一键反代但配置分散"该进化成的形态
4. **按场景而非按模型名路由**：用户不关心模型叫什么，只关心"这个活用什么档次的模型"

### 不该抄什么

- **Node.js 技术栈**：workmom 是 Python，重写不值
- **纯 API 层定位**：它假设 key 静态，这是它做不了 WB 登录态的根本原因——这恰恰是 workmom 的空间

### 一句话对比

CCR 是"**同赛道最强对手，但站在不同楼层**"。它在 API 转发层做到极致，workmom 在登录态层。抄它的路由设计和面板，守住自己的楼层。

---

## 三、songquanpeng/one-api 与 Calcium-Ion/new-api

### 核心机制：两级调度

官方 FAQ 只有两句话，但含义很实在：

- **优先级（Priority）**：数字越大优先级越高，优先被使用
- **权重（Weight）**：同优先级渠道内按权重比例分配

拆开看：每个请求独立选路，从最高优先级档开始找"启用 + 模型匹配"的候选，找到就用，**根本不往下看**；只有同一档内才轮到权重分摊。**不同档之间的权重完全不参与。**

源码佐证（`model/ability.go`）：首次选路是 `WHERE priority = MAX(priority)`，只取最高档。所以"优先被使用"的准确含义是——**只要最高档有可用渠道，低优先级渠道的流量恒为 0**。

### 失败重试机制

- **请求级重试**：某渠道失败，用同样参数尝试其他可用渠道
- **模型兼容性检查**：只重试到支持相同/兼容模型的渠道
- **智能跳过**：已失败的渠道暂时跳过
- **结果一致性**：任一渠道成功即返回成功

### 渠道自动禁用（参数值得直接抄）

- **自动禁用失败渠道**：建议开启
- **最大连续失败次数**：建议 **3-5 次**（太少易误判临时波动，太多用户体验差）
- **检查间隔**：建议 **10-30 分钟**（配置值 600 = 10 分钟）
- **分组重试次数**：建议 **2-3 次**
- **重试延迟**：建议 **100-500 毫秒**（配置值 200）

### 必须避开的已知缺陷（反面教材）

`new-api` 的 upstream issue **#2367** 记录了这个问题：

- `RetryTimes=0`（默认）时，档内选中的渠道报错，**直接把错误返回给客户端**——既不换同档其他渠道，也不降级。结果就是"最高档持续报错、低档健康渠道干瞪眼"
- `RetryTimes>0` 时进入重试循环，但源码里 `priorities[retry]` **直接把 retry 次数当下标用**，第一次重试取的是第二档，不会回到同档再抽一个。同档其他渠道在这次请求里彻底没机会

**同档多渠道的"轮流上岗"是跨请求维度的**（每次请求重新按 weight 随机），不是请求内维度的。

### 能抄什么

1. **自动禁用的三个具体数值**：连续失败 3-5 次 → 禁用 → 10-30 分钟检查一次。这套数值有实战验证
2. **模型兼容性检查**：重试只到"支持同一模型"的渠道，不要盲目重试到不支持的渠道
3. **两级调度（档位 + 权重）**：比纯阈值更清晰

### 必抄的教训

**重试必须在同档内先穷尽，再降级。** workmom 切号失败重试时必须检查：是不是一次失败就跳到下一档了？如果是，就犯了和 new-api 一样的错——好号闲着、坏号被打。

### 一句话对比

one-api 系是"**配置驱动 + 简单可靠**"的路线，数值经验值得抄，但调度算法的缺陷必须避开。

---

## 四、Portkey-AI/gateway

**地址**：https://github.com/Portkey-AI/gateway ｜ 官网 https://portkey.ai

### 核心能力（官网自述）

- **统一 API**：1600+ LLM/提供商，3000+ GenAI 团队在用
- **智能路由（Conditional Routing）**：按可配置规则动态切模型、分配负载、故障转移
- **缓存**：**simple caching + semantic caching** 两种，用于重复请求
- **虚拟 key 管理**：key 存在 vault 里，支持轮换、吊销、用量监控
- **智能批量**：用 provider 的 batch API 或自定义批处理
- **多模态原生**：vision、audio、图像生成
- **可观测**：日志导出到报表工具

### 能抄什么

1. **条件路由的规则表达**：把"什么条件下走哪条路"做成可配置的规则，而不是硬编码 if-else
2. **虚拟 key 概念**：每个客户端一个虚拟 key，映射到底层真实账号，能独立限流/统计/吊销——这正好对应 workmom 该做的"每客户端独立 token"
3. **批量处理**：多个小请求攒一批发，省调用次数

### 不该抄什么

- **语义缓存（semantic cache）**：靠 embedding 相似度命中缓存，误命中会导致答非所问。对 Claude Code 这种要求精确的场景，风险大于收益。**建议只做精确 hash 缓存**
- 企业级治理那一套（PII 脱敏、内容审核、预算告警）：workmom 是个人工具，不需要

### 一句话对比

Portkey 是"**功能最全但最重**"的商业化产品。抄它的虚拟 key 和条件路由思路，别抄它的重量。

---

## 五、值得关注但我没深挖的

| 项目 | 方向 | 是否值得跟进 |
| --- | --- | --- |
| alibaba/higress AI gateway | 云原生网关 + AI 插件 | 企业向，个人工具用不上 |
| Helicone | LLM 可观测性（代理式埋点） | 值得看它的埋点字段设计 |
| GPTCache | 语义缓存专库 | 不建议（同 Portkey 语义缓存的风险） |

---

## 六、三份文档的分工

| 文档 | 回答什么 |
| --- | --- |
| `ROADMAP.md` | 做哪些事、什么优先级、多少工作量、建议做不做 |
| `OPTIMIZATION_MATRIX.md` | 更省/更稳/更广各有哪 9 项手段、现状如何、怎么验收 |
| 本文 `GITHUB_REFERENCE.md` | 每项手段参照谁、抄哪一段、哪些坑要避开 |

---

## 七、如果只记三句话

1. **CCR 已经把 WorkBuddy 写进适配清单了，反代不再是壁垒。workmom 该往上走一层——做登录态编排，别人到不了这层。**
2. **litellm 的冷却触发条件分级（429 只等 5 秒 / 失败率 50% / 401 直接长冷却）比 workmom 细，抄这个；但它的固定 100 秒冷却比 workmom 的指数退避落后，别倒退。**
3. **new-api 的 #2367 缺陷是"一次失败就跳档"，重试必须在同档内先穷举。这个坑现在就去查 workmom 有没有踩。**
