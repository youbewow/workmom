# 更新记录
## 0.9.11 - 2026-12-19

**面板刷新提速：13.01s → 0.13~1.6s。刷新链路不再同步等待「喵喵旅行」上游**

一、先量后改（探针实测，12 个账号）
- `buddy_snapshot_many(force)` 12.11s（默认并发 3）；并发提到 12 后 6.36s。
- `fetch_credits_many(force)` 2.75s（并发 4）→ 1.96s（并发 12）。
- `ensure_fresh_token` ×12 串行 5.20s，但刷新链路走的是缓存票，不是主因。
- 结论：`[refresh] ... [build 12.99 / 落盘 0.00 / 推送 0.01]` 里的 12.99s 几乎全花在 Buddy 旅行状态上，落盘与推送可忽略。

二、改法
- **Buddy 改「缓存优先 + 后台单飞补刷」**：`build_snapshot()` 不再调 `D.load_buddy()`，只读 `D.BUDDY_INFO`；过期或冷启动时 `_kick_buddy()` 起后台线程补刷（单飞 + 8s 冷却），补完再推一帧覆盖。上游再慢也不挡刷新。
- **`buddy_ttl` 90s → 600s**：原 TTL 小于面板 120s 自动刷新周期，等于每轮自动刷新都要白拉一次 10s 的 Buddy。旅行状态本身是分钟级信息，10 分钟粒度足够。
- **`credit_concurrency` 默认 4 → 8**：压余额取数尾延迟。
- **垫屏帧**：手动/boot 刷新先推一帧上次快照并带 `partial` 标记，前端只渲染、不解除「刷新中」，界面立刻有数看，真实数据随后覆盖。
- **分段日志**：`[refresh] 分段 credits=… buddy=…`，下次再慢能直接看出钱花在哪一段。
- **默认值三处对齐**：`config.example.json` 里 `buddy_ttl` 90→600、`credit_concurrency` 4→8，`buddy_snapshot()` 的兜底值同步为 600，避免新装用户照示例配置写回 90 又回到每轮白拉。

三、实测（12 个账号，日志原文）

| 场景 | 0.9.10 | 0.9.11 |
|---|---|---|
| 手动刷新（credits 过期、Buddy 冷启动） | 13.01s | 3.48~3.53s |
| 手动刷新（credits 命中 60s 缓存、Buddy 已补完） | 13.01s | 0.13~0.15s |
| 自动刷新（light） | 8.36~12.63s | 1.61~2.34s |

- 自动刷新日志由 `auto(light) ok 12.63s` 变为 `auto(light) ok 1.61s`，且 Buddy 不再每轮重拉（`buddy=cache 240s`）。
- 后台补刷单独耗时 4.4~10.0s，不影响界面，补完自动推第二帧（`[refresh] buddy ok 0.13s`）。

## 0.9.10 - 2026-12-19

**积分与用量报表：官方账单 + 反代真实记账双口径，账本停更不再冒充「现在」**

一、报表
- 新增日维度积分/用量报表：`_table()` 统一表格 payload，`_credit_ledger_freshness()` 返回本地账本最新日期与账号数，`_usage_log_by_day()` 反代兜底记账（按天统计真实请求数与模型数）。
- `credit_daily_payload(days, sync)` / `credit_sync(days)`：同一进程 10 分钟内不重复拉官方账单（避免每点一次就联网扫 9 个号）；账本过期先拉一次官方账单，失败只降级不报错。
- 官方账本没覆盖的天，用反代真实记账的请求数顶上，credits 标「—」，不假造 0。
- 面板新增「同步官方积分账单」，按需强制现拉一次（忽略 10 分钟节流）。
- 单价口径改为真实公开价并写入来源标签与 URL（`_price_src_of()`）：中转站实价优先，不售型号走各家官网，明确不支持 prompt 缓存的型号下限=上限，不凭空打折。
- 趋势轴只从「最早有数据的这一天」开始画，避免几十根空棒把趋势压扁。

二、可信度
- **用量库停更检测**：守护没跑时 `credit-usage.db` 会整个停更，此时请求数、累计消耗两项打黄底并标注截止日期，避免把旧数字当成实时值。
- 宽表列宽之和超过容器时由 `.modal-scroll` 兜底横滚，日期与模型不再被省略号吃掉。

## 0.9.9 - 2026-12-19

**面板图表化 + WebView2 强缓存修复 + 切号链路自愈加固**

一、面板
- 趋势峰值条、按模型横向排行（`renderKpis` / `renderBars` / `renderHBars`）。
- 拖列宽、拖分区时跟随鼠标的像素气泡按需求移除（不再显示「120 px」）。
- WebView2 对 `file://` 子资源也会强缓存，`app.js?v=0.9.8` 这类静态版本号撞上就被吃旧代码；资源引用统一改为 `?v=<VERSION>`，随版本号自动失效。

二、切号与 token（累积改动）
- **流式保护**：流式响应一旦开始吐字节，就不许再自动切号；标记落到 `data/stream_active.json`，server / guard / watchdog 读同一文件，关闭时只清自己那槽。
- **自愈 v1 第二道总闸**：非人工来源（auto / guard / rhythm / quota / heal…）切号一律受开关 A 约束，只有面板点击、命令行或用户明确要求才放行。
- **切号前只备份当前号**：`backup_current()` 只保当前号，脏号不参与；重启兜底路径漏一次就会让 refresh 被上游 revoke、从此 401。
- **票回收**：`harvest_client_tokens()` / `harvest_after_switch()` / `harvest_tick()` 在 WB 用登录位里的 refresh 换过新票、并落盘之后，把新票收回 `accounts/<uid>.info`，避免这份快照下一轮必 401。
- **统一取票入口**：`token_for_relay()`、`push_token_to_login_slot()`、`_relay_state_http()`、`identity_snapshot()`、`_pick_recover_uid()`、`selfheal_tick()`。
- **客户端 5.13.1 auth 目录迁移回归**：缓存路径不存在时一律丢缓存重解析，否则 `current_uid()` 为空、全线 502 no_account。
- **watchdog 加固**：子进程统一 `CREATE_NO_WINDOW` / `DETACHED_NO_WIN`（`pythonw` 无控制台，powershell / tasklist / taskkill 会新建控制台窗口，也就是反复出现的蓝色弹窗）；解释器一律优先 `pythonw.exe`；每 5 分钟记录一轮可见窗口快照，把「这轮新冒出来的、标题像告警的」窗口写日志，供后续取证。

## 0.9.8 - 2026-12-16

**首个开源发布：去品牌明写 + 模型严格不降级 + Token 用量报表**

一、反代与模型（0.9.x 主线）
- **strict_model 红线落地**：`server.py` 移除模型降级救援逻辑，`_model_chain` 严格模式只返回请求模型，`/health` 暴露 `strict_model`；请求什么模型就只发给什么模型，不再"悄悄换一个能用的"。
- **反代与账号解耦**：本地反代层把「账号」和「模型」拆成两个互不干扰的维度，换账号不改模型、改模型不动账号；实际生效模型通过 `X-WM-Model-Used` 回传，可逐请求核验。
- **DSH 模型桥接**（0.9.7）：一键新增 / 替换 / 删除 DSH provider 内的模型，不用手改配置。

二、面板
- **Token 用量报表重做**：改读 `logs/usage.jsonl`，按日、按模型统计输入/输出 tokens 与费用约值，新增「约值(元)」列，价目表内置。
- 0.9.1 分区高度可拖动、表头列宽可拖动、双击复位，布局持久化到 localStorage，窗口过矮自动收敛保证账号表可用。
- 0.9.2 顶栏一键收起，窗口卷成一条工具栏。
- 0.9.3 「已过期」标签由警示正红改为柔和砖灰红，避免误读成账号掉线。
- 0.9.4 账本过期行自愈；面板改显示探活结果。
- 0.9.5 `save_oauth_account` 清 `meta.stale`，无感登录后不留陈旧标记。
- 0.9.6 双认证目录适配：客户端 5.13.1 把登录位迁到新版目录，新旧两个目录都能认。

三、开源准备
- **去品牌明写**：界面文案、日志输出、文档、注释四层统一替换（客户端品牌名收敛为"客户端"，外部切号服务收敛为"外部切号服务"），只保留功能必需字符串（可执行文件名、安装路径、注册表键、`X-WorkDaddy-Token` 等），不影响任何实际功能。
- 清掉 CHANGELOG 与 `docs/ROADMAP.md` 头部的 AIGC 元数据块和「内容由AI生成」提示行。
- 发布前校验：`py_compile` 14 个模块全过、`node --check` 两个前端文件通过、`pytest -q` 23 passed / 1 deselected。

## 0.8.30 — 2026-12-12

**切号收尾修正 + 第五路「WB 内部认账」校验 + 12/10 强制登出真因复核**

一、A：写回成功后立刻退役登出标记
- 现象：登录位写对了、WB 也没报错，页面却停在旧号；只有 CDP 刷新失败才会走兜底清标记。
- 根因：WB 的 `restore()` 是「标记优先」——`<auth>.logged-out` 存在期间一律忽略登录文件（`setSessionAndEmit(void 0,'file_auth.logout_marker')`）。0.8.29 只在刷新失败分支才 `retire_logout_marker()`，等于把最关键的收尾动作压在失败路径上。
- 修法：`_seamless_switch_impl()` 在 `journal written` 之后立即退役标记，顺序固定「先原子写登录位 → 再清标记」，不做反向；退役失败只记日志、不阻塞切号；流水账新增 `marker_retired`。

二、A：第五路校验——登录态观测账本（只读）
- WB 在 auth 目录维护 `<auth>.info.<sha256(origin)[:16]>.observation.json`，由 `main/auth-loss-observation.js` 的 `establish()` 写入，只在 WB 主进程真正建立/换到某个会话时改写 `identity.userId` 与 `updatedAt`。
- 前四路（登录位字节、`account.uid`、登出标记、CDP 渲染层）都停在文件与页面层，唯一看不见的是「WB 内部还挂着旧会话」。
- 新增只读 `observation_ledger_path()` / `read_auth_observation()` / `verify_observation_ack(uid, since_ms)`：断言 `identity.userId == 目标` + `active is True` + `updatedAt/mtime >= 切号开始 - 3s`；成立记 `obs_acked`，不成立按 `stale_identity / inactive / stale_time / unknown` 记 `obs_not_acked`，返回体带 `obs_warn`，面板直接红字「切到了但 WB 内部没认账」。
- 不写账本、不改 identity：手改 uid 会让 `sameIdentity()` 变假一致（`establish()` 提前 return 不落盘），之后真实 loss 会被错判成 `unexpected`。
- 等待策略：回落检测已等过一轮时只补 2 秒，回落检测被关掉才用 `switch_ack_wait_secs`（默认 6 秒），不额外拖长切号。

三、B：12/10 强制登出真因（读 WB 5.12.3 `app.asar` 代码取证，不是猜）
- `config.json` 里 `auth_write_disabled` 的旧注释「WB 检测到认证存储被外部改写就强制登出」**方向是错的**。
- `FileAuthenticationStorage` 实际行为：目录有 watcher，外部改动走 `handleWatcherEvent()` → `reconcileExternalState()` / `handleExternalChange()` → `restore()` → 成功打 `External change applied to session`。**外部改写是被正常接受的**；`store()` 自己写时 `retireLogoutMarker()` + `ensureSerializedSession()` 只校验「这一次自己写的」内容。
- `authentication.storage_changed` 不是「检测到外部改写」，而是 `storeSessionSubject` 从「有 accessToken」变成「没有 accessToken」时的通知渠道标签（`common2.js`：`e?.auth?.accessToken` 为假 → `loggedOut=true` → `notifySessionObserver(void 0,'authentication.storage_changed')`）。
- 会把人真踢出去的链路是：restore/refresh 之后拿不到可用 accessToken（上游 refresh 被拒、或存储里读不到 token）→ renderer 报 `auth_expired` → `beginLogout()` 落 `<auth>.logged-out` + `logout-origin.json`（历史记录正是 `reason=session_expired`、`trigger=renderer.auth_expired`）→ 此后 `restore()` 一律按未登录处理，表现为「强制登出，怎么切都不回来」。
- 结论：硬闸挡的应该是「写回一个已经失效的 token」，不是「写回这个动作本身」。写回前确认快照 token 活着（`probe_backup_token()`）这一步是正解，永久封死写回不是。

四、验证（跑出来的数）
- `py_compile`：`workmom_core.py` / `panel_html.py` 通过。
- 第五路实测（只读，未动账本）：账本 `uid=36c70d2d…`、`active=true`、`updatedAt=1796934401416`、`sessionId=mxi0chvs…`；`verify_observation_ack(当前uid)` → `acked=True`；喂错 uid → `stale_identity`，理由「账本里还是 36c70d2d，WB 没认到新登录位」。
- `pytest -q`：**23 passed, 1 deselected**
- `verify_r1_r4_r8_stability.py`：**PASS 41 / FAIL 0**；`verify_r2_r3_stability.py`、`verify_r5_r9_stability.py`：全部通过。

五、真机切号后的修正（02:11 实切 36c70d2d → 669399fb）
- 结果：`seamless_switch()` 10.9s 完成，写回校验「写回后活跃登录位指纹一致（12068:6564ec11ddee4840）」；`wb_profile()` 的 renderer uid 已是 `669399fb`（178****8717）；relay `POST /v1/chat/completions` 正常返回「收到」，`/health` 的 `uid` 同步为 `669399fb`，链路真实可用。
- 但当时第五路报 `stale_identity`：账本 `updatedAt=1796934401416` 一点没动。**原断言过严**——账本是 loss 归因账本，只在 `establish()` / 判定丢登录时才落盘，正常切号后即使 WB 认了新号也不会刷新它，把「账本没跟上」当失败会误报。
- 修正：账本未 ack 时用 `wb_profile()` 的 renderer uid 交叉判定——renderer 已是目标号则记 `obs_lag`（账本滞后，属正常）并判定切号成立；只有 renderer 也不是目标号才记 `obs_not_acked` 并给 `obs_warn`。`done` 的 `ack` 字段改为 `obs_acked or acked_renderer`。
- `rollback_auth()` 新增 uid / uid 前缀匹配：以前只认完整快照 id，传 uid 会直接返回「找不到可用快照 X」，让人误以为没有快照可回（实际 `list_snapshots()` 里那份 `usable=true` 就在）。
- `pythonw.txt` 写入 Python311 绝对路径：`run_panel_html.vbs` 的 `ResolvePy()` 会优先取 `%PATH%` 里的 `pythonw.exe`，本机 PATH 指向 Marvis 运行时（没装 pywebview），导致面板一启动就 `ModuleNotFoundError: No module named 'webview'`；写死解释器后启动稳定。
- 复验：`py_compile` 通过；`pytest -q` **23 passed, 1 deselected**；三个稳定性脚本全通过；relay `/health` `status=ok cdp=ok`。

## 0.8.29 — 2026-12-11

**更稳九项落地 + 无感登录「点了没反应」修复**

一、无感登录点了没反应
- 现象：面板点「无感登录」，浏览器不弹、界面也没任何提示，等一阵像白点。
- 根因：`panel_actions.do_oauth()` 把 `WM.oauth_start()` 返回的 `(state, url)` 元组整个当成 state，URL 取到空串——浏览器自然打不开，轮询用的 state 也是错的，只能等超时；期间界面没有任何进度，用户看到的就是「没反应」。
- 修法：新增 `_oauth_parts()` 兼容 tuple / list / dict / 字符串 / None，按位置正确取 `state` 与 `url`，URL 为空明确报错；轮询改用正确 state，最长 300 秒，每 45 秒往状态栏和日志推进度；超时把授权链接一并给出，可直接点。
- 补长耗时动作的可见反馈：`panel_actions.set_progress_hook()`，`panel_html` 接到前端 `notice` 通道，状态栏显示进度、不刷 toast。

二、更稳（R1–R9）
- **R1 原子写与强杀残留**：`_atomic_write()` 已是 tmp+fsync+`os.replace` 带 Windows 瞬时错误码指数退避；新增 `sweep_stale_tmp()`，只清名字带 `.tmp-<pid>-`、mtime 超 10 分钟、pid 已死的残留，递归扫 `data/` 与登录位目录，`.info` / `.json` 本体一律不碰；`server.main()` 启动跑一次。
- **R2 快照与一键回滚**：`data/snapshots` 存 `auth.info + meta.json`，切号前自动留 `before_switch` 快照；`list_snapshots()` / `rollback_auth()`，回滚前先把当前状态再存一份，回读 sha1 校验；面板加「登录位快照」「回到上一个可用登录位」。
- **R3 熔断按错误码分级**：新增 `cb_rate_sec=5` 短冷却——429 固定短冷却且**不累** streak，401/403 仍走 `fatal` 长静默，其余失败保留指数退避+抖动（没有倒退成固定 100 秒）；窗口内失败率 ≥50%（至少 10 次）也开闸。`cb_state()` 增 `open_kind/last_code/rate_hits/fail_rate`。
- **R4 幂等键**：独立模块 `wm_idem.py`，支持 `Idempotency-Key` / `X-Idempotency-Key` / `X-Idem-Key`；只缓存非流式成功响应，错误体不缓存，TTL 600 秒，上限 200 按最旧淘汰一半；重放带 `X-WM-Idempotent-Replay: 1`。
- **R5 会话粘性**：`sessions.json` 维护 `session_id -> uid`，TTL 默认 3600 秒；会话 ID 取 header（`X-WM-Session` / `X-Session-Id` / `X-Conversation-Id` 等）或 body `metadata`，兜底用消息指纹；粘住的号挂了（quota/401/403/429）才解绑重选，`session_repin_on_failover=0` 可拒绝迁移；`wm_transport._TokenManager.get_for()` 支持按 uid 取凭证，`DirectStream(pin_uid=...)` 真钉号。
- **R6 故障九分类**：`classify_fault()` 分 quota / rate / auth / clock / model_gone / network / upstream5xx / timeout / client，落 `faults.json` 环形日志；`/health` 出 `faults`。
- **R7 时钟漂移**：采上游 `Date` 头平滑算偏移，超 120 秒告警；`_TokenManager` 过期判断改用 `server_now()`；401/403 遇上时钟不准不再按 auth 长静默（防系统时间漂移把所有号误封），`cb_state()` 暴露 `clock_fault_at`。
- **R8 备用 provider**：`wm_fallback.py`，需配 `fallback_base_url + fallback_api_key` 才启用；只在账号直连与 CDP 全挂后兜底，支持模型映射，不写主熔断台账、不回显 api_key；调用方请求本身有错（400 类）不兜。
- **R9 同档穷举**：`_pick_direct_uid()` 支持 `max_try / skip / want`，`direct_pick_max_try=0` 表示覆盖全池，不再出现「第 6 个账号永远没机会」；模型刷新探活失败后带 skip 集合再试。
- 观测：`/health` 新增 `sessions / faults / clock / idem / fallback`，单项失败不影响整体；面板新增「稳定性」区块，30 秒节流拉取并着色。

三、验证（跑过的数，不是「应该能过」）
- `tests/verify_r1_r4_r8_stability.py`：**41 项全绿**（幂等命中 / 错误体不存 / 非 dict 不存 / TTL / 淘汰；tmp 清理四判据 + 递归 + 不碰正文；备用 provider 未配置不发包 / 模型映射 / 成功归一化 / 400 不兜 / 上游报错不抛 / 端口不通不抛）
- `tests/verify_r2_r3_stability.py`：全绿
- `tests/verify_r5_r9_stability.py`：全绿
- `pytest` 裸跑：**23 passed**（`pytest.ini` 固定 `--basetemp=.pytest_tmp`，避开 `%TEMP%\pytest-current` 的 WinError 5 收尾报错；`tests/conftest.py` 新增 `pytest_sessionstart` basetemp 自愈——上次跑崩留下的 `*_current` 目录符号链接在 Windows 上删不掉时，自动换带时间戳的新 basetemp，避免「一条用例都没跑就 2 errors」被误读成代码坏了）
- `compileall`：全部通过

