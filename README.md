# workmom —— WorkBuddy 账号 / 模型 总控（自研，不依赖 WorkDaddy）

一个本地小工具集，把 WorkBuddy 桌面端的「账号」和「模型」拆成两个互不干扰的维度来管：

- **账号**：无感登录新号、无感切号（不重启 WorkBuddy）、每日自动领积分
- **模型**：随时切换，持久化在本地；换账号**不会**改模型，改模型**不会**动账号
- **反代**：`http://127.0.0.1:18793`，OpenAI 兼容，给 Marvis 等客户端当上游

---

## 零、它解决什么问题

WorkBuddy 桌面端把「用哪个账号」和「用哪个模型」绑在一块：换号要退出重登、换模型要重新点、额度用满了只能干等。
workmom 把这两件事拆开，并且把 WorkBuddy 已经登录好的渲染进程直接当成本地 LLM 网关来用：

- 对外只暴露一个本机回环地址 `http://127.0.0.1:18793`，同时说三种协议（OpenAI Chat / Anthropic Messages / OpenAI Responses）；
- Claude Code、Codex CLI、各类 OpenAI 兼容客户端只要把 base_url 指过来，就能借 WorkBuddy 的额度干活；
- 账号、模型各自独立切换，互不影响；额度爆了自动换号，客户端全程无感。

## 一、装起来（三步）

前面不需要看别的东西，就三步。

**第 0 步：把整个目录弄到本地**（二选一）

| 方式 | 怎么做 | 适合谁 |
| --- | --- | --- |
| 下载 ZIP | 页面右上绿色 `Code` → `Download ZIP` → 解压到任意普通文件夹，比如 `D:\workmom` | 不装 git 的人 |
| git clone | `git clone https://github.com/youbewow/workmom.git D:\workmom` | 想随时 `git pull` 更新的人 |

两点要留意：
- **要整个目录，不要只下单个文件。** `server.py` 离开 `workmom_core.py` 等同伴跑不起来。
- **别放在 `C:\Program Files` 这类受保护目录。** 脚本要写 `config.json` 和 `logs\`，放这些地方会因为权限失败。桌面、D 盘、用户目录都可以。

**第 1 步：双击 `setup.bat`**

它会把该做的事一次做完，全程中文提示，缺什么当场问你：

| 步骤 | 做什么 | 出问题会怎样 |
| --- | --- | --- |
| 1 | 检查 Python 版本（要 3.9+）和目录完整性 | 提示去哪装、装的时候要勾什么 |
| 2 | 检查并安装 `websocket-client`、`cryptography` | 给出换清华源重试的命令 |
| 3 | **自动定位 WorkBuddy.exe**（注册表 → 常见目录 → 运行中进程 → App Paths） | 给下载地址，也可手工粘路径 |
| 4 | 生成 `config.json`（保留你改过的项）和 `pythonw.txt` | 坏掉的 config 改名 `.broken` 保留，不删 |
| 5 | 检查 CDP 调试端口，不通会先问你 | 给出手动启动命令 |
| 6 | 拉起反代跑一次 `/health` 自检 | 告诉你去哪个日志里找 |
| 7 | 在桌面建 `workmom` 快捷方式 | 提示直接双击 `start_all.vbs` |
| 8 | **注册自愈守护计划任务**（每 5 分钟体检 + 登录即跑一次） | 打印失败原因和手工注册命令；`--no-watch` 可跳过 |

两个以前最劝退的点，现在都不用管了：

- **WorkBuddy 装在哪都行。** 以前要手工把 `wb_exe` 改成实际路径，而这台机器可能装在 D 盘、E 盘或改过文件夹名。现在脚本从注册表卸载信息、App Paths、常见安装目录、正在运行的进程四个地方找，找到就自动写进配置。
- **调试端口不用自己加参数。** 以前必须手动退出 WorkBuddy，再用命令行带 `--remote-debugging-port=9226` 启动。现在脚本检测到端口不通会**先问你**：WorkBuddy 在跑就问「要重启它吗（默认否）」，没跑就问「现在启动吗」。关掉它会丢未保存的东西，所以默认不替你做主。

**第 2 步：双击桌面的 `workmom` 快捷方式**

等价于双击仓库里的 `start_all.vbs`，一把拉起反代 + 守护 + 面板。浏览器打开 `http://127.0.0.1:18793` 就是面板。

要在 Claude Code / Codex CLI / Marvis 里用，把 base_url 指向 `http://127.0.0.1:18793`，详见「四·五」。

**就这三步。** 下面是备查细节。

### 手工部署（不想用脚本，或脚本卡住时）

```powershell
cd <你 clone 下来的目录>
pip install -r requirements.txt
copy config.example.json config.json     # wb_exe 留空也行，运行时会自动探测
python server.py 18793                   # 反代
python dashboard.py                      # 总控面板（另开窗口）
```

同一个脚本的非交互用法：

```powershell
python setup.py                # 交互式，等同双击 setup.bat
python setup.py -y             # 全用默认值；关 WorkBuddy 这类动作仍然默认不执行
python setup.py --no-selftest  # 跳过第 6 步反代自检
python setup.py --no-shortcut  # 不建桌面快捷方式
python setup.py --no-watch     # 不注册自愈守护计划任务
```

脚本是幂等的，重复跑不会破坏已有配置，随时可以再来一次。

**WorkBuddy 必须带调试端口启动**（用 `setup.bat` 会自动处理，手工部署时的验证方法）：

```powershell
# 路径换成你自己的实际位置，不知道在哪就直接搜 WorkBuddy.exe
& "D:\Nworkbuddy\WorkBuddy.exe" --remote-debugging-port=9226
```

浏览器打开 `http://127.0.0.1:9226/json/version` 能返回 JSON 即通。想常驻就改快捷方式的目标，在 exe 路径后加
` --remote-debugging-port=9226`，或用 `boot_silent.vbs` 接管启动。

想后台常驻：双击 `start_all.vbs`（反代 + 守护 + 面板），或把 `boot_silent.vbs` 的快捷方式丢进
`shell:startup` 做开机静默自启。

**pythonw 从哪来**：几个 `run_*.vbs` 按顺序找解释器——同目录 `pythonw.txt`（一行，写 pythonw.exe 的完整路径）
→ 同目录 `.venv\Scripts\pythonw.exe` → 系统 `PATH` → 再扫一遍常见安装位（`%LOCALAPPDATA%\Programs\Python`、
`%ProgramFiles%`、系统盘 `Python3*`，取版本号最高的那个）。都没有时不会弹窗，而是把原因写进
`logs/launch_error.log`。`setup.bat` 会自动把 `pythonw.txt` 写好；装了 Marvis 之类自带 Python 的客户端，
想换成它的 `pythonw.exe`，改这一个文件就行。

### 自愈守护：崩了会自己起来

反代或面板哪次挂了、被别的程序顶了端口、重启后忘了双击快捷方式，不用你管——`wm_watch.py` 会定期做一次
**幂等体检**：探反代 `/health`（要它自己答 `app == "workmom"`，端口被别人占着就不去抢）、看有没有
workmom 面板窗口，缺哪个拉哪个，结果写进 `data/watch.json`。同一时刻只跑一份（`data/watch.lock`）。

`setup.bat` 第 8 步会把它注册成 Windows 计划任务，两个任务，**缺一不可**：

| 任务名 | 触发 | 作用 |
| --- | --- | --- |
| `workmom-watch-5m` | 每 5 分钟 | 机器开着就一直盯着 |
| `workmom-watch-onlogon` | 登录/开机 | 开机后立刻体检一次，不必等第一个 5 分钟 |

任务名必须不同：老版本 `--print-task` 打的两条命令用的是同一个名字 `workmom-watch`，照着建第二条会把
第一条覆盖掉，结果只剩登录触发、每 5 分钟那条悄悄没了。0.8.26 起由 `--install` 一次性建两个不同名任务。

```powershell
python wm_watch.py --check      # 只体检，不动手（排障先跑这个）
python wm_watch.py --ensure     # 体检并自愈
python wm_watch.py --install    # 注册/重建两个计划任务（幂等，自带回读校验）
python wm_watch.py --status     # 查两个任务在不在、下次几时跑
python wm_watch.py --uninstall  # 卸载
python wm_watch.py --print-task # 不注册，只打印等价的 schtasks 命令
```