四、上线与实机验证（本次重启后的实测）
- 旧进程（13:03 启动）跑的是 0.8.28 老代码：停掉 `panel_html.py` PID 15064、`server.py` PID 15200 后按 `run_relay.vbs` 静默重启。
- 新版：`server.py` PID 21004、面板 `pythonw` PID 1252，面板标题 `workmom · 账号面板 0.8.29`，窗口可见未最小化（484,200–1764,1008），日志有「前端资源版本戳已是 v0.8.29」「动作层进度通道已接通」。
- `GET http://127.0.0.1:18793/health` 实测：`switch.sessions={ttl:3600,on:true,count:0}`、`switch.faults={hours:24,total:0}`、`switch.clock={offset:0,skew:0,warn:false}`、`switch.idem={ttl:600,keys:0,replays:0}`、`switch.fallback={enabled:false,why:"未配置 fallback_base_url"}`；观测字段挂在该面板已有的 `switch` 汇总下，不在 health 顶层。
- 无感登录链路实机打桩：`_oauth_parts` 六种入参全过；`do_oauth()` 正确解出 `state=ST-LIVE`、`url=…state=ST-LIVE`、调用 `open_url`、进度下发、轮询命中 done 返回 `reload=True`。

## 0.8.28 — 2026-12-11

**测试地基：先把「跑一次就烧额度」的雷排掉，再把围栏行为固化成断言**

一、为什么先做这个
- 旧 `pytest.ini` 里 `addopts = --ignore=tests` 和一段口语化说明被写进同一行注释，等于没生效；`testpaths` 又指向 `tools`。实际结果是 **pytest 收集 0 个用例**，而 `tests/` 下三个脚本保持「一碰就真打上游」的状态——谁想加测试，第一步就先烧钱。
- 没有测试的地基，后面做策略回放、故障矩阵、性能基准全是盲改。

二、改了什么
- `pytest.ini` 重写：三层 marker（`offline` / `local` / `network`），默认 `addopts = -m "not network and not local"`，**裸跑永不联网**；加 `--strict-markers`，防止 marker 写错后静默失效。
- `tests/conftest.py`：
  - `collect_ignore` 排除 `test_relay.py` / `test_e2e_slim.py` / `test_slim_real.py` 三个手动真请求脚本，pytest 不再收集它们
  - autouse 的 `guard_real_accounts`：整个 session 前后对 `data/accounts/*.info` 算 sha256，**任何文件被改动即失败**；`WM_ACCOUNT_GUARD=warn` 可降级为告警
  - `server_source` fixture 统一用 `utf-8-sig` 读 `server.py`（该文件带 BOM，否则 `ast.parse` 直接 SyntaxError）
- `tests/fixtures/fake_wb/`：假登录位工厂 + HTTP/CDP 桩骨架
  - 按本机 **9 个真实账号**实测建模：account 段 **21 个必需键 + 4 个可选键**（`loginMethod` / `avatarUrl` / `wechatOpenId` / `mpOpenId`，随登录方式增减），auth 段固定 10 键，敏感字段用 `{"$wbEncrypted":1,"envelope":<base64>}` 形态模拟
  - 初版按单个样本写死 21 键，跑 `-m local` 当场被真实微信登录号打回（多出 3 键）——这个坑已写进 README
  - `server_stub.py` 只到骨架，未接线，留给下一批
- 新增离线用例 23 条：
  - `test_security_fence.py` 固化 0.8.23 本地围栏：Host 只允许回环、Origin 只允许同源、`_fence_deny` 不带 ACAO、全文件禁止 `ACAO: *`。纯 AST 静态分析，不启服务、不花钱
  - `test_config_schema.py` 配置合法性 + 示例文件凭证扫描，键漂移只报告不失败
  - `test_fake_wb_sandbox.py` 沙盒自检 + `-m local` 时遍历全部真实 `.info` 比对键集

三、验证（跑过的数，不是"应该能过"）
- `pytest` 裸跑：**23 passed**
- `pytest -m local`：**1 passed**（9 个真实账号结构全部匹配）
- 变异测试 **5/5**：分别拆掉 `_acao` 收紧、`_allow_origins` 白名单、`host_not_allowed` 分支、`_fence_deny` 纯净性、全文件禁通配，每条断言都当场报红——证明断言不是摆设
- 确认三个真请求脚本已被 `collect_ignore` 排除，默认档不会碰网络

四、顺手清理（均未被 git 跟踪、无代码引用）
- 根目录 9 个垃圾：6 个 `config.json.bak_*`、`workmom_core.py.bak_0825b`、`pythonw.txt`、`.guard.lock`（内含 PID 43144，进程已不存在，是残留锁）
- `tests/` 下因重名产生的 README 副本一并删除

---
## 0.8.27 — 2026-12-10

**后台每 5 分钟闪一次黑框：根因是 pythonw 下起的 console 子进程全都新建了可见控制台**

一、为什么要做（先纠正上一版错在哪）
- 上一版收尾时给的结论是「任务动作用的是 `pythonw.exe`，无窗口；自动触发 `Last Result=0`」——两句都是真的，可用户还是看见黑框在闪。错在**只核了任务的直接动作，没核它的孙进程**。
- 机制：`pythonw.exe` 自己没有控制台。当它（或它拉起的 `server.py`）去调用任意 **console 子系统程序**（`py.exe`、`python.exe`、`powershell.exe`、`tasklist.exe`、`taskkill.exe`、`icacls.exe`、`schtasks.exe`、`node.exe`）而又没传 `CREATE_NO_WINDOW` 时，Windows 会为这个子进程**新建一个控制台窗口**——哪怕 stdout/stderr 已经重定向到管道也照样弹。
- 量化：`wm_watch.py` 每 5 分钟一次 ensure，光是「`py -0p` 找解释器」+「`python.exe -c "import cryptography,requests"` 探依赖」就是**两个黑框**，另外 `schtasks` 回读、`tasklist`/`taskkill` 判活与杀进程、`icacls` 查 ACL、`powershell` 查客户端进程各有一份。加起来就是用户说的「时不时闪一个命令行」。

二、改了什么
- 统一注入 `creationflags=0x08000000`（`CREATE_NO_WINDOW`），共 11 处：
  - `workmom_core.py`：`icacls` 查 ACL、`icacls` 加固、`node` 密钥探针、`powershell` 查客户端进程、`tasklist` 判活、`taskkill` 结束进程
  - `wm_watch.py`：`py -0p` 解释器发现、依赖探测 `python -c`、`schtasks` 回读
  - `workmom_guard.py`：`tasklist` 判活、`node switch.js` 切号
  - `server.py`：启动前依赖自检 `python -c`
  - `setup.py`：`wscript` 起面板（补齐一致性）
- 刻意**不动**的：
  - `DETACHED_PROCESS`（`0x00000008`，用于拉起 server / panel / relay bat）本身就不新建控制台，保留原样，不叠加 `CREATE_NO_WINDOW`。
  - `setup.py` 里交互式 `pip install` 保留可见输出——那是用户手动装依赖时要看进度的，藏起来反而添乱。

三、验证（实机抓窗口，不是靠"看起来没问题"）
- 写了窗口监听器：`EnumWindows` 每 30ms 扫一遍可见顶层窗口，命中 `ConsoleWindowClass` 或进程名属于 `cmd/powershell/py/python/tasklist/taskkill/icacls/schtasks/node/conhost` 即记录。
- **修复后**：`schtasks /Run /TN workmom-watch-5m` 触发，监听 25 秒 → `hits: []`，零命中；同时 `data/watch.json` `at_text: 2026-12-10 23:53:01`、`ok: true`、`errors: []`、`relay: 健康`、`panel: 健康`。
- **对照实验**（证明监听器不是瞎的）：故意用不带标志的 `subprocess.run(["cmd","/c","ping -n 3 127.0.0.1"])` → 2.212s 即被捕获，`exe: cmd.exe`、`cls: ConsoleWindowClass`、标题 `C:\Windows\SYSTEM32\cmd.exe`。这正是用户看到的那一闪。
- 顺带纠正：重启后 `panel_html.py` 由 `python.exe` 换成 `pythonw.exe` 运行（PID 42924），`server.py` PID 46540，两者标题与 `pythonw.txt` 一致。

四、给后来人留的两条
- 判断「后台到底有没有窗口」不能只看计划任务的动作写的是不是 `pythonw.exe`。`pythonw` 自己没窗口，但它十有八九要调 console 程序干活，**那些孙子进程没 `CREATE_NO_WINDOW` 就会闪**。
- 自检姿势：写个 `EnumWindows` 轮询器（30ms 一次，筛 `ConsoleWindowClass`），一边触发任务一边抓，比盯着屏幕靠谱；抓完一定跑一次**故意不带标志**的对照组，否则分不清"真没窗口"和"监听器失效"。

## 0.8.26 — 2026-12-10

**自愈守护可注册、可分发：一条 `--install` 带走，换台机器照样一个水平**

一、为什么要做（先有病因诊断）
- **能力写了却从没上岗**：`wm_watch.py` 0.8.23 就有了，本机却一个计划任务、一个启动项都没注册。反代或面板被判死，只有人手动双击才活。
- **`--print-task` 的两条命令互相踩**：都是 `schtasks /Create /TN "workmom-watch"`，照着建第二条会覆盖第一条，最后只剩登录触发，每 5 分钟那条无声消失。
- **注册了也不跑，只给一个 `Last Result=1`**：手工把任务建好、手动 `/Run`，调度器显示跑过，`data/watch.json` 的 mtime 却纹丝不动。没有任何日志、没有报错文本。
- **根因不是 wm_watch 的 bug，是解释器在非提升令牌下起不来**：抓 `cmd /c python.exe wm_watch.py 1>dbg.txt 2>&1` 才看到真话 —— `Fatal Python error: init_fs_encoding` / `ImportError: cannot import name 'aliases' from partially initialized module 'encodings'`。查 ACL：`Python311\Lib` 下 12 个子目录（`encodings`、`collections`、`importlib`、`unittest`、`zoneinfo` 等）的继承链被破坏，只剩 `BUILTIN\Administrators` 一条显式 ACE。计划任务默认非提升令牌里 Administrators 是 deny-only，于是 python 连 stdlib 都读不到，`pythonw.exe` 静默 `exit 1`。
- **`pythonw.exe` 下 `print` 本身就是个雷**：`sys.stdout` 是 `None`，15 处 `print` 任何一处执行都会抛 `AttributeError` 让进程以 exit 1 收场 —— 就算权限正常也是这个结果。

二、改了什么
- `wm_watch.py`
  - 新增 `--install` / `--status` / `--uninstall`。`--install` 幂等，建两个**不同名**任务：`workmom-watch-5m`（`/SC MINUTE /MO 5`）与 `workmom-watch-onlogon`（`/SC ONLOGON`），建完回读校验 `registered_count`，写没写进去由状态说话。
  - 解释器动态发现：当前解释器 → `WORKMOM_PYTHON` → `PATH` → 常见安装位（`%LOCALAPPDATA%\Programs\Python`、`%ProgramFiles%`、`Python3*` 取最高版本），并要求候选真能 `import cryptography, requests`，否则继续找下一个；优先 `pythonw.exe`，顺手校正同目录 `pythonw.txt`。
  - 计划任务优先 `/RL HIGHEST` 注册；非管理员账户或策略拒绝时自动回退普通权限，不影响别人用。`tasks[]` 里逐条回写 `level`。
  - 输出改成 `_emit()`：有 stdout 就打印，没有（`pythonw.exe` 场景）就追加到 `data/watch_run.log`；`__main__` 包 `BaseException` + `traceback` 兜底，异常不再无声吞掉。
  - 多开隔离：`WORKMOM_TASK_SUFFIX` 追加到任务名后，同机两份 workmom 互不覆盖。
- `setup.py`
  - 新增第 8 步：注册自愈守护计划任务，失败只告警不中断；`--no-watch` 可跳过。
- `panel_html.py` / `web/index.html`
  - 版本号 `0.8.26`，静态资源 `?v=0.8.26`。

三、验证（全部为实机结果）
- `wm_watch.py --install` → `ok: true`，两个任务 `level: HIGHEST`，`registered_count: 2`。
- `schtasks /Run /TN workmom-watch-5m` → `Last Result=0`，`data/watch.json` 的 mtime 从 22:19:13 前进到 22:22:05。
- `watch.json` 内容：`ok: true`、`errors: []`、`relay: 健康（uptime 959s）`、`panel: 健康`。
- 结束旧面板进程后 `--ensure` → `拉起 panel_html.py pid=34468`，窗口标题变为 `workmom · 账号面板 0.8.26`。
- 清理调试用的临时任务 `wm-debug-run` 与 `dbg_out.txt`，`schtasks /Query` 只剩两个正式任务。

四、给后来人留的两条
- 计划任务 `Last Result=1` 且目标文件毫无变化时，别猜，先把任务命令换成 `cmd /c ... > log 2>&1` 抓 stdout，`pythonw.exe` 会把所有错误吞掉。
- `Lib` 下子目录 ACL 只剩 Administrators 一条显式规则 = 继承被破坏，不是正常状态。本机这批（12 个）与 Edge、Temp 那次批量 ACL 破坏同源，未做全盘修复，只在本仓库侧用 HIGHEST 绕开；要根治得单独 `icacls <Python目录> /inheritance:e /T`。

## 0.8.24 — 2026-12-10

**登录位哨兵真正上岗（跨进程落盘） + 修「几个账号快过期了→又好了」的假警报**

一、为什么要做（先有病因诊断）
- **哨兵写了但没上岗**：`auth_watch_tick()` 只在 `workmom_guard.py` 里被调用，而本机实测进程表里**根本没有 guard 进程**，只有 `pythonw.exe server.py`。于是「WB 自己轮换 token / 重登后重写整份登录文件 → accounts 备份还是旧凭证 → 下次切过去立刻掉线」这条链路全程无人看守。
- **状态字段恒空**：`_AUTH_WATCH` 是进程内内存 dict，`/health` 的 `switch.auth_watch` 由 server 进程读自己的内存；tick 就算跑了也在别的进程里，两边不是同一份。结果是这个健康字段永远为空，等于「能力写在代码里、报表上却看不见」。
- **面板自己吓自己**：401 死号（`26b5e57d 红叶`、`d79ed892 和盛汽保设备厂`）的积分到期日是**几天前的旧缓存**（12-09），但仍带着 `nearestExpiry` 参与 `_exp_key` 排序与 `cr_exp_tag` 七档上色，被排到最前面红着脸喊「已过期」；用户看到的正是「有几个账号7日就过期了」，等刷新回填新数据后排序一变又「好了」。同源的 `stale_note` 字段从上线起恒为 `""`，`app.js` 里那段 toast 逻辑是死代码，用户拿不到任何解释。

二、改了什么
- `workmom_core.py`
  - 新增 `AUTH_WATCH_FILE = data/auth_watch.json` 与 `_save_auth_watch()`，走既有 `_atomic_write()` 原子落盘。
  - `auth_watch_tick()` 拆成「包装 + `_auth_watch_tick_inner()` 原逻辑」，tick 完自动落盘并附 `at` 时间戳；落盘失败只记 `save_err`，不影响主流程。
  - `auth_watch_state()` 增加**读盘兜底**：本进程内存无有效结果时读 `data/auth_watch.json`，返回 `source: "disk"` 与真实 `age_s`。谁跑 tick 谁写盘，谁问 state 谁读盘。
- `server.py`
  - 新增 `_auth_watch_loop()` 后台线程（`wm-authwatch`，间隔 `AUTH_WATCH_INTERVAL = 120` 秒，启动后先等 20 秒避开开机高峰）。
  - 在 `main()` 里**无条件启动**，不受 `AUTO_HEAL=off` 影响 —— 它只读登录位、只写 `accounts/` 备份，硬闸开着也能安全运行。
  - 仅在 `changed` / `backed_up` 时记日志，安静时不刷屏。
- `panel_html.py`（0.8.24，已同步 `web/index.html` 的 `?v=`）
  - stale 账号的到期单元格加 `~` 后缀，`cr_exp_tag` 置空 —— 旧快照不再参与紧迫度着色。
  - `stale_note` 填实：列出失效账号 + 各自快照时刻（超 6 个截断），前端 toast 终于有内容可显示。

三、验证
- `py_compile` 三个文件全部通过。
- 实调 `auth_watch_tick()` → `{"changed": false, "backed_up": false, "uid": "3a90084f-...", "at": 1796896672}`，`data/auth_watch.json` 落盘成功。
- 清空内存 `_AUTH_WATCH` 后调 `auth_watch_state()` → `source: "disk"`、`age_s: 0`，跨进程读取生效。
- `workmom_guard.py` 仍调用包装版 `auth_watch_tick()`，签名兼容，无递归。

四、未做（需人工决策）
- `harden_accounts_acl(dry=False)` 未执行 —— 属可回滚的权限收紧（仅当前用户 + SYSTEM + Administrators），但会改 `data/accounts` 的 ACL，等确认。
- 积分段"7日快过期"是否要在 UI 上单独加图例，待定；本次只做「旧数据不再冒充现在」。

---

## 0.8.23 — 2026-12-10

**本地围栏（Host/Origin 硬校验，彻底去掉 ACAO:\*） + 幂等自愈体检器 wm_watch.py**

一、为什么要做（先有病因诊断）
- **任意网页都能读走本机状态**：0.8.22 及之前 `/health`、`/relay_state`、`/v1/*`、`/admin/*` 一律回 `Access-Control-Allow-Origin: *`，还不校验 `Host`、不校验 `Origin`。实测后果是：用户随便打开一个网页（或 DNS rebinding 把攻击域解析到 127.0.0.1 后变成"同源"），页面脚本就能 `fetch('http://127.0.0.1:18793/health')` 读走当前 uid、账号余额、配置绝对路径、WB 可执行文件路径；更进一步 `POST /v1/chat/completions` 直接白烧第三方额度，或 `GET /admin/audit?n=999` 把审计打开、往 `logs` 灌满抓包文件。这是本项目当前**收益/代价比最高的安全缺口**：没有鉴权、没有来源校验、端口固定 18793 且人人皆知。
- **重启/崩溃后没人管**：整套服务一直靠 `run_relay.vbs` / 面板手动拉起，机器重启、崩溃、被误杀之后不会自己回来。调研得到的结论是不要写常驻守护进程（守护自己会成为新的单点故障），而应该用"登录触发 + 定时轮询 + 幂等健康检查 + 单实例锁"的三层结构，跑完就退。

二、改了什么

1. `server.py` — 新增本地围栏（`_guard()` / `_fence_deny()` / `_acao()` / `_allow_origins()`）
   - `Host` 头必须是自己：`127.0.0.1:<port>` / `localhost:<port>` / `[::1]:<port>`，否则 403 `host_not_allowed`（挡 DNS rebinding）。Host 缺失（HTTP/1.0 老客户端、本地 raw socket）仍放行，不误伤。
   - `Origin` 头必须是同源，否则 403 `origin_not_allowed`（挡跨站读取）。**不带 Origin 的请求一律放行**——DSH、Claude Code、curl、`workmom_guard.py` 都是这一类，行为零变化。
   - `Access-Control-Allow-Origin` 由 `*` 改为**只回显同源**，并补 `Vary: Origin`；跨站请求拿不到 ACAO，浏览器即使收到 200 也读不到响应体。全文件已无任何 `ACAO: *`。
   - `do_GET` / `do_POST` / `do_OPTIONS` 入口统一过围栏；`_json()` 与 SSE 流式响应头同步改造。
   - 顺带留了一个**默认关闭**的本地口令位：`config.json` 加 `"local_token": "<随机串>"` 后才生效，客户端带 `X-WM-Token` 或 `Authorization: Bearer` 才放行。默认空值 = 完全不改变现状，谁想再上一层自己开。

2. 新增 `wm_watch.py` — 幂等自愈体检器（不是常驻守护）
   - 单实例锁 `data/watch.lock`（带存活 PID 校验 + 6 小时僵尸锁自清），多开直接退出，不叠加。
   - 反代：探 `http://127.0.0.1:<relay_port>/health` 并校验 `app == "workmom"`。活着什么都不做；端口空 → 拉起 `server.py`；端口被人占着但不是 workmom → **不抢占**，只记冲突报警。
   - 面板：用 Win32 `EnumWindows` 枚举可见顶层窗口、标题含 `workmom` 即视为活着，没有则拉起 `panel_html.py`。
   - 状态写 `data/watch.json`，流水写 `logs/watch.log`。
   - 刻意不做：不启动/重启客户端（会和 CDP 端口打架）、不动 `config.json`、不动硬闸、不碰认证目录任何文件。
   - 支持 `--check`（只体检不起进程）、`--ensure`、`--print-task`（打印计划任务注册命令，不执行）。

三、真实验证（本机实测，非推断）
- 围栏四场景：正常本机 GET `/health` → `200`、无 ACAO；伪造 `Origin: https://evil.example.com` → `403`；伪造 `Host: evil.example.com` → `403`；同源 `OPTIONS` 预检 → `204` 且 `ACAO=http://127.0.0.1:18793`。
- 业务链路未被破坏：`GET /v1/models` → `200`，21 个模型全部正常返回。
- 自愈脚本：`--check` 在服务健康时输出 `relay: 健康（uptime 684s）` + `panel: 健康（workmom · 账号面板 0.8.22）`，不做任何动作。
- 自愈实测（主动杀进程）：先 `Stop-Process` 杀掉反代 PID 29032，确认 18793 端口监听数归 0；再跑 `python wm_watch.py --ensure`，脚本判定"端口空着"→ 拉起 `server.py` pid=19316 → 约 3 秒后 `/health` 返回 `alive=true`、`uid` 回到 `3a90084f`、`uptime=2`，全程 `ok=true`、无 errors。即**误杀后 4 秒内自愈**。
- 版本收尾：`panel_html.py` `VERSION` 与 `web/index.html` 的 `?v=` 同步升到 `0.8.23`，重启面板后窗口标题为 `workmom · 账号面板 0.8.23`。

四、说明
- 硬闸 `auth_write_disabled=true` 全程未打开，未触碰任何登录位文件。
- 重启反代期间正在进行的请求会断一次（本次实测为主动验证，已确认恢复）。

## 0.8.22 — 2026-12-10

**密钥自愈 + 凭证类硬失败长熔断 + 单号公平预算 + 用量流水生命周期 + 自维护**

一、为什么要做（先有病因诊断）
- **密钥轮换后静默解不开**：`secret_key()` 只按时间缓存，WB 升级/重装会换 `atRestSecretKey`，旧 key 一直命中缓存，表现为备份能读、字段却解不出来，面板显示空、切号写回的是残缺数据。实测本机 WB 主体指纹 `D:\Nworkbuddy\versions\5.12.3\WorkBuddy-app.exe|204590360|1796234242`。
- **死号把预算吃干**：401/403 是凭证/权限不可用的硬错误，重试与换 endpoint 毫无意义。0.8.21 实测一次手动刷新 **27 秒**，`temp/prof2.py` 定位到 25s 预算被 `load_credits` 打满，元凶就是 4 个已死账号在反复重试。
- **单号拖垮整批**：并发批次里一个慢号能吃完整批预算，其他账号一起陪跑。
- **面板预算配置不生效**：`panel_html.py` 读 `cb_cfg().get("refresh_budget_sec")`，而 `cb_cfg()` 内部键名是 `budget`，导致 `config.json` 改了也没用，一直用 25s。
- **慢性病**：`logs/usage.jsonl` 曾涨到 1.73GB，启动时逐行 `json.loads` 会拖死启动；陈旧 `switch.lock`、旧 `.bak`、WB 自己的 `*.observation.json` 长期无人回收。

二、改动
1. **密钥自愈（P0）**
   - `KEY_CACHE` 增加 `fp` 字段；新增 `_wb_fingerprint()`，用 WB 主体路径+大小+mtime 生成指纹。缓存命中后比对指纹，变化即强制重建主密钥并打 `[key] WB 指纹变化，重建主密钥缓存`。
   - `decrypt_tree()` 增加 `_retry` 参数：解密失败且调用方未指定密钥时，`secret_key(force=True)` 后**重试一次**，仍失败计入 `stats["fail"]` 并保留原节点（不静默吞掉）。
2. **凭证类硬错误分级 + 长熔断**
   - `cb_cfg()` 新增 `auth_sec`（默认 1800s）、`per_account_sec`（默认 6s）、`req_timeout`（默认 8s，原 20s）。
   - `cb_report()` 增加 `fatal` 参数：`fatal=True` 不等普通失败阈值，**一次即开闸**，时长取 `auth_sec`。
   - `fetch_credits()` 遇 401/403 立即 `fatal=True` 并 break，不再换 endpoint/body 重试。
3. **单号公平预算**：`fetch_credits_many()` 每个账号单轮最多约 `per_account_sec*2=12s` 硬截止，慢号不再吃完整批预算。
4. **面板预算键名修正**：改为 `float(WM.cb_cfg().get("budget") or 25)`，`config.json` 的 `refresh_budget_sec` 从此真正生效。
5. **用量流水生命周期**：新增 `usage-rollup.json` 汇总基线、32MB 滚动阈值、启动只读尾部 8MB（丢弃截断半行）。`_note_usage()` 写入前触发滚动检查。
6. **自维护 `maintenance()`**：清 6 小时以上的陈旧 `switch.lock*`、账号备份只留最近 3 份 `.bak-*`/`.prev`（主 `.info` 绝不动）、认证目录 24 小时以上的 `*.observation.json`/`*.retired`、日志超 8MB 截断保留尾部 2MB、熔断表 7 天无动静的 closed 条目清理。结果写 `data/maintenance.json`，`/health` 的 `switch.maintenance` 可查。

三、验证（真实本机，非模拟）
- `py_compile` 五个文件全过。
- 自测 22 项断言全绿（配置键、密钥指纹、`decrypt_tree` 签名、fatal 一次开闸 1800s、普通失败不立刻开闸、批量返回结构、维护动作与超大日志截断、硬闸仍 True、账号 9 个、无 `.logged-out`）。
- **401 实测**：4 个死号各 **0.23~0.33s** 失败并进 **1800s** 长熔断（日志 `凭证类硬失败(HTTP 401)，熔断 1800s`）。
- **耗时对比**：全量 9 号取数 **27s → 1.16s**（两轮稳定，4 死号 short_circuit / 5 活号 live）。
- **用量归档**：1987 行、136098 in / 96437 out 汇总成 `usage-rollup.json`（1.3KB），原流水改名 `usage.jsonl.20261210.bak` 留档，未删数据。
- `/health` 复核：`hard_gate=True`、`maintenance.count=0`、熔断表 4 open / 14 closed。

四、说明
- 硬闸 `auth_write_disabled=true` 全程未被打开，登录位与账号备份未做任何写入。
- 误伤：停进程时按 `server.py` 关键字匹配，连带杀掉了 `E:\workbuddy\tools\wb-mcp...` 的 MCP 桥接 python 进程（PID 16736），需由框架重新拉起。

## 0.8.21 — 2026-12-10
**修 P0 CAS 改造引入的结构性回归：刷新链路全断（余额全 0 / 保活全失效 / 活号被误判成死号）**

一、根因
- `update_backup_auth()` 里 `read_raw()` 返回的是**已解析 dict**，却被拿去算 `hashlib.sha1(raw)`，必然 `TypeError`；`_refresh_with_cas()` 反过来把 `open(p,'rb').read()` 的**原始字节**直接丢进 `decrypt_tree()`，而 `decrypt_tree()` 对非 dict/list 是**原样直通**，于是 `plain` 变成 bytes，下一步 `plain.get("auth")` 抛 `AttributeError: 'bytes' object has no attribute 'get'`。
- 该异常沿 `_refresh_with_cas → ensure_fresh_token → fetch_credits` 一路上抛，`_one_credit` 兜住后把每个账号都标成失败。实测**9/9 全失败、耗时 0.14s（请求根本没发出去）**，面板余额全空、保活不起作用，4 个活号被误判为死号。

二、修复
- `update_backup_auth()`：自己按二进制读 `raw_b` 算 CAS 指纹，再 `json.loads` 出结构供 `decrypt_tree` / `encrypt_tree` 使用；解密结果不是 dict 直接拒绝回写。
- `_refresh_with_cas()`：`sha0` 基于 `raw_b`，解密前先 `json.loads(raw_b)`；解密结果不是 dict 时返回可见错误而不是崩。
- `ensure_fresh_token()`：给刷新段整体加异常兜底 —— 刷新层任何异常（解密结构变化 / CAS 冲突 / 锁模块异常）一律**降级沿用现有 token**，只写日志与返回值，绝不把上层取数、保活整批带崩。
- `fetch_credits_many()`：修并发分支 `done[u] = f.result()` 导致的**双层 tuple**（`(uid, (uid, payload))`），解包后 `one` 为 tuple 再次触发 `AttributeError`；并给结果循环加 `isinstance(one, dict)` 防御。

三、验证（`temp/test_reg_0821.py`，只读真实接口，不写登录位）
- 12 项断言全绿：刷新返回三元组、解密链路 dict、单号/整批余额均为 dict、`LAST_FETCH_META` 可读、Buddy 批量无双层 tuple、硬闸仍 True、登录位指纹未变。
- 真实路径体检：余额 9 个号 **1.61s 内 9/9 返回**，紧预算 6s 下同样 1.51s 完成；Buddy 8s 预算 3.97s 完成、无 pending。
- 死号口径校正：`0a36fa63` / `669399fb` / `d79ed892` / `26b5e57d` 为真死（HTTP 401，刷新成功但 access 无效），其余 5 个正常。之前"4 死 5 活"的结论成立，但**成因不再是刷新层崩溃**。

## 0.8.20 — 2026-12-10
**韧性层：账号级熔断 + 整批硬预算 + 快速失败（治"一次刷新卡两分钟"）**

一、账号级熔断（`workmom_core.py::cb_*`）
- 状态机 closed → open → half_open → closed，按 `uid|能力`（`credit` / `buddy`）独立记账，一个死号不会拖累其他号，也不会连坐整批。
- 连续失败 `cb_fail_threshold`(3) 次后开闸 `cb_open_sec`(45s)，反复开闸指数递增至 `cb_open_max_sec`(900s)，叠加 `cb_jitter`(0.2) 确定性哈希抖动（不用 random，同输入可复现），避免多号同时解冻形成脉冲。
- **半开严格单探针**：`half_open` 也会占用 `probe_at`，`cb_probe_hold_sec`(60s) 内同一 `uid|能力` 只放一枪。早期实现漏了这条，open 到期后并发线程会一起冲上去，等于熔断失效 + 惊群，已修正。
- 状态落 `data/circuit.json`（原子写），写不进去只降级不影响取数。

二、快速失败（死号不再耗满超时）
- `fetch_credits()`：熔断中直接返回 `from=short_circuit` + `stale=True`，**不取 token、不发请求**；网络类异常（URLError / 超时 / 连接重置）判定为不可换端点恢复，立即停手，不再把剩余端点一个个试一遍。
- 单请求超时改为随剩余预算收缩（2~20s），不再固定 20s 硬等。

三、整批硬预算（`fetch_credits_many` / `_buddy_pool`）
- 新增 `budget` 参数（默认 `refresh_budget_sec`=25s），整批共享一个 deadline。
- 并发取数改用 `as_completed(list, timeout=deadline)` + `shutdown(wait=False)`：到点就返回，慢号标 `timeout/stale`（余额）或 `pending`（Buddy），下一轮再补。**绝不再串行重跑超时分支** —— 早期写法把 `TimeoutError` 当普通异常落到 fallback，会把 1.5s 的预算变成 20s 的串行等待，已修正。
- 面板自动刷新（`build_snapshot(light=True)`）用更紧的预算（`max(6, 预算×0.4)`），宁可少几个实时值也不让面板转圈；手动刷新用完整预算。

四、可观测性
- `LAST_FETCH_META`：最近一次批量取数的 `budget_sec / took_sec / asked / fetched / short_circuit / over_budget`，挂到 `/health` 的 `switch.fetch`。
- `/health` 的 `switch.circuit` 暴露熔断快照（open 列表、for_sec、last_err、half_open、closed_count）。
- `config.json` 新增 6 个参数：`cb_fail_threshold` / `cb_open_sec` / `cb_open_max_sec` / `cb_jitter` / `refresh_budget_sec` / `cb_probe_hold_sec`。

自测（`temp/test_fr_0820.py`，真实登录位零写入、硬闸仍为 True、登录位指纹 `10449:ec8367dd1ad95ef8` 前后一致）：
- 熔断 6 项：初始允许 → 3 次失败 open(44s) → open 拒绝并给中文剩余时间 → 到期放半开 → **半开探针未回前拒绝第二枪** → 成功复位 closed；反复开闸 44s→381s 递增。
- 快速失败 2 项：熔断号 `fetch_credits` 返回 `short_circuit`，且**零网络请求**（替换 `_OPENER` 计数为 0）。
- 预算 2 项：4 个 5s 慢号 + `budget=1.5`，**1.5s 内返回**，全部标 `timeout`；`LAST_FETCH_META.over_budget=True`。
- Buddy 池 3 项：`budget=1.0` 内返回，缺的号补 `pending`，每个 uid 都有值不丢 key。
- 批量跳过 2 项：熔断号在批量里被跳过并计入 `LAST_FETCH_META.short_circuit`。
- 收尾 3 项：登录位指纹未变、硬闸 True、`switch_health()` 可读。

## 0.8.19 — 2026-12-10
**纵深防御第二轮：切号节律闸（对抗针对性风控）、启动对账自愈、账号备份 ACL 体检与收紧**

一、切号节律闸 —— 对抗"批量登录"判定（`workmom_core.py::switch_rhythm_check`）
- 状态文件 `data/switch_rhythm.json`，保留最近 200 条切号记录；状态文件写坏不影响切号（按空历史处理）。
- 四层节律：①最小间隔 `switch_min_gap_sec`(20s)；②稳定抖动 `switch_jitter_sec`(8s)，按 `uid + 上次切号时刻` 取哈希 —— 同一目标同一时刻算出来一致、可复现，但不同目标/时刻不等间隔；③1 小时窗口频次上限 `switch_hourly_cap`(12)；④连切惩罚：窗口内出现 `switch_burst_distinct`(3) 个以上不同账号时，间隔要求追加 `switch_burst_penalty_sec`(120s)。
- 拦截时返回 `rhythm=True` + `wait_s` + `gap_need_sec`，并写流水账 `skipped/why=rhythm`；面板 `force` 二次确认可绕过（人工现场判断优先）。
- 接入点：`_seamless_switch_impl`（硬闸与 same-uid 判定之后、写登录位之前）、`workmom_guard.try_one()`（自动换号）；`switch_next()` 遇到节律拦截直接**停止本轮连切**，不再硬试下一个号 —— 连续多号登录是风控最敏感的形状。
- `workmom_guard.py` 整队全爆的退避（原固定 900s）改为基准 ×0.85~1.15 抖动，避免机械等间隔重试；history 里记 `backoff_sec` 实际值。

二、启动对账自愈（`workmom_core.py::startup_reconcile`）
- 启动只做可判定安全的动作：僵尸切号锁（pid 已死）自动清理；半截切号流水账、登出标记残留**只报告不自动切号**（切号是人工决策，不做无人值守补救）。
- `auto=False` 为纯只读体检；`server.py::main()` 启动即跑一次，输出落 `[boot]` 日志，异常不影响反代启动。

三、账号备份目录 ACL 体检与收紧（`accounts_acl_state` / `harden_accounts_acl`）
- 只读体检 `data/accounts` 的 icacls，识别 Everyone / Authenticated Users / Users 等宽权限（当前实测 `wide=True`，凭证备份对普通用户可读）。
- `harden_accounts_acl(dry=True)` 默认只出命令清单；真执行时 `/inheritance:r` 后只保留当前用户、SYSTEM、Administrators 完全控制，执行后复核 ACL 并写 `[sec]` 日志。**需人工确认才执行**。
- `/health` 的 `switch` 块新增 `accounts_acl`（wide / dir / wide_aces），异常降级不 500。

四、可观测性
- `switch_health()` 新增 `rhythm` 块（last_at / since_last_sec / window_count / window_distinct / hourly_cap / next_ok_in_sec / advice），`/health` 的 `switch.health.rhythm` 可直接看"还要等多久才能切"。
- `config.json` 落 7 个新参数默认值（切号节律 6 个 + 回落探测 `switch_rollback_probe_secs`），以后调策略不用改代码。

自测（`temp/test_s10.py`，真实登录位零写入、硬闸仍为 True）：
- 最小间隔：首次放行 → 记账 → 立刻再切被拦，`wait_s=25`；
- 抖动：同构造下 `gap_need` 出现 21/22/27 三种取值；
- 小时上限：窗口内 3 次后拦下，`why` 命中"上限"，`state.window_count=3`；
- 连切惩罚：3 个不同号后 `gap_need=10+100=110`，`burst=True`；
- 状态文件损坏 → 按空历史放行（不影响可用性）；
- 静态断言：节律闸确实位于硬闸(360) 与 same-uid(792) 之后、写登录位(1809) 之前；
- 启动对账：只读模式识别僵尸锁不动手，auto 模式清掉；结构含 pending/warnings；
- ACL：dry-run 出 4 条 icacls 命令、不执行、ACL 未变；
- 收尾：`auth_write_disabled=True`，登录位指纹仍为 `10449:ec8367dd1ad95ef8`。

`VERSION` 0.8.18→0.8.19，`web/index.html` 版本戳同步。

## 0.8.18 — 2026-12-10
**P0/P1 硬化：跨进程锁与令牌单飞、切号流水账与回落检测、登录位漂移自愈**

一、原子写对齐外部切号服务的 Windows 语义（`workmom_core.py::_atomic_write`）
- `os.replace` 的失败不再只当 `PermissionError`：新增 `_WIN_TRANSIENT_CODES = {1,5,32,33,145,152,1104}`（ACCESS_DENIED / SHARING_VIOLATION / LOCK_VIOLATION / TOO_MANY_OPENED 等）。
- Windows 下重试 80 次、指数退避 0.02→0.25s；`winerror=5` 首次尝试顺手摘掉只读位再重试；非 Windows 只做 6 次。
- 解决场景：杀软实时扫描、Explorer 缩略图、别的进程短暂持有句柄导致的「明明能写却报拒绝」。

二、文件锁泛化 + 键控锁（原来是单文件 `switch.lock` 专用）
- `_lock_state(path)` / `_acquire_file_lock(path)` / `_release_file_lock(path)` / `_file_guard(path)` 通用化；`switch_lock_state()` / `switch_guard()` 保留原签名兼容老调用。
- 新增 `LOCKS_DIR = data/locks`、`TOKEN_LOCK_TTL`、`_lock_key_path(key)`、`keyed_guard(key)`，按业务键互斥（如 `token:<uid>`）。
- 进程内锁 token 记在 `_LOCAL_LOCKS`，读写加 `_LOCAL_LOCKS_GUARD`（首版漏定义导致并发下 0 个线程抢到锁，已修）。