几个装机时容易踩的点，脚本已经替你处理：

- **解释器不写死。** 按当前解释器 → `WORKMOM_PYTHON` 环境变量 → `PATH` → 常见安装位依次找，还要求选中的
  解释器真能 `import cryptography, requests`，否则继续找下一个。所以换台机器、换个用户名、装在别的盘都认。
- **用 `pythonw.exe` 跑。** 每 5 分钟闪一次黑框谁都受不了。
- **顺手校正 `pythonw.txt`。** 守护注册好了但双击快捷方式起不来，通常就是这里指了条不存在的路径。
- **优先以最高权限注册，拿不到就自动降级。** 计划任务默认用非提升令牌，一旦 Python 安装目录的 ACL 继承
  被破坏（本机 `Python311\Lib` 下就有 12 个子目录中过招，只剩 `BUILTIN\Administrators` 一条显式规则），
  非提升进程连 `encodings` 都 import 不了，pythonw 静默 `exit 1`，`schtasks` 的 Last Result 只显示 `1`，
  查不出任何原因。所以先试 `/RL HIGHEST`，非管理员账户注册失败会自动退回普通权限。
- **无控制台时不丢输出。** `pythonw.exe` 下 `sys.stdout` 是 `None`，直接 `print` 会抛异常让进程以 exit 1
  收场，看着像守护坏了。0.8.26 起输出改写到 `data/watch_run.log`。
- **同一台机器放两份 workmom。** 设环境变量 `WORKMOM_TASK_SUFFIX=xxx`，任务名会变成
  `workmom-watch-5m-xxx`，互不覆盖。

排障看三处：`data/watch.json`（最近一次体检结论）、`data/watch_run.log`（无控制台时的输出）、
`data/watch.lock`（谁在跑）；`schtasks /Query /TN workmom-watch-5m /FO LIST /V` 看 `Last Result`
是不是 `0`。

## 一·五、别人 clone 下来能直接用吗

**能，双击 `setup.bat` 就行。** 以前有四道手工门槛，现在都被脚本接管了：

| 以前要你手工做的事 | 现在 |
| --- | --- |
| 自己找出 WorkBuddy 装在哪，改 `wb_exe` | 四路自动探测（注册表 / 常见目录 / 运行中进程 / App Paths），装任意盘都认 |
| 自己退出 WB，再用命令行带 `--remote-debugging-port=9226` 重启 | 检测端口，不通会问你要不要重启，并自带等待就绪（最多 120 秒） |
| 自己 `pip install -r requirements.txt` | 自动检查缺哪个装哪个，失败给换源命令 |
| 自己 `copy config.example.json config.json` 再逐项改 | 自动生成，保留已改过的值；解析失败的文件改名 `.broken` 留证，不删 |
| 自己写计划任务让反代/面板挂了能自动起来 | 第 8 步自动注册 `workmom-watch-5m` + `workmom-watch-onlogon`，解释器、权限、无控制台输出都按本机实际情况适配 |

剩下真正属于「这台机器自己」的、脚本没法替你解决的：

| 前提 | 缺了会怎样 |
| --- | --- |
| 本机装了 WorkBuddy，并登录了**你自己的**账号 | 拿不到登录态和密钥，请求全部失败（脚本会提示没装并给下载地址） |
| 端口 9226、18793 没被占用 | 9226 被占改 `config.json` 的 `cdp_port`；18793 被占改 `relay_port`（**改一处就够**，反代 / 守护 / 面板 / 快捷方式全跟着走）。setup 会先探测端口：发现是别的程序占着会直接报出来让你换，不会傻启动 |
| 账号本身有可用额度 | 这是 WorkBuddy 官方账号体系决定的，跟本仓库无关 |

**仓库里没有任何个人数据**：`config.json`、`data/`、`logs/`、`backups/`、`guard_state.json`、
`rate_limit_ledger.json`、`pythonw.txt` 全在 `.gitignore`，`git clone` 下来是干净的，不会带出别人的账号 uid 或本机路径。

**这版专门修掉的三个「下了用不了」**：

- `CDP_PORT` 以前写死 9226，`config.json` 里改 `cdp_port` 不生效（9226 被占用的人直接废）→ 现在真的读 config；
- `config.json` 带 BOM（Windows 记事本 / PowerShell 存盘默认带 BOM）时配置被静默吞掉，改了不生效 → 现在按 `utf-8-sig` 读；
- `wb_exe` 只认 `%LOCALAPPDATA%\Programs\WorkBuddy` 一种安装位置，装在别的盘就找不到 → 现在四路探测，找不到还会在运行时自动回填。

**做不到的事**：WorkBuddy 官方接口或密钥机制一旦变化，上游调用就会挂。这不在本仓库能控制的范围，
届时更新 `workmom_core.py` 的探测 / 解密逻辑。

## 二、文件说明

| 文件 | 作用 |
| --- | --- |
| `workmom_core.py` | 核心：凭据加解密、账号库、无感切号、无感登录 OAuth、每日签到、模型状态 |
| `server.py` | 反代（默认 listen `127.0.0.1:18793`），经 CDP 复用 WorkBuddy 登录态转发到上游 |
| `dashboard.py` | 总控面板（Tkinter），账号表 + 模型表，双击即切 |
| `workmom_guard.py` | 自动切号守护：盯反代 `/relay_state`，遇 6004 限流自动换号 |
| `wm_watch.py` | 进程级自愈体检器：探反代 `/health` 与面板窗口，缺了拉起；`--install` 注册每 5 分钟 + 登录触发的两个计划任务 |
| `config.json` | 配置：WB 路径、CDP 端口、反代端口、默认模型 |
| `data/accounts/*.info` | 各账号登录态备份（与 WorkBuddy 登录文件同格式，密文原样） |
| `data/current_model.json` | **当前模型**（与账号完全解耦，唯一权威来源） |
| `data/checkin.json` | 各账号每日领积分结果（按 uid + 日期去重） |
| `rate_limit_ledger.json` | 限流账本：哪个号哪个模型、限流到什么时候 |
| `guard_state.json` | 守护状态：上次切号、退避、历史 |
| `logs/` | `workmom.log` / `workmom_guard.log` / `relay.out.log` / `relay.err.log` |
| `relay_protocols.py` | 三协议转换层：Anthropic Messages / OpenAI Responses ↔ OpenAI Chat（非流式 / 兼容用） |
| `wm_transport.py` | **直连传输层**：直接拿 token 走 httpx 打上游，真流式逐行产出、无全局锁、结构化识别 429/6004、模型级熔断 |
| `relay_stream.py` | **增量流式翻译器**：上游来一个 chunk 就吐一个，不再「攒全文再切片」 |
| `panel.html` | （可选）自定义 Web 面板；没有这个文件时用 `server.py` 内置的默认面板 |
| `tests/test_relay.py` | 回归测试：13 项覆盖真流式 / 并发 / 限额透传 / 面板 / 账本 / 看门狗 |
| `run_relay.bat` | 守护发现反代掉了时用它拉起（`run_relay.vbs` 的批处理壳） |
| `config.example.json` | 配置模板，复制成 `config.json` 再改 |
| `pythonw.txt` | （可选，不入库）一行写死 pythonw.exe 路径，供 `.vbs` 启动器使用 |
| `setup.bat` | **一键初始化入口，双击这个即可**。纯 ASCII + CRLF，只负责找 Python 并调 `setup.py` |
| `setup.py` | 初始化脚本本体：定位 WB、生成配置、装依赖、查 CDP、跑自检、建快捷方式（可重复执行） |
| `requirements.txt` | 运行依赖，只有两个第三方包 |
| `docs/ARCHITECTURE.md` | 架构与实现要点：链路、协议层、加密、切号原理、踩过的坑、自测清单 |
| `CHANGELOG.md` | 更新记录 |
| `LICENSE` | MIT |

## 三、启动 / 停止