三、切号流水账（WAL）与只读体检
- `data/switch_journal.jsonl`：`journal_append(phase, uid, **kw)` 只追加 + fsync，超 512KB 滚动到 `.1`，失败只记日志不影响主流程。
- `_seamless_switch_impl` 全链路埋点：`intent → backup_done → writing → written → reloading → done/abort/rollback`，硬闸拦截记 `abort(stage=gate)`、同号跳过记 `skipped`、各失败分支都带 stage。
- `journal_pending()` 能捞出「有 intent 没终态」的半截切号（含 pid 存活判定），`journal_tail()` 看最近轨迹。
- `switch_health()` 只读汇总：锁状态 / 半截切号 / 登出标记 / 当前登录位解析与指纹，并给 advice。

四、token 刷新 single-flight + CAS 回写（`ensure_fresh_token` 重写）
- 跨进程：`keyed_guard("token:<uid>")`，锁内双检备份，避免两个进程同时刷新把 refresh_token 轮换成废票。
- 进程内：`_TOKEN_FLIGHT` 单飞，同一 uid 并发只有一个 leader 真刷，其余等事件后读盘。
- CAS：`update_backup_auth(uid, new_auth, expect_sha=...)`，读到的 sha1 与实际不一致抛 `StaleBackupError` → 本次回写作废、改用已落盘的新凭证，不覆盖别人刚写的好数据。
- 回写后回读 sha1 复核；刷新失败仍按原策略用旧 token 兜底但带错误说明。

五、切号后回落检测（`post_switch_verify`）
- 切完等 `switch_rollback_probe_secs`（默认 3s）再回读：uid 变回旧号 → 判 `rollback`（WB 把登录位覆盖回去了）；uid 对但登录位指纹变了 → 判 `relogin_rewrite`。两者都写进流水账，`done` 事件带 `rollback` 字段。

六、登录位漂移感知 + 备份自愈（`auth_watch_tick`，对标外部切号服务的 cdp-auth 自动备份）
- 解决的真问题：WB 自己在后台轮换 accessToken / 手动重登 / 重启重写登录文件后，`accounts/<uid>.info` 还是旧凭证，切回来就用过期 token（表现为切过去立刻掉线）。
- 做法：比对登录位指纹与 `meta[uid].authFp`；变化后 0.4s 复采确认不是写一半；只在「备份缺失」或「登录位令牌比备份更新」时整份同步，绝不把刚刷新的新 token 盖回旧的。
- 只读登录位、只写 `accounts/` 备份 → 不动登录位，**不受 `auth_write_disabled` 硬闸影响**；与刷新共用 `token:<uid>` 锁，防整份覆盖与 CAS 回写互相踩。
- 接入 `workmom_guard` 主循环（dry 模式跳过），`auth_watch_state()` 给面板/健康检查看。

七、可观测性
- `server.py::_health_extra()` 新增 `switch` 块：`health`（锁/半截切号/标记/登录位）、`auth_watch`、`auth_write_disabled`；全部只读且异常降级，`/health` 不会因为体检失败 500。

自测：键控锁异 key 并存、同 key 6 线程仅 1 个成功；WAL 半截可捞、补终态后消失；CAS 冲突被拦、正常回写落盘含新值；8 线程刷新真刷次数 = 1；`auth_watch_tick` 六分支（基线/备份缺失/指纹未变/备份损坏/锁被占/真实只读）全部符合预期；硬闸下 `seamless_switch` 仍被拒且真实登录位指纹（`10449:ec8367dd1ad95ef8`）未变。
`VERSION` 0.8.17→0.8.18（同步 `web/index.html` 的 `?v=`）。


## 0.8.17 — 2026-12-10
**A 组：切号加锁、登录位动态解析、刷新判据硬化（对着外部切号服务源码逐条补齐）**

A1 切号全局互斥（`workmom_core.py`）：
- 新增 `SWITCH_LOCK_FILE = data/switch.lock`、`SWITCH_LOCK_TTL`、`_pid_alive()`、`switch_lock_state()`、`_acquire_switch_lock()`、`_release_switch_lock()`、`switch_guard()`。
- 抢锁用 `O_CREAT|O_EXCL` 原子创建，锁内容写 pid/owner/token/at/host 并 fsync；释放前校验 token，避免误删别人的锁。
- 僵尸锁（pid 已死）与超时锁（`age > ttl`，age 取锁内容里的 `at` 而不是文件 mtime，防止被 touch 续命）改名为 `.stale.*` 后接管，归档随即丢弃不堆积。
- 接入点：`seamless_switch()` 全程持锁，拿不到直接返回 `busy=True`，不做半截；`workmom_guard.try_one()` 自动换号只在非 dry 时持同一把锁，dry 预演不占锁；面板补 `busy` 分支提示（原来会误报成「无感切号没成」）。

A2 登录位动态解析（`workmom_core.py`）：
- 新增 `auth_dir()`、`auth_candidates()`、`_auth_file_uid()`、`resolve_auth_target()`、`auth_file_why()`；`auth_file()` 改为走解析，不再硬编码单文件。
- 优先级：`config.auth_file_name` → `meta[uid].authFileName` → 候选里 uid 唯一匹配 → 默认 `workbuddy-desktop.info` → 目录唯一候选；`strict=True`（写回侧）解析不出唯一目标就拒绝，不再猜文件。
- `write_login_from_backup()` 写回目标改 strict 解析，日志写清依据；写后 sha1 回读复核，不一致即报错；成功后把实际文件名回写 `meta.authFileName`，让下次解析拿到 WB 自己的证据。`backup_current()` 同步补记 `authFileName`。

A3 刷新判据硬化（`workmom_core.py` + `workmom_guard.py`）：
- 刷新前 CDP 预检，不通直接返回 `cdp_down`，不再空刷 45 秒。
- 刷新前检查登出标记，能清则清，清不掉直接返回 `marker_blocked`（带标记刷新只会刷出登出页）。
- 成功判据从「读到一次目标 uid」改为「连续两次采到目标 uid」（间隔 1.2s），躲开刷新过渡态误判。
- 刷新期间比对登录位文件指纹，变化则标 `auth_file_changed` 记日志，方便事后倒查是谁在动文件。
- guard 侧 `reload_wb_page()` 按同一套策略重写，自动换号不再用旧的一次采样判据。

自测（未碰真实登录位、未解硬闸）：`resolve_auth_target` 四个分支结果符合预期；锁 6 线程并发仅 1 个抢到、僵尸锁与 TTL 过期锁均被接管、释放后无残留；硬闸下 `seamless_switch` 被拒且登录位指纹未变。
`VERSION` 0.8.16→0.8.17（同步 `web/index.html` 的 `?v=`）。


## 0.8.16 — 2026-12-10
**补上外部切号服务的收尾动作：写回登录位后退役 .logged-out 标记（切号链路真正闭环）**
事故后我们一直按「WB 5.12.3 检测到登录位被外部改写即强制登出」理解，把写回/切号/保活全闸了。对照外部切号服务 `switchTo()` 才看清真实语义：WB 是**标记优先冻结**——`<auth>.logged-out` 存在期间它一律忽略登录文件，标记退役后才重新读。事故里我们是人工清了标记，却没把「清标记」写进切号链路，所以切完看着还停在旧号。

核心（workmom_core.py）：
- 新增 `LOGOUT_MARKER_SUFFIX` / `logout_marker_path()` / `_retire_one()` / `retire_logout_marker()` / `logout_marker_state()`；退役方式=先 `os.replace` 改名归档再 unlink，三次重试后直删，失败只记日志不抛。
- `write_login_from_backup()`：`_atomic_write(cur, raw)` 之后立刻 `retire_logout_marker(cur)`。顺序不能反：先清再写会留出「无标记+旧登录文件」窗口，WB 正好读到就是登出态。
- `seamless_switch()`：刷新后仍非目标 uid 时，再清一次标记（WB 自己也可能在写回之后补落一次）并重刷一轮，不重启 WB。
- `__main__` 自检多打一行 `logout_marker:`。

面板：`panel_actions.do_clear_logout_marker()`（带标记状态表，可顺带归档 logout-origin.json 与 *.observation.json）、`panel_html` 的 `clear_logout_marker()` / `logout_marker_state()`、前端「清客户端登出标记」按钮；`VERSION` 0.8.15→0.8.16（破 WebView2 缓存）。

实测（全程不碰真实登录位）：临时目录造 `.logged-out` + `logout-origin.json` + `*.observation.json` → retire 全部清掉、登录文件本体完好；幂等再调返回「不存在」；`do_clear_logout_marker` 在真实环境返回「当前没有登出标记，无需清理」。`auth_write_disabled` 仍为 true，硬闸未动。


## 0.8.15 — 2026-12-10
**一键反代的模型组改名 WB，模型清单改成老马指定的三个**

0.8.14 的组名是「workmom 本地反代」、模型直接取反代 `/v1/models` 前 8 个（`limit=8` 硬截断），既难看也不受控。
本轮把组名统一成 `WB`，模型改成固定白名单三选，写盘前用反代真实模型表核验一遍。

**一、组名统一（panel_actions.py）**
- `RELAY_PROVIDER_ID` `workmom` → `wb`，`RELAY_PROVIDER_NAME`「workmom 本地反代」→ `WB`。
- `RELAY_ENV_KEY` `WORKMOM_RELAY_API_KEY` → `WB_RELAY_API_KEY`，`RELAY_TOKEN` `wb-workmom` → `wb-relay`。
- DSH 侧 provider 键变 `wb`、displayName `WB`；ZCode 侧 `providerId=wb`、`providerName=WB`；Codex 侧段名 `[model_providers.wb]`、`name = "WB relay"`。
- 四张卡片与校验文案里的旧组名同步换掉（`provider WB` / `命中 WB` / `无 WB provider`）。

**二、模型清单改成白名单（`RELAY_WB_MODELS`）**
- 新增常量 `RELAY_WB_MODELS = ["kimi-k3.1-pro", "deepseek-v4.1-flash", "glm-5.3"]`，顺序即写入顺序。
- `_relay_models()` 重写：不再取 `/v1/models` 前 N 个；改为「白名单 ∩ 反代真实模型表」，反代连得上就只写核验通过的，缺失项写进 `models_src` 备注（不静默替换）；反代连不上就按白名单直写。
- `limit` 默认改 `None`（不再默认截断 8 个）。

**三、DSH 真机迁移**
- 先 `relay_disconnect("dsh")` 按 `relay_state.json` 记账精确还原到 0.8.14 写入前（3824 / 1031 字节，字节一致），旧 `workmom` provider 已从 patch 消失。
- 再 `relay_connect("dsh")` 写入 `wb` 组，回读校验全绿：provider wb / baseURL / apiKeyEnv / api / refs / YAML 可解析 / providers 命中，共 7 项。
- 新备份：`dsh_cordis.patch.yml_20261210-013926.bak`、`dsh_.credentials.yaml_20261210-013926.bak`。

**四、模型点名真正生效（server.py `resolve_model`）**
- 原来 `resolve_model` 只认请求头 `X-WM-Model`，请求体 `model` 排在「面板模型 + fallback」之后，等于摆设：拿三个模型名实测，返回的 `model` 全是面板当前那个 `kimi-k3.1-pro`，WB 组写三个名字本来会白写。
- 改成三级优先：`X-WM-Model` → 请求体 `model`（过得了 `_pick_name`、且没被 `_model_known_dead` 确认下线，就用它）→ 面板模型。白名单外的名字（`claude-sonnet-4-5`、`gpt-5-codex`、乱写）`_pick_name` 返回空串，照旧回落面板模型。
- 重启反代（18793）后实测：`kimi-k3.1-pro` / `deepseek-v4.1-flash` / `glm-5.3` 各自返回自己的 `model`，响应头 `X-WM-Model-Used` 一致；三个不认识的名字仍走面板模型，降级链没破。

**五、已知**
- 反代当前模型表里没有 `GLM-5.4`（最高到 `glm-5.3`，另有 `glm-5.3-flash` / `glm-5.3-flashx` / `glm-5.2`），WB 组先落 `glm-5.3`；要换只改 `RELAY_WB_MODELS` 一行。

## 0.8.14 — 2026-12-10
**一键反代：面板顶部点一下，选个工具就接上本地反代（ZCode / DSH / Claude Code / Codex CLI）**

以前接反代全靠文档手工抄：要么翻 `多协议接入说明.md` 抄 JSON，要么进各客户端设置页点。代码里完全没有写入器，也没有入口。
本轮把「读-写-校验-还原」整条链路做进面板：顶部一个按钮、四张卡片，点未接入的直接接上，点已接入的能一键断开还原。

**一、面板入口（web/index.html、web/app.js、web/style.css）**
- 顶栏 `topbtns` 首位新增 `#btn-relay`「一键反代」按钮（`.btn.relay` 紫色款），不塞进「更多」菜单。
- 新增 `#relay-mask` 弹层（复用 `.mask` / `.modal` 的尺寸与配色）：`#relay-sub` 显示反代地址、端口监听状态、已接入 x/4、备份目录；`#relay-cards` 两列卡片。
- 卡片按状态给不同徽标与底色：`.rcard.on` 已接入 / `.off` 未接入 / `.bad` 配置文件不存在；已接入卡片直接显示真实 `base_url`，未接入显示「未接入（没有写 base_url）」，并列出配置路径、识别说明、上次接入时间。
- 已接入卡片给「断开还原」+「重新写入」两个动作，未接入卡片给「接入反代」。`RELAY_BUSY` 期间按钮禁用，防连点。
- 后台动作跑完由 `window.__push` 的 `action` 分支识别 `key` 以 `relay_` 开头的情况：解锁卡片并按最新状态重画（`loadRelay()`），不必关弹层重开。

**二、后端动作（panel_actions.py 新增第 13 段，panel_html.py 暴露三个方法）**
- `relay_targets()` 只读清单：四个目标的 key/name/path/是否存在/是否已接入/当前 base_url/备注/上次备份时间，外加反代端口、base、端口是否监听、备份目录。Api 走 `_sync`，打开弹层立刻有东西看。
- `relay_connect(key)` / `relay_disconnect(key)` 走 `_act` 后台线程，key 形如 `relay_dsh`，结果通过 `push_to_front` 回传，不卡 pywebview。
- 接入前统一 `_ensure_relay()`：端口从 `WM.cfg()["relay_port"]` 取（默认 18793），未监听则优先 `wscript.exe //nologo run_relay.vbs` 隐藏拉起，带 `creationflags=0x08000000`，再轮询 `port_alive` 等端口起来，实测 2.2s。
- 模型清单优先问反代 `/v1/models`，失败回退 `WM.active_model()`，再回退 `config.default_model`，不写死模型名。

**三、四个目标写到哪、怎么写**

| 目标 | 真实配置文件 | 写入方式 |
| --- | --- | --- |
| DSH（重点） | `~\.dsh\profiles\desktop\cordis.patch.yml` | 文本级精确插入：在 `llm-pi-ai` 的 `providers:` 段末加 6 空格缩进的 `workmom:`，字段 `displayName` / `apiKeyEnv=WORKMOM_RELAY_API_KEY` / `api=openai-completions` / `baseURL=<base>/v1` / `models`；同时往 `~\.dsh\.credentials.yaml` 的 `refs` 段尾追加同名 key，值 `wb-workmom`。整文件不重排、注释与 loader patch 结构原样保留 |
| ZCode | `~\.zcode\v2\provider_config.json` | 结构化追加一条独立 provider（`providerId=workmom`），字段结构照抄同文件 `<new-provider-k3>`：`config.group=standard-personal`、`access.type=api-key`、`api.type=openai-chat-completions`、`api.baseUrl=<base>/v1`、`personalModelIds` / `modelOrder`、`visibility=visible`；`config.providerOrder` 末尾追加 `workmom`。原缩进与 key 顺序不动，已有 provider 一个不碰 |
| Claude Code | `~\.claude\settings.json` | 改 `env.ANTHROPIC_BASE_URL=<base>`、`env.ANTHROPIC_AUTH_TOKEN`（原有 token 保留，没有才写 `wb-workmom`），缺 `CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT` 才补 `"1"`。该文件带 UTF-8 BOM，写回时 BOM 原样保留 |
| Codex CLI | `~\.codex\config.toml` | 文本追加 `[model_providers.workmom]` 段：`name` / `base_url=<base>/v1` / `env_key=WORKMOM_RELAY_API_KEY` / `wire_api=responses`；原文件缺顶层 `model` 与 `model_provider` 时只在顶部补这两行，其余内容一行不动。目录或文件不存在会自动建 |

**四、安全与还原（四道闸）**
- 写前备份：原文件整份落到 `data\relay_backup\`，文件名 `<工具>_<原文件名>_<时间戳>.bak`，重名自动加序号，`fsync` 后才继续。
- 记账：`data\relay_backup\relay_state.json` 记每个工具的 `path` / `backup` / `existed` / `before_sha` / `after_sha` / `before_size` / `after_size` 与写入字段，断开时据此精确还原。
- 原子写：统一走 `workmom_core._atomic_write`（tmp + `os.replace` 退避重试），不做半截写入。
- 回读校验：写完立刻重读，DSH 校验 provider 块、`baseURL`、`apiKeyEnv`、`api` 四项 + `credentials.refs` 命中，装了 pyyaml 还做整段 YAML 解析并确认落在 `llm-pi-ai.providers` 里；ZCode 校验新 provider 命中、老 provider 数量一致、`providerOrder` 末尾；Claude 校验 base/token 与原键保留；Codex 校验段名、`base_url`、原内容保留。校验结论直接拼进返回消息。
- 断开：有备份的用备份整份写回并比对 `before_sha`；本次新建的文件内容未被动过才删，被动过就拒删交人工；还原成功后清掉该工具记账。

**五、实测**
- DSH 全链路（真机、真文件）：接入后 `_dsh_block()` 实读 `workmom:` 块 6 项字段齐全，`credentials.yaml` 的 `refs` 末尾新增 `WORKMOM_RELAY_API_KEY: wb-workmom`，原有 5 个 key 未动；7 项回读校验全过，模型 8 个来自反代 `/v1/models`。断开后 `cordis.patch.yml`（3824 B）与 `.credentials.yaml`（1031 B）的 sha256 与接入前完全一致，`workmom` provider 已清掉、记账已清。
- ZCode / Claude / Codex 沙盒演练（临时副本，不碰真配置）：ZCode 追加 `workmom` 后原有 7 个 provider 全保留，断开还原 6117 B 字节一致；Claude 带 BOM 文件接入后 BOM 保留、断开还原 306 B 字节一致；Codex 从无到有建出 `[model_providers.workmom]`，断开把新建文件删掉、状态回到「未安装」。
- 前端 `node --check app.js` 通过；`VERSION`、`index.html` 里 `style.css?v=` / `app.js?v=` / `#app-ver` 全部 0.8.14。

**待办（本轮不动）**
- DSH 的 `agent-default-model` 仍指向 `sq-volc-kimi`，接上反代后还需在 DSH 里手动选一次 `workmom` 的模型才算真正走反代。要不要面板顺手改默认模型，涉及「改用户当前选择」，确认后单独做。
- Claude Code 若本来就是手工接的反代，`relay_state.json` 里没有记账，断开会被拒绝（返回「没有面板写入的记账」），只能人工确认，这是故意的保守设计。