| 操作 | 方式 |
| --- | --- |
| 全量启动（反代 + 守护 + 面板） | 桌面 `workmom` 快捷方式（`setup.bat` 自动创建）→ `start_all.vbs` |
| 首次安装 / 重装 / 配置坏了 | 双击 `setup.bat`，幂等，随时可重跑 |
| 只开面板 | 桌面 `workmom 总控面板.lnk` → `run_panel.vbs` |
| 开机自启（静默，只反代+守护，不弹面板） | 启动文件夹 `workmom 自启.lnk` → `boot_silent.vbs` |
| 全停 | `stop_all.bat`（只杀**本目录**下的 python 进程，按 `%~dp0` 定位，不认盘符） |

> 所有 `.vbs` 都是**纯 ASCII**写的。别往里面加中文注释——WScript 按 GBK 解析会把下一行吞掉，报「缺少对象: 's'」。

## 四、面板怎么用

- **双击账号行** = 无感切到那个号（写登录文件 + CDP 刷新页面，**不重启 WorkBuddy**，约 3 秒）
  - 那个号正在限流里，会提示；5 秒内再双击一次 = 强切
  - 0.5.8 起**写登录文件前先体检快照**：拿快照里的 token 打一发只读鉴权接口，上游 401 就直接拒绝
    「✘ 没切：X 的快照登录态已被服务端注销，写回去你现在就掉线，已拦住。要切它，先在 WorkBuddy 里重新登录这个号。」
    —— 这种号一旦被写进官方登录位，WorkBuddy 当场 401 登出，还会把当前健康的登录态一起冲掉
  - 「强切」（5 秒内第二次双击）**只跳过限流判断，不跳过体检**；真要硬写死号走命令行 `--force`
  - 被判死的号在账号表里名字前带 `⚠`，扫一眼就知道得重登
- **双击模型行** = 把全部请求切到这个模型。跟换账号**完全无关**，切完账号还是原来那个号
  - 0.5.4 起**切之前先探活**：这个模型要是已经被上游下线，会直接提示「✘ 已不可用，没切」，不会让你切进坑里
- `模型体检`（0.5.4 起）= 当场探一遍当前模型与候选模型还活着没；发现当前模型已被下线会**自动回退**，
  结果直接弹在状态栏。已下线的模型在模型表里标红并注明「（已下线）」
- `+ 无感登录新号` = 生成官方 OAuth 链接并打开浏览器，登录完自动入库，全程不打断 WorkBuddy
- `一键领全部积分` = 给所有号领当日积分（凭证过期会先自动 refresh）
- `一键派喵喵旅游`（0.6.0 起）= 让所有号的喵喵去成长中心旅行，回来带积分礼物。已在家待着的自动派，正在旅行中的跳过并告诉你几点回来
- `领喵喵礼物`（0.6.0 起）= 把已经回站的旅行礼物一次性领掉。没到站的不会被算成失败，会提示「还没回站，预计 MM-DD HH:MM 回来」
- `积分到期分布`（0.6.0 起）= 弹窗看积分按到期时间分桶（24 小时内 / 7 天内 / 30 天内 / 更久 / 未知），并按最近到期排序列出每个号的余额与段数
- 账号表新增两列：`积分最近到期`（越近越红，`credit_expiry_warn_days` 内标红）与 `喵旅行`（在家待着 / 旅行中 X 分钟 / 可领礼物）
- 顶部统计条新增 `24h内过期` / `7天内过期` / `喵旅行在途·待领` 三格，积分和旅行状态一眼看清
- `重启 WB(兜底)` = 只有无感切号失败、CDP 不可用时才用，会重启 WorkBuddy
  - 0.5.7 起**只杀占着自己调试端口的实例**：别家端口（例如 WorkDaddy 的 9222）的实例一律不碰，
    没带端口的普通实例才接管
  - 杀不掉会明确报原因（`kill_failed`），不再"杀失败也照样拉起、白等 120 秒"；
    失败原因落 `data/restart-state.json`，同步出现在 `/health` 的 `wb_restart` 里，
    并在 `restart_fail_cooldown`（默认 600 秒）内不再重复尝试

## 四·五、模型选在哪、怎么接进 agent

一条链路三个点，各管一段，别搞混：

| # | 在哪做 | 干什么 | 落到哪 |
| --- | --- | --- | --- |
| ① 选模型 | `dashboard.py` 面板 → **双击「模型使用情况」表里的那一行** | 决定反代所有请求默认用哪个模型 | `data/current_model.json` |
| ② 接 agent | agent 客户端里填 `base_url` = `http://127.0.0.1:18793` | 让 agent 把请求发到反代而不是官方 API | 该 agent 自己的配置文件 |
| ③ 单次覆盖 | 请求头 `X-WM-Model: glm-5.3` | 这一次请求换个模型，不动面板 | 仅本次请求 |

各类 agent 的落点：

| agent / 客户端 | 配在哪 | 关键字段 |
| --- | --- | --- |
| Claude Code | `%USERPROFILE%\.claude\settings.json` | `env.ANTHROPIC_BASE_URL` = `http://127.0.0.1:18793`；`env.ANTHROPIC_AUTH_TOKEN` = 任意非空串（如 `wb-workmom`）；`model` = 面板选的那个 |
| Codex CLI | `~/.codex/config.toml` | `base_url` = `http://127.0.0.1:18793/v1`，`wire_api = "responses"` |
| Marvis / Cherry Studio / Cline 等 OpenAI 兼容客户端 | 客户端「自定义模型 / API 设置」 | Base URL `http://127.0.0.1:18793/v1`；API Key 随便填一个非空串；模型名填面板当前模型 |

要点：**API Key 填任意非空串就行**——反代不校验 key，真正用的凭证是 WorkBuddy 桌面端已经登好的那套。
完整片段见 `多协议接入说明.md`。

## 五、两条硬规则（设计核心）

1. **选定模型后，换任何账号，模型都是当前这个。**
   模型只存在 `data/current_model.json`，切号逻辑从头到尾不碰它。
2. **选定账号后，改任何模型，账号都是当前这个。**
   切模型只写 `current_model.json`，不碰登录文件、不刷新页面、不动 WB。

## 五·五、配置项速查（`config.json`）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `wb_exe` | 自动探测 | WorkBuddy.exe 路径 |
| `cdp_port` | `9226` | WorkBuddy 的远程调试端口（必须带 `--remote-debugging-port` 启动） |
| `relay_port` | `18793` | 反代监听端口（命令行参数优先） |
| `default_model` | `kimi-k3.1-pro` | 兜底默认模型；真正生效的是 `data/current_model.json` |
| `cdp_timeout_sec` | `300` | 单次 CDP 往返超时 |
| `cdp_wait` | `120` | 兜底重启后等 CDP 就绪的最长秒数，超时记 `cdp_timeout` |
| `restart_kill_foreign` | `false` | 带**别家**调试端口（如 WorkDaddy 的 9222）的实例要不要一起杀，默认不碰 |
| `restart_kill_portless` | `true` | 没带调试端口的普通实例是否接管（杀掉并按自己的 `cdp_port` 重启） |
| `restart_fail_cooldown` | `600` | 一次重启失败后多久内不再重复尝试（秒），`0` = 每次都试 |
| `transport` | `auto` | `auto` 直连优先失败回落 / `direct` 只直连 / `cdp` 只走渲染进程 |
| `max_concurrency` | `4` | 直连通道最大并发（超出排队） |
| `direct_timeout_sec` | `600` | 直连单次请求总超时 |
| `stream_idle_timeout_sec` | `180` | 流式「多久没新数据算断」 |
| `fallback_models` | pro → k3-2 → k3-1 → deepseek → glm | 上游 6004 / 429 时的自动降级顺序 |
| `auto_heal` | `report` | 看门狗：`off` 关闭 / `report` 只上报 / `restart` 自动重启 WorkBuddy |
| `heal_interval_sec` | `60` | 看门狗探活间隔 |
| `quota_switch_percent` | `92` | 已用额度到多少就主动换号（`92` = 用掉 92% 才换；想早点换就调小，如 `80`） |
| `quota_switch_min_secs` | `900` | 两次主动换号的最小间隔（秒），防多号同窗限流原地打转 |
| `quota_warn_percent` | `80` | 用量过这个比例在 `/health` 与面板上标黄预警 |
| `quota_sweep_secs` | `600` | 全号额度巡检间隔（0.5.2）：每隔这么久把所有账号的额度都探一遍写进 `/relay_state` |
| `switch_6004_min_secs` | `45` | 撞到 6004 后紧急换号的最小间隔（0.5.2）：已真撞墙，比主动换号宽松得多 |
| `switch_probe` | `true` | 切号前快照体检总开关（0.5.8）：用快照里的 token 打一发只读鉴权接口，401 就拒绝写回；设 `false` 退回「只校验 uid」的老行为 |
| `switch_probe_timeout` | `10` | 快照体检请求超时秒数（0.5.8）；超时/5xx 按「没结论」处理，照原逻辑放行，不误杀 |
| `switch_probe_path` | `/v2/plugin/login/account` | 快照体检用的只读鉴权端点（0.5.8）：有效 token 回 200（业务码 12151 属正常），失效回 401 |
| `credit_segment_body` | `true` | 查余额时带上资源明细查询体（0.6.0）。**关掉就只能拿到总余额，看不到每段积分哪天到期** |
| `credit_expiry_warn_days` | `7` | 多少天内到期算「快过期」（0.6.0）：面板标红 + 统计条计入 7 天内 |
| `credit_expiry_first` | `true` | 切号时在同额度档内**优先烧快到期的积分**（0.6.0，WorkDaddy credit-rotation 移植）。`false` 退回只看额度 |
| `growth_host` | `""` | 成长中心域名（0.6.0）。留空自动按 token issuer + 官方双域名探测，一般不用填 |
| `buddy_ttl` | `90` | 喵喵旅行状态缓存秒数（0.6.0）。调小 = 状态更新更勤，向上游请求更多 |
| `buddy_concurrency` | `3` | 批量派喵喵 / 批量领礼物的并发数（0.6.0）。号多调大，怕限流调小 |
| `audit_requests` | `3` | 请求审计保留最近几条完整请求体，`0` 关闭（落 `logs/req_audit.jsonl`） |
| `slim_enabled` | `true` | 输入瘦身总开关（0.5.1，见下节） |
| `slim_keep_recent_tools` | `3` | 最近 N 条工具结果原样保留，更早的按 `slim_old_tool_chars` 压缩 |
| `slim_old_tool_chars` | `1500` | 老工具结果压缩后保留的字符数（头尾各半） |
| `slim_strip_reasoning` | `true` | 剥掉历史里的 reasoning/思考字段（上游不认，纯占位） |
| `slim_merge_system` | `true` | 多条 system 消息合并成一条 |
| `slim_dedupe_min_chars` | `3000` | 超这个长度的重复段落去重 |
| `slim_para_min_chars` | `500` | 长段落里的空白/重复换行折叠阈值 |
| `model_check_secs` | `1800` | 模型存活自检间隔（0.5.4）：守护每隔这么久探一次模型死活，当前模型下线就自动回退；设为 `0` 关闭周期自检（启动那次仍会跑） |

改完不需要重装，重启反代生效：`stop_all.bat` 后双击桌面 `workmom`。

| `keepchat` | `{enabled:false, prompt:"1+1=", model:"deepseek-v4.1-flash", interval_days:3, max_accounts:0}` | 0.7.0 逐号会话保活；会真实建 WorkBuddy 会话，默认关 |
| `credit_daily_keep_days` | `400` | 0.7.0 每日积分消耗日账保留天数 |
| `token_stats_dir` | `""` | 0.7.0 Token 统计扫的会话目录，留空自动定位 |
| `probe_avoid_current` | `true` | 0.7.1 探活/巡检不拿当前登录账号当探针：优先用备份号直连官方，备份号全废才退回本机反代；`false` 恢复旧行为 |
| `probe_gap_ms` | `400` | 0.7.1 两发探活之间最小间隔（全文共享一条时间轴，多线程也排队） |
| `probe_reuse_sec` | `90` | 0.7.1 模型自检结论复用窗口；当前模型与已判死模型不吃复用，必须真探 |
| `quota_skip_current` | `true` | 0.7.1 额度巡检把当前登录账号排到最后，优先探备份号；`false` 恢复旧顺序 |
| `quota_current_probe_ttl` | `3600` | 0.7.1 当前登录账号的额度缓存有效期（比备份号默认 1800 秒更宽松，少打它） |

## 六、反代接口

- `GET /health` —— 存活 + 当前模型 + 当前 uid + 模型清单；另带自检字段 `cdp` / `hint` / `cdp_port` /
  `cdp_timeout_sec` / `config_exists` / `wb_exe_exists` / `python` / `uptime_sec`，装完先看这一个就够定位。
  0.5.0 起再加 `transport` / `transport_ready` / `max_concurrency` / `direct` / `cdp_health` /
  `cooldowns` / `usage` / `auto_heal` / `fallback_models`；
  0.5.1 起再加 `quotas`（各号各模型用量）/ `quota_switch_percent` / `quota_warn_percent` /
  `audit_left`（审计还留几条）/ `slim`（瘦身开关与累计节省）；
  0.5.2 起 `quotas` 的完整明细也进了 `/relay_state`（见下条），`/health` 另带 `last_pro_6004_uid`
- `GET /` `GET /panel` —— **Web 面板**（浏览器直接看，不用开 Tkinter）：通道健康、CDP 探活、限流冷却倒计时、
  用量账本、近期错误表，10 秒自动刷新
- `GET /relay_state` —— 运行状态（守护只读消费，零额外 token）。0.5.2 起带全账号额度明细：
  `uid`（当前有效号）/ `quotas_by_uid`（`{uid: {model: {percent, reset_at, at}}}`，面板靠它逐行显示「额度已用」）/
  `last_pro_6004_uid`（最近一次撞 6004 的是哪个号）
- `GET /v1/models` —— OpenAI 格式模型列表（0.5.4 起走白名单，已下线的带 `workmom_alive:false` 与原因）
- `GET /admin/model_health`（别名 `/model_health`）—— 模型存活台账，0.5.4 起
- `POST /admin/model_check`（别名 `/model_check`）—— 手动模型体检，0.5.4 起，详见「六·五」
- `POST /v1/chat/completions` —— OpenAI Chat 协议，`model` 字段留空则用当前模型
- `POST /v1/messages` —— Anthropic Messages 协议（Claude Code 等）
- `POST /v1/messages/count_tokens` —— Anthropic token 估算（本地算，不耗额度）
- `POST /v1/responses` —— OpenAI Responses 协议（Codex CLI 等）

三套协议共用同一上游调用，转换逻辑在 `relay_protocols.py`；接入配置见 `多协议接入说明.md`。
请求头 `X-WM-Model: <模型名>` 可临时覆盖面板模型。

### 流式与并发（0.5.0 起）

| 项 | 0.4.x 之前 | 0.5.0 |
| --- | --- | --- |
| 流式 | 上游全量生成完，Python 侧再按 512 字符切片发 → 首字延迟 = 全量耗时 | 直连上游 SSE，**来一个 chunk 吐一个**，首字节 ≈ 2 秒 |
| 并发 | `threading.Lock()` 包住整个 CDP 往返，多客户端排队，等效并发 1 | 直连无锁，`max_concurrency` 限流（默认 4） |
| 传输 | 只能过 WorkBuddy 渲染进程（`window.wb.http.post`），WB 卡死即全挂 | `transport=auto` 优先直连，直连不可用才回落 CDP |

`config.json` 里 `transport` 可选 `auto`（默认）/ `direct`（只直连，失败直报错）/ `cdp`（只走渲染进程，旧行为）。

### 错误怎么透传（这条是 0.5.0 的重点）

以前上游 429 频率限制会被兜成 **502 + 空 body**，客户端只能显示「原因暂不明确」，看不出是额度问题。
现在按协议返回 **HTTP 429**，body 是结构化错误，带重置时间：

```json
{
  "error": {
    "type": "rate_limit_error",
    "code": "6004",
    "message": "您的使用量已超出频率限制，将在 2026-11-13 05:56:45 UTC+8 重置，您也可以切换其他模型继续使用。",
    "reset_at": "2026-11-13 05:56:45"
  }
}
```

响应头另带 `Retry-After`（秒）与 `X-WM-Quota-Exceeded: 1`。
**0.5.2 改了策略：额度类错误（429/6004）不再换模型顶。** 额度是账号维度的，换模型等于把同一条上下文丢给
另一个模型（上下文被来回搅坏），同源备用模型还会被顺手烧掉。现在 429 原样透传给客户端 —— 看到 429 说明
**该换账号**了，守护会在 `switch_6004_min_secs`（默认 45 秒）内完成无感切号，客户端重试即可。
只有 404（模型名写错/不存在）才会在同一账号内按 `fallback_models` 顺序降级。