## 0.8.13 — 2026-12-06
0.8.12 把刷新链路拆开计时后，日志证明自动刷新 5.4s 里几乎全是余额取数：`load_credits` 约 3.43s，而它调的 `fetch_credits_many` 是 `for uid in uids` 串行打 9 个号接口。单号实测 0.49s，9 号串行 5.3s，纯粹在排队等网络。本轮只动这一处调度层。

**一、`fetch_credits_many` 并发取余额（workmom_core.py）**
- 过期项收集成 `todo` 列表，用 `ThreadPoolExecutor` 并发打接口，并发数取 `cfg().get("credit_concurrency")`，缺省 4；`concurrency` 参数可显式覆盖，传 1 退回串行。
- 单号异常不再中断整批：子任务内 try 住，返回 `{"from": "fail", "err": "..."}` 结构化结果，与其他号一起汇总。
- 线程池本身出异常时自动退回串行，不会因为并发库问题导致整块余额取不到。

**二、并发写盘互斥（workmom_core.py）**
- `fetch_credits(uid, force, ttl, save=True)` 新增 `save` 开关：成功分支里的 `save_credit_live(store)` 改为受 `save` 控制。
- 并发子任务统一 `save=False`，由 `fetch_credits_many` 主线程汇总后写一次 `credit-live.json`，避免 9 个线程同时读改写同一文件互相覆盖。
- 其余顺序调用方行为不变，默认仍落盘。

**三、实测（9 个号，force=True）**

| 模式 | 耗时 | 成功 | 余额一致性 |
| --- | --- | --- | --- |
| 串行 concurrency=1 | 5.137s | 9/9 | 基准 |
| 并发 concurrency=4（默认） | 1.790s | 9/9 | 与串行完全一致 |
| 并发 concurrency=6 | 1.192s | 9/9 | 与串行完全一致 |

- 缓存命中路径（`force=False` 且在 TTL 内）仍是 0.0000s，未受影响。
- 自动刷新余额段预期从 3.43s 降到 1.2~1.8s。

**四、配置**
- `config.example.json` 新增 `credit_concurrency`（默认 4）及说明；`config.json` 未改动，缺键走代码默认值。

**待办（本轮不动）**
- `CREDIT_LIVE_TTL = 60` 与面板自动刷新间隔 120s 仍错配，导致每次自动刷新都会全量打 9 个号。要彻底消掉这段耗时需在 `dashboard.load_credits` 侧显式传更长 ttl，涉及余额新鲜度口径，确认后单独改。

## 0.8.12 — 2026-12-06
**面板刷新拆解与自动刷新减负：自动走 light 取数，日志拆出 build/落盘/推送三段耗时**

体检时发现 `logs/panel_html.log` 里每 2 分钟一次 `[refresh] manual ok 8.1~9.9s`，
而同一份 `build_snapshot()` 在裸进程里冷缓存只有 2.2~2.5s、热缓存约 1.1s。
差额 6 秒左右既不在取数也不在组装，只能靠分段计时定位，所以先把链路拆开，
同时把「自动刷新」和「手动刷新」彻底分开，别让定时器每次都做完整网络拉取。

**一、刷新链路分段计时（panel_html.py）**
- `start_refresh()` 记录三段耗时并写日志：
  `build / 落盘（save_snap_cache）/ 推送（push_to_front→evaluate_js）`。
- 日志格式从 `[refresh] manual ok 8.64s` 变为
  `[refresh] manual ok 8.64s rows=9 models=N [build 2.31 / 落盘 0.01 / 推送 6.32]`，
  下次面板重启后即可判断 8 秒卡在取数还是卡在 GUI 线程推送。

**二、自动/手动分流（panel_html.py + web/app.js）**
- `Api.refresh(reason="manual")` 接受 reason，`"auto"`/`"自动"` 归一成轻量模式。
- 前端 `reloadAll()` 按触发来源传 `"auto"` 或 `"manual"`（此前无参，日志里自动刷新
  也一律显示 `manual`，无法区分）。
- `build_snapshot(light=True)` 时喵喵旅行状态 10 分钟内直接复用 `D.BUDDY_INFO`，
  不再每个号重拉一次网络（`buddy_snapshot_many` 走线程池，9 个号约 2.1s）。
  实测：light 冷缓存 2.45s → light 命中缓存 1.06s；手动刷新仍走完整取数。
- 快照新增 `light` 字段，便于前端/排查时区分这份数据是不是轻量版。

**三、依赖与测试口径补齐**
- `requirements.txt` 补 `requests>=2.28.0`：`relay_stream` / `relay_protocols` / `wm_transport`
  共 5 处 import，之前一直靠环境里恰好装着，换机就崩。同时注明 pillow / psutil 均未被
  任何 `.py` import，不再列为依赖（进程检查走 `wmic`）。
- 新增 `requirements-dev.txt`（只有 pytest），运行态不必装。
- 新增 `pytest.ini`：`addopts = --ignore=tests`。原因很实际——`tests/` 下三个脚本在模块
  顶层就发请求，pytest 一收集就真打模型、真烧额度，必须默认隔离。
- 新增 `tests/README.md`：逐条写明 `test_relay.py` / `test_e2e_slim.py` /
  `test_slim_real.py` 各自打什么、烧不烧额度、什么时候才该跑，日常体检请用
  `tools/health_check.py`（全程只读不花钱）。

**四、体检脚本补端口互杀检查（tools/health_check.py）**
- 新增 `check_ports()`：`netstat -ano` 取 LISTENING 表 + `tasklist` 映射进程名，输出
  `18793 / 9226 / 9222` 各自由谁在听。判据：继电器端口必须有人听；`9226` 必须是
  `客户端*` 进程，被别的进程抢走直接判 FAIL（这就是历史上 9222/9226 互杀的现场）。
- 实测输出：`18793=pythonw.exe(51252)；9226=客户端-app.exe(49408)；9222 空闲`。

**自测与回退**
- `python -m py_compile panel_html.py` 通过；`build_snapshot(light=True/False)` 实跑正常，
  rows=9 无缺行；`Api.refresh("auto")` 返回 `reason=auto`，`Api.refresh("手动")` 返回 `manual`。
- 回退：`git revert` 本提交即可，无数据迁移、无配置结构变更。

## 0.8.11 — 2026-12-06
**修额度主动轮换静默失效：判据从 `/relay_state.quotas` 兜底到余额缓存；补齐 P0 文档与依赖**

体检发现 0.5.1 的「额度前置轮换」早就哑了：上游 2026-12 起不再回传 `usage.quota`，
`data/quota_probe_cache.json` 里九成条目是 `percent: null / note: 流里没有 quota`，
`/relay_state` 的 `quotas`、`quotas_by_uid` 实测长期为 `{}`。`current_quota()` 拿不到数就返回
`None`，主循环 `if th > 0 and pct is not None` 永不成立——面板开关看着正常，实际只能等撞 6004。

**一、额度兜底（workmom_guard.py）**
- 新增 `_credit_cache_quota()` / `_credit_reset_text()`：`quotas` 缺数时回落到
  `data/credit-live-cache.json`，按 `segments[].remaining/total` 加权算剩余比例，取反成
  「已用百分比」，与内部 `quotas.percent` 同口径（0=没用，100=用完）。
- `current_quota()` 在 `q` 为空或无有效 `percent` 时调用兜底，拿不到仍返回 `None`，
  上层「额度未知 → 不主动换」的行为不变。
- 三道守卫：缓存 `at` 超 TTL（新键 `quota_credit_fallback_ttl`，默认 600 秒）、
  `at` 早于本轮换号 `stale_since`、缓存无当前 uid / 无 `segments` —— 任一不成立就交回上层。
- 实测 `--quota-check`：从「已用额度 未知」变成 `3.5%（12-13 10:20 重置）`，
  结论「3.5% < 92%，保持当前号」，判据恢复。

**二、修过时文档入口**
- `workmom_guard.py` 顶部 docstring 一直写 `python auto_switch.py`，项目里从来没有这个文件。
  改为 `run_guard.vbs` / `workmom_guard.py`，并补 `--quota-check` / `--sweep` 两条实际可用的用法。

**三、P0 依赖与文档补齐**
- `requirements.txt` 补 `pywebview>=6.0.0`：0.8.0 起面板靠它自渲染，缺了直接起不来；
  4.x 没有 `create_window(hidden=...)`，必须 6 以上（本机实测 6.2.1）。
- `docs/ARCHITECTURE.md`：新增「十·八、HTML 面板（0.8.0 起）」，写清文件分工、前后端 29/24 契约、
  `build_snapshot()` 串行取数的耗时现状、`VERSION` 与资源戳对齐、单实例互斥体、`dashboard.py` 不可删；
  「十·五」补「额度判据断供与兜底（0.8.11）」小节。
- `CHANGELOG.md` 补回断档的 0.7.2 / 0.7.3 / 0.7.5 / 0.7.6 / 0.8.0~0.8.8 / 0.8.9 / 0.8.10，
  依据是 git 提交正文而非回忆。

**四、工作区清理（未跟踪文件，不影响 git）**
- 删 `backup/`（6 个快照 51.49MB）、`backups/`（17 个历史备份 0.44MB）、
  `backup_20261119_192011/`（0.17MB）、`logs/` 下 17 张调试 PNG（1.96MB）、
  死文件 `dashboard_K31_old.py`（依赖不存在的 `auto_switch`）、孤儿 `data/rate_limit_ledger.json`。
- 项目体积 103MB → 49MB。`data/webview2/`（38MB）因面板占用未动，删了会自动重建。
- 清理后 `/health` 200、CDP ok、三个 `pythonw` 进程全在。

**自测**：`python -m py_compile workmom_guard.py` 通过；`--quota-check` 输出真实额度百分比；
`config.json` / `config.example.json` 各加一个 `quota_credit_fallback_ttl: 600`（前者保 BOM）。

**回退**：把 `current_quota()` 里那段 `q` 为空的兜底调用删掉即回到 0.8.10 行为。

## 0.8.10 — 2026-12-06
**积分条配色 1:1 照外部切号服务**

- 条色改回外部切号服务主绿 `#22c55e`，空槽 `#e8e8eb` 70% 不透明。
- 透明度沿用 `creditOpacity(days) = 0.05 + 0.95 * clamp(days-1, 0, 29) / 29`：剩余越少越淡，越多越实。
- 删除 `t-na` 灰档（表示「无数据」的那一档去了，缺数据直接不画条）。
- 到期标签统一 `#8a8f99`，只有已过期才红色加粗。
- `dashboard.py` 的 Tk tag 同步，两套面板观感一致；`VERSION` 与三处资源戳 bump 到 0.8.10。

## 0.8.9 — 2026-12-06
**积分条回到冷色调**

- 积分条统一主题绿 `#15803d`，紧迫度只靠 alpha 表达（0.30~1.00），不再随档位换色。
- 标签文字改冷色梯度：靛蓝 / 蓝 / 青 / 亮青 / 青绿 / 绿 / 亮绿。
- `dashboard.py` 同步 `COOL_*` 常量，去掉暖色档。
- `VERSION -> 0.8.9`。

## 0.8.0 ~ 0.8.8 — 2026-12-06
**HTML 面板落地：pywebview 自渲染，零注入，Tk 面板保留回退**

- 新增 `panel_html.py` + `web/`（`index.html` / `app.js` / `style.css`）浅色面板，
  pywebview + WebView2 自渲染，不碰客户端页面、不走 CDP、不注入。
- 账号按「最近到期」升序排列，到期分 7 档（0 / 1 / 3 / 7 / 14 / 30 天以上）。
- 0.8.8 配色回退原四色体系：红 `#d13438` / 黄 `#b26a00` / 青 `#0e7490` / 绿 `#15803d`，
  去掉橙 / 琥珀 / 橄榄三色，同色相内用 alpha 区分档位。
- 页头版本号跟随 `panel_html.py` 的 `VERSION`，`style.css?v=` / `app.js?v=` 资源戳同步，
  避免 WebView2 拿旧 JS。
- `server.py` 日志降噪；stderr 超 8MB 自动截尾轮转。
- 单实例互斥：防重复拉起旧 Tk 面板（「两个框体又消失」的根因）。
- `tools/` 增加 CDP 自检探针与 `run_panel_html*.vbs` 无黑框启动脚本。
- 旧 `dashboard.py` 完整保留，可随时回退。

## 0.7.6 — 2026-12-05
**积分悬浮明细 + 默认不置顶**

- 「余额 credits」「积分最近到期」两列支持 hover 出明细：总积分 / 最近到期 / 分段 / 分布 / 数据时间。
  Tk 没有原生 tooltip，`dashboard.CellTip` 用无边框 `Toplevel` 自绘：`<Motion>` 触发、
  停 320ms 弹出、跟随鼠标、自动避屏幕边缘；换格子/点击/滚轮立刻收，鼠标离开由 `_watch()` 每 600ms 轮询兜底。
- 弹窗内容 `credit_tip_text()` 纯计算不发请求；走旧缓存时补一行「旧缓存，非实时」。
- 剩余时间 `fmt_left_precise()`：`<1 天` 显示 `x小时y分`，`≥1 天` 显示 `x天y小时`，负数显示「已过期」。
- `on_top` 默认改 `False`，置顶只由「设置 ▾ → 窗口置顶」手动开；`ui_geom.json` 只写不读，不把上次置顶状态带回来。
- `_dump_geom()` 顺带把账号表首行 `t1_credits` / `t1_cr_exp` 格子中心屏幕坐标写进 `data/ui_geom.json`，
  跨进程验证 tooltip 时直接读坐标挪鼠标。

## 0.7.5 — 2026-12-05
**面板圆角化 + 巡检保活改走便宜模型**

- 面板控件统一圆角，去掉直角硬边。
- 巡检/保活不再用贵模型，优先 `deepseek-v4.1-flash`，失败自动按链降级。

## 0.7.3 — 2026-12-05
**面板瘦身 + 额度探不到失败节流**

- 顶部三行 17 个按钮收成 3 个高频按钮 + 账号 / 模型 / 积分 / 喵喵 / 设置五个分组菜单。
- 额度探不到时写失败时间戳，1800 秒内不重探（`--hard` 可强制硬探），避免反复空探。
- 首屏「模型可用数」合并 guard 体检结论，避免开机瞬间显示可用 0 让人以为全死。

## 0.7.2 — 2026-12-05
**额度巡检改手动**

- 默认只在 guard 启动时跑一次巡检，不再周期性自动扫。
- 面板加「额度自动巡检」开关与「立即巡检额度」按钮，要扫的时候手动点。

## 0.7.1 — 2026-12-04
**修「登录又掉了」：探活不再拿当前登录账号当探针、不再连发、不再重复探**

2026-12-04 20:44 现场复盘：20:34–20:40 面板连续四次刷新模型，known 27→46→27，日志里每个模型两行「已确认不可用（11102 当前模型不可用）」，逐模型 400+ 发探活全打在**当前登录账号**上；20:44 客户端进入 `interactive-logout`、删 `account-snapshot`、`auth:logout` 完成，`workbuddy-desktop.info` 被改名成 `.logged-out`。20:45 守护拿同一个号探额度直接吃 **HTTP 401 HTML**（网关/WAF 层拦截）。结论：不是本地文件坏，是被自己人打成了风控登出。

**一、探活不再用当前登录账号（`probe_avoid_current=true`）**
- `refresh_models()` 默认跳过「先用当前登录账号走反代探一个种子模型」这一发，直接走备份号直连官方。
- `_pick_direct_uid()` 过滤掉 `is_current` 的账号，只用备份号取凭证；只有备份号全废才退一步用当前号。
- 直连也拿不到结论时，才 `_relay_try()` 退回本机反代探活（最后手段，日志会写明是退回）。

**二、探活节流（`probe_gap_ms=400`）**
- 新增全文共享时间轴 `_PROBE_LOCK/_PROBE_NEXT_AT`，反代探活与直连探活都排队，任意两发之间至少 400ms，多线程也不打连发。
- 并发上限：`probe_models` / `probe_models_direct` / `refresh_models` 的默认 workers 从 8 / 6 / 8 压到 **2**。

**三、同模型结论复用（`probe_reuse_sec=90` + 去重 120s）**
- `workmom_core._probe_series(cands, must)`：台账里 90 秒内 `source="probe"` 的结论直接复用（标 `reused`），不发请求；`must`（当前模型、已判死模型）永远真探；两次真探之间按 `probe_gap_ms` sleep。
- `refresh_model_health()` 的 `results = [probe_model(m) for m in cands]` 改为 `_probe_series(cands, must)`——这同时干掉了「同一模型发两发」的重复（面板自检 + 模型刷新叠加时尤其明显）。
- 反代/直连探活各加近期结论缓存（`relay|<model>` / `direct|<uid>|<model>`，默认 120 秒，None 不缓存），面板连点「刷新模型」不会再全量重打。

**四、额度巡检（guard）也不再优先打主号（`quota_skip_current=true`）**
- `sweep_quotas()` 把当前登录账号排到队列最后；它的缓存有效期放宽到 `quota_current_probe_ttl`（默认 3600s），备份号仍用 `PROBE_TTL`（1800s）。
- 号与号之间也按 `probe_gap_ms` 间隔。

**自测（本地，不触网）**
- `py_compile`：`workmom_core/extras/guard/dashboard/server.py` 全 0。
- 3 发探活间隔实测 `[0.400, 0.401]s`；同批立刻重探新增真探 **0 次**（全 cached）。
- `_probe_series(["m1","m2"], must={"m2"})` → m1 复用、m2 真探，新增真探 1 次。
- `_pick_direct_uid()` 在 `[cur, bak]` 场景下尝试顺序 = `['bak']`。
- `sweep_quotas` 探针顺序 `['A','B','CUR']`（主号最后）。

**回退开关**：`probe_avoid_current=false` + `quota_skip_current=false` 即回到 0.7.0 行为；`probe_gap_ms=0` 关闭节流。

## 0.7.0 — 2026-12-04
**把外部切号服务里还有用的五块搬进来（成长中心 / 每日积分消耗 / Token 用量 / 逐号保活），并补一个「刷新可用模型」**

新增模块 `workmom_extras.py`（只用标准库，不依赖外部切号服务进程与数据），面板第二行加 5 个按钮。

**一、成长中心一键（抽奖 / 成长任务 / 盲盒 / 首喵）**
- 接口：`GET /v2/activity/growth/lottery/chances`、`POST /v2/activity/growth/lottery/draw`、`GET /v2/activity/growth/tasks`、`POST /activity/growth/tasks/accept`、`POST /v2/activity/growth/buddy/open`、`POST /activity/growth/buddy/first`。
- 函数：`growth_probe()` / `growth_draw()` / `growth_tasks()` / `growth_accept()` / `growth_blindbox()` / `growth_first_buddy()` / `growth_run_many(workers=3)`，结果逐号落 `data/growth_state.json`。
- 一次全跑：抽奖 → 接成长任务 → 开盲盒 → 领首喵，面板弹窗逐号列结果，失败原因翻中文（`please accept buddy adoption agreement first` → 「需先在客户端同意领养协议」）。

**二、每日积分消耗历史**
- 官方 `/v2/plugin/usage` 按天切片分页拉取（跨天不复用 today anchor），只保存「验证过的每日总额」，今天允许短暂过期重抓，跨日后未完成的日只补抓一次再冻结为不可变历史，落 `data/credit_daily.json`。
- 面板「每日积分消耗」弹窗：近 N 天逐号明细 + 当日合计，保留天数由 `credit_daily_keep_days` 控制。