### 输入瘦身 slim（0.5.1 起）

客户端每轮都把整段历史重发一遍，而工具返回（读文件、grep、日志、代码）动辄上万字，一轮轮叠上去输入 token 涨得比输出快得多。
实测这类请求里**工具返回占输入 token 的 42.5%**，是第一大膨胀源。
0.5.1 起反代在转发前对入参做四层**无副作用压缩**（只改发出去的副本，不改客户端、不改落盘）：

| 层 | 做什么 | 开关 |
| --- | --- | --- |
| 1 老工具结果压缩 | 最近 `slim_keep_recent_tools` 条原样保留，更早的压成「头 65% + 尾 25% + 中间省略量标注」 | `slim_old_tool_chars` |
| 2 剥 reasoning | 历史里的思考字段上游不认，纯占位，直接剥掉 | `slim_strip_reasoning` / `slim_keep_last_reasoning` |
| 3 长重复去重 | 超 `slim_dedupe_min_chars` 的重复段落只留一份 | `slim_dedupe_min_chars` |
| 4 system 合并 | 多条 system 消息合并成一条 | `slim_merge_system` |

实测节省：**消息部分 −36%，含工具定义的全量 −29.8%**。上线头 23 次请求累计省下 **23.7 万 tok**，
最近一次真实请求 59,792 → 42,735 tok（−28.5%）。

不会打坏 prompt cache：瘦身是确定性的（同样的输入必然得到同样的输出），上游缓存照常命中。

观测：响应头带 `X-WM-Slim-Before` / `X-WM-Slim-After` / `X-WM-Slim-Saved` / `X-WM-Slim-Pct`；
`GET /health` 的 `slim` 块里有累计 `requests` / `saved_est_total` 和最后一次明细。想关掉设 `slim_enabled=false`。

### 额度主动轮换（0.5.1 起）

0.5.0 是「撞到 6004 才换号」，等于每次都要先浪费一次失败请求。0.5.1 起守护在主循环里做**前置判断**，四个条件同时满足才动手：

1. 当前号该模型已用额度 ≥ `quota_switch_percent`（默认 92%）
2. 距上次「额度换号」≥ `quota_switch_min_secs`（默认 900 秒，防抖）
3. 当前不在限流退避窗口里
4. 号池里存在比当前更干净的号

任何一条不满足就原地不动 —— 尤其第 4 条，避免多号同窗限流时来回横跳却换不出额度。
想早点换就把阈值调小，比如 `quota_switch_percent=80` 表示剩余 20% 就开始换。

先看它想干什么（**零副作用，只判断不切号**）：

```bat
python workmom_guard.py --quota-check
```

会逐条打印阈值、当前用量、距上次换号多久、有没有更干净的号，最后给一句结论。加 `--probe` 会实打一次上游拿真实额度（那一次会计费）。

### 额度可见 + 撞墙只换号不换模型（0.5.2 起）

三个坑一次填掉：

**1. 额度摊到面板上，不再只有当前号一个数字。**
面板「额度已用」有两个数据源，按可信度排：

| 来源 | 谁写的 | 覆盖范围 | 优先级 |
| --- | --- | --- | --- |
| 反代实测 | 反代每次成功响应顺手记上游 `usage.quota` → `/relay_state` 的 `quotas_by_uid` | 只覆盖**真正被用过**的号 | 高（最准） |
| 守护探测 | `quota_sweep_secs`（默认 600 秒）一轮全号巡检，落 `data/quota_probe_cache.json`，2 小时内有效 | 覆盖**号池全部**账号 | 低（兜底） |

`/relay_state` 同时带 `uid`（当前有效号）与 `last_pro_6004_uid`（最近一次撞 6004 的是哪个号）。
面板显示 `84%` 正常 / 黄色预警（过 `quota_warn_percent`）/ ≥99.5% 红；两个源都没有就显示 `—`，不会留空行。

**2. 撞 6004 只换账号，绝不换模型。**
`server.py` 里 429/6004 不再走 `fallback_models` 降级（那会把同一条上下文丢给另一个模型，还会把
`kimi-k3-1` / `kimi-k3-2` 这类同源备用号一起烧掉），改为原样透传 429 + 打 `quota` 熔断标记；
守护看到后走紧急换号通道（`switch_6004_min_secs`，默认 45 秒），额度到 **100%** 更是立即切、不等冷却。
切号后旧号的额度读数一律作废（`quota_stale_since`），不会拿过期数字判断新号。

**3. 面板刷新不再一断就死。**
以前定时刷新把数据直接往 `Listbox` 里铺，列定义与数据长度必须严格相等 —— 加了「额度已用」列的这一版
一开始就是「刷新一下就不动」的状态。现在统一走 `safe_refresh()`，`_tick_body()` 把取数、格式化、渲染分段隔离，
任何一列缺失按 `—` 补位，异常写 `logs/panel_error.log` 后继续排下一次刷新，不用重开面板。

### 额度读数只认「新鲜的」（0.5.3 起）

0.5.2 让额度可见，但可见的是**带时间戳的历史快照**，而读取端没人看那个时间戳。典型后果：某个号 18:00 撞了
6004 记下 `100%`，它的 `reset_at`（17:54）其实早就过了、额度已经回来了，但只要它之后没被请求过，面板就会一直
给它标红「额度耗尽」，守护挑号也把它排在队尾 —— 明明是最干净的号，反而最后一个被选中。

0.5.3 把所有读取端统一到一个口径：**一条额度读数只有在「没过 TTL」且「它自己声明的 `reset_at` 还没到」时才算数**，
否则当场作废、回落到重新探测。

| 位置 | 0.5.3 前 | 0.5.3 后 |
| --- | --- | --- |
| `/relay_state` 的 `quotas` / `quotas_by_uid` | 原样吐出，过期不管 | `_quota_entry_live()` 逐条作废过期快照，`exhausted` 不再虚报 |
| 响应头 `X-WM-Quota-*` | 过期快照照样发，客户端拿到假满额就判死不切号 | `_quota_headers()` 走同一道校验，过期就不发 |
| 面板 `quota_of()` | 实测分支直接 `return exhausted=True` | `_reset_ts()` / `_quota_live()` 校验，实测与探测两分支都过 |
| 守护挑号 `_queue_quota_rank()` / 额度巡检 | 只判 `PROBE_TTL`，撞墙的 100% 能在缓存里躺满 30 分钟 | `_qcache_live()` 同时判 TTL 与 `reset_at`，过期即视为未知、重新探测 |

附带两个体验修正：面板默认置顶（`-topmost`，构造期设置的会被 Tk 丢掉，所以映射完成后补设一次），
手动刷新会写 `data/panel_actions.log` 并在状态栏回执「手动第 N 次 · 耗时 X.XXs」，按钮点击期间显示「刷新中…」并禁用。

## 六·五、模型存活管理（0.5.4 起）

### 为什么要有这个

上游会**把模型下线**。`hy4-free` 被下线那次，面板里 `current_model.json` 还钉着它，而 `resolve_model()`
把面板模型排在最高优先级 —— 于是客户端**请求体里填什么模型都无效**（被静默覆盖），一律 400 / `11102`。
链路完全正常，入口锁死在一个不存在的模型上，重启多少次都没用：

- `wm_transport` 早把 11102 标成 `fallbackable=True`，但 `server.py` 的降级判定只认 `http == 404`，降级链走不到；
- `DEFAULT_MODEL` 是 import 期冻结的常量，配置改了它也不变；
- `_model_chain()` 还多一道 `in _known_models()` 过滤，`known_models` 为空时降级链永远只有主模型；
- 守护、面板都没有"模型还活着吗"这个概念，人能随手切到一个已下线的模型上。

0.5.4 起把**模型当资源管**：模型也有"活 / 死"，死了要记账、要跳过、要能自动回退。

### 判死的标准

| 信号 | 判定 |
| --- | --- |
| HTTP 404 | 已下线 |
| 上游业务码 `11102`（`model not exist` / `service info not found`） | 已下线 |
| 文案含 `model not exist` / `模型不存在` / `未接入` 等 | 已下线（兜底） |
| 探活回 200 但**实际干的不是它**（被降级接走） | 已下线（`code:fallback`） |
| HTTP 429 / 业务码 `6004` | **不是** 模型问题 → 只换账号，**绝不换模型**（红线不变） |

> **0.5.4 补丁要点：200 不等于活着。** 探活本身是走本机反代发出去的，而反代这版开始会降级 ——
> 拿一个已死的模型去探，反代会偷偷换成活的再回 200，光看状态码就会把它判成「活着」，白修一场。
> 所以判活一律以**实际返回的模型名**为准：响应体 `model`（或响应头 `X-WM-Model-Used`）与探测名
> 不一致，即判死，备注`请求被静默降级到 X（本模型不可用）`。

### 客户端怎么知道被偷换了

反代成功响应会回显真正干活的模型：

| 响应头 | 含义 |
| --- | --- |
| `X-WM-Model-Used` | 这一轮**实际**使用的模型（被降级后是降级后的那个） |
| `X-WM-Model-Fallback: 1` | 出现过「点名 A、实际用 B」，即中途被降级 |

两个头都在 CORS `Access-Control-Expose-Headers` 里，浏览器端也读得到。客户端想确认自己点名的模型
到底有没有被满足，看 `X-WM-Model-Used` 就行，不用再靠猜。

> **0.5.5 起流式也带头。** 之前只有非流式带 `X-WM-Model-Used`，`stream:true` 的请求一个头都不带 ——
> 于是「流式请求被静默降级」这件事客户端完全看不见，`probe_model` 也只好退回读响应体。
> 现在 `/v1/chat/completions`、`/v1/messages`、`/v1/responses` 的**流式与非流式**都是先发头再吐数据，
> 三协议 × 两种模式 = 6 个出口一个不漏，头名与语义完全一致。

### 台账与接口

- 台账文件：`data/model_health.json`，记录每个模型 `alive` / `code` / `msg` / `checked_at` / `source`。
- `GET /admin/model_health`（别名 `/model_health`）：只读台账全量 + 当前模型存活结论。
- `POST /admin/model_check`：**手动体检**，body 可带 `{"models":[...], "allow_switch":true, "reason":"..."}`；
  不带参数就探「当前模型 + 白名单 + 降级链」，当前模型已死会自动回退。
- `/health`、`/relay_state` 里内嵌 `model_health` 摘要（`current` / `current_alive` / `known_dead`）。
- `/v1/models` 改用白名单（`known_models` ∪ `fallback_models` ∪ `default_model` ∪ 内置），
  **每一条都带明确状态**：`workmom_alive` 为 `true`（存活）/ `false`（已下线，附 `workmom_note` 原因）
  / `null`（尚未体检，注「状态未知」），另有 `workmom_checked_at` 体检时间。客户端一眼看出该切谁。

### 三个刷新时机（这次的主要新增）

| 时机 | 触发 | 行为 |
| --- | --- | --- |
| **首次登录后** | 面板「+ 无感登录新号」成功 | 自动跑一次模型体检，结果弹在状态栏；发现当前模型下线会直接回退 |
| **手动** | 面板「模型体检」按钮 / `python workmom_guard.py --model-check` / `POST /model_check` | 同上；`--no-switch` 或 `allow_switch:false` 只探不切 |
| **周期 + 启动** | 守护主循环第 6 步（`model_check_secs`，默认 1800 秒）；**每次启动必探一次** | 存活只记日志；确认下线 → 自动回退到备用模型 + 写告警 |

面板侧还有两道闸：**切模型前先探活，已下线直接拒绝**（提示「✘ 已不可用，没切」）；
模型表里已下线的模型标红并注明「（已下线）」。

> **0.5.5 起体检是全量，不再截断。** 0.5.4 的 `refresh_model_health` 内部把候选队列砍到 `limit=6`，
> 死模型只能靠「插队」挤进来 —— 白名单里的存活模型一旦超过 6 个，排在第 7 位之后的死模型**永远探不到**
> （`hy4-free` 就是这么漏的：台账里它排第 9）。现在 `limit` 默认 `0` = 不截断，且**已判死的模型进 `must`
> 集合强制必探**，白名单多长都不会被挤掉。12 个已知模型全量探一遍约 34 秒，走后台线程，不挡请求。
> 另外 `config.json` 补了 `known_models`（12 个）+ `model_probe_timeout`，探活队列不再依赖「碰巧配了白名单」。

### 常用命令

```bat
:: 只探不切（安全，看一眼就走）
python workmom_guard.py --model-check --no-switch

:: 探 + 自动回退（当前模型死了才动手）
python workmom_guard.py --model-check

:: 走反代接口（反代在跑时）
curl -s -X POST http://127.0.0.1:18793/model_check -H "Content-Type: application/json" -d "{\"allow_switch\":true}"
curl -s http://127.0.0.1:18793/admin/model_health
```

`--model-check` 退出码：`0` = 当前模型存活，`2` = 当前模型已下线（方便接进开机脚本/监控）。

## 六·六、余额实时化与凭证保活（0.5.6 起）

### 面板余额不再读旧账

0.5.5 之前 `data/credits.json` 只在跑 `--quota-check` 时写一次，面板刷新只重读那份快照，从来不打接口。
结果是余额可以停更几天甚至几周，面板显示的和真实用量彻底脱钩。

| 项 | 0.5.5 及以前 | 0.5.6 起 |
| --- | --- | --- |
| 数据来源 | `data/credits.json` 历史快照 | 官方 `POST /v2/billing/meter/get-user-resource`（`codebuddy.cn` / `workbuddy.cn` 双域名轮试） |
| 写入时机 | 只有额度巡检命令 | 面板每次刷新按需触发 |
| 缓存 | 无（快照即全部） | 60 秒 TTL（`CREDIT_LIVE_TTL`），过期才真打接口 |
| 取不到时 | 直接显示旧值，无任何标记 | 回落旧快照，并在余额后标 `*` 表示非实时 |
| 数值口径 | 各字段分别相加 | `CycleCapacityRemainPrecise` 求和 |

看到余额后带 `*` 不是 bug，是本轮没拿到官方响应、退回旧快照了。点「刷新」或等下一轮即可。

### refresh 到期为什么必须滚动续期

WorkBuddy 的凭证两条命：`access` 约 28 天、`refresh` 约 30 天。前者 WorkBuddy 自己会刷，
但**库里的 `refreshExpiresAt` 只在扫码登录那一刻写一次**，到点就整号失效，8 个号就是 8 次重新扫码。

0.5.6 起守护主循环每轮检查 `data/keepalive-state.json` 里的 `last_at`，距上次成功保活满 10 天，
就把**全部账号**强制换一轮新凭证：`access` 与 `refresh` 同时顺延，任何账号都停在 30 天硬墙之内。

- 修了 `refresh_token_of()` 的判据：以前拿 `access` 的到期字段去判断 `refresh`，判据本身是错的；
- `ensure_fresh_token()` 换完 token 把新的 `refreshExpiresAt` 一并落库，续期才真正成立；
- 每个号的 before/after 时间戳记进 `data/keepalive-state.json`，失败的号写守护日志。

手动触发一轮全账号保活（不改配置、不动进程）：

```bat
python -c "import workmom_core as WM, json; print(json.dumps(WM.keepalive_all(), ensure_ascii=False, indent=2))"
```

想改周期或缓存时长的，改 `workmom_core.py` 顶部两个常量：`KEEPALIVE_DAYS = 10`、`CREDIT_LIVE_TTL = 60`。

## 六·七、积分有效期与喵喵旅行（0.6.0 起）

这两块能力是从 WorkDaddy 搬进来的，搬的方式是**抽出它的接口逻辑重写成 workmom 自己的模块**，不依赖 WorkDaddy 的进程、脚本或数据目录——WorkDaddy 卸载了 workmom 照样用。

### 积分不是一笔整数，是一堆会过期的段

上游返回的余额其实是**按到期日分段的资源明细**：`总额 = Σ 每段余额`，每段各带自己的 `expiresAt`。只看总额会踩两个坑：

1. 以为有 3 万分很富裕，其实其中一大半这个月就过期，白扔；
2. 切号只看额度不看有效期，等于放着快到期的分过期，去烧有效期长的分。