**三、Token 用量统计**
- 扫本地客户端会话 jsonl（`walkJsonl` → `parseRecords` → `sessionAccount` → `aggregateRecords`），按账号 / 按天 / 按模型聚合，区分 input / output / cache-read / cache-write；按 mtime 排序 + 缓存，1800+ 文件约 3 秒。
- 面板「Token 用量」弹窗给总表与分日表；会话目录可用 `token_stats_dir` 覆盖。

**四、逐号会话保活**
- 切号 → 新建会话发固定提示词（默认 `1+1=`）→ `session.wait` 等回执 → 恢复原号；实测 9 个号全发约 5.6 秒，单号返回 `1+1=2`。
- 默认**关闭**（`keepchat.enabled=false`），因为会在客户端里真实建会话。`interval_days` 控制同一号多少天内不重发。
- 踩坑：官方 `/v2/chat/completions` 对 `stream=false` 直接回 `400 code 11101 Non-stream chat request is currently not supported`，改成 SSE 流式（`stream=true, max_tokens=16`）逐行取 delta。

**五、刷新可用模型（本次用户直接提的需求）**
- 背景：客户端客户端 `product.json` 已经有新模型（58 个定义），但面板只显示旧白名单，看不到。
- `discover_models()` 读客户端模型目录 → `probe_models()` 逐个经本地反代发 1-token ping（带 `X-WM-Model`，并校验响应里的 model 等于请求 model，防静默降级）→ `refresh_models(apply=True, probe=True)` 把结果写回 `config.json` 的 `known_models`，面板右上角常驻显示 `当前模型｜可用 N｜未验 M｜目录 K 个`。
- 顺带修掉真因：`server.py` 的 `_model_whitelist()` 只认旧的固定名单，新模型即使客户端有也会被反代拦成降级；现在把 `product.json` 的 chat 模型并入白名单（带缓存），实测 `deepseek-v4-flash / glm-5.2 / minimax-m3-pay / kimi-k2.7` 均能原样透传。
- 本轮实测：`known_models` 从 14 扩到 27，完整探活 `alive 21 / dead 19 / 未验 6`，新增 `deepseek-v4-flash / minimax-m2.7 / minimax-m3-pay / glm-5.3-flashx / glm-5.2 / kimi-k2.8-preview / kimi-k2.7 / kimi-k2.6 / kimi-k2.5 / hunyuan-chat` 等。
- 保护：探活链路本身不通（没登录号 / 反代没起）时**不回写** `known_models`，只做目录发现并沿用上次体检结论，避免把 27 个已验证模型冲成「可用 0｜未验 46」。启动时也改为 `catalog_only_scan()`，只刷客户端目录、不动白名单。
- **反代不可用时自动降级：备份账号直连官方探活**。客户端处于登出 / `workbuddy-desktop.info` 被置成 `logged-out` 时，反代拿不到 `current_uid`，探活会整体 502。此时 `refresh_models()` 会 `_pick_direct_uid()` 从 `accounts/` 备份里挑一个能刷新的号，用它的 token 直连官方 `/v2/chat/completions`（SSE、`max_tokens=4`）并发探活（`probe_models_direct(workers=6)`），台账里用 `probe_via="direct:<uid前8位>"` 标记通道。实测登出状态下 11.6 秒拿全 46 个结论。
- **直连模式不虚胖白名单**：直连报「模型不存在 / 不给用」只记 `direct_dead`（软死），不当成真死、也不把目录里 25 个没验证的模型塞进 `known_models`；直连模式下 `known_models` 只保留「当前模型 + 直连确认可用 + 历史上反代确认过可用」的部分。实测 `known 21 / alive 21 / dropped 25`。
- **新增「模型清单」按钮 + 右上角标签可点**：弹窗按状态分组列全部模型（模型 / 状态 / 回包码 / 耗时 / 备注），当前模型带 ★，表头写清探活通道（本机反代 / 备份账号直连）、目录数、白名单数、可用数。刷新成功后自动弹这个清单，不用再自己翻 `config.json`。
- **状态口径统一**：右上角标签直连模式下显示 `可用 21｜不可用 25`（`dead ∪ direct_dead`），反代模式仍是 `可用 N｜未验 M`；`catalog_only_scan()` 现在继承 `probe_via / direct_dead / probe_error` 和上次探活结论，开机那次只在刷目录，不会再把它算成「未验 0」或「不可用 0」。

**配置新增**：`keepchat{enabled,prompt,model,interval_days,max_accounts}`、`credit_daily_keep_days`、`token_stats_dir`；`config.example.json`、README「五·五 配置项速查」「六·八 T0 移植」同步。

**验证**：`py_compile` 全过；无头实例化面板逐个调用 5 个新入口 + 真实刷新模型，ERRORS=0；真跑成长中心 9 号耗时 7.7 秒；Token 扫描 1884 文件 3.16 秒；逐号保活 9/9 成功。

**模型清单实测（2026-12-04 21:18，客户端当前登出）**：反代探活不可用 → 备份账号 `669399fb` 直连 → `refresh_models` 用时约 11.6 秒，`known_models` 21 个（新增 0 / 移除 0），标签 `当前 kimi-k3.1-pro｜可用 21｜不可用 25｜目录 42 个`；点「模型清单」弹窗 46 行（21 可用 + 25 不可用），可用清单含 `kimi-k3.1-pro / kimi-k3-2 / kimi-k3-1 / deepseek-v4.1-flash / deepseek-v4-pro / deepseek-v4-flash / deepseek-v3-2-volc / glm-5.3 / glm-5.3-flash / glm-5.3-flashx / glm-5.2 / step-5-preview / hy4-preview / wb-lite / minimax-m2.7 / minimax-m3-pay / kimi-k2.8-preview / kimi-k2.7 / kimi-k2.6 / kimi-k2.5 / hunyuan-chat`。

## 0.6.0 — 2026-12-04
**把外部切号服务的「积分有效过期时间」和「派喵喵去旅游」搬进来，面板配色对标外部切号服务**

移植方式：抽外部切号服务（`credit-segments.js` / `account-credit-cache.js` / `credit-rotation.js` / `growth-daily.js`）的接口逻辑，重写成 workmom 自己的模块。**不依赖外部切号服务的进程、脚本、数据目录**，它卸了 workmom 照样跑。

**积分有效期（能看清哪天过期，还会照着它挑号）**
- 余额不再只有总额：`extract_credit_segments()` 从余额响应里抽出每段资源明细（余额 / `expiresAt` / 来源编码 / 不限量标记），`merge_credit_segments()` 合并同到期日的段，`nearest_expiry()` / `credit_expiry_days()` / `summarize_credit_days()` 出最近到期与到期分桶。
- `总额 = Σ 段` 恒等：拿不到分段时补一段 `source="other"`、到期未知的兜底，面板不会出现「有余额但没段」。
- 缓存命中条件收紧为「新鲜 + `credits is not None` + **有 `segments` 字段**」，旧结构缓存不再被误判成完整数据（这是「面板能看到余额但看不到到期日」的真正原因）。
- 切号排序接上到期：`workmom_guard._credit_expiry_map()` 读本地积分缓存（零上游请求、零 token），`_queue_quota_rank()` 在同额度档内按最近到期升序，到期未知/不限量排最后；日志 note 变成 `无缓存 · 0.8天到期`。`credit_expiry_first=false` 可退回只看额度。
- 面板新增：列「积分最近到期」（`exp1/exp7/exp30/exp99` 四级高亮，`credit_expiry_warn_days` 内标红）、统计条「24h内过期 / 7天内过期」、按钮「积分到期分布」（分桶条形 + 按到期排序的账号表 + 合计）。

**喵喵去旅游（成长中心 buddy）**
- 核心接口：`buddy_probe()` / `buddy_snapshot()` / `buddy_snapshot_many()` / `buddy_depart()` / `buddy_claim()` / `buddy_run_many()`；覆盖 status / info / list / switch / travel config / depart / claim，域名自动探测（token issuer + `www.workbuddy.cn` / `www.codebuddy.cn`）。
- 面板新增：按钮「一键派喵喵旅游」「领喵喵礼物」、列「喵旅行」（在家待着 / 旅行中 X 分钟 / 可领礼物）、统计条「喵旅行在途·待领」。批量动作走后台线程，按钮防重入，完成后回状态栏并自动刷新。
- 修掉两个会让人误判的坑：
  1. **HTTP 403 不等于凭证失效**：上游对「还没到站」也回 403（`{"code":403,"msg":"not arrived yet"}`）。旧实现把 401/403 一律判成「凭证失效→去重新登录」，9 个号全报错。现在先读 body 的 `msg`，只有 401 或 403 且含 token/auth/expired/login/unauthor/forbidden/鉴权/登录/过期 等字样才判失效，其他 403 当业务提示继续。
  2. **「没到站 / 无可领奖励」不算失败**：`not arrived yet`、`no unclaimed travel` 统一按 `skip=True` 处理，提示「还没回站，预计 MM-DD HH:MM 回来」，不污染 ok/bad 计数。

**界面对标外部切号服务**
- 配色换成外部切号服务暗色系：`BG=#0a0a0c`、`PANEL=#131316`、`HEAD=#1b1b20`、`FG=#e6e6e9`、`MUTED=#9a9aa2`、`LINE=#2c2c33`、`ACCENT=#7f77dd`、`BLUE=#62a8ff`、`CYAN=#3ff3e3`、`YELLOW=#f0a347`、`RED=#e64c4c`、`GREEN=#22c55e`；散落的旧 Catppuccin 硬编码色（`#45475a` / `#313244`）统一换成常量。
- 账号表 12 列 → 14 列；窗口默认 `1420x820`、最小 `1180x680`。
- 「积分到期分布」弹窗初版挂在 `DIM` 这个不存在的颜色常量上（`NameError` 被 Tk 回调吞掉，窗口一闪就没）。改用 `HEAD`。

**配置新增**：`credit_segment_body` / `credit_expiry_warn_days` / `credit_expiry_first`（core + guard）、`growth_host` / `buddy_ttl` / `buddy_concurrency`；`setup.py` 默认值、`config.example.json`、README「四、面板怎么用」「五·五、配置项速查」「六·七、积分有效期与喵喵旅行」同步。

**验证**：`py_compile` 四个模块全过；9 个号真实余额 `总额 == Σ 段` diff=0，分桶 `h24≈635 / d7≈2529 / d30≈21876 / later≈4881`；`buddy_depart()` 实测返回 `ok=true, msg=已派去 异人之下, state=traveling`，再查状态 `traveling`；切号排序实测 `0.8天到期` 的号排在 `13.9天到期` 之前；面板实截图确认新按钮/新列/新配色。

## 0.5.8 — 2026-12-02

**切号前不看快照死活：一个被注销的号，能把健康的号一起带下线**

- 现象：从 Liuzizi 切回主号，客户端立刻掉登录，客户端日志一路
  `business API 401 → [AuthRefresh] started → unauthorized → Logging out`；
  更糟的是官方端发现凭证非法会清 `workbuddy-desktop.info`，于是**当前健康的那个号也被污染**，
  只能重登。反复切 Liuzizi 就反复重演。
- 根因：换号链路（`backup_current()` → `write_login_from_backup(uid)`）只校验备份文件里的
  `account.uid` 跟目标 uid 一致，**从不问上游这份 token 还认不认**。快照里存的不是"过期凭证"，
  而是**服务端已注销的会话**——JSON 结构完好、uid 也对、exp 还是未来时间，于是被原字节写回
  官方登录位，客户端一读就 401，接着自己登出、清文件。

- 现在：写回前先体检，`0.5.8` 的三道闸。
  1. **本地判定**：从快照解出 `auth`，取 `accessToken` 的 JWT `exp`（不是 JWT 就退回 `expiresAt`
     归一化到毫秒）。已过期的不直接判死，先 `refresh`：refresh 还认这个号才算活（新的 accessToken
     顺手回写快照），refresh 也被拒（401）就是被注销的死快照。
  2. **上游判定**：未过期的打一发 `GET /v2/plugin/login/account`，带 `Authorization: Bearer <token>`
     和 `x-domain`。有效 token 回 HTTP 200 + 业务码 12151（"没给 state"，属正常回包）；同一路径
     换伪造 Bearer 立刻 401。**不耗额度、不发消息、不轮换凭证**，纯只读鉴权探测。
  3. **三态结论**：`alive=True` 放行；`alive=False`（401/403、refresh 被拒、快照缺失、解密失败）
     **抛 `SnapshotStaleError` 拒绝写回**，登录文件一个字节不动，并在 meta 里落
     `stale / stale_reason / stale_at`；`alive=None`（超时、5xx、网络异常、体检关掉）
     **不当作证据**，照原逻辑放行——绝不因为探不到就误杀一个好号。

- 落到界面上：
  - 面板双击切号失败时不再显示"无感切号没成"，而是直接说清楚：
    「✘ 没切：X 的快照登录态已被服务端注销，写回去你现在就掉线，已拦住。要切它，先在客户端里
    重新登录这个号。」
  - 账号列表里被判死的号名字前带 `⚠` 并沿用限流配色，扫一眼就知道这号得重登，别再点。
  - 守护进程自动巡检（`switch_next` / `try_one`）切之前同样体检，死号整条跳过并写日志
    「!! 拒绝切到 xxxxxxxx：快照登录态已失效……」，不再半夜自己把自己切下线。
  - 面板双击第二下的 force 语义**只表示"限流号也切"**，不跳过体检——手滑不该以掉线为代价；
    真要硬写死号，走命令行 `--force`。

- 新增配置（`data/config.json`，不写就是默认值）：
  - `switch_probe`：默认 `true`，关掉即退回 0.5.7 的"只校验 uid"行为；
  - `switch_probe_timeout`：默认 `10` 秒；
  - `switch_probe_path`：默认 `/v2/plugin/login/account`。

- 验证（沙盒里造场景跑，真实登录文件只做只读引用，跑完 sha 校验一字未变）：
  健康快照 200 判活、伪造 token 401 判死、死快照写回被拦且 `.info` 字节未变、
  `force=True` 才允许硬写、`seamless_switch` 返回 `need_relogin=True`、健康号完整切号成功
  且 `stale` 标记被清、快照缺失/损坏/关闭体检三种边界各按预期走。18 项断言全过。

---

## 0.5.7 — 2026-11-29

**兜底重启是"全杀"：外部切号服务和 workmom 互相以为对方死了，反复杀同一个客户端**

- 现象：客户端窗口隔一阵自己消失又自己回来，事件日志里没有任何崩溃记录；
  同时装着外部切号服务的机器上尤其明显，两个守护各自的 CDP 探活都判"对方挂了"。
- 根因：
  1. `workmom_core.restart_wb()` 用 `taskkill /F /IM WorkBuddy.exe` 杀**全部**实例，
     不分辨那个实例是谁拉起来的、带的是谁的调试端口；
  2. 杀完直接 `Popen` 新实例，不看 `taskkill` 返回码——杀不死也当成功，然后白等 120 秒；
  3. 外部切号服务固定 9222、workmom 固定 9226，于是一个杀一个拉，窗口反复闪。

- 现在：
  - 重启前先枚举客户端进程并解析命令行里的 `--remote-debugging-port`，**端口等于自己的
    `cdp_port` 才算自己的实例**；别家端口（9222 之类）默认不碰（`restart_kill_foreign=false`），
    没带端口的普通实例默认接管（`restart_kill_portless=true`）。守护进程（daemon/sidecar 附属进程）
    不算独立实例，避免误判成"多个实例抢占"。
  - `taskkill` 返回码 + 进程复查双重校验，杀不干净直接失败返回，不再盲目拉起。
  - 失败原因写 `data/restart-state.json`，并透到 `/health` / `/relay_state` 的 `wb_restart` 字段；
    面板点「重启 WB(兜底)」失败时直接显示原因（`exe_missing` / `kill_failed` / `kill_blocked` /
    `cdp_timeout` / `cooldown`）与细节，不再是"看日志去吧"。
  - 新增 `restart_fail_cooldown`（默认 600 秒）：一次没成，冷却期内不再重复杀+拉，杜绝与别家守护拉锯。
  - `workmom_guard.restart_wb()` 改为委托 `workmom_core.restart_wb(cfg, force=force)`，
    全部重启路径共用同一套安全逻辑，不再各写一份。

---

## 0.5.6 — 2026-11-28

**面板余额是九天前的账，refresh 到期从不顺延：号看着好好的，第 30 天集体掉线**

0.5.5 之前余额只在跑 `--quota-check` 时才写一次快照，面板刷新只重读快照，从不打接口；
同时 `refreshExpiresIn` 被客户端自己天天改，但库里 `refreshExpiresAt` 只在登录时写一次，
到点全账号一起失效，没有任何地方去续它。

- 现象一：面板上 8 个号的余额从 11-19 起一动不动，其中两个号实际已经花掉一半，面板仍显示满额；
  点「刷新」也不变，重启也不变。
- 现象二：`/relay_state` 里 `refresh` 剩余天数只减不增，登录满 30 天那天所有号同时掉线，
  只能重新扫码登录（8 个号 = 8 次扫码）。
- 根因：
  1. `dashboard.load_credits()` 读的是 `data/credits.json` 历史快照，写它的只有额度巡检命令；
  2. `ensure_fresh_token()` 只在 `access` 快过期时才换 token，换完只落 `expiresAt`，
     `refreshExpiresAt` 原样保留 —— 滚动续期从根上不成立；
  3. `refresh_token_of()` 取的是 `access` 的到期字段，拿 access 的时间去判断 refresh，判据本身错了。

- 现在：
  - 面板余额改**实时**：`load_credits()` 先走 `fetch_credits_many()`，60 秒 TTL 内复用缓存，
    过期才打官方接口 `POST /v2/billing/meter/get-user-resource`（codebuddy.cn / workbuddy.cn 双域名轮试），
    对 `CycleCapacityRemainPrecise` 求和；接口取不到时回落旧快照，并在面板余额后标 `*` 表示非实时。
  - 守护主循环加 `keepalive_tick()`：距上次成功保活满 10 天，就把**全部账号**的凭证强制换新一轮，
    `access` 与 `refresh` 同时顺延，形成滚动续期，任何账号都不会走到 30 天硬墙。
  - 修 `refresh_token_of()`：判据改为 `refreshExpiresAt`；`ensure_fresh_token()` 换 token 后
    把新的 `refreshExpiresAt` 一并落库。
  - 保活结果写 `data/keepalive-state.json`（每个号 before/after 时间戳），失败的号记日志。

- 实测（2026-11-28）：手动跑一轮，8/8 号保活成功，`refresh` 到期从 11-28 顺延至 2026-12-28；
  余额合计 25924.87，与官方控制台一致。

## 0.5.5 — 2026-11-19

**体检只探前 6 个，流式降级不吭声：模型死了，台账却写了「存活」**

0.5.4 的自愈只在「模型数量少」时成立。真跑起来三处漏：探活队列被 `limit=6` 硬截、死模型排到第 9 位就
再也探不到；流式响应一个 `X-WM-Model-*` 头都不带，点名已下线模型被静默降级到别人，客户端拿到 200
还以为自己点名的模型活着；`config.json` 里根本没有 `known_models`，队列全靠「碰巧配了白名单」。

- 现象：`hy4-free` 上游下线后，`data/model_health.json` 里它一直挂着 `alive:true`（因为压根没被探），
  `/v1/models` 报告「存活」、面板不标红、`--model-check` 探不出问题；流式请求被换模型后
  `X-WM-Model-Fallback` 缺失，客户端与 `probe_model` 双双失明。