workmom 现在的做法：

- `workmom_core.extract_credit_segments()` 从余额响应里抽出每一段（余额 / 到期时间 / 来源编码 / 是否不限量），`merge_credit_segments()` 合并同到期日的段，`nearest_expiry()` 取最近到期。
- 拿不到分段时（老接口 / 缓存是旧结构）会补一段 `source="other"`、到期未知的兜底，保证 `总额 = Σ 段` 这个恒等式永远成立，面板不会出现「有余额但没段」的空窗。
- 缓存命中条件收紧为「新鲜 + 有余额 + **有 segments 字段**」，旧缓存不会再被误当成完整数据。
- `workmom_guard._credit_expiry_map()` 直接读本地缓存（`data/credit-live-cache.json`），**零上游请求、零 token**，用于切号排序：同额度档内最近到期早的排前面，到期未知/不限量的排最后。日志里会写成 `无缓存 · 0.8天到期` 这种样子，能一眼看出为什么选了它。
- `credit_expiry_first=false` 可以退回「只看额度」的老行为。

### 喵喵旅行

走成长中心 `/activity/growth/buddy/*` 系列接口：

| 动作 | 端点 | 说明 |
| --- | --- | --- |
| 查状态 | `GET /activity/growth/buddy/travel/status` | 在家 / 旅行中 / 可领礼物，含 `arrive_at` 到站时间 |
| 派出去 | `POST /activity/growth/buddy/travel/depart` | 未领养的号要先在成长中心同意领养协议 |
| 领礼物 | `POST /activity/growth/buddy/travel/claim` | 回站后才能领，每号每日一次 |

两个坑已经踩过并修掉了：

- **HTTP 403 不等于凭证失效。** 上游对「还没到站」也回 403（`{"code":403,"msg":"not arrived yet"}`）。早期实现把所有 403 一律判成「凭证失效，先去重新登录」，结果 9 个号全报 403。现在会读 body 里的 `msg`，只有 401 或 403 且消息含 token/auth/expired/login/鉴权 等字样才判凭证失效，其他 403 按业务提示处理。
- **「没到站 / 无可领奖励」不算失败。** `not arrived yet`、`no unclaimed travel` 这类回包统一按跳过处理，提示「还没回站，预计 MM-DD HH:MM 回来」或「暂时没礼物可领」，不污染成功/失败计数。

命令行直接调（面板按钮背后就是这几个）：

```bat
python -c "import workmom_core as WM, json; print(json.dumps(WM.buddy_snapshot_many(force=True), ensure_ascii=False, indent=2))"
python -c "import workmom_core as WM, json; uids=[a['uid'] for a in WM.list_accounts()]; print(json.dumps(WM.buddy_run_many(uids, mode='depart'), ensure_ascii=False, indent=2))"
```

## 六·八、T0 移植：成长中心 / 积分日账 / Token / 逐号保活 / 刷新模型（0.7.0 起）

以上五块都在 `workmom_extras.py`（标准库实现，WorkDaddy 卸了照跑），面板第二行直接点。

### 刷新可用模型（最常用）
面板右上角常驻 `当前模型｜可用 N｜未验 M｜目录 K 个`（直连通道时显示 `可用 N｜不可用 M`）；点「刷新可用模型」= 重新读客户端 `product.json` + 逐模型探活，把活的写进 `config.json` 的 `known_models`。想知道「现在到底有哪些能用」，点旁边的「模型清单」按钮（或直接点右上角那行标签），弹窗按可用 / 不可用分组列全部模型，带当前模型 ★、回包码、耗时、失败原因。

- 模型**必须过反代探活**才算可用（只出现在目录里但 ping 不通的记「未验」，不当成可用）。
- 探活会校验响应 `model` 是否等于请求 `model`，防止上游静默降级成别的模型还被记成可用。
- **探活链路不通时（没登 WorkBuddy / 反代没起）不会回写白名单**，只刷目录并沿用上次体检结论，状态栏红色提示原因。
- **反代不通会自动降级**：WorkBuddy 登出（`workbuddy-desktop.info` 变 `logged-out`）时反代拿不到 `current_uid`，此时改用 `accounts/` 里一个备份账号的 token 直连官方 `/v2/chat/completions` 探活，台账记 `probe_via=direct:<uid>`。直连说「模型不存在」只记软死（`direct_dead`），不踢白名单，也不把目录里没验证的模型塞进 `known_models`。
- 直连探活报 `11102 / 11150 / 11158` 的模型，在客户端 / 反代里未必真死（参数与用户类型不同），想准就等 WorkBuddy 登录后再点一次「刷新可用模型」，走反代口径复核。
- 命令行等价物：`python workmom_extras.py models`（发现+探活）、`python workmom_extras.py all`（全部自测）。

### 成长中心一键
抽奖（`lottery/chances` + `lottery/draw`）→ 接成长任务（`growth/tasks` + `tasks/accept`）→ 开盲盒（`buddy/open`）→ 领首喵（`/activity/growth/buddy/first`），后台线程跑、按钮防重入，结束弹窗逐号给结果。失败原因翻中文，例如 `please accept buddy adoption agreement first` → 「需先在客户端同意领养协议」。

### 每日积分消耗
`/v2/plugin/usage` 按天分页拉，落 `data/credit_daily.json` 当不可变日账：今天允许过期重抓，跨日后只补抓一次就冻结。面板「每日积分消耗」看近 N 天逐号明细与合计，保留天数 `credit_daily_keep_days`。

### Token 用量
扫本地会话 jsonl 按账号 / 天 / 模型聚合，区分 input / output / cache-read / cache-write，按 mtime 增量扫描（1800+ 文件约 3 秒）。面板「Token 用量」给总表与分日表；目录不自动找到时用 `token_stats_dir` 指定。

### 逐号保活发消息
切号 → 新建会话发固定提示词 → `session.wait` 等回执 → 恢复原号。9 个号实测约 5.6 秒。

- **默认关闭**（`keepchat.enabled=false`）：会在 WorkBuddy 里真实建会话。
- 官方 `/v2/chat/completions` 不支持 `stream=false`（会回 `400 11101`），所以这里走 SSE。
- `interval_days`：同一个号多少天内不重复发；`max_accounts`：单轮最多几个号，0=不限。

## 七、排障

| 现象 | 先看哪 |
| --- | --- |
| 反代活着、`/health` 也 ok，但请求一律 400 / `11102 model not exist`，填什么模型都一样 | 面板模型被锁在一个已下线的模型上（`resolve_model` 面板优先级最高，请求体会被覆盖）。跑 `python workmom_guard.py --model-check`，它会告诉你当前模型死没死并自动回退；或临时加 `X-WM-Model: kimi-k3.1-pro` 头验证链路本身是好的 |
| 面板能点「切模型」，切完照样 11102 | 0.5.4 起切之前会先探活，已下线会直接拒绝并提示「✘ 已不可用，没切」。若还能切过去，说明跑的是旧进程，`stop_all.bat` 后重起 |
| 想看某模型到底什么时候被判死的 | `data/model_health.json`（`checked_at` 是 unix 秒）；或 `GET /admin/model_health` |
| 模型表里一列都标红「（已下线）」 | 上游整批下线 / key 失效。看 `/health` 的 `transport`、`upstream_base`，以及 `relay.err.log` 最近的错误码 |
| 想让它检查得更勤 | `config.json` 加 `"model_check_secs": 600`（默认 1800 秒）；改完重启守护 |
| 探活回 200，`model_health` 里却记成「已下线 / 请求被静默降级到 X」 | **这是正常的，也是对的**。反代自己会降级，拿死模型去探必然拿到别人回的 200；判死看的是实际模型名而不是状态码，别被 200 骗了 |
| 客户端说「我明明点名了 A，感觉回答不对/模型是老的」 | 看响应头 `X-WM-Model-Used` 与 `X-WM-Model-Fallback`：有 `Fallback: 1` 就是中途被降级接走了，实际干活的模型在 `X-WM-Model-Used` 里 |
| 台账里同一个模型出现两条 / 状态来回跳 | 0.5.4 补丁起台账带文件锁（`data/model_health.lock`），三个进程并发写不再互相覆盖；若还有异常，删 `data/model_health.json` 重新体检一次即可（只丢历史，不丢配置） |

| 客户端只报「原因暂不明确」/「未知错误」，看不出是不是额度 | 0.4.x 的老问题（上游 429 被兜成空 502）。0.5.0 起已改成结构化 429，可直接看到 `code 6004` + 重置时间。若还看到空 body：`curl -s -i -X POST http://127.0.0.1:18793/v1/chat/completions -H "Content-Type: application/json" -d "{\"model\":\"kimi-k3.1-pro\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}"` 亲眼确认状态码与 body；仍是 502 说明跑的还是旧进程，`stop_all.bat` 后重起 |
| 明明上游限流了，反代却像「没发生」 | 这是降级在起作用：反代按 `fallback_models` 自动换到下一个没用满的模型，客户端拿到的是 200。想确认当下真实状态看 `GET /`（Web 面板「限流冷却」区块）或 `/health` 里的 `cooldowns` / `pro_6004` 计数 |
| 只有部分请求能出字、偶发卡死，重启 WorkBuddy 就好 | 渲染进程主线程卡死的典型症状。0.5.0 起有看门狗：`/health` 的 `cdp_health` 里看 `ok` / `fail_streak` / `last_err`；`auto_heal=report` 只上报，想让它自动重启 WorkBuddy 就改 `auto_heal=restart`（连续 2 次探活失败且直连 5 分钟没成功才动手） |
| 双击 `setup.bat` 窗口一闪就没 | 多半是没装 Python 或没勾 Add to PATH。开个 cmd 把 bat 拖进去运行，就能看到报错 |
| `setup.bat` 说没找到 WorkBuddy | 先装 WorkBuddy；脚本会问你要路径，也可以自己在 `config.json` 填 `wb_exe`（留空则运行时自动探测） |
| `setup.bat` 说 CDP 不通、自检失败 | 按它打印的手动命令带 `--remote-debugging-port=9226` 重启 WorkBuddy，再跑一次 `setup.bat` |
| 反代没起来 / `端口监听 False` | `logs/relay.out.log`、`logs/relay.err.log`；多半是端口被旧进程占着，跑 `stop_all.bat` 再起 |
| 切号没反应 | `logs/workmom.log` 里找「无感切号完成」；失败时看是不是 CDP 9226 不通（WorkBuddy 没带 `--remote-debugging-port=9226` 启动） |
| 面板「额度已用」列一直显示 `—` | 守护还没跑过一轮额度巡检（等 `quota_sweep_secs`，默认 10 分钟），或探测被上游拒。手动触发一次：`python workmom_guard.py --quota-check`（零副作用）或加 `--probe` 实打一次；看 `logs/workmom.log` 里有没有「全号额度」相关行 |
| 面板刷新一下就不动了 / 按钮全失灵 | 0.5.2 已修（列数与数据长度不等导致 `_tick` 抛异常中断）。若仍出现：看 `logs/panel_error.log` 最新一行；确认跑的是新进程，`stop_all.bat` 后重起 |
| 某个号明明没用过，面板却标「额度耗尽」 | 0.5.3 已修（旧快照不看 `reset_at` 就直接判满）。想当场核实：`python workmom_guard.py --quota-check --probe` 看它真实用了多少；若面板仍标红，先确认跑的是新进程（`stop_all.bat` 后重起），再删 `data/quota_probe_cache.json` 让巡检重探一轮 |
| 点「刷新」没反应 | 0.5.3 起面板默认置顶；若关掉了置顶，按钮可能被别的窗口压住（点的是别的程序）。看 `data/panel_actions.log` 有没有新行：没有＝点击根本没进面板，把窗口切上来再点；有＝刷新已执行，看状态栏「手动第 N 次 · 耗时」 |
| 响应头里 `X-WM-Quota-Percent` 突然没了 | 正常。0.5.3 起过期快照不再发（八成是当前号那条读数已跨过 `reset_at` 或超 TTL），等下一次成功请求会重新带上 |
| 面板余额后面带 `*` | 正常，不是 bug。0.5.6 起余额改走官方实时接口，本轮没拿到响应就回落旧快照并打星标。点「刷新」重试；确认是否真卡住可 `curl -s http://127.0.0.1:18793/relay_state` 看该号 `credits` 的时间戳有没有更新 |
| 多个号同一时间一起掉线、要重新扫码登录 | 0.5.5 及以前的老毛病：`refreshExpiresAt` 只在扫码时写一次，从不顺延，登录满约 30 天整批失效。0.5.6 起守护每 10 天给全部账号滚动续期一次，已掉线的号仍需手动重登一次，之后不会再集体失效。核实续期有没有跑：看 `data/keepalive-state.json` 的 `last_at` |
| 日志里切号成功刚 10 秒就又报「额度 93% 超阈值但暂不动」 | 正常。切号瞬间反代进程还按旧号视角回 `/relay_state`，那几秒读到的仍是旧号残留读数；`current_quota` 有 uid 校验 + `quota_stale_since` 双重过滤，判不出当前号就 `None` 不动，不会瞎切。等反代刷新到新号即恢复（通常十几秒），想立刻确认跑 `--quota-check` |
| 每轮输入 token 都很大，像历史被重发了一整遍 | 先确认瘦身是开着的：`curl -s http://127.0.0.1:18793/health` 看 `slim.enabled` 与 `slim.requests` 有没有在涨；再看响应头 `X-WM-Slim-Pct`（省了多少百分比）。如果 `saved_est_total` 一直是 0，多半是 `config.json` 里 `slim_enabled=false` 或进程没重启 |
| 想确认「额度主动换号」到底判没判、为什么没换 | 跑 `python workmom_guard.py --quota-check`（零副作用，绝不切号）。它会逐条打印：阈值多少、当前号该模型已用多少、距上次换号多久、号池里有没有更干净的号，最后一句结论。四条件缺哪条一目了然 |
| 领积分说"已签到" | 正常，`data/checkin.json` 里已有当天记录，别重复请求 |
| 一直 6004 | 该账号该模型在滚动窗口里用完，看面板「限流倒计时」；换模型或等重置 |
| 弹 `Windows Script Host` / `run_guard.vbs 第2行` / `缺少对象: 's'` / `800A01A8` | **换行符不是 CRLF**。VBScript 的注释行只认 `CR` 结束，纯 `LF` 的文件会让第 1 行注释把 `Set s = ...` 吞掉，于是 `s` 从未创建。修复：所有 `.vbs`/`.bat` 必须是 **CRLF + 纯 ASCII**（无中文注释、无 BOM）。批量转法：`$t = ($t -replace "`r`n","`n") -replace "`n","`r`n"` 后按单字节编码写回；改完用 `cscript //nologo xxx.vbs` 干跑验证退出码 0 |
| 双击 `run_*.vbs` 没任何反应 | `logs/launch_error.log`：一定是找不到 `pythonw.exe`。把它写进同目录 `pythonw.txt`，或建 `.venv` |
| 反代在、`/health` 也 ok，但请求卡很久后回 **504 `cdp_timeout`** | WorkBuddy 渲染进程主线程卡死（CDP 浏览器级能连、页面级 `Runtime.evaluate` 超时）。错误文案里已列出排查顺序；重启 WorkBuddy，`Page.reload` 救不回来。超时时长用 `config.json` 的 `cdp_timeout_sec` 调（默认 300 秒） |
| `/health` 里 `cdp: error` | 看同响应里的 `hint`：WorkBuddy 没带 `--remote-debugging-port` 启动，或 `config.json` 的 `cdp_port` 跟实际不一致 |
| `/health` 里 `config_exists: false` / `wb_exe_exists: false` | 还没 `copy config.example.json config.json`，或 `wb_exe` 路径写错（面板切号要用它） |

当前只以本仓库为准。想回退到改造前的版本，用你自己 `backups\` 下的 `server.py.bak-*`（该目录不入库）。

## 八、License 与免责

MIT License，见 `LICENSE`。

- 本项目只是把**你自己机器上、你自己已经登录的**桌面客户端复用到本地回环口上，不破解、不分发任何凭证；
- 它不提供、也不绕过任何账号或额度限制，所有额度仍由 WorkBuddy 官方账号体系决定；
- 请自行确认你的使用方式符合 WorkBuddy 服务条款；由此产生的任何后果由使用者自负。