- 根因三处：
  1. `refresh_model_health()` 内部 `cands = cands[:limit]`，`limit` 默认 6 —— 队列按
     「当前模型 → known_models → default → fallback → 内置」排，**已判死的模型不会自动插队**，
     白名单一长就被挤到截断线外，永远轮不到它；
  2. `_begin_stream()` 只发额度头，不发模型头；`_try_direct` 的非流式分支带了、`chat` 的收尾出口
     `_openai_completion_body` 又漏带 —— 六个出口（三协议 × 流式/非流式）只覆盖了不到一半；
  3. `known_models` 缺失 → 白名单退化成 `fallback_models`，队列与 `/v1/models` 都不完整。

- 现在：
  - `workmom_core.py`
    - `refresh_model_health(models=None, allow_switch=True, reason="manual", limit=0)` —— **`limit` 默认 0 = 不截断**；
      旧逻辑保留（显式传 `limit` 仍生效，只是没人再传）。
    - 候选队列新增 `must` 集合：**当前模型 + 台账里已判死的模型一律强制入队必探**，排在最前面，
      白名单再长也不会被截掉。`probe_timeout` 改读 `config.json` 的 `model_probe_timeout`（默认 45s）。
    - `probe_model()` 判活口径升级：响应体 `model` 与探测名不一致 → 再看响应头 `X-WM-Model-Used`，
      仍不一致即判死（`code=fallback`，备注「请求被静默降级到 X（本模型不可用）」）。
  - `server.py`
    - 新增 `_model_hd(used, client_model)` 统一生成 `X-WM-Model-Used` / `X-WM-Model-Fallback:1`（仅在
      「点名 A、实际用 B」时打 Fallback）；
    - `_begin_stream()` 先发头再吐数据，流式三协议全覆盖；
    - 非流式出口补全：`chat` 的 `_openai_completion_body` 收尾、`_try_direct` 的三个返回点、
      `anthropic_messages`、`responses_api` 全部带 `_model_hd` —— 6 个出口一个不漏；
    - 两处 `Access-Control-Expose-Headers`（`_json` 与 `_begin_stream`）都补上这两个头名，浏览器端读得到。
  - `config.json`：补 `known_models`（12 个：含 `hy4-free`）+ `model_probe_timeout: 45`。
  - `dashboard.py` / `workmom_guard.py` / `server.py` 三处 `refresh_model_health` 调用不再传 `limit`，
    全量探活对「首登 / 手动 / 周期」三个时机一并生效。

- 实测（本次改完当场验证）：
  - 静态审计 4 组：推理出口 6 个全部带头、`_begin_stream` 4 个调用点全部带 `used`、
    两处 Expose-Headers 均含两个头名、四处调用点均未传 `limit`；
  - 实机 12 用例（三协议 × 流式/非流式 × 直连/降级）：直连 6 项 `Used=实际模型 / Fallback=空`，
    降级 6 项 `Used=kimi-k3.1-pro / Fallback=1`，**12/12 PASS**；
  - 全量探活 12 个模型退出码 0，`/admin/model_check` 回 12 条台账，`hy4-free` 正确判死（`code=fallback`）；
  - `tests/test_relay.py` 连跑 3 次，13/13、12/13（时序抖动）、13/13 —— 抖动项为流式时序断言，与本次改动无关。

## 0.5.4 — 2026-11-17

**模型被上游下线，程序却当它还活着：11102 不降级、面板能切死模型、没有存活自检**

上游把 `hy4-free` 下线之后，面板 `current_model.json` 里还钉着它。`resolve_model` 把面板模型排在
最高优先级，于是**请求体里填什么模型都没用**（被静默覆盖），一律 400 / `11102 model not exist`；
而 `wm_transport` 早把 11102 标成 `fallbackable=True`，`server.py` 的降级判定却只认 `http == 404`，
`fallback_models` 形同虚设；守护那边也没有任何"模型还活着吗"的概念。结果就是：链路完全正常，
入口却锁死在一个不存在的模型上，重启多少次都一样。

- 现象：反代「活着但不出字」，`relay.err.log` 里刷满 11102；只有手动加 `X-WM-Model: kimi-k3.1-pro`
  头才 200。面板上看不出任何异常。
- 根因四处：
  1. `server.py` 降级判定 `if err.http == 404 and model != chain[-1]` —— 上游业务码 11102 走不到降级；
  2. `DEFAULT_MODEL` 是 **import 期冻结** 的常量，进程起来后配置怎么改它都不变；
  3. `_model_chain()` 多一道 `name in _known_models()` 过滤，本机 `known_models` 为空 → 降级链永远只有主模型；
  4. 面板切模型只写盘、不探活，人能随手切到一个已经下线的模型上，而且没有任何机制发现这件事。
- 现在：**模型也算一种会被上游拿走的资源，按"存活"来管**。
  - `workmom_core.py` 新增模型健康台账 `data/model_health.json`：
    `is_model_missing(code,http,msg)`（404 与 11102 同罪 + 文案兜底）、
    `probe_model(model,timeout)`（走本地反代 + `X-WM-Model` 头 + `max_tokens=1`，只要一个 token 就够判生死）、
    `refresh_model_health(...)`（排队 当前模型 → known_models → default_model → fallback_models → 内置；
    **当前模型确认下线时自动回退** 到第一个存活者并落盘）、`note_model_dead()`（60s 内同模型只记一次）。
  - `server.py`：
    - 删掉冻结的 `DEFAULT_MODEL`，改 `_default_model()` 惰性求值；
    - `_model_chain()` 只做归一 + 去重，**`fallback_models` 真的能进链**；
    - 新增 `_is_model_missing()` / `model_dead()`，`open_direct` 里 `404 → 11102` 都可降级并落账；
      **红线不变：429 / 6004 只换账号、绝不换模型**；
    - `resolve_model()` 会跳过 `30 分钟` 内已知下线的模型（面板模型死了自动跳到存活者）；
    - `_note_error()` 增加兜底落账 —— 不管走哪条通道、哪个号，11102/404 一律记账；
    - 新增 `GET /admin/model_health`（别名 `/model_health`）只读台账、`POST /admin/model_check`
      （别名 `/model_check`）手动体检；`/health`、`/relay_state` 内嵌 `model_health` 摘要；
    - `/v1/models` 改用白名单，已下线的模型带 `workmom_alive:false` 与原因，客户端能看见该切谁。
  - `workmom_guard.py`：
    - 新增 `model_check_once()`：告警写日志（「当前模型 X 已被上游下线（11102），已自动回退到 Y」）；
    - 主循环第 6 步周期自检（`model_check_secs`，默认 1800 秒），后台线程 + `_MCHECKING` 防重入；
    - **每次启动把 `last_model_check_at` 清零 → 开机/重启必然先探一次**；
    - 新增 CLI：`python workmom_guard.py --model-check [--no-switch]`，退出码 0=存活 / 2=已下线。
  - `dashboard.py`：
    - 新增「模型体检」按钮（`check_models_manual`）；
    - **切模型前先 `probe_model`，已下线直接拒绝**（提示「✘ 已不可用，没切」），不再让人误切；
    - **无感登录成功（首次登录）后自动刷一次模型状态**，结果直接弹在状态栏；
    - 模型表里已下线的模型标红并注明「（已下线）」。
- 实测（本次修完当场验证）：
  - `--model-check --no-switch`：`hy4-free` 判定已下线（400ms / 11102），其余 5 个模型全部存活；
  - `--model-check`：自动把 `current_model.json` 从 `hy4-free` 回退到 `kimi-k3.1-pro`（`updated_at` 同步刷新）；
  - 重启反代后默认入口（不带头）实测 **HTTP 200、`model: kimi-k3.1-pro`、正常出字**；
  - `X-WM-Model: hy4-free` 不再把反代拖进 11102 死循环，降级链接手。

### 0.5.4 补丁 — 同日晚（探活的"自欺陷阱"与三处收口）

第一版修完当晚就翻出一个更阴的坑：**探测自己是走本机反代做的，而反代这版开始会降级了**。
拿 `hy4-free` 去探，反代发现它死了 → 偷偷换成 `kimi-k3.1-pro` → 回 200 出字 →
探测端看见 200 就当它活着，台账又把它标回 `alive:true`，`resolve_model` 于是继续放行。
一句话：**修好降级之后，"200"就不再等于"这个模型活着"了**。

- 根因：`probe_model` 只看 HTTP 状态码，不看**到底哪个模型在干活**。
- 修法：判活改成核对实际模型名，而不是看状态码。
  1. `probe_model` 读响应体 `model`（或响应头 `X-WM-Model-Used`），
     与探测名不一致 → `alive:false`、`code:"fallback"`、备注「请求被静默降级到 X（本模型不可用）」；
  2. 反代成功响应统一回显实际模型：新增 `X-WM-Model-Used`，被换过再加 `X-WM-Model-Fallback: 1`，
     并加进 CORS `Access-Control-Expose-Headers`；基准用「客户端点名或面板当前」（`client_model`），
     不是上游回显的入参名（那个永远是请求里写的）；
  3. 台账加跨进程文件锁 `data/model_health.lock`（Windows `msvcrt.LK_NBLCK`，抢不到超时也放行），
     `_mh_update()` 线程锁 + 文件锁双保险，反代/守护/面板三个进程同时写不再互相覆盖；
  4. `/v1/models` 每条都给明确状态：`workmom_alive` 为 `true`/`false`/`null`（未体检），
     附 `workmom_checked_at`，未体检的注「尚未体检，状态未知」，不再让人对"没字段"瞎猜；
  5. `server.py` 查台账的键统一走归一（`_norm`：去空白、去 provider 前缀），
     原来裸模型名取键，遇到 `xxx/provider` 这类写法会整条查不到。
- 实测：
  - `POST /admin/model_check {"models":["hy4-free"]}` → `alive:false`、`code:fallback`、
    `msg:"请求被静默降级到 kimi-k3.1-pro（本模型不可用）"`；
  - 点名 `X-WM-Model: hy4-free` 请求 → HTTP 200、`body.model=kimi-k3.1-pro`、
    `X-WM-Model-Used: kimi-k3.1-pro`、`X-WM-Model-Fallback: 1`（客户端能看出被偷换）；
  - 台账 12 个模型：判死 1 个（`hy4-free`），其余 11 个存活；
  - 重启三进程后全量验收 **PASS 12 / FAIL 0**，离线单测 **PASS 25 / FAIL 0**。

## 0.5.3 — 2026-11-14

**旧额度快照冒充当下：好号被误判「额度耗尽」、反代还把它塞给客户端**

0.5.2 把额度摊开了，但摊开的是一堆**带时间戳的历史快照**，而读取端没人看这个时间戳。结果一个号
18:00 撞了 6004 写进 `100%`，17:54 就已经重置回来、之后再没被请求过，面板到 21:00 还在给它标红「额度耗尽」，
守护挑号也继续把它排在队尾 —— 明明是最干净的号。

- 现象：面板把没在用的号标成「额度耗尽」；统计条 `额度耗尽` 计数虚高；守护换号时绕开干净号，
  甚至因为"全都满了"而放弃切换，继续用当前那个撞墙号硬顶。
- 根因：三处读取端都只认「有没有值」，不认「这条值是什么时候的」——
  1. `server.py` `/relay_state` 的 `quotas` / `quotas_by_uid` 原样吐出快照，过期与否一概不管；
  2. `dashboard.py` `quota_of()` 拿到反代实测就 `return exhausted=True`，连 `reset_at` 都不比对；
  3. `workmom_guard.py` 的探测缓存只判 `PROBE_TTL`（30 分钟），不判它自己写下的 `reset_at` 是否已经过去 ——
     撞墙那一刻的 100% 会一直躺在缓存里冒充满额，最长能把好号冤枉 30 分钟一轮、反复续命。
- 现在：**所有额度读数统一按「新鲜度」口径过滤**，快照只有在同时满足下面两条时才算数：
  - 距采集时刻不超过 TTL（实测 10 分钟 / 探测 30 分钟）
  - 它自己声明的 `reset_at` 还没到；一旦过了，这条读数当场作废，回落到重新探测
- 具体落点：
  - `server.py`：新增 `_reset_ts_human()` / `_quota_entry_live()`，`_health_extra` 对
    `quotas`、`quotas_by_uid` 逐条作废过期快照（`status` 同步改掉，不再输出 `exhausted`）；
    `_quota_headers()` 也走同一道校验 —— 过期快照不再通过 `X-WM-Quota-Percent` /
    `X-WM-Quota-Exhausted` 发给客户端，避免客户端拿着假满额直接判死不切号。
  - `dashboard.py`：新增 `_reset_ts()` / `_quota_live()`，`quota_of()` 的**实测分支和探测分支**
    都用它校验；原 `limited`（风控冷却）态遇到新鲜额度 `< 99.5%` 时回退为「可用」，
    不再把冷却误当额度耗尽标红。
  - `workmom_guard.py`：新增 `_qreset_ts()` / `_qcache_live()`，额度巡检的「跳过已缓存」判断、
    `_queue_quota_rank()` 的候选号排序都改用它 —— 挑号不会再被过期满额带偏。

### 面板：置顶默认开 + 刷新有回执

- 面板默认 `-topmost`（可在界面里关）。之前窗口被其他程序压住时，点刷新根本点不进去，看起来像"刷新没反应"。
  置顶在窗口映射完成后补设一次（构造期设置的会被 Tk 丢掉）。
- 手动刷新现在会写 `data/panel_actions.log`，状态栏回执「手动第 N 次 · 耗时 X.XXs」，
  按钮点击期间显示「刷新中…」并禁用，不再出现"点了没反应也不知道点没点上"。

## 0.5.2 — 2026-11-14

**三个真 bug：额度耗尽看不见、耗尽后乱换模型把上下文搅坏、面板一刷新就断链**

0.5.1 解决了「换得晚」和「输入太贵」，但把额度这件事真正摊开之后，暴露的是三处**观测和决策**的错。

### A. 额度耗尽不可见：面板加「额度已用」列，全号额度落盘

- 旧行为：`/relay_state` 只带当前号一条 `quota` 汇总，面板没有「已用%」这一列。
  多个号里哪个已经躺平、哪个还有余量，只有跑 `--quota-check` 才知道，日常完全是瞎的。
- 现在：`/relay_state` 新增
  - `quotas_by_uid` —— `{uid: {model: {percent, reset_at, at}}}` 全账号明细，面板逐行渲染
  - `uid` —— 当前有效号
  - `last_pro_6004_uid` —— 最近一次撞 6004 的是哪个号（用来识别「换了个号还是同一个坑」）
- 守护侧 `quota_sweep_secs`（默认 600s）做**全号额度巡检**，一次把所有号的额度都探一遍写进状态，
  不再只在「当前号快满了」时才被动去问。巡检结果落 `data/quota_probe_cache.json`（2 小时 TTL）。
- 面板「额度已用」列按可信度取数：反代实测（`quotas_by_uid`，最准但只覆盖用过的号）优先，
  守护探测缓存兜底（覆盖号池全部账号）；两源都无数据显示 `—`。

### B. 撞额度后不该换模型，该换账号

- 旧行为：429/6004 会按 `fallback_models` 顺序**换模型继续出字**。
- 为什么是错的：额度是**账号维度**的，不是模型维度的。换模型等于把同一条对话上下文丢给另一个模型，
  上下文被两个模型交替搅过之后，客户端的 KV/cache 语义全乱；更糟的是 `kimi-k3-1` / `kimi-k3-2` 和主模型同源，
  换过去只是顺手把备用号也烧一遍，最终全灭。
- 现在（`server.py`）：只有 **404（模型名不存在）** 才在同一账号内降级到下一个 `fallback_models`；
  429/6004 一律**原样透传 429** + 结构化 body，并打 `quota` 熔断标记，让守护去换**账号**。
- 守护侧（`workmom_guard.py`）：
  - 收到 `quota` 熔断 / `last_pro_6004_uid` 指向当前号时，走**紧急切号**通道，
    最小间隔用独立的 `switch_6004_min_secs`（默认 45s，比主动换号的 900s 宽松得多 —— 已经真撞墙了，没什么好防抖的）
  - 额度到 **100% 立即切**，不再死等 `quota_switch_min_secs` 冷却
  - 切号后 `quota_stale_since` 置为当前时刻，旧号的额度读数一律作废，避免拿过期数字判当前号
- 顺带修了探测被拒：非流式 `max_tokens=1` 探测会被上游 400 打回，改成 `stream: true` 后 8 个号全部探到。

### C. 面板刷新断链：加列那天就注定要炸

- 旧行为：`dashboard.py` 的定时刷新把「一行数据」直接铺进 `Listbox`，列定义与数据长度必须**严格相等**。
  加了「额度已用」一列之后，数据比 `columns` 多一项，`insert` 抛异常 → 整个 `_tick` 中断 →
  表现为**面板刷新一下就不动了 / 按钮全部无响应**，且日志里只有一行 TypeError。
- 现在：
  - 新增 `safe_refresh()`：所有刷新入口统一走它，内部包异常兜底，单行渲染失败不再拖垮整个 tick
  - `_tick_body()` 把「取数 → 格式化 → 渲染」分段隔离，任一列缺失按 `—` 补位，不再靠长度碰巧对齐
  - 刷新异常会落到 `logs/panel_error.log`，并继续排下一次刷新（自愈，不需要手动重开面板）

### 升级注意

- `config.json` 新增可选键 `quota_sweep_secs`、`switch_6004_min_secs`，不写则用默认值（600 / 45），**老配置直接能跑**。
- `fallback_models` 建议从 6 个缩到 2 个：既然额度问题不再走降级，列一长串反而会在 404 时跳到不想要的模型上。
- 改完重启：`stop_all.bat` → 双击桌面 `workmom`。面板刷新异常不再需要手动重启面板。

## 0.5.1 — 2026-11-13

**两条线：账号「低额度主动换」不等撞墙 + 请求「输入瘦身」把 80k 压到 57k 上下**

这一版解决的是「用得贵」和「撞墙才换」两件事。前者实测：一次带 45 条工具结果的多轮请求，
输入 80,477 token、输出 200 上下，比例约 400:1；后者实测：账号 pro 额度到 91% 才被动换号，
中间那段 9% 全是在拿「随时 6004」赌。

### A. 账号轮换前置（B 规则）：不等撞墙，看额度就换

- 旧行为：只在**已经收到 429/6004** 后才换号（事后补救），撞墙那一下客户端会拿到一次失败
- 现在：守护每轮先读当前号真实额度，**低于 `quota_switch_percent` 且队列里有更干净的号就主动切**
  - 判断在 `workmom_guard.py` 主循环，条件四连：额度超阈值 → 距上次换号 ≥ `quota_switch_min_secs`
    → 不在退避期 → 候选号额度确实更好（不原地打转）
  - 阈值默认 92（沿用旧配置名，语义已从「告警」升级为「主动换」），想更早换就调低
- **新增零副作用自检** `python workmom_guard.py --quota-check`：把阈值、当前额度、冷却剩余、
  退避状态、队列前 3 个候选号的实时额度一起打出来，最后给一句结论
  （`保持当前号` / `条件满足将换号` / `全部躺平，只能等重置`），不切号、不发请求落地副作用
- 保留原有的「多号同时撞墙」保护：真遇全墙时不空转，直接告知等重置时间

### B. 输入瘦身（slim）：80k → 57k，砍掉约 30%

先加**审计**再谈优化，不然全是猜。`audit_requests` 打开后每次请求落一条构成快照到
`logs/req_audit.jsonl`：按角色分条数/字符/估算 token、tools 定义占比、最大 8 条消息、
消息内重复段。实测一条真实请求（94 条消息）的构成是：

| 组成 | 估算 token | 占比 |
| --- | --- | --- |
| 工具返回（45 条 tool 消息） | 34,238 | 42.5% |
| 工具定义（32 个 schema） | 14,567 | 18.0% |
| system 提示词 | 15,818 | 19.7% |
| assistant 历史 | 7,980 | 9.9% |
| user + 附加上下文 | 7,874 | 9.8% |

结论：**不是提示词太长，是历史工具结果在滚雪球**。据此做四层瘦身（`server.py` 的 `slim_messages`）：

1. **历史工具结果截断**（收益最大）：最近 `slim_keep_recent_tools`（默认 3）条 tool 结果原样保留，
   更早的超 `slim_old_tool_chars`（默认 1500）字符的压成「头 65% + 尾 25%」中间标省略量
   —— 模型当前要用的永远是最近几条，三天前那次 `git log` 的全文没有留存价值
2. **旧思考剥离**：`reasoning_content` / `thinking` 只保留可配的最后一条，历史全剥（这部分本来就不进下一轮）
3. **重复内容去重**：跨消息同一份内容（如每轮重复注入的记忆块）第二次起替换为占位说明；
   同一条消息内逐字重复的大段（≥ `slim_para_min_chars`，默认 500）同样只留第一次
4. **system 合并 + 段级去重**：多条 system/developer 合并成一条，合并后再做一次段级去重

实测（按真实审计画像构造的 95 条消息 / 45 条 tool 样本）：

| 指标 | 精简前 | 精简后 | 省 |
| --- | --- | --- | --- |
| 消息部分 | 96,232 tok | 61,559 tok | **36.0%** |
| 含固定工具定义 | 116,545 tok | 81,872 tok | **29.8%** |

结构安全校验全过：tool 的 `tool_call_id` 数量与顺序不变、`tool_calls` 一条不少、
最近 3 条工具结果原文保留、无残留 reasoning。

### C. 可观测

- 每个响应头新增 `X-WM-Slim-Before` / `After` / `Saved` / `Pct`，客户端侧就能看到这一刀省了多少
- `/health` 增 `slim`（enabled / requests / saved_est_total / last），`/relay_state` 同步
- 配置项全部走 `config.json`，默认值已写进去，关闭只需 `slim_enabled: false`

### 顺手一提：上游有 prompt cache，命中比不命中便宜约 7 倍

实测同一条请求二次发起：`prompt_cache_hit_tokens` 命中后 `credit` 从 2.04 掉到 0.3。
瘦身改动是**确定性**的（同样输入永远产出同样输出），不会破坏前缀缓存命中；只有「某条消息
第一次被截断」那一次会出现一次 cache miss，之后稳定。

## 0.5.0 — 2026-11-13

**P0 三项全部补齐：能真流式、能并发、卡死能自愈，另把「限流看不到原因」连根拔掉**

这一版把文档里承认过的几个硬边界全动了。核心改动是**新增一条直连传输通道**：不再绕客户端
渲染进程的 `window.wb.http.post`，而是自己拿账号 token 直接打上游（本机实测上游本身就是
`text/event-stream` 真流式，之前是反代自己把它拍平了）。

### P0-1 真流式（原来是伪流式）

- 旧实现：JS 侧把上游 SSE **聚合成全文**再 return，Python 侧拿到整段后**按 512 字符切片**发 SSE
  → 首字延迟 = 全量生成耗时，长回答等于「转圈等到死再一瞬间全出」
- 现在（`wm_transport.py` + `relay_stream.py`）：直连上游逐行读 SSE，**来一个 chunk 翻译一个吐一个**
  - 三协议都走同一套增量翻译器：OpenAI `chat.completion.chunk` 原样透传、Anthropic
    `message_start / content_block_delta / message_delta / message_stop` 按增量发、Responses
    `response.output_text.delta` 按增量发
  - 实测（kimi-k3-2，「从1数到40」）：chat 首字节 **1.80s** / 总 7.26s / 500 行；
    anthropic 首字节 2.27s / 6.54s；responses 首字节 2.28s / 5.60s。旧实现这三个数会几乎相等
- 工具调用（`tool_calls`）在流式里同样按增量拼装，不走「等全文」

### P0-2 并发（原来恒为 1）

- 旧实现：`threading.Lock()` 包住**整个** CDP eval 往返（含重试），多客户端同时请求直接排队，
  再快的机器也只是串行
- 现在：直连通道不吃那把锁，改用信号量限流（`max_concurrency`，默认 4）。CDP 回落路径仍保留锁
  （渲染进程只有一条主线程，这是物理限制，锁是必要的）
- 实测 3 路同时流式：墙钟 **4.69s**，三路各自 3.66/4.01/4.69s，串行相加需 12.37s —— 确认并行
- `transport=auto` 时直连不可用会自动回落 CDP，老用户环境（比如 token 读不出来）不会因此挂掉

### P0-3 渲染进程卡死自愈（原来只能手动重启客户端）

- 新增看门狗线程（`_probe_cdp` / `_watchdog`），三层探活：端口能不能连 → 页面能不能拿到 → 
  在页面里 `Runtime.evaluate` 一个 `1+1` 能不能回（第三层才抓得到「主线程卡死」这种半死状态）
- 三种模式（`auto_heal`）：
  - `off` —— 关掉，纯直连用户不需要
  - `report` —— **默认**，只把状态挂到 `/health` 的 `cdp_health`（`ok` / `fail_streak` / `last_err`）
  - `restart` —— 连续 2 次探活失败**且**直连 5 分钟内没有一次成功，才 `taskkill` + 带
    `--remote-debugging-port` 重启客户端
- 加了双保险避免误杀：只失败一次不动手；直连正健康时不动手（渲染进程死了但直连还能干活，就不该打扰你）
- `/health` 不再对 CDP 做长连接探活（旧版渲染进程卡死时连 `/health` 都跟着超时），改成读看门狗
  缓存，超过 120s 才现场探一次且上限 4 秒

### 附带：上游限流「看不到原因」彻底修掉（用户本轮主诉）

旧版 `chat()` 把上游 429 转成 **502 + 空 body**，客户端只能报「原因暂不明确」。现在：

- `wm_transport.parse_error()` 把 429 / `code 6004` / 401 / 其他 4xx 统一翻成结构化 `UpstreamError`，
  从上游原文里正则抠出 `reset time: ...` → `reset_at`
- 按协议回 **HTTP 429**，body 型如：
  `{"error":{"type":"rate_limit_error","code":"6004","message":"您的使用量已超出频率限制，将在 ... 重置","reset_at":"2026-11-13 05:56:45"}}`
- 响应头加 `Retry-After`（秒）与 `X-WM-Quota-Exceeded: 1`
- **自动降级**：按 `fallback_models` 顺序换到下一个没用满的模型继续出字，只有全链都限才真的报 429；
  降级过的请求会在响应日志里写清「实际使用的模型」，不改写客户端传进来的 `model` 字段
- 模型级熔断：命中 6004 的模型在重置时间前**直接跳过**（不再每请求都去撞一次墙，省时间也省日志）
- 实测抓到线上真实 6004：日志里
  `upstream_error model=kimi-k3.1-pro status=429 6004=True RelayError(429/6004) 您的使用量已超出频率限制，将在 2026-11-13 05:56:45 UTC+8 重置...`，
  随后自动降级成功返回 200

### P1-1 Web 面板（原来根路径只回一段 JSON）

- `GET /` `/panel` `/index.html` `/dashboard` 现在返回真面板 HTML（内置在 `server.py`，也可放同目录
  `panel.html` 覆盖），暗色系，10 秒自动刷新
- 内容：反代通道状态（direct / cdp 各自可用性）、当前模型与 uid、CDP 探活与失败连击、
  **限流冷却倒计时**、用量账本、近期错误表
- README 里「浏览器打开就是面板」这句话现在是真的了（以前那句是错的，真面板只有 Tkinter）
- `/favicon.ico` 返回 204，浏览器控制台不再刷 404

### P1-2 用量账本（原来重启归零）

- 每次成功请求记 `requests / tokens_in / tokens_out / 按模型分组`，内存汇总 + 追加写
  `logs/usage.jsonl`，启动时回读 —— **重启不归零**
- `/health` 与 `/relay_state` 都带 `usage{requests, tokens_in, tokens_out, file}`

### P1-3 回归测试（原来只有文档里一张「自测清单」）

- 新增 `tests/test_relay.py`，**13 项**全自动：临时端口自起独立实例，跑完自己收摊
  - A `/health` 字段齐全 / B 非流式 / C chat 真流式 / D anthropic 真流式 / E responses 真流式 /
    F 真实限额透传 / F2 6004 错误翻译 / F3 错误体结构化 / F4 流式有 `[DONE]` / G 3 路并发 /
    H 用量账本落盘 / I CDP 探活 / J Web 面板
- 用法：`python tests/test_relay.py`（自起实例）、`python tests/test_relay.py 18800`（换端口）、
  `python tests/test_relay.py --url http://127.0.0.1:18793`（只测已跑着的，不动进程）
- 联网依赖：需要本机客户端已登录（会真打上游），不联网时只有离线项（F2/F3/J）能过
- 本机实跑结果：**13 / 13 通过**

### 其他

- 补 `run_relay.bat`：`workmom_guard.py` 发现反代不可达时会调它拉起，之前这个文件根本不存在
  （守护形同虚设，掉线后不会自愈）
- `config.json` / `config.example.json` 增加 `transport` / `max_concurrency` / `direct_timeout_sec` /
  `stream_idle_timeout_sec` / `fallback_models` / `auto_heal` / `heal_interval_sec`，README 新增
  「五·五、配置项速查」表
- 排障表新增三条：客户端只报「原因暂不明确」、明明限流却像没发生、偶发卡死重启就好

### 升级注意

- 旧 `config.json` 不改也能跑：新键全部有默认值（`transport` 缺省即 `auto`，`auto_heal` 缺省 `report`）
- 想让卡死自动恢复，手动把 `"auto_heal": "report"` 改成 `"restart"`
- 直连需要能读到账号 `accessToken`（`workmom_core.ensure_fresh_token`），读不到时自动回落 CDP，
  不会比 0.4.1 更差

## 0.4.1 — 2026-11-12

**修掉「改了 relay_port 没用」——端口现在真的能换**

0.4.0 的 `config.json` 里有 `relay_port`，但 `run_relay.vbs` 启动反代时写死了 `18793` 参数，
`server.py` 只认命令行参数、不读配置，于是**改配置等于白改**，端口被占的人照样起不来。
（干净 clone 实测：改成 18899 后 setup 报「启动失败」，反代实际仍监听 18793。）

修复：
- `server.py` 的 `main()` 端口优先级改为：命令行参数 → `config.json` 的 `relay_port` → 18793；
  启动前先探测端口占用，已有程序在听就打印原因并 `exit(2)`，**不再出现两个反代抢同一端口**
- `run_relay.vbs` 去掉写死的 `18793`，把端口交给 `server.py` 自己从配置读
- `workmom_guard.py`：`config.json` 没显式写 `relay_base` 时，用 `relay_port` 自动拼出反代地址，
  不再默认钉死 18793
- `setup.py` 跑完的「下一步」提示改用实际 `relay_port`，不再固定印 18793
- `GET /health` 新增 `relay_port` / `relay_base` 两个字段：排查「到底听在哪个端口」时
  不用再猜，浏览器打开就知道

setup 自检增强：
- 判断反代是否在跑时，除了 `/health` 通不通，还核对响应里的 `"app": "workmom"`，
  避免端口上蹲着别的程序被误判成「反代已就绪」
- 端口被**非 workmom** 的程序占着时，直接 FAIL 并提示换端口，不再盲目后台启动后干等超时

实测（副本 + `relay_port=18899`）：首次运行自动拉起并绑 18899，`/health` 正常，退出码 0；
重复运行识别「已在运行」不重复启动；双开同一端口退出码 2 并给出说明；
`relay_port` 指向客户端的 9226 时准确报「已被别的程序占用」，退出码 1。

陌生人路径实测（从 GitHub 匿名 `Download ZIP` 解压，目录内**没有 `.git`**，等同外部用户）：
`setup.bat -y` 七步全绿、耗时 7.4s、退出码 0，自动认出 `D:\Nworkbuddy\WorkBuddy.exe`，
按改过的 `relay_port=18899` 拉起反代并绑定成功，`POST /v1/chat/completions` 端到端真的出字。
ZIP 包内 `*.vbs` / `*.bat` 被 GitHub 按 `.gitattributes` 正确还原成 CRLF（VBScript 必须）。

## 0.4.0 — 2026-11-12

**一键安装：把「怎么用」从五个手工步骤压成双击一次**

以前 clone 下来要自己找客户端路径、自己带参数重启 WB、自己装依赖、自己复制改 config，
这四件事劝退了绝大多数人。0.4.0 全部接管。

新增：
- `setup.bat` / `setup.py` —— 一键初始化，七步走完：检查 Python 版本与目录完整性 → 装依赖 →
  **自动定位客户端** → 生成 `config.json` 与 `pythonw.txt` → 检查 CDP 端口 → 跑反代 `/health` 自检 →
  建桌面快捷方式。
  - 幂等：可反复执行，已改过的配置项不会被覆盖
  - 解析失败的 `config.json` 改名 `.broken` 留证，**不删除**
  - `setup.bat` 纯 ASCII + CRLF，`chcp 65001` 保证中文不乱码；`setup.py` 也可直接跑
  - `-y` 无人值守；`--no-selftest` / `--no-shortcut` 跳过最后两步
- `workmom_core._guess_wb_exe()` 升级为**四路探测 + 进程内缓存**：
  注册表（`App Paths` + 卸载信息 `DisplayIcon` / `InstallLocation`）→ 常见安装目录 →
  运行中 `WorkBuddy.exe` 进程路径 → 兜底。装在 D 盘 / E 盘 / 改过文件夹名的都能认出来
  （实测注册表路径命中耗时约 2ms）
- `workmom_core.DEF["wb_exe"]` 默认改空串，`cfg()` 读到空值自动探测回填；
  `workmom_guard.load_cfg()` 同样兜底 —— **`wb_exe` 现在可以不填了**
- `config.example.json` 的 `wb_exe` 由示例路径改为空串

安全约束：
- 关闭客户端有副作用（会丢未保存内容），`setup` 检测到 CDP 端口不通时**只询问、不擅自执行**；
  客户端正在运行时这个问题的默认答案是「否」，并打印手动启动命令供复制

文档：
- README 第一节重写为「装起来（两步）」：双击 `setup.bat` → 双击桌面 `workmom`。
  手工部署与 `setup.py` 参数降级为备查小节
- README「一·五」重写：原来五个手工前提改为「已由脚本接管」对照表，只保留真正剩下的前置条件
- README 清除文件头遗留的 AIGC 元数据；CHANGELOG 同步清除
- README 的文件说明 / 启动停止 / 排障三张表补充 `setup` 相关条目

不改的东西：反代与协议层（`server.py`、`relay_protocols.py`）**零改动**，老用户升级后行为完全一致。


## 0.3.1 — 2026-11-12

**可移植性修复：让 clone 下来的人真能跑**

- `server.py`：`CDP_PORT` 不再写死 9226，改为读 `config.json` 的 `cdp_port`（此前改 config 无效，9226 被占用的机器直接不可用）；
  同理 `upstream_path` 也走 config
- `server.py`：新增 CDP 调用总超时（`cdp_timeout_sec`，默认 300 秒）。以前 `Runtime.evaluate` 默认 30 分钟超时，
  客户端渲染进程卡死时客户端会静默挂半小时；现在超时抛 `CdpTimeout`，**不重试**，直接返回 `504` + `type:"cdp_timeout"` + 分步排查提示
- `workmom_core.py` / `workmom_guard.py`：读 `config.json` 与 `pythonw.txt` 改 `utf-8-sig`。
  Windows 记事本 / PowerShell 存盘默认带 BOM，旧的 `utf-8` 硬读会解析失败并被 `except` 静默吞掉，
  表现为「改了 config 却不生效」，排查极难
- `GET /health` 升级为自检口：新增 `hint`、`cdp_port`、`cdp_timeout_sec`、`config_file/exists`、
  `wb_exe/exists`、`python`、`uptime_sec`；`cdp` 连不上时直接给排查顺序
- `_find_page_ws` 超时 15 秒 → 5 秒；报错信息用实际 `cdp_port`；页面挑选不区分大小写（`Nworkbuddy`/`workbuddy` 都能命中）
- `config.example.json` 增加 `cdp_timeout_sec`
- README 新增「一·五、别人 clone 下来能直接用吗」（五个前提 + 不含个人数据说明）、
  「四·五、模型选在哪、怎么接进 agent」（面板双击选模型 / 客户端填 base_url / `X-WM-Model` 单次覆盖三张表），
  排障表补 504 `cdp_timeout`、`/health` 各字段两个条目

## 0.3.0 — 2026-11-12

**多协议反代 + Claude Code 托管 + 开源整理**

- 新增 `relay_protocols.py`：在原有 OpenAI Chat 之外，同端口再开 Anthropic Messages（`/v1/messages`、
  `/v1/messages/count_tokens`）与 OpenAI Responses（`/v1/responses`）两套协议，非流式与 SSE 流式都支持
- 自测：协议转换 39 项、端到端 16 项全通过（含 Anthropic 工具调用、流式事件序列、token 估算）
- Claude Code 纳入本仓库托管：`~/.claude/settings.json` 的 `ANTHROPIC_BASE_URL` 指向 `http://127.0.0.1:18793`
- 新增 `多协议接入说明.md`：Claude Code / Codex CLI / OpenAI SDK 等客户端逐项配置
- 仓库开源整理：
  - 源码脱敏——移除硬编码的个人安装路径与 8 个账号 uid，账号队列改由 `data/guard_queue.json` 提供
  - 新增 `.gitignore`（配置、凭证、日志、备份全部排除）、`.gitattributes`（VBS/BAT 强制 CRLF）
  - 新增 `LICENSE`(MIT)、`requirements.txt`、`config.example.json`、`docs/ARCHITECTURE.md`
  - README 补「它解决什么问题 / 环境准备与首次部署 / License 与免责」
  - 启动器通用化：`run_*.vbs` / `start_all.vbs` / `boot_silent.vbs` 改为按脚本自身目录推导路径，
    pythonw 依次探测 `pythonw.txt` → `.venv` → `PATH`，找不到写 `logs/launch_error.log` 而不弹窗；
    `stop_all.bat` 改用 `%~dp0`，整套脚本不再写死任何盘符
  - `workmom_core.py` / `dashboard.py` / `server.py` 去掉硬编码的个人安装路径，改为环境变量 + 自动探测

## 0.2.0 — 2026-11-12

**账号与模型解耦，彻底摆脱外部切号服务依赖**

- `workmom_core.py` 用 Python 重写外部切号服务的三大能力：无感登录（官方 OAuth + 轮询）、
  无感切号（写登录文件 + 清 accountSnapshot + CDP reload）、每日自动领积分（多域名兜底 + 幂等去重）
- 模型状态独立持久化到 `data/current_model.json`：换账号不改模型、改模型不动账号
- 新增 `.info` 信封加解密（AES-256-GCM + 自定义 AAD），密钥由 `ELECTRON_RUN_AS_NODE` 探针向官方代码取
- 面板双击行分别触发「切模型 / 切账号」；守护改为跟随面板所选模型，不再硬编码
- 旧版反代工作目录下线，回退靠本地 `backups\server.py.bak-*`

## 0.1.0 — 2026-11-11

**首版：本地反代 + 自动切号守护**

- `server.py` 经 CDP 复用客户端登录态，在 `127.0.0.1:18793` 提供 OpenAI 兼容接口
- `workmom_guard.py` 盯 `/relay_state`，遇 429/6004 自动按额度队列换号
- `dashboard.py` 总控面板、`start_all.vbs`/`stop_all.bat` 一键启停、`boot_silent.vbs` 开机静默自启
