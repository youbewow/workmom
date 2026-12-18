#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
workmom core  —— 客户端账号/模型控制核心（纯自研，不依赖外部切号服务）

能力：
  1) 无感登录客户端账号（官方 OAuth state 轮询，全程不退出客户端）
  2) 无感切换账号（自研写登录文件 + CDP 刷新，不重启客户端）
  3) 自动领积分（每日签到，多域名兜底、幂等去重）
  4) 凭证保活（refresh_token 换新 accessToken，密文原位回写）
  5) 模型状态（当前模型独立持久化，与账号完全解耦）

加密：WorkBuddy 5.6+ 的 workbuddy-desktop.info 里凭据字段是 $wbEncrypted 信封，
      内层 AES-256-GCM（sym-v1 帧 + 自定义 AAD），密钥 = SHA256(atRestSecretKey)，
      atRestSecretKey 只能通过客户端自身的 electron binding 取（ELECTRON_RUN_AS_NODE 探针）。
"""

import base64
import contextlib
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

# ------------------------------------------------------------------ 路径与常量
BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
ACCOUNTS_DIR = os.path.join(DATA, "accounts")
LOGS_DIR = os.path.join(DATA, "logs")
META_FILE = os.path.join(DATA, "meta.json")
CHECKIN_FILE = os.path.join(DATA, "checkin.json")
MODEL_FILE = os.path.join(DATA, "current_model.json")
CONFIG_FILE = os.path.join(BASE, "config.json")
LOG_FILE = os.path.join(LOGS_DIR, "workmom.log")
KEY_PROBE_JS = os.path.join(DATA, "_keyprobe.js")
# 兜底重启的结果落盘：成功时 restart_fail_reason 清空，失败时写明原因，
# 面板 / /health 都能读到，不用再翻日志猜"为什么不重启"
RESTART_STATE_FILE = os.path.join(DATA, "restart-state.json")

APP_NAME = "workmom"


_WB_EXE_CACHE = {"v": None}
_WB_IMAGE = "WorkBuddy.exe"


def _wb_exe_from_registry():
    """从注册表找客户端：App Paths → 卸载信息 DisplayIcon / InstallLocation。

    客户端允许自定义安装目录（D:\\xxx 这类），靠枚举常见路径必然漏，
    但装过它的机器在卸载信息里一定留着 DisplayIcon 完整路径且与盘符、目录名无关，
    所以把它作为首选探测手段。只读，无副作用。
    """
    try:
        import winreg
    except Exception:
        return ""

    def _as_exe(raw):
        p = str(raw or "").strip().strip('"')
        if "," in p:                     # DisplayIcon 形如 "D:\\x\\WorkBuddy.exe,0"
            p = p.split(",")[0]
        p = p.strip().strip('"')
        return p if p and os.path.basename(p).lower() == _WB_IMAGE.lower() and os.path.isfile(p) else ""

    roots = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)
    views = (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY, 0)

    # 1) App Paths
    for root in roots:
        for view in views:
            try:
                k = winreg.OpenKey(root,
                                   r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\\" + _WB_IMAGE,
                                   0, winreg.KEY_READ | view)
                p = _as_exe(winreg.QueryValueEx(k, "")[0])
                if p:
                    return p
            except Exception:
                pass

    # 2) 卸载信息：DisplayName 含 workbuddy 的条目
    for root in roots:
        for view in views:
            try:
                base = winreg.OpenKey(root, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                                      0, winreg.KEY_READ | view)
            except Exception:
                continue
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(base, i)
                except OSError:
                    break
                i += 1
                try:
                    sk = winreg.OpenKey(base, sub)
                    name = str(winreg.QueryValueEx(sk, "DisplayName")[0] or "")
                except Exception:
                    continue
                if "workbuddy" not in name.lower():
                    continue
                for field in ("DisplayIcon", "InstallLocation"):
                    try:
                        val = str(winreg.QueryValueEx(sk, field)[0] or "")
                    except Exception:
                        continue
                    p = _as_exe(val)
                    if p:
                        return p
                    if val.strip():
                        cand = os.path.join(val.strip().strip('"'), _WB_IMAGE)
                        if os.path.isfile(cand):
                            return cand
    return ""


def _wb_exe_from_common_paths():
    """常见安装目录兜底枚举（覆盖安装器默认位置 + 各盘根下常见目录名）。"""
    la = os.environ.get("LOCALAPPDATA") or ""
    ad = os.environ.get("APPDATA") or ""
    pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
    pf86 = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
    pd = os.environ.get("ProgramData") or r"C:\ProgramData"

    direct = [os.path.join(la, "Programs", "WorkBuddy", _WB_IMAGE) if la else "",
              os.path.join(la, "WorkBuddy", _WB_IMAGE),
              os.path.join(ad, "WorkBuddy", _WB_IMAGE),
              os.path.join(pf, "WorkBuddy", _WB_IMAGE),
              os.path.join(pf86, "WorkBuddy", _WB_IMAGE),
              os.path.join(pd, "WorkBuddy", _WB_IMAGE)]
    for c in direct:
        if c and os.path.isfile(c):
            return c

    # 各盘根目录下的常见目录名（自定义安装常落在这里，如 D:\\Nworkbuddy）
    dirnames = ("WorkBuddy", "workbuddy", "Nworkbuddy", "WorkBuddyApp", "工作助手")
    for base in ("C:\\", "D:\\", "E:\\", "F:\\"):
        if not os.path.isdir(base):
            continue
        for n in dirnames:
            p = os.path.join(base, n, _WB_IMAGE)
            if os.path.isfile(p):
                return p
    return ""


def _wb_exe_from_process():
    """从正在运行的客户端进程取 exe 路径。最准，但要拉起 PowerShell，放最后兜底。"""
    if os.name != "nt":
        return ""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "(Get-Process -Name WorkBuddy -ErrorAction SilentlyContinue | "
             "Where-Object { $_.Path } | Select-Object -First 1).Path"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, creationflags=0x08000000)
        p = (r.stdout or "").strip().splitlines()
        p = p[-1].strip() if p else ""
        if p and os.path.isfile(p):
            return p
    except Exception:
        pass
    return ""


def _guess_wb_exe():
    """探测客户端主程序路径；探测不到返回空串。

    顺序：注册表（对自定义安装盘最有效）→ 常见目录 → 运行中进程（慢，兜底）。
    结果缓存，避免 server / dashboard / guard 反复探测。
    注意：config.json 里显式写了 wb_exe 的永远优先，本函数只是没配时的兜底。
    """
    if _WB_EXE_CACHE["v"] is not None:
        return _WB_EXE_CACHE["v"]
    found = ""
    for fn in (_wb_exe_from_registry, _wb_exe_from_common_paths, _wb_exe_from_process):
        try:
            found = fn()
        except Exception:
            found = ""
        if found:
            break
    _WB_EXE_CACHE["v"] = found
    return found


DEF = {
    # 留空表示由 _guess_wb_exe() 自动探测（比写死路径可移植）；
    # config.json 里显式写了就以此为准，setup.bat 会帮你写进去
    "wb_exe": "",
    "cdp_port": 9226,
    "api_host": "https://www.workbuddy.cn",   # 国内版；国际版填 https://www.workbuddy.ai
    "oauth_platform": "workbuddy",
    "relay_port": 18793,
    "wd_dir": "",   # WorkDaddy 目录（可选退路），留空表示不用
    "default_model": "kimi-k3.1-pro",
    "known_models": [
        "kimi-k3.1-pro", "kimi-k3-2", "kimi-k3-1",
        "deepseek-v4.1-flash", "deepseek-v4-pro",
        "glm-5.3", "glm-5.3-flash", "step-5-preview",
        "hy4-free", "hy4-preview", "hy3", "wb-lite",
    ],
    "checkin_concurrency": 3,
    # ---- 兜底重启策略：只动属于本应用 CDP 端口的实例，别家的实例默认不碰 ----
    "cdp_wait": 120,                  # 重启后等 CDP 就绪的上限（秒）
    "restart_kill_foreign": False,    # 存在别的调试端口实例（如外部切号服务的 9222）时也一起杀
    "restart_kill_portless": True,    # 无调试端口的普通启动实例（手动双击起的）允许接管
    "restart_fail_cooldown": 600,     # 重启失败后多少秒内不再重试，避免两个守护互相拉锯
    # ---- 切号前快照体检（0.5.8）：失效快照一律拒绝写回，避免把官方登录位怼成掉线 ----
    "switch_probe": True,             # 写回登录文件前先验快照 token 还活着没
    "switch_probe_timeout": 10,       # 体检请求超时（秒）
    # 体检端点：有效 token 返回 200（业务码 12151 属正常），失效 token 直接被网关打 401；
    # 不耗额度、不发消息、不轮换凭证，是当前能找到的最轻的活性判据
    "switch_probe_path": "/v2/plugin/login/account",
    # ---- 积分有效期（0.6.0）：按资源包解析每段积分的到期日，跟外部切号服务一个口径 ----
    "credit_expiry_warn_days": 7,     # 多少天内到期算"快过期"，面板高亮 + 优先消耗排序用
    "credit_segment_body": True,      # 查余额时带上资源明细查询体（不带只能拿到总余额，看不到到期日）
    # ---- 派喵喵去旅游（0.6.0）：成长中心 Buddy 旅行，接口口径照外部切号服务 ----
    "growth_host": "",                # 成长中心域名，留空则按 token issuer + 官方双域名自动探测
    "buddy_ttl": 600,                 # 旅行状态缓存秒数。0.9.11：90→600——拉一次约 10s，
                                      # 90s 小于面板 120s 自动刷新周期，等于每轮白拉一次。
    "buddy_concurrency": 3,           # 批量查/批量派时的并发数
}

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_LOG_LOCK = threading.Lock()
KEY_CACHE = {"key": None, "fail_at": 0.0, "reason": "", "fp": ""}
KEY_RETRY_SECONDS = 60


def cfg():
    c = dict(DEF)
    if os.path.exists(CONFIG_FILE):
        try:
            # utf-8-sig：Windows 记事本 / PowerShell 写出来的 config.json 常带 BOM，
            # 用 utf-8 硬读会解析失败并静默退回默认值，导致改了配置却不生效
            with open(CONFIG_FILE, encoding="utf-8-sig") as f:
                c.update(json.load(f) or {})
        except Exception:
            pass
    # wb_exe 没配（或配了空串）时自动探测，保证 clone 下来不改配置也能跑
    if not c.get("wb_exe"):
        c["wb_exe"] = _guess_wb_exe()
    return c


def auth_write_disabled():
    """应急硬闸：config.json 里 auth_write_disabled=true 时，
    禁止任何写回官方登录位的动作，并让自动保活空转。

    2026-12-10 事故的真实链路（0.8.30 读 WB 5.12.3 asar 代码修正，旧注释方向是错的）：
    - 外部改写**不是**触发源。`FileAuthenticationStorage` 的目录 watcher 会走
      handleWatcherEvent → reconcileExternalState / handleExternalChange → restore()，
      成功还会打 `External change applied to session`；`authentication.storage_changed`
      只是「拿不到 accessToken」时的通知渠道标签，不是防篡改告警。
    - 真正踹人的是：restore/refresh 之后拿不到可用 accessToken → renderer 报
      `auth_expired` → `beginLogout()` 落 `<auth>.logged-out` + `logout-origin.json`
      （reason=session_expired / trigger=renderer.auth_expired）→ 此后 restore() 一律
      按未登录处理，表现为「强制登出，怎么切都不回来」。
    - 所以硬闸该挡的是「写回一枚已失效的 token」，不是「写回这个动作」。日常防线是
      写回前 probe_backup_token() 体检（默认开启），硬闸只作事故时的总闸用。
    """
    try:
        return bool(cfg().get("auth_write_disabled"))
    except Exception:
        return False


# ---------------------------------------------------------------- 方案A：双认证目录
# 2026-12-13，对照 WB 5.13.1 解包源码（main/auth-storage-paths.js、
# main/auth-storage-location.js、main/runtime-context2.js）确认：
#   旧目录：%LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth      （5.12.x 唯一目录）
#   新目录：<configDir>\auth，configDir = WORKBUDDY_CONFIG_DIR || ~/.workbuddy
#          → Windows 默认 C:\Users\<u>\.workbuddy\auth
# 5.13.1 的选择语义（resolveAuthFileForSyncRead / resolveSettledState）：
#   新目录有登录位 → 只读新；已落 <name>.info.migrated 标记 → 只读新；
#   否则才回退旧目录，并在首次读取时把旧目录登录位迁到新目录。
# workmom 侧按同一语义选目录（新优先、旧回退），写回时对两个目录各自同名落一份
# 并逐份指纹核对 —— 这样 5.12.3 现在能用，升级 5.13.1 后无需重新登录、也能继续切号。
AUTH_NAME_LEGACY_DEFAULT = "workbuddy-desktop.info"   # 5.12.x 唯一活跃登录位名
AUTH_NAME_NEW_DEFAULT = "auth.info"                   # 5.13.1 authenticationId 默认 auth
MIGRATED_MARKER_SUFFIX = ".migrated"                  # 5.13.1 迁移完成标记


def _auth_config_dir():
    """5.13.1 的 configDir：环境变量优先，否则 ~/.workbuddy（与 runtime-context2.js 一致）。"""
    env = os.environ.get("WORKBUDDY_CONFIG_DIR")
    if env and str(env).strip():
        return str(env).strip()
    return os.path.join(os.path.expanduser("~"), ".workbuddy")


def _auth_dir_legacy():
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    return os.path.join(local, "CodeBuddyExtension", "Data", "Public", "auth")


def _auth_dir_new():
    return os.path.join(_auth_config_dir(), "auth")


def auth_dirs():
    """按优先级返回认证目录列表：新目录（5.13.1）在前，旧目录（5.12.x）在后。"""
    out, seen = [], set()
    for d in (_auth_dir_new(), _auth_dir_legacy()):
        k = os.path.abspath(d)
        if k in seen:
            continue
        seen.add(k)
        out.append(d)
    return out


def _dir_auth_names(d):
    """列出某认证目录里真正的登录位文件名（排除归档/临时/旁证）。"""
    try:
        names = sorted(os.listdir(d))
    except Exception:
        return []
    out = []
    for n in names:
        if not _auth_name_ok(n):
            continue
        try:
            if os.path.isfile(os.path.join(d, n)):
                out.append(n)
        except Exception:
            continue
    return out


def _dir_preferred_name(d):
    """该目录「活跃登录位」应该叫什么名字（已存在则沿用它，否则按版本默认名）。

    5.12.x 只认 workbuddy-desktop.info；5.13.1 认 <authenticationId>.info（默认 auth.info）。
    双写时不能把同一个名字硬塞给两边，否则 5.12.3 会视而不见。
    """
    names = _dir_auth_names(d)
    if names:
        for pref in (AUTH_NAME_LEGACY_DEFAULT, AUTH_NAME_NEW_DEFAULT):
            if pref in names:
                return pref
        return names[0]
    return AUTH_NAME_NEW_DEFAULT if os.path.abspath(d) == os.path.abspath(_auth_dir_new()) \
        else AUTH_NAME_LEGACY_DEFAULT


def _dir_settled(d):
    """该目录是否「已被客户端认作当前认证存储」。

    严格对齐 5.13.1 resolveSettledState：目录内有登录位（target-present）或已有
    <name>.info.migrated 标记（already-migrated）即视为已落定。
    """
    if not d or not os.path.isdir(d):
        return False
    if _dir_auth_names(d):
        return True
    try:
        for n in os.listdir(d):
            if n.endswith(MIGRATED_MARKER_SUFFIX):
                return True
    except Exception:
        pass
    return False


def _has_migrated_marker(d):
    """目录里是否有 5.13.1 写的 <name>.info.migrated 标记（只有 5.13.1 会写）。"""
    try:
        for n in os.listdir(d):
            if n.endswith(MIGRATED_MARKER_SUFFIX):
                return True
    except Exception:
        pass
    return False


_WB_VER_CACHE = {"at": 0.0, "ver": ""}


def wb_running_version(refresh=False, ttl=300.0):
    """当前在跑的客户端版本号（从 versions\\<ver>\\客户端-app.exe 路径里取）。

    为什么认证目录要靠它判：双写之后两个目录里都有登录位、mtime 还只差几毫秒，
    光看文件完全分不出「现在到底是 5.12.3 在读旧目录」还是「5.13.1 在读新目录」。
    猜错的代价是切号写进 WB 根本不看的那一边。缓存 300 秒，避免反复拉 PowerShell。
    """
    now = time.time()
    if not refresh and _WB_VER_CACHE.get("ver") and (now - _WB_VER_CACHE.get("at", 0.0) < ttl):
        return _WB_VER_CACHE["ver"]
    ver = ""
    try:
        for p in _wb_processes():
            cmd = str(p.get("cmd") or "")
            m = re.search(r"versions[\\/]([0-9]+\.[0-9]+\.[0-9]+)[\\/]", cmd, re.I)
            if m:
                ver = m.group(1)
                break
    except Exception:
        ver = ""
    _WB_VER_CACHE.update({"at": now, "ver": ver})
    return ver


def _wb_ver_tuple(ver):
    try:
        parts = [int(x) for x in str(ver or "").split(".")[:3]]
        while len(parts) < 3:
            parts.append(0)
        return tuple(parts)
    except Exception:
        return None


def auth_dir():
    """客户端认证目录（登录位所在目录）：按「谁真的在读」判定，不凭空偏向新目录。

    判定顺序：
      1) 新目录里有 .migrated 标记 → 5.13.1 已完成迁移接管，新目录
      2) 当前在跑的客户端版本 ≥ 5.13 → 新目录；< 5.13 → 旧目录（最硬的证据）
      3) 版本探不到 → 只有一边落定就用那边；两边都落定（双写常态）→ 旧目录
    两个目录都没落定也返回旧目录：不凭空在新目录造登录位，保持 5.12.x 现状。
    """
    new_d, old_d = _auth_dir_new(), _auth_dir_legacy()
    if _has_migrated_marker(new_d):
        return new_d
    tv = _wb_ver_tuple(wb_running_version())
    if tv:
        return new_d if tv >= (5, 13, 0) else old_d
    sn, so = _dir_settled(new_d), _dir_settled(old_d)
    if sn and not so:
        return new_d
    return old_d


DEFAULT_AUTH_NAME = AUTH_NAME_LEGACY_DEFAULT


def auth_dirs_state():
    """两个认证目录的现场快照（只读，供面板/自检展示）。"""
    out = []
    for d in auth_dirs():
        row = {"dir": d, "exists": os.path.isdir(d), "settled": False,
               "active": os.path.abspath(d) == os.path.abspath(auth_dir()),
               "names": [], "migrated": False, "preferred": ""}
        try:
            row["names"] = _dir_auth_names(d)
            row["settled"] = _dir_settled(d)
            row["preferred"] = _dir_preferred_name(d)
            row["migrated"] = any(n.endswith(MIGRATED_MARKER_SUFFIX)
                                  for n in os.listdir(d))
        except Exception:
            pass
        out.append(row)
    return out
_AUTH_RESOLVE_CACHE = {"key": None, "val": None}


def _auth_name_ok(name):
    """只认真正的登录位文件：<xxx>.info，排除归档/临时/旁证文件。"""
    ln = str(name or "").lower()
    if not ln.endswith(".info"):
        return False
    for bad in (".prev", ".tmp", ".retired", ".stale", ".bak", ".logged-out",
                ".observation", ".orig", ".save"):
        if bad in ln:
            return False
    return True


def _auth_file_uid(path):
    """读某个登录位文件里的账号 uid（account.uid 是明文字段，不解密）。"""
    try:
        obj = read_raw(path)
    except Exception:
        return ""
    return str(((obj or {}).get("account") or {}).get("uid") or "")


def auth_candidates(refresh=False):
    """扫描所有认证目录（5.13.1 新目录 + 旧目录），列出可当登录位的候选文件。

    每项带 dir / dir_role，调用方据此判断这个候选落在哪个认证存储里；
    按 auth_dirs() 的优先级顺序收集，新目录的候选排在前面。
    """
    out = []
    seen = set()
    new_abs = os.path.abspath(_auth_dir_new())
    for d in auth_dirs():
        try:
            names = sorted(os.listdir(d))
        except Exception:
            continue
        role = "new" if os.path.abspath(d) == new_abs else "legacy"
        for n in names:
            if not _auth_name_ok(n):
                continue
            p = os.path.join(d, n)
            k = os.path.abspath(p)
            if k in seen:
                continue
            try:
                if not os.path.isfile(p):
                    continue
                si = os.stat(p)
            except Exception:
                continue
            if si.st_size <= 0:
                continue
            seen.add(k)
            out.append({"name": n, "path": p, "uid": _auth_file_uid(p),
                        "size": si.st_size, "mtime": int(si.st_mtime),
                        "dir": d, "dir_role": role})
    return out


def resolve_auth_target(uid="", strict=False, refresh=False):
    """动态解析「该往哪个登录位文件写/读」（A2）。

    返回 (path, why)。strict=True 解析不出唯一目标时返回 ("", 原因)，调用方必须拒绝写回——
    宁可报错也不猜，猜错就是把 WB 的登录位写成别的产品的文件。

    优先级：
      1) config.auth_file_name 显式指定（人工兜底口）
      2) meta[uid].authFileName（WB 上次实际用的那个文件，最强证据）
      3) 候选里 uid 精确匹配且唯一
      4) 默认名 workbuddy-desktop.info 存在
      5) 目录里只有一个候选
      6) 都不满足 → strict 拒绝 / 非 strict 退回默认名路径
    """
    uid = str(uid or "").strip()
    d = auth_dir()
    key = (d, uid, bool(strict))
    if not refresh and _AUTH_RESOLVE_CACHE.get("key") == key and _AUTH_RESOLVE_CACHE.get("val"):
        _cached = _AUTH_RESOLVE_CACHE.get("val") or ("", "")
        _cp = _cached[0] if isinstance(_cached, (tuple, list)) and _cached else ""
        # 2026-12-19：缓存的路径必须还在磁盘上。客户端 5.13.1 迁移会把
        # workbuddy-desktop.info 换成 auth.info 并把旧名移走，relay 若继续吃缓存里的
        # 旧路径，read_raw 直接抛错 → current_uid() 空 → 全线 502 no_account，
        # 而磁盘上明明有个正常的 auth.info。缓存陈旧一律丢缓存重解析。
        if _cp and os.path.exists(_cp):
            return _cached
        _AUTH_RESOLVE_CACHE.update({"key": None, "val": None})
    default_name = _dir_preferred_name(d)
    default_path = os.path.join(d, default_name)
    cands = auth_candidates()
    # 双写之后同名文件会同时存在于新旧两个目录：同名冲突时「活跃目录内的」「新目录的」优先。
    # 不这么排，by_name 会被旧目录那份覆盖，解析出的写入目标会悄悄退回 5.12.x 目录。
    _act = os.path.abspath(d)
    _new = os.path.abspath(_auth_dir_new())
    cands.sort(key=lambda x: (0 if os.path.abspath(x.get("dir") or "") == _act else 1,
                              0 if os.path.abspath(x.get("dir") or "") == _new else 1))
    by_name = {}
    for c in cands:
        by_name.setdefault(c["name"], c)
    out = None
    try:
        c = cfg()
    except Exception:
        c = {}

    # 1) config 显式指定
    want = str((c or {}).get("auth_file_name") or "").strip()
    if want:
        hit = by_name.get(want)
        if hit:
            out = (hit["path"], "config.auth_file_name")
        else:
            out = (os.path.join(d, want), "config.auth_file_name(不存在，按配置名创建)")
    # 2) meta 记录的目标文件
    if not out and uid:
        try:
            rec = (load_meta().get(uid) or {})
        except Exception:
            rec = {}
        nm = str(rec.get("authFileName") or "").strip()
        if nm and nm in by_name:
            out = (by_name[nm]["path"], "meta.authFileName=%s" % nm)
    # 3) uid 精确匹配
    if not out and uid:
        same = [x for x in cands if x["uid"] and x["uid"] == uid]
        if len(same) == 1:
            out = (same[0]["path"], "uid 唯一匹配 %s" % same[0]["name"])
        elif len(same) > 1:
            # 双写后的正常形态就是「新旧目录各一份同 uid 登录位」。此时必须落到活跃目录
            # 那一份，否则写回会打到 WB 根本不读的目录上（现象：切完还是旧号）。
            in_act = [x for x in same if os.path.abspath(x.get("dir") or "") == _act]
            pool = in_act or same
            pref = [x for x in pool
                    if x["name"].lower() in (AUTH_NAME_LEGACY_DEFAULT, AUTH_NAME_NEW_DEFAULT)]
            if len(pool) == 1:
                out = (pool[0]["path"], "uid 匹配多个，取活跃目录内 %s" % pool[0]["name"])
            elif len(pref) == 1:
                out = (pref[0]["path"], "uid 匹配多个，取默认名 %s" % pref[0]["name"])
            elif strict:
                out = ("", "该账号同时在多个登录位文件里：%s，拒绝猜测"
                       % ", ".join("%s(%s)" % (x["name"], x.get("dir_role") or "?")
                                   for x in same))
    # 4) 默认名（活跃目录的首选名优先，其次历史默认名）
    if not out and default_name in by_name \
            and os.path.abspath(by_name[default_name].get("dir") or "") == _act:
        out = (by_name[default_name]["path"], "默认登录位 %s" % default_name)
    if not out and DEFAULT_AUTH_NAME in by_name:
        out = (by_name[DEFAULT_AUTH_NAME]["path"], "默认登录位")
    # 5) 唯一候选
    if not out and len(cands) == 1:
        out = (cands[0]["path"], "目录内唯一候选 %s" % cands[0]["name"])
    # 6) 兜底
    if not out:
        if strict:
            out = ("", "认证目录里有 %d 个候选登录位且无法确定目标（%s），拒绝猜测写入"
                   % (len(cands), ", ".join(x["name"] for x in cands[:4]) or "空"))
        else:
            out = (default_path, "兜底默认名")
    _AUTH_RESOLVE_CACHE.update({"key": key, "val": out})
    return out


def auth_file():
    """当前登录位文件路径（读用，宽松解析；写回请用 resolve_auth_target(strict=True)）。"""
    p, _why = resolve_auth_target("", strict=False)
    return p


def auth_file_why():
    p, why = resolve_auth_target("", strict=False)
    return {"path": p, "why": why, "dirs": auth_dirs_state(), "candidates": [
        {"name": c["name"], "uid": c["uid"][:8], "size": c["size"],
         "dir_role": c.get("dir_role") or ""} for c in auth_candidates()]}


# ------------------------------------------------------- 方案A：登录位双写（镜像）
def auth_mirror_targets(authfile=""):
    """给定活跃登录位，返回「另一个认证目录」里应当同步的同名目标。

    名字不硬套源文件名：5.12.x 只认 workbuddy-desktop.info，5.13.1 认 auth.info，
    把同一个名字塞给两边等于一边白写。目标名由 _dir_preferred_name() 按目录定。
    """
    f = authfile or auth_file()
    if not f:
        return []
    act = os.path.abspath(os.path.dirname(f))
    new_abs = os.path.abspath(_auth_dir_new())
    out = []
    for d in auth_dirs():
        if os.path.abspath(d) == act:
            continue
        out.append({"dir": d,
                    "path": os.path.join(d, _dir_preferred_name(d)),
                    "role": "new" if os.path.abspath(d) == new_abs else "legacy"})
    return out


def mirror_auth_file(authfile="", raw=None, tag="switch", retire_marker=True):
    """把一个认证目录里的登录位字节镜像到另一个认证目录（5.12.x ↔ 5.13.1）。

    为什么必须双写：5.13.1 只要在新目录看到登录位就只读新目录；5.12.x 只读旧目录。
    只写一边，换个版本启动就是「没登录」或「切完还是旧号」。

    每份镜像写完立刻回读比对指纹，不一致留证据（journal + 日志）；但整体不抛异常——
    镜像只是「升级前后都能无感切号」的保险，不能把主链路拖崩。
    """
    out = []
    try:
        f = authfile or auth_file()
        if not f:
            return out
        if raw is None:
            with open(f, "rb") as fh:
                raw = fh.read()
        if not raw:
            return out
        want_fp = "%d:%s" % (len(raw), hashlib.sha1(raw).hexdigest()[:16])
        for t in auth_mirror_targets(f):
            rec = {"dir": t["dir"], "role": t["role"], "path": t["path"],
                   "ok": False, "fp": "", "why": "", "backup": ""}
            try:
                os.makedirs(t["dir"], exist_ok=True)
                if os.path.exists(t["path"]):
                    with open(t["path"], "rb") as fh:
                        old = fh.read()
                    if old == raw:
                        rec.update({"ok": True, "fp": want_fp, "why": "已一致"})
                        out.append(rec)
                        continue
                    # 镜像也是登录位，写歪照样掉线：覆盖前先留一份可回溯证据
                    try:
                        bak = "%s.bak-%s" % (t["path"], time.strftime("%Y%m%d-%H%M%S"))
                        _atomic_write(bak, old)
                        rec["backup"] = os.path.basename(bak)
                    except Exception:
                        pass
                _atomic_write(t["path"], raw)
                with open(t["path"], "rb") as fh:
                    back = fh.read()
                got = "%d:%s" % (len(back), hashlib.sha1(back).hexdigest()[:16])
                rec["fp"] = got
                rec["ok"] = (got == want_fp)
                if not rec["ok"]:
                    rec["why"] = "指纹不符 want=%s got=%s" % (want_fp, got)
                if retire_marker:
                    mk = t["path"] + LOGOUT_MARKER_SUFFIX
                    done, _why = _retire_one(mk)
                    if done:
                        rec["marker_retired"] = os.path.basename(mk)
            except Exception as e:
                rec["why"] = "%s: %s" % (type(e).__name__, str(e)[:120])
            out.append(rec)
            try:
                journal_append("mirror_write", "", file=os.path.basename(t["path"]),
                               role=t["role"], ok=bool(rec["ok"]),
                               fp=rec.get("fp") or "", tag=str(tag),
                               why=str(rec.get("why") or "")[:160])
            except Exception:
                pass
            if rec["ok"]:
                _how = ("覆盖并留 .bak" if rec.get("backup")
                        else ("内容已一致" if (rec.get("why") or "") == "已一致" else "首次写入"))
                log("登录位镜像已同步 → %s/%s（%s）"
                    % (t["role"], os.path.basename(t["path"]), _how))
            else:
                log("登录位镜像失败 → %s/%s（%s）"
                    % (t["role"], os.path.basename(t["path"]), rec["why"]))
    except Exception as e:
        try:
            log("登录位镜像整体跳过（%s: %s）" % (type(e).__name__, str(e)[:120]))
        except Exception:
            pass
    return out


def auth_mirror_state():
    """两个认证目录里登录位是否一致（只读，供自检/面板展示）。"""
    rows = []
    base = {}
    for d in auth_dirs():
        name = _dir_preferred_name(d)
        p = os.path.join(d, name)
        rec = {"dir": d, "name": name, "exists": os.path.exists(p),
               "size": 0, "fp": "", "uid": "", "same_as": ""}
        if rec["exists"]:
            try:
                rec["size"] = os.path.getsize(p)
                rec["fp"] = _file_fingerprint(p)
                rec["uid"] = (_auth_file_uid(p) or "")[:8]
            except Exception:
                pass
        if rec["fp"]:
            if rec["fp"] in base:
                rec["same_as"] = base[rec["fp"]]
            else:
                base[rec["fp"]] = rec["name"]
        rows.append(rec)
    return rows


# ---------------------------------------------------------- 登出标记生命周期
# 客户端是「标记优先冻结」语义：只要 <auth>.logged-out 还在，它一律忽略登录文件。
# 所以只把备份原字节写回登录位、不清这个标记，WB 刷新/重启后仍按未登录处理，
# 表现就是「切完还停在旧号」或者「一下被踢去登录页」——而不是登录文件写错了。
# 2026-12-10 对照外部切号服务 switchTo() 才看清：它写完登录位紧跟 retireLogoutMarker()
# 把标记改名归档，这就是整套无感切号里我们一直缺的收尾动作。
LOGOUT_MARKER_SUFFIX = ".logged-out"
AUTH_SIDE_FILES = ("logout-origin.json",)


def logout_marker_path(authfile=""):
    """返回登录文件对应的登出标记路径；拿不到登录文件路径时返回空串。"""
    f = authfile or auth_file()
    return (f + LOGOUT_MARKER_SUFFIX) if f else ""


def _retire_one(path, prefix=".retired"):
    """把一个标记文件改名归档（再尝试删除），返回 (是否处理过, 说明)。

    先 rename 再 unlink，不直接删：WB 可能正持有句柄，NTFS 上改名通常还能成功，
    删除却会因共享锁失败；即便留下归档文件也无害，且给事后复盘留了证据。
    """
    if not path or not os.path.exists(path):
        return False, "不存在"
    retired = "%s%s.%d.%d" % (path, prefix, os.getpid(), int(time.time() * 1000))
    last = ""
    for attempt in range(3):
        try:
            os.replace(path, retired)
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, str(e)[:120])
            time.sleep(0.15 * (attempt + 1))
            continue
        try:
            os.remove(retired)
        except Exception:
            pass  # 归档残留无害，别为了删干净把主流程搞崩
        return True, os.path.basename(retired)
    try:
        os.remove(path)
        return True, "直删"
    except Exception as e:
        return False, last or "%s: %s" % (type(e).__name__, str(e)[:120])


def retire_logout_marker(authfile="", side_files=False):
    """清掉客户端的登出标记，返回 (是否清过, 说明)。

    side_files=True 时顺带归档 logout-origin.json 与 *.observation.json：
    这两个是事故归因记录，留着不影响登录，但会污染下一次排查的判据。

    方案A：两个认证目录的同名标记都要清。5.13.1 在新目录看到 .logged-out 一样按未登录
    处理，只清旧目录等于换个版本启动又变回「切完还停在登录页」。
    """
    f = authfile or auth_file() or ""
    marker = logout_marker_path(f)
    done, why = _retire_one(marker)
    detail = ["%s=%s" % (LOGOUT_MARKER_SUFFIX, "已清" if done else why)]
    try:
        # 注意：两边登录位文件名可能不同（auth.info / workbuddy-desktop.info），
        # 所以镜像侧的标记名必须按目标目录的首选名拼，不能直接套源文件名。
        for t in auth_mirror_targets(f):
            ok2, why2 = _retire_one(t["path"] + LOGOUT_MARKER_SUFFIX)
            if ok2:
                detail.append("镜像%s=%s/%s" % (LOGOUT_MARKER_SUFFIX, t["role"],
                                                os.path.basename(t["path"])))
    except Exception:
        pass
    if side_files:
        for d in auth_dirs():
            if not d:
                continue
            try:
                names = os.listdir(d)
            except Exception:
                names = []
            for n in names:
                if n == "logout-origin.json" or n.endswith(".observation.json"):
                    ok1, why1 = _retire_one(os.path.join(d, n), ".retired")
                    detail.append("%s=%s" % (n, "已清" if ok1 else why1))
    return done, "；".join(detail)


# ---------------------------------------------------------- 第五路：登录态账本（只读）
# 客户端 5.12.3 的 auth 目录里除了登录位，还有一份登录态观测账本：
#   <auth>.info.<sha256(origin)[:16]>.observation.json
# 由 main/auth-loss-observation.js 的 establish() 维护，只在 WB 主进程真正
# 「建立/换到某个会话」时改写 identity.userId 与 updatedAt，含义就是
# 「WB 内部认了这个登录位」。
# 前四路（登录位字节、account.uid、登出标记、CDP 渲染层）都停在文件与页面层，
# 唯一看不见的就是这一层：文件写对了、WB 也没登出，但它内部还挂着旧会话。
# 这里只做只读校验：不写账本、不改 identity（改 uid 会让 sameIdentity 变假一致，
# 之后真正的 loss 反而被错判成 unexpected）。
OBSERVATION_SUFFIX = ".observation.json"


def observation_ledger_path(authfile=""):
    """定位 WB 登录态账本；找不到返回空串（老版本 WB 没有这份文件）。"""
    f = authfile or auth_file()
    d = os.path.dirname(f or "")
    if not d or not os.path.isdir(d):
        return ""
    try:
        names = os.listdir(d)
    except Exception:
        return ""
    cands = [n for n in names
             if n.endswith(OBSERVATION_SUFFIX) and ".retired" not in n]
    if not cands:
        return ""
    base = os.path.basename(f or "")
    same = [n for n in cands if base and n.startswith(base + ".")]
    return os.path.join(d, sorted(same or cands)[0])


def read_auth_observation(authfile=""):
    """读登录态账本，返回结构化快照。只读，任何异常都退化成 found=False。"""
    p = observation_ledger_path(authfile)
    out = {"path": p, "found": False}
    if not p:
        return out
    try:
        with open(p, "rb") as f:
            raw = f.read()
        mt = int(os.path.getmtime(p) * 1000)
        obj = json.loads(raw.decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("账本不是 JSON 对象")
    except Exception as e:
        out["error"] = "%s: %s" % (type(e).__name__, str(e)[:120])
        return out
    ident = obj.get("identity") or {}
    if not isinstance(ident, dict):
        ident = {}
    out.update({
        "found": True,
        "size": len(raw),
        "mtime": mt,
        "version": obj.get("version"),
        "uid": str(ident.get("userId") or ""),
        "enterprise_id": str(ident.get("enterpriseId") or ""),
        "account_type": str(ident.get("accountType") or ""),
        "session_id": str(obj.get("sessionId") or ""),
        "active": obj.get("active"),
        "updated_at": int(obj.get("updatedAt") or 0),
        "facts": obj.get("facts") if isinstance(obj.get("facts"), list) else [],
    })
    return out


def verify_observation_ack(uid, since_ms=0, wait_s=None, interval=0.4):
    """第五路校验：等 WB 主进程把账本改写成目标账号。

    三条同时成立才算「WB 内部真认账」：
      1) identity.userId == 目标 uid
      2) active 为 True
      3) updatedAt（或文件 mtime）>= 切号开始时刻 - 容差
    任一条不成立就是「文件层切了、WB 内部没跟上」，可以回滚止损。
    wait_s<=0 时只做一次即时读，不等待。
    """
    uid = str(uid or "").strip()
    if wait_s is None:
        try:
            wait_s = float(cfg().get("switch_ack_wait_secs", 6.0))
        except Exception:
            wait_s = 6.0
    slack = 3000  # 账本时刻由 WB 自己取，容忍 3s 时钟/落盘抖动
    floor = int(since_ms or 0) - slack
    t_start = time.time()
    deadline = t_start + max(0.0, float(wait_s))
    last = {}
    while True:
        last = read_auth_observation()
        if last.get("found"):
            fresh = max(int(last.get("updated_at") or 0), int(last.get("mtime") or 0))
            if (last.get("uid") == uid and last.get("active") is True
                    and fresh >= floor):
                return {"acked": True, "waited": round(time.time() - t_start, 1),
                        "uid": last.get("uid"), "active": last.get("active"),
                        "updated_at": last.get("updated_at"),
                        "session_id": (last.get("session_id") or "")[:8],
                        "path": last.get("path")}
        now = time.time()
        if now >= deadline:
            break
        time.sleep(min(interval, max(0.05, deadline - now)))
    # 没认账就把原因说清楚，别只丢一个 False
    if not last.get("found"):
        why = "没找到登录态账本（%s）" % (last.get("error") or "文件不存在")
        verdict = "unknown"
    elif last.get("uid") != uid:
        why = "账本里还是 %s，WB 没认到新登录位" % (str(last.get("uid") or "-")[:8])
        verdict = "stale_identity"
    elif last.get("active") is not True:
        why = "账本 active=%s，WB 把它当成未登录" % last.get("active")
        verdict = "inactive"
    else:
        why = ("账本 updatedAt=%s 没前进到本次切号之后（WB 在复用旧会话）"
               % last.get("updated_at"))
        verdict = "stale_time"
    return {"acked": False, "verdict": verdict, "why": why,
            "waited": round(time.time() - t_start, 1),
            "uid": last.get("uid"), "active": last.get("active"),
            "updated_at": last.get("updated_at"), "path": last.get("path")}


def logout_marker_state():
    """给面板看的只读状态：标记在不在、多大、什么时候落的。"""
    p = logout_marker_path()
    st = {"path": p, "exists": False, "size": 0, "mtime": 0}
    try:
        if p and os.path.exists(p):
            si = os.stat(p)
            st.update({"exists": True, "size": si.st_size, "mtime": int(si.st_mtime)})
    except Exception:
        pass
    return st


def ensure_dirs():
    for d in (DATA, ACCOUNTS_DIR, LOGS_DIR):
        os.makedirs(d, exist_ok=True)


# ------------------------------------------------------------ 切号全局互斥（A1）
# 事故模型：面板点切号的同时 guard 因为额度/6004 也在自动换号，两个线程各写各的登录位、
# 各刷各的页面，结果是「A 写的文件 + B 的清标记 + C 的 reload」交叉执行，
# 最后谁都不知道 WB 现在到底登录的是谁。外部切号服务用 assertAccountSwitchIdle() 挡这个，
# 我们这里用跨进程文件锁挡，锁必须覆盖「备份→写回→清标记→刷新→收尾」全程。
SWITCH_LOCK_FILE = os.path.join(DATA, "switch.lock")
SWITCH_LOCK_TTL = 1200        # 单次切号最长持有秒数，超了视为僵尸锁可被接管


def _pid_alive(pid):
    """判断 pid 还活着没（Windows 用 OpenProcess + STILL_ACTIVE）。"""
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return False
            try:
                code = ctypes.c_ulong(0)
                ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
                return bool(ok) and code.value == STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:
            pass
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


# 进程内记录「本进程持有的锁 token」：释放时先核 token，别把别的进程/线程的锁删了
_LOCAL_LOCKS = {}
_LOCAL_LOCKS_GUARD = threading.Lock()


def _lock_state(path, ttl=SWITCH_LOCK_TTL):
    """只读：某把锁被谁持有、持有多久、持有者是否还活着。"""
    st = {"path": path, "exists": False, "pid": 0, "owner": "",
          "age": 0, "alive": False, "at": 0}
    try:
        if not os.path.exists(path):
            return st
        si = os.stat(path)
        file_age = max(0, int(time.time() - si.st_mtime))
        st.update({"exists": True, "age": file_age})
        with open(path, encoding="utf-8", errors="replace") as f:
            d = json.loads(f.read() or "{}")
        at = int(d.get("at") or 0)
        st.update({"pid": int(d.get("pid") or 0), "owner": str(d.get("owner") or ""), "at": at})
        # 以锁内容里的时间戳为准（文件 mtime 会被 touch 之类动作改写，不可靠）
        if at > 0:
            st["age"] = max(0, int(time.time() - at))
        st["alive"] = _pid_alive(st["pid"])
    except Exception:
        pass
    return st


def _acquire_file_lock(path, owner="switch", wait=0.0, ttl=SWITCH_LOCK_TTL):
    """抢一把跨进程文件锁。返回 (是否拿到, 说明)。O_CREAT|O_EXCL 保证跨进程原子性。

    僵尸判定：持有者 pid 已经不在了，或持有时长超过 ttl —— 直接改名接管，不让一次崩溃
    永久锁死整条链路。
    """
    ensure_dirs()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except Exception:
        pass
    tok = uuid.uuid4().hex
    payload = json.dumps({"pid": os.getpid(), "owner": str(owner)[:80], "token": tok,
                          "at": int(time.time()),
                          "host": os.environ.get("COMPUTERNAME", "")},
                         ensure_ascii=False).encode("utf-8")
    deadline = time.time() + max(0.0, float(wait or 0))
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, payload)
                try:
                    os.fsync(fd)
                except Exception:
                    pass
            finally:
                os.close(fd)
            with _LOCAL_LOCKS_GUARD:
                _LOCAL_LOCKS[path] = tok
            return True, "已持有"
        except FileExistsError:
            info = _lock_state(path)
            if (not info.get("alive")) or info.get("age", 0) > ttl:
                stale = "%s.stale.%d.%d" % (path, os.getpid(), int(time.time() * 1000))
                try:
                    os.replace(path, stale)
                    try:
                        os.remove(stale)     # 抢走后立刻丢弃归档，别让 .stale 文件堆积
                    except Exception:
                        pass
                    log("接管僵尸锁（%s pid=%s owner=%s age=%ss alive=%s）"
                        % (os.path.basename(path), info.get("pid") or "?",
                           info.get("owner") or "?", info.get("age") or 0, info.get("alive")))
                    continue
                except Exception:
                    pass
            if time.time() < deadline:
                time.sleep(0.2)
                continue
            return False, ("另一个动作正在进行（%s pid=%s，%s，已持有 %ss），本次不并发执行"
                           % (os.path.basename(path), info.get("pid") or "?",
                              info.get("owner") or "?", info.get("age") or 0))
        except Exception as e:
            return False, "锁创建失败（%s）：%s: %s" % (os.path.basename(path), type(e).__name__, str(e)[:120])


def _release_file_lock(path):
    """释放自己持有的锁（先核 token，别把别人的锁删了）。"""
    with _LOCAL_LOCKS_GUARD:
        tok = _LOCAL_LOCKS.get(path) or ""
    if not tok:
        return False
    ok = False
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            d = json.loads(f.read() or "{}")
        if str(d.get("token") or "") == tok:
            os.remove(path)
            ok = True
    except Exception:
        pass
    with _LOCAL_LOCKS_GUARD:
        _LOCAL_LOCKS.pop(path, None)
    return ok


@contextlib.contextmanager
def _file_guard(path, owner="switch", wait=0.0, ttl=SWITCH_LOCK_TTL):
    got, why = _acquire_file_lock(path, owner, wait, ttl)
    if got:
        log("锁已获取（%s / %s）" % (os.path.basename(path), owner or "switch"))
    else:
        log("锁被占用（%s / %s）：%s" % (os.path.basename(path), owner or "switch", why))
    try:
        yield got, why
    finally:
        if got:
            _release_file_lock(path)


# -------- 键控锁：同一个 uid 的凭证读写（刷新/回写）也必须有互斥，别再交叉写 --------
LOCKS_DIR = os.path.join(DATA, "locks")
TOKEN_LOCK_TTL = 120          # 单次 token 刷新最长持有秒数，超了视为僵尸锁


def _lock_key_path(key):
    safe = re.sub(r"[^0-9A-Za-z_.\-]", "_", str(key or "default"))[:64]
    return os.path.join(LOCKS_DIR, safe + ".lock")


@contextlib.contextmanager
def keyed_guard(key, owner="", wait=0.0, ttl=TOKEN_LOCK_TTL):
    """with keyed_guard("token:3a90084f") as (got, why): 按业务键互斥。"""
    path = _lock_key_path(key)
    with _file_guard(path, owner or key, wait=wait, ttl=ttl) as got_why:
        yield got_why


def _acquire_switch_lock(owner="switch", wait=0.0, ttl=SWITCH_LOCK_TTL):
    """抢切号锁（A1 原接口，保持在 switch.lock 这条固定路径上）。"""
    return _acquire_file_lock(SWITCH_LOCK_FILE, owner, wait, ttl)


def _release_switch_lock():
    return _release_file_lock(SWITCH_LOCK_FILE)


def switch_lock_state():
    """只读：当前切号锁被谁持有、持有多久、持有者是否还活着。"""
    return _lock_state(SWITCH_LOCK_FILE)


@contextlib.contextmanager
def switch_guard(owner="switch", wait=0.0, ttl=SWITCH_LOCK_TTL):
    """with switch_guard("panel-switch") as (got, why): ... 全程持锁，异常也释放。"""
    with _file_guard(SWITCH_LOCK_FILE, owner, wait, ttl) as got_why:
        yield got_why


# ---------------------------------------------------------------- 切号流水账（P0）
# 事故模型：切号走到「登录位已写、页面还没刷」这一步被强杀 / 断电 / WB 崩溃，
# 只留下一个和当前内存态不一致的登录位，事后没人知道上次到底停在哪儿。
# 这里用只追加的 journal 记 intent → written → reloaded → done/abort，
# 下次启动一扫就知道有没有半截切号，能判断该重试还是该回滚。
JOURNAL_FILE = os.path.join(DATA, "switch_journal.jsonl")
_JOURNAL_LOCK = threading.Lock()
JOURNAL_MAX_BYTES = 512 * 1024
JOURNAL_TERMINAL = ("done", "abort", "skipped")


def journal_append(phase, uid="", **kw):
    """追加一条切号流水账（fsync 落盘；写失败不影响主流程）。"""
    ensure_dirs()
    rec = {"ts": int(time.time()),
           "at": time.strftime("%Y-%m-%d %H:%M:%S"),
           "pid": os.getpid(), "phase": str(phase), "uid": str(uid or "")}
    rec.update(kw)
    line = json.dumps(rec, ensure_ascii=False)
    try:
        with _JOURNAL_LOCK:
            try:
                if os.path.exists(JOURNAL_FILE) and os.path.getsize(JOURNAL_FILE) > JOURNAL_MAX_BYTES:
                    os.replace(JOURNAL_FILE, JOURNAL_FILE + ".1")
            except Exception:
                pass
            fd = os.open(JOURNAL_FILE, os.O_CREAT | os.O_WRONLY | os.O_APPEND)
            try:
                os.write(fd, (line + "\n").encode("utf-8"))
                try:
                    os.fsync(fd)
                except Exception:
                    pass
            finally:
                os.close(fd)
    except Exception as e:
        try:
            log("切号流水账写入失败（忽略）：%s: %s" % (type(e).__name__, str(e)[:100]))
        except Exception:
            pass
    return rec


def journal_tail(n=200):
    """读最近 n 条流水账。"""
    out = []
    try:
        if not os.path.exists(JOURNAL_FILE):
            return out
        with open(JOURNAL_FILE, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        for ln in lines[-int(n or 200):]:
            ln = ln.strip()
            if not ln:
                continue
            try:
                d = json.loads(ln)
                if isinstance(d, dict):
                    out.append(d)
            except Exception:
                continue
    except Exception:
        pass
    return out


def journal_pending(max_age_s=6 * 3600):
    """找出「有 intent 但没终态」的半截切号。

    返回 [{"uid","started_at","last_phase","age_s","pid","pid_alive"}]，从旧到新。
    max_age_s 之外的陈年记录不报（避免历史噪声一直挂在那儿）。
    """
    recs = journal_tail(600)
    open_map = {}
    now = int(time.time())
    for r in recs:
        uid = str(r.get("uid") or "")
        ph = str(r.get("phase") or "")
        if ph == "intent":
            open_map[uid] = r
        elif ph in JOURNAL_TERMINAL:
            open_map.pop(uid, None)
        elif uid in open_map:
            open_map[uid] = dict(open_map[uid], last_phase=ph, last_ts=r.get("ts"))
    out = []
    for uid, r in open_map.items():
        started = int(r.get("ts") or 0)
        age = max(0, now - started) if started else 0
        if max_age_s and age > max_age_s:
            continue
        out.append({"uid": uid,
                    "started_at": r.get("at") or "",
                    "last_phase": str(r.get("last_phase") or r.get("phase") or ""),
                    "age_s": age,
                    "pid": int(r.get("pid") or 0),
                    "pid_alive": _pid_alive(r.get("pid") or 0)})
    out.sort(key=lambda x: x.get("age_s") or 0, reverse=True)
    return out


def switch_health():
    """切号链路体检：僵尸锁、半截切号、登出标记、当前登录位指纹。只读。"""
    h = {"lock": switch_lock_state(), "pending": journal_pending(),
         "marker": {}, "auth": {}, "rhythm": {}, "advice": []}
    try:
        h["rhythm"] = switch_rhythm_state()
        if h["rhythm"].get("advice"):
            h["advice"].append(h["rhythm"]["advice"])
        if h["rhythm"].get("hourly_cap") and h["rhythm"].get("window_count", 0) >= h["rhythm"]["hourly_cap"]:
            h["advice"].append("1 小时内切号次数已到上限，节律闸会拦住后续切号"
                               "（防上游按批量登录判定）")
    except Exception as e:
        h["rhythm"] = {"error": str(e)[:100]}
    try:
        h["marker"] = logout_marker_state()
    except Exception as e:
        h["marker"] = {"error": str(e)[:100]}
    try:
        path, why = resolve_auth_target("", strict=False)
        h["auth"] = {"path": os.path.basename(path or ""), "why": why,
                     "fp": _file_fingerprint(path) if path else "", "uid": current_uid()}
    except Exception as e:
        h["auth"] = {"error": str(e)[:100]}
    if h["lock"].get("exists") and not h["lock"].get("alive"):
        h["advice"].append("切号锁是僵尸锁（持有者进程已退出），下次切号会自动接管；"
                           "想立刻清干净就走 switch_health 的清理动作")
    if h["pending"]:
        h["advice"].append("有 %d 条半截切号流水账（进程中途被杀），建议对最新那条重跑一次切号"
                           % len(h["pending"]))
    if h["marker"].get("exists"):
        h["advice"].append("登录位旁边有登出标记残留，下次切号会被自动退役")
    return h


def startup_reconcile(auto=True, grace_sec=90):
    """启动对账：把上次异常退出留下的垃圾收拾掉，只做「可判定安全」的动作。

    上次进程被杀/断电最常见的三种残留：
      1) 僵尸切号锁（持有者 pid 已死）——直接删，否则下次切号要先等 TTL 或接管；
      2) 半截切号流水账（有 intent 没终态）——只报告 + 给建议，绝不自动切号，
         因为「该回滚还是该补完」取决于 WB 当时把登录位改成了什么，误判会更糟；
      3) 登出标记残留——报告，下次切号会自动退役。
    auto=False 时纯只读。
    """
    out = {"stale_lock": False, "pending": [], "actions": [], "warnings": []}
    try:
        st = switch_lock_state()
        if st.get("exists") and not st.get("alive"):
            if auto:
                try:
                    os.remove(SWITCH_LOCK_FILE)
                    out["stale_lock"] = True
                    out["actions"].append("已清理僵尸切号锁（持有者进程 %s 已退出）"
                                          % st.get("pid"))
                except Exception as e:
                    out["warnings"].append("僵尸切号锁清理失败：%s" % str(e)[:100])
            else:
                out["stale_lock"] = True
                out["warnings"].append("存在僵尸切号锁，auto=False 未清理")
    except Exception as e:
        out["warnings"].append("切号锁检查失败：%s" % str(e)[:100])
    try:
        pend = journal_pending(max_age_s=6 * 3600)
        for p in pend or []:
            age = float(p.get("age_s") or 0)
            item = {"uid": p.get("uid"), "last_phase": p.get("last_phase"),
                    "age_s": int(age), "pid": p.get("pid"), "pid_alive": p.get("pid_alive")}
            out["pending"].append(item)
            if age >= grace_sec:
                out["warnings"].append(
                    "半截切号：目标 %s 停在 %s（%d 分钟前，进程%s）"
                    % (str(item["uid"])[:8], item["last_phase"], age // 60,
                       "还活着" if item["pid_alive"] else "已退出"))
    except Exception as e:
        out["warnings"].append("半截切号检查失败：%s" % str(e)[:100])
    if out["actions"] or out["warnings"]:
        for a in out["actions"]:
            log("[startup] " + a)
        for w in out["warnings"]:
            log("[startup] !! " + w)
    return out


def accounts_acl_state():
    """只读：data/accounts 当前的 ACL 摘要（安全体检用）。"""
    out = {"dir": ACCOUNTS_DIR, "exists": os.path.isdir(ACCOUNTS_DIR), "aces": [], "wide": False}
    if not out["exists"]:
        return out
    try:
        p = subprocess.run(["icacls", ACCOUNTS_DIR], capture_output=True, text=True,
                           timeout=15, encoding="mbcs", errors="replace", creationflags=0x08000000)
        lines = [ln.strip() for ln in (p.stdout or "").splitlines() if ln.strip()]
        out["raw"] = lines[:40]
        wide = []
        for ln in lines[1:]:
            low = ln.lower()
            for grp in ("everyone", "authenticated users", "users", "codex", "所有人",
                        "经过身份验证的用户"):
                if grp in low and not low.startswith("administrators"):
                    wide.append(ln)
                    break
        out["wide_aces"] = wide
        out["wide"] = bool(wide)
    except Exception as e:
        out["error"] = str(e)[:150]
    return out


def harden_accounts_acl(dry=True):
    """把 data/accounts 的权限收紧成「只有当前用户 + SYSTEM + Administrators」。

    账号备份里是 AES 加密的登录凭证，但目录本身若对 Users/Authenticated Users
    可读，任何本机普通进程都能把 .info 拷走做离线爆破，加密只剩一层。
    收紧后：去掉继承 ACL，只留当前用户完全控制。
    dry=True 只报告要执行什么，不改系统状态（改权限属于变更类操作，先看后做）。
    """
    out = {"dir": ACCOUNTS_DIR, "dry": bool(dry), "cmds": [], "ok": False,
           "before": accounts_acl_state()}
    if not os.path.isdir(ACCOUNTS_DIR):
        out["error"] = "accounts 目录不存在"
        return out
    user = os.environ.get("USERNAME") or ""
    if not user:
        out["error"] = "取不到当前用户名"
        return out
    cmds = [
        ["icacls", ACCOUNTS_DIR, "/inheritance:r"],
        ["icacls", ACCOUNTS_DIR, "/grant:r", "%s:(OI)(CI)F" % user],
        ["icacls", ACCOUNTS_DIR, "/grant", "SYSTEM:(OI)(CI)F"],
        ["icacls", ACCOUNTS_DIR, "/grant", "Administrators:(OI)(CI)F"],
    ]
    out["cmds"] = [" ".join(c) for c in cmds]
    if dry:
        return out
    results = []
    for c in cmds:
        try:
            p = subprocess.run(c, capture_output=True, text=True, timeout=30,
                               encoding="mbcs", errors="replace", creationflags=0x08000000)
            results.append({"cmd": " ".join(c), "rc": p.returncode,
                            "out": (p.stdout or "").strip()[:200],
                            "err": (p.stderr or "").strip()[:200]})
        except Exception as e:
            results.append({"cmd": " ".join(c), "rc": -1, "err": str(e)[:150]})
    out["results"] = results
    out["after"] = accounts_acl_state()
    out["ok"] = all(r.get("rc") == 0 for r in results if r.get("rc") != -1) and not out["after"].get("wide")
    log("[sec] data/accounts ACL 收紧%s（之前是否有宽权限：%s）"
        % ("成功" if out["ok"] else "未完全成功", bool(out["before"].get("wide"))))
    return out



def log(msg):
    ensure_dirs()
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        with _LOG_LOCK:
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 2 * 1024 * 1024:
                with open(LOG_FILE, encoding="utf-8", errors="replace") as f:
                    tail = f.readlines()[-2000:]
                with open(LOG_FILE, "w", encoding="utf-8") as f:
                    f.writelines(tail)
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        pass


# ------------------------------------------------------------------ 密钥探针
_PROBE_SRC = r"""try {
  var binding = process._linkedBinding('electron_browser_workbuddy_storage');
  var payload = JSON.parse(binding.loggerGet());
  if (payload && payload.version === 1 && typeof payload.atRestSecretKey === 'string') {
    var crypto = require('crypto');
    var key = crypto.createHash('sha256').update(payload.atRestSecretKey, 'utf8').digest();
    process.stdout.write('WORKMOM_KEY ' + key.toString('base64') + '\n');
    process.exit(0);
  }
  process.stderr.write('payload schema mismatch');
  process.exit(4);
} catch (e) {
  process.stderr.write(String((e && e.message) || e).slice(0, 200));
  process.exit(3);
}
"""


def _probe_bin(exe):
    """密钥探针要的是真正的 Electron 主体，不是启动器。

    客户端 5.12.3 起安装目录变成「launcher + versions\\<版本>\\客户端-app.exe」：
    主 exe 只有 0.5MB，把参数整个吞掉去打 activation-log，根本不认 ELECTRON_RUN_AS_NODE，
    于是探针 stdout 里永远没有 WORKMOM_KEY —— 取不到 at-rest 密钥，本地备份里的 token
    一个都解不开，签到/喵喵/额度全变 HTTP 401。这里自动往 versions 里找主体。
    """
    try:
        root = os.path.dirname(os.path.abspath(exe))
        vdir = os.path.join(root, "versions")
        if os.path.isdir(vdir):
            cands = []
            for name in os.listdir(vdir):
                p = os.path.join(vdir, name)
                if not os.path.isdir(p):
                    continue
                for fn in os.listdir(p):
                    if fn.lower().endswith(".exe") and "app" in fn.lower():
                        cands.append((name, os.path.join(p, fn)))
            if cands:
                def vkey(t):
                    return [int(x) if x.isdigit() else 0
                            for x in str(t[0]).replace("-", ".").split(".")]
                cands.sort(key=vkey)
                return cands[-1][1]
    except Exception:
        pass
    return exe


def _wb_fingerprint():
    """WB 主体指纹：路径 + 大小 + mtime。变了说明可能轮换了 atRestSecretKey。"""
    try:
        exe = _probe_bin(cfg()["wb_exe"]) or ""
        st = os.stat(exe)
        return "%s|%d|%d" % (exe, st.st_size, int(st.st_mtime))
    except Exception:
        return ""


def secret_key(force=False):
    """取 AES-256 主密钥（32 字节）。失败缓存 60 秒，避免反复拉进程。

    0.8.22：密钥缓存加 WB 指纹校验。WB 升级/重装会轮换 atRestSecretKey，
    旧缓存解不开新信封；指纹一变就自动重取，避免常驻进程"永久解不开"。
    """
    if KEY_CACHE["key"] and not force:
        fp = _wb_fingerprint()
        if not fp or not KEY_CACHE.get("fp") or fp == KEY_CACHE["fp"]:
            return KEY_CACHE["key"]
        log("[key] WB 指纹变化，重建主密钥缓存")
        force = True
    if not force and KEY_CACHE["fail_at"] and time.time() - KEY_CACHE["fail_at"] < KEY_RETRY_SECONDS:
        raise RuntimeError(KEY_CACHE["reason"] or "取密钥暂不可用")
    exe = cfg()["wb_exe"]
    if not os.path.exists(exe):
        KEY_CACHE["fail_at"] = time.time()
        KEY_CACHE["reason"] = "找不到 WorkBuddy.exe：%s" % exe
        raise RuntimeError(KEY_CACHE["reason"])
    # launcher 型安装要把探针指向 versions 里的真主体，否则永远拿不到密钥
    probe_exe = _probe_bin(exe)
    ensure_dirs()
    with open(KEY_PROBE_JS, "w", encoding="utf-8") as f:
        f.write(_PROBE_SRC)
    env = dict(os.environ)
    env["ELECTRON_RUN_AS_NODE"] = "1"
    try:
        # 探针进程的 stderr 可能混入非 UTF-8 字节，一律按 bytes 取回再自己解码，
        # 避免 subprocess 在 reader 线程里抛 UnicodeDecodeError
        r = subprocess.run([probe_exe, KEY_PROBE_JS], env=env, capture_output=True,
                           text=False, timeout=25, creationflags=0x08000000)
        r.stdout = (r.stdout or b"").decode("utf-8", "replace")
        r.stderr = (r.stderr or b"").decode("utf-8", "replace")
    except Exception as e:
        KEY_CACHE["fail_at"] = time.time()
        KEY_CACHE["reason"] = "取密钥进程异常: %s" % e
        raise RuntimeError(KEY_CACHE["reason"])
    out = r.stdout or ""
    for line in out.splitlines():
        if line.startswith("WORKMOM_KEY "):
            key = base64.b64decode(line.split(" ", 1)[1].strip())
            if len(key) != 32:
                break
            KEY_CACHE["key"] = key
            KEY_CACHE["fail_at"] = 0.0
            KEY_CACHE["fp"] = _wb_fingerprint()
            return key
    KEY_CACHE["fail_at"] = time.time()
    KEY_CACHE["reason"] = "取密钥失败: %s %s" % ((r.stderr or "").strip()[:150], out.strip()[:80])
    raise RuntimeError(KEY_CACHE["reason"])


# ------------------------------------------------------------------ 信封加解密
def _b64(b):
    return base64.b64encode(b).decode("ascii")


def _lp(s):
    b = (s or "").encode("utf-8")
    return struct.pack(">I", len(b)) + b


def _u32(n):
    return struct.pack(">I", int(n))


def envelope_aad(env):
    return (b"WB-AAD\x00" + b"\x01" + _lp("WBEV1") + _lp("sym-v1")
            + _u32(env.get("suite") or 1) + _lp(env.get("keyId") or "")
            + b"\x02" + b"\x00" + b"\x00")


def _parse_env(node):
    raw = base64.b64decode(node["envelope"])
    return json.loads(raw.decode("utf-8"))


def open_envelope(env, key):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = base64.b64decode(env["nonce"])
    ct = base64.b64decode(env["ciphertext"])
    tag = base64.b64decode(env["authTag"])
    return AESGCM(key).decrypt(nonce, ct + tag, envelope_aad(env)).decode("utf-8")


def seal(value, env, key):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    blob = AESGCM(key).encrypt(nonce, value.encode("utf-8"), envelope_aad(env))
    ct, tag = blob[:-16], blob[-16:]
    inner = {
        "suite": env.get("suite") or 1,
        "keyId": env.get("keyId") or "",
        "nonce": _b64(nonce),
        "authTag": _b64(tag),
        "ciphertext": _b64(ct),
    }
    return {"$wbEncrypted": 1, "envelope": _b64(json.dumps(inner, ensure_ascii=False).encode("utf-8"))}


def _is_env(node):
    return isinstance(node, dict) and node.get("$wbEncrypted") == 1 and isinstance(node.get("envelope"), str)


def decrypt_tree(node, key=None, stats=None, _retry=True):
    """原地语义解密：把所有 $wbEncrypted 信封替换成明文值；失败保留原值。

    0.8.22：单次解密失败且未由调用方指定密钥时，强制重建主密钥后重试一次。
    WB 升级或安全策略轮换 atRestSecretKey 后，旧缓存密钥会安静地全部解不开，
    这里做一次自愈，避免"备份全部读不出、刷新全部失败"的静默雪崩。
    """
    if stats is None:
        stats = {"ok": 0, "fail": 0}
    if isinstance(node, list):
        return [decrypt_tree(x, key, stats, _retry) for x in node]
    if isinstance(node, dict):
        if _is_env(node):
            try:
                k = key or secret_key()
                stats["ok"] += 1
                return open_envelope(_parse_env(node), k)
            except Exception as e:
                if _retry and not key:
                    try:
                        k2 = secret_key(force=True)
                        v = open_envelope(_parse_env(node), k2)
                        log("[key] 解密失败后重建主密钥成功（疑似 WB 轮换了密钥）")
                        stats["ok"] += 1
                        return v
                    except Exception:
                        pass
                stats["fail"] += 1
                log("解密失败: %s" % str(e)[:120])
                return node
        return {k2: decrypt_tree(v, key, stats, _retry) for k2, v in node.items()}
    return node


CRED_KEYS = {"accessToken", "access_token", "refreshToken", "refresh_token",
             "idToken", "id_token", "token"}


def encrypt_tree(value, template, key=None):
    """按模板的字段信封结构重新加密（凭据字段缺模板时用首个信封兜底）。"""
    if not _contains_env(template):
        raise RuntimeError("没有可复用的加密模板，拒绝降级明文写入")
    k = key or secret_key()
    fallback = {"env": None}

    def find_env(node):
        if _is_env(node):
            env = _parse_env(node)
            try:
                open_envelope(env, k)          # 先验证密钥与信封匹配
            except Exception as e:
                raise RuntimeError("模板信封校验失败: %s" % str(e)[:120])
            if fallback["env"] is None:
                fallback["env"] = env
        elif isinstance(node, (dict, list)):
            for v in (node.values() if isinstance(node, dict) else node):
                find_env(v)

    find_env(template)

    def walk(val, orig, in_auth=False, field=""):
        if _is_env(orig):
            if _is_env(val) and val.get("envelope") == orig.get("envelope"):
                return dict(orig)
            if not isinstance(val, str):
                raise RuntimeError("加密字段类型非法: %s" % field)
            return seal(val, _parse_env(orig), k)
        if in_auth and field in CRED_KEYS and isinstance(val, str):
            return seal(val, fallback["env"], k)
        if isinstance(val, list):
            o = orig if isinstance(orig, list) else []
            return [walk(v, o[i] if i < len(o) else None, in_auth, "") for i, v in enumerate(val)]
        if isinstance(val, dict):
            o = orig if isinstance(orig, dict) else {}
            return {n: walk(v, o.get(n), in_auth or n == "auth", n) for n, v in val.items()}
        return val

    return walk(value, template)


def _contains_env(node):
    if _is_env(node):
        return True
    if isinstance(node, (dict, list)):
        return any(_contains_env(v) for v in (node.values() if isinstance(node, dict) else node))
    return False


# ------------------------------------------------------------------ 登录文件读写
_RAW_CACHE = {"path": None, "mtime": 0.0, "size": -1, "raw": None, "plain": None}


def read_raw(path=None):
    """读登录文件原始 JSON（密文原样）。"""
    p = path or auth_file()
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def read_plain(path=None, use_cache=True):
    """读并解密登录文件（明文 dict），带 mtime 缓存。"""
    p = path or auth_file()
    try:
        st = os.stat(p)
    except Exception:
        return None
    c = _RAW_CACHE
    if (use_cache and c["path"] == p and c["mtime"] == st.st_mtime and c["size"] == st.st_size
            and c["plain"] is not None):
        return c["plain"]
    raw = read_raw(p)
    plain = decrypt_tree(raw)
    _RAW_CACHE.update({"path": p, "mtime": st.st_mtime, "size": st.st_size, "raw": raw, "plain": plain})
    return plain


_WIN_TRANSIENT_CODES = {1, 5, 32, 33, 145, 152, 1104}
# 1=ERROR_INVALID_FUNCTION(Python 未知 errno 的兜底映射) 5=ACCESS_DENIED
# 32=SHARING_VIOLATION 33=LOCK_VIOLATION 145=DIR_NOT_EMPTY 152=TOO_MANY_OPENED
# 1104=NO_MORE_FILES —— 都按「等一下再来」处理，不当成硬失败


def _atomic_write(path, data):
    """原子写文件。

    0.8.6 修复 config.json 被写坏的根因：
      1) tmp 名带 pid + 线程号。原来固定叫 xxx.tmp，server / guard / 面板多进程同时写时
         会打开同一个 tmp 句柄、内容互相踩，最终落盘的就是半截拼接体
         （历史表现：合法 JSON 尾部多出 "20 }"，ConvertFrom-Json 报"无效的 JSON 基元"）；
      2) os.replace 遇到目标被别的进程占用（WinError 32 / 5）时指数退避重试，不当场丢数据；
      3) 写完 fsync 再替换，避免掉电 / 被强杀时留下半截正式文件。
    """
    payload = data if isinstance(data, bytes) else data.encode("utf-8")
    tmp = "%s.tmp-%d-%d" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        # P0 硬化：Windows 上 rename 失败绝大多数不是「真没权限」，而是杀软实时扫描或
        # 别的进程短暂持有句柄导致的瞬时错误（ERROR_ACCESS_DENIED / SHARING_VIOLATION /
        # LOCK_VIOLATION）。外部切号服务的 atomic-file-write.js 为此重试到 80 次，
        # 这里对齐；非 Windows 平台瞬时错误面小，只做少量重试。
        delay = 0.02
        attempts = 80 if os.name == "nt" else 6
        for attempt in range(attempts):
            try:
                os.replace(tmp, path)
                return
            except OSError as e:
                code = getattr(e, "winerror", None)
                if code is not None:
                    transient = code in _WIN_TRANSIENT_CODES
                else:
                    transient = isinstance(e, PermissionError)
                if not transient or attempt == attempts - 1:
                    raise
                if code == 5 and attempt == 0 and os.path.exists(path):
                    try:
                        os.chmod(path, 0o666)   # 只读位是 EPERM 的常见诱因，先摘掉再重试
                    except Exception:
                        pass
                time.sleep(delay)
                delay = min(delay * 2.0, 0.25)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


# 0.8.29 R1：进程被强杀时 finally 跑不到，.tmp-<pid>-<tid> 会残留一堆垃圾；
# 更要防的是残留 tmp 被误当成「写到一半的半截登录位」。这里只做两件事：
# 1) 清掉陈旧残留（超过 10 分钟且进程已不在）；2) 保证登录位本体永远是完整字节。
_STALE_TMP_MIN_AGE = 600


def _pid_alive(pid):
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, 0, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            return code.value == 259                               # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def sweep_stale_tmp(dirs=None, now=None):
    """清理 _atomic_write 留下的陈旧 tmp。返回 {"removed":n, "kept":n, "files":[...]}。

    判据（缺一不可，宁留不误删）：名字带 .tmp-<pid>- 前缀、mtime 超过 10 分钟、pid 已不在。
    明确只碰自己命名的 tmp，任何 .info/.json 本体一律不碰。
    """
    now = time.time() if now is None else now
    out = {"removed": 0, "kept": 0, "files": []}
    cands = list(dirs or [])
    base = os.path.dirname(os.path.abspath(__file__))
    cands.append(os.path.join(base, "data"))
    try:
        cands.append(os.path.dirname(auth_file()))
    except Exception:
        pass
    # 方案A：另一个认证目录同样会留 .tmp-/残留旁证，一起扫
    try:
        cands.extend(auth_dirs())
    except Exception:
        pass
    seen = set()
    for d in cands:
        try:
            if not d or not os.path.isdir(d):
                continue
            if os.path.abspath(d) in seen:
                continue
            seen.add(os.path.abspath(d))
            # 递归扫：data/accounts、data/snapshots 都是子目录，只扫一层会漏
            walk = []
            for root, subdirs, files in os.walk(d):
                # 不跟软链、不进 .git / 虚拟环境，避免跑偏
                subdirs[:] = [x for x in subdirs
                              if x not in (".git", ".venv", "venv", "__pycache__", "node_modules")
                              and not os.path.islink(os.path.join(root, x))]
                for name in files:
                    if ".tmp-" in name:
                        walk.append((root, name))
            for root, name in walk:
                p = os.path.join(root, name)
                try:
                    if not os.path.isfile(p):
                        continue
                    age = now - os.path.getmtime(p)
                    pid = name.split(".tmp-")[1].split("-")[0]
                    if age > _STALE_TMP_MIN_AGE and not _pid_alive(pid):
                        os.remove(p)
                        out["removed"] += 1
                        out["files"].append(os.path.relpath(p, d).replace("\\", "/"))
                    else:
                        out["kept"] += 1
                except Exception:
                    out["kept"] += 1
        except Exception:
            continue
    if out["removed"]:
        log("清理陈旧临时文件 %d 个（强杀留下的 .tmp，非正文，登录位本体未动）：%s"
            % (out["removed"], ", ".join(out["files"][:6])))
    return out


def current_uid():
    """当前登录账号 uid（account.uid 是明文字段，不需要解密）。

    2026-12-19：加了失效兜底。客户端 5.13.1 迁移登录位时会换文件名，如果进程里
    还压着旧路径缓存，第一次读会直接读空；这里读空就丢掉缓存强制重解析再读一次，
    避免 relay 因为一次陈旧路径就全线 502 no_account。
    """
    try:
        obj = read_raw()
    except Exception:
        obj = None
    uid = str(((obj or {}).get("account") or {}).get("uid") or "")
    if uid:
        return uid
    try:
        p, why = resolve_auth_target("", strict=False, refresh=True)
        if p:
            obj = read_raw(p)
            uid = str(((obj or {}).get("account") or {}).get("uid") or "")
            if uid:
                log("[auth] current_uid 缓存路径失效，已重解析登录位：%s（%s）" % (p, why))
                return uid
    except Exception:
        pass
    return ""


def current_account():
    plain = read_plain() or {}
    acc = dict(plain.get("account") or {})
    auth = dict(plain.get("auth") or {})
    return {
        "uid": str(acc.get("uid") or ""),
        "nickname": str(acc.get("nickname") or ""),
        "phone": str(acc.get("phoneNumber") or ""),
        "uin": str(acc.get("uin") or ""),
        "expiresAt": auth.get("expiresAt") or auth.get("expires_at") or 0,
        "domain": str(auth.get("domain") or ""),
    }


# ------------------------------------------------------------------ 账号备份库
def backup_path(uid):
    return os.path.join(ACCOUNTS_DIR, "%s.info" % uid)


def load_meta():
    try:
        with open(META_FILE, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def save_meta(meta):
    ensure_dirs()
    _atomic_write(META_FILE, json.dumps(meta, ensure_ascii=False, indent=2))


def update_meta(uid, **kw):
    meta = load_meta()
    item = dict(meta.get(uid) or {})
    item.update({k: v for k, v in kw.items() if v is not None})
    item["updated_at"] = int(time.time())
    meta[uid] = item
    save_meta(meta)
    return item


def backup_current():
    """把当前登录文件原样复制到 accounts/<uid>.info（密文原字节，切回即用）。"""
    uid = current_uid()
    if not uid:
        return ""
    src = auth_file()
    try:
        with open(src, "rb") as f:
            raw = f.read()
    except Exception as e:
        log("备份当前账号失败（读不到登录文件）: %s" % e)
        return ""
    dst = backup_path(uid)
    old = b""
    if os.path.exists(dst):
        try:
            with open(dst, "rb") as f:
                old = f.read()
        except Exception:
            old = b""
    if old != raw:
        _atomic_write(dst, raw)
        log("已备份账号 %s" % uid[:8])
    info = current_account()
    update_meta(uid, nickname=info.get("nickname"), phone=info.get("phone"),
                uin=info.get("uin"), domain=info.get("domain"),
                authFileName=os.path.basename(src))
    return uid



def _auth_exp_key(plain):
    """取凭证里的「过期时间」，用于判断两份登录文件谁更新。

    不同版本 WB 写法不一致（数字毫秒 / ISO 字符串），这里统一成可比较的键：
    数字一律按毫秒归一，字符串按 ISO8601 字典序（天然有序）。取不出一致类型时返回 None。
    """
    a = (plain or {}).get("auth") or {}
    for k in ("expiresAt", "expireAt", "expires_at", "exp"):
        v = a.get(k)
        if v in (None, "", 0, "0"):
            continue
        if isinstance(v, (int, float)):
            return ("n", float(v) / 1000.0 if float(v) > 1e12 else float(v))
        s = str(v).strip()
        if s.isdigit():
            f = float(s)
            return ("n", f / 1000.0 if f > 1e12 else f)
        return ("s", s)
    return None


_AUTH_WATCH = {"last_fp": "", "last_check": 0.0, "last_changed_at": 0.0, "last_reason": ""}
AUTH_WATCH_FILE = os.path.join(DATA, "auth_watch.json")


def _save_auth_watch(out):
    """0.8.24：哨兵结果落盘，让别的进程也看得见。

    修的真问题：_AUTH_WATCH 是进程内内存 dict。auth_watch_tick() 只在 workmom_guard.py
    里被调用，而 /health 的 switch.auth_watch 是 server.py 读自己进程的内存 —— 两边不是
    同一份；本机实测 guard 压根没在跑，于是这个字段永远是空的，等于能力写了但没上岗。
    落盘 + 读盘兜底后：谁跑 tick 谁写盘，谁问 state 谁读盘。
    """
    ensure_dirs()
    _atomic_write(AUTH_WATCH_FILE,
                  json.dumps(out, ensure_ascii=False, indent=2).encode("utf-8"))


def auth_watch_tick(stable_gap=0.4):
    out = _auth_watch_tick_inner(stable_gap)
    out["at"] = int(time.time())
    try:
        _save_auth_watch(out)
    except Exception as e:
        out["save_err"] = "%s: %s" % (type(e).__name__, str(e)[:80])
    return out


def _auth_watch_tick_inner(stable_gap=0.4):
    """登录位漂移感知 + 备份自愈（对标外部切号服务的 cdp-auth 自动备份，但不依赖 CDP 事件流）。

    要解决的坑：WB 自己在后台轮换 accessToken、或重启/重登后重写了一整份登录文件，
    而我们 accounts/<uid>.info 里的备份还是旧凭证 —— 切回来就用过期 token，
    表现为「切过去立刻掉线 / 刷不出额度」。这里检测登录位指纹变化，把更新的那份同步成备份。

    安全边界：
      1. 只读登录位、只写 accounts/ 备份，绝不写登录位 → 不受 auth_write_disabled 硬闸影响；
      2. 只在「备份缺失」或「登录位令牌比备份更新」时整份同步，避免把刚刷新的新 token 盖回旧的；
      3. 与 token 刷新共用 token:<uid> 键控锁，防止整份覆盖和 CAS 回写互相踩；
      4. 指纹变化后先做一次稳定性复采（文件可能正被写一半），不一致就下轮再说。
    """
    out = {"changed": False, "backed_up": False, "uid": "", "why": ""}
    try:
        cur = auth_file()
        if not os.path.exists(cur):
            out["why"] = "登录位不存在"
            return out
        fp = _file_fingerprint(cur)
        uid = _auth_file_uid(cur)
        if not uid:
            out["why"] = "登录位读不到 uid"
            return out
        out["uid"] = uid
        _AUTH_WATCH["last_check"] = time.time()
        last = str((load_meta().get(uid) or {}).get("authFp") or "")
        if not last:
            update_meta(uid, authFp=fp)
            out["why"] = "首次记录基线"
            _AUTH_WATCH["last_fp"] = fp
            return out
        if last == fp:
            _AUTH_WATCH["last_fp"] = fp
            return out

        # 指纹变了：先确认不是「正在写一半」
        time.sleep(max(0.0, float(stable_gap)))
        if _file_fingerprint(cur) != fp:
            out["why"] = "登录文件正在被写，下轮再判"
            return out
        out["changed"] = True
        _AUTH_WATCH["last_changed_at"] = time.time()

        dst = backup_path(uid)
        reason = ""
        if not os.path.exists(dst):
            reason = "备份缺失"
        else:
            try:
                ke, kb = _auth_exp_key(read_plain(cur)), _auth_exp_key(read_plain(dst))
                if ke and kb and ke[0] == kb[0] and ke[1] > kb[1]:
                    reason = "登录位令牌更新"
            except Exception as e:
                reason = "备份解不开(%s)" % type(e).__name__

        lk = _lock_key_path("token:%s" % uid[:8])
        got, why = _acquire_file_lock(lk, "authwatch:%s" % uid[:8], wait=3.0, ttl=TOKEN_LOCK_TTL)
        if not got:
            out["why"] = "该号正在刷新/回写，本轮不同步"
            _AUTH_WATCH["last_reason"] = out["why"]
            return out
        try:
            if reason:
                with open(cur, "rb") as f:
                    raw = f.read()
                _atomic_write(dst, raw)
                out["backed_up"] = True
                _AUTH_WATCH["last_reason"] = reason
                log("登录位漂移已同步备份 %s（%s，%s）" % (uid[:8], reason, fp))
                try:
                    journal_append("note", uid, event="backup_synced", reason=reason, fp=fp)
                except Exception:
                    pass
            else:
                out["why"] = "备份不比登录位旧，只更新指纹"
            update_meta(uid, authFp=fp, authFileName=os.path.basename(cur))
            _AUTH_WATCH["last_fp"] = fp
        finally:
            _release_file_lock(lk)
        return out
    except Exception as e:
        out["why"] = "%s: %s" % (type(e).__name__, str(e)[:120])
        return out


def auth_watch_state():
    """只读：漂移感知的最近一次结果，给面板/健康检查用。

    0.8.24：本进程内存没有有效结果（本进程没跑过 tick）时，读 data/auth_watch.json 兜底 ——
    tick 可能跑在 guard 或 server 的哪个进程里，谁写盘谁算数，别再给个恒空字段糊弄人。
    """
    st = dict(_AUTH_WATCH)
    if not st.get("last_check"):
        try:
            with open(AUTH_WATCH_FILE, "r", encoding="utf-8") as f:
                disk = json.load(f) or {}
            if isinstance(disk, dict) and disk:
                at = int(disk.get("at") or 0)
                st["last_fp"] = str(disk.get("last_fp") or "")
                st["last_reason"] = str(disk.get("last_reason") or "")
                st["last_check"] = float(at or 0)
                st["last_changed_at"] = float(disk.get("at") or 0) if disk.get("changed") else 0.0
                st["last_result"] = disk
                st["source"] = "disk"
                st["age_s"] = int(time.time() - at) if at else -1
                return st
        except Exception:
            pass
    st["source"] = "mem"
    st["age_s"] = int(time.time() - st["last_check"]) if st["last_check"] else -1
    return st


def import_external_backups():
    """首次运行把外部切号服务的历史备份导入本应用（只补缺，不覆盖本地）。"""
    ensure_dirs()
    wd = cfg().get("wd_dir") or ""
    src = os.path.join(wd, "data", "accounts") if wd else ""
    if not src or not os.path.isdir(src):
        return 0
    n = 0
    for name in os.listdir(src):
        if not name.endswith(".info"):
            continue
        dst = os.path.join(ACCOUNTS_DIR, name)
        if os.path.exists(dst):
            continue
        try:
            with open(os.path.join(src, name), "rb") as f:
                data = f.read()
            _atomic_write(dst, data)
            n += 1
        except Exception:
            continue
    if n:
        log("从旧目录导入 %d 个账号备份" % n)
    return n


def list_backups():
    ensure_dirs()
    out = []
    for name in sorted(os.listdir(ACCOUNTS_DIR)):
        if name.endswith(".info"):
            out.append(name[:-5])
    return out


def account_summary(uid):
    """从备份解密出账号展示信息（解密失败则退回 meta 缓存）。"""
    info = {"uid": uid, "nickname": "", "phone": "", "uin": "", "expiresAt": 0}
    meta = load_meta().get(uid) or {}
    info.update({k: meta.get(k) or "" for k in ("nickname", "phone", "uin")})
    p = backup_path(uid)
    try:
        plain = decrypt_tree(read_raw(p))
        acc = dict(plain.get("account") or {})
        auth = dict(plain.get("auth") or {})
        if acc.get("nickname") or acc.get("uid"):
            info["nickname"] = str(acc.get("nickname") or info["nickname"] or "")
            info["phone"] = str(acc.get("phoneNumber") or info["phone"] or "")
            info["uin"] = str(acc.get("uin") or info["uin"] or "")
        info["expiresAt"] = auth.get("expiresAt") or auth.get("expires_at") or 0
        info["domain"] = str(auth.get("domain") or "")
        info["hasToken"] = bool(auth.get("accessToken") or auth.get("access_token"))
    except Exception as e:
        info["error"] = str(e)[:120]
    return info


def list_accounts():
    cur = current_uid()
    rows = []
    for uid in list_backups():
        s = account_summary(uid)
        s["is_current"] = (uid == cur)
        rows.append(s)
    rows.sort(key=lambda r: (not r["is_current"], (r.get("nickname") or r["uid"])[:1]))
    return rows


# ------------------------------------------------------------------ 无感切换
class AuthWriteDisabled(RuntimeError):
    """硬闸：config.json 里 auth_write_disabled=true 时禁止写回官方登录位。

    2026-12-10 事故后加的保险：WB 5.12.3 一检测到 authentication.storage_changed
    就强制登出，写回是唯一外部改写源，所以出问题时用它一键封死。
    """


class SnapshotStaleError(RuntimeError):
    """快照里的登录态已被上游判死（401），拒绝写回官方登录位。

    为什么要有这个异常：写回一个服务端已注销的快照，等于当场把客户端踢下线；
    更狠的是官方端发现凭证非法会清 auth 文件，反过来把健康账号的登录态也污染掉。
    """


def _jwt_exp_ms(tok):
    """从 JWT 里抠 exp（毫秒）。抠不到（opaque token / 非 JWT）就返回 0。"""
    try:
        part = str(tok or "").split(".")
        if len(part) < 2:
            return 0
        seg = part[1].replace("-", "+").replace("_", "/")
        seg += "=" * ((4 - len(seg) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(seg).decode("utf-8", "replace"))
        exp = payload.get("exp")
        return int(float(exp) * 1000) if exp else 0
    except Exception:
        return 0


def _crypto_missing():
    """0.8.25：本进程是否缺 cryptography。

    WB 的凭证是信封密文（$wbEncrypted/envelope），没有 cryptography 就解不开。
    缺了还不算崩 —— decrypt_tree 会降级保留原密文返回 —— 但后续把密文当 Bearer
    发出去必然 401，于是「环境坏了」被误读成「号死了」。这里单独探一次，供上层区分。
    """
    try:
        import importlib.util as _ilu
        return _ilu.find_spec("cryptography") is None
    except Exception:
        return True


def probe_backup_token(uid, timeout=None, use_network=None):
    """切号前体检：这份快照里的登录态，上游现在还认不认？

    返回 {"uid","alive","http","msg","source","ms","at","exp"}：
      alive=True   上游认（HTTP 200），或已过期但 refresh 刚换回了新凭证
      alive=False  上游明确不认（401/403），或本地已过期且 refresh 也被拒 —— 这份快照是死的
      alive=None   说不清（超时 / 5xx / 网络异常 / 关掉了体检），不能当证据，调用方按原逻辑走

    判据为什么用 /v2/plugin/login/account：
      带有效 Bearer 打过去，网关 200 + 业务码 12151（没给 state，属正常回包）；
      同一路径换成伪造 Bearer 立刻 401。既不耗额度、不发消息，也不轮换凭证 —— 只读鉴权探测。
    """
    out = {"uid": uid, "alive": None, "http": None, "msg": "", "source": "",
           "ms": 0, "at": int(time.time()), "exp": 0}
    t0 = time.time()

    def _done(alive, msg="", source="", http=None):
        out.update(alive=alive, msg=msg, source=source or out["source"], http=http)
        out["ms"] = int((time.time() - t0) * 1000)
        return out

    src = backup_path(uid)
    if not os.path.exists(src):
        return _done(False, "快照文件不存在", "local")
    out["source"] = "local"
    try:
        plain = decrypt_tree(read_raw(src)) or {}
        auth = dict(plain.get("auth") or {})
    except Exception as e:
        # 0.8.25：解不开 ≠ 号死了。
        # 旧行为一律 alive=False，跑在缺 cryptography 的解释器上时（例如 Marvis 自带
        # runtime python311）加密信封解不开，会把活号假判成「上游 401 死号」，还会让
        # write_login_from_backup 抛 SnapshotStaleError 假拦切号 —— 查半天查不出因，
        # 因为号是好的、环境是坏的。
        # 现在按成因分开处理：
        #   a) 本进程缺 cryptography → 纯环境问题，abstain（alive=None，说明不清），
        #      让上层按原逻辑放行，同时在 msg 里点名真因，一眼看出是环境坏了；
        #   b) 依赖齐全却仍解不开 → 快照文件真坏了，保守拦住（alive=False）。
        if _crypto_missing():
            return _done(None,
                         "本进程解不开凭证信封（缺 cryptography，解释器=%s），"
                         "体检无结论，按原逻辑放行: %s" % (sys.executable, str(e)[:100]),
                         "skip")
        # 解密不出来就写回一个坏文件，同样要拦
        return _done(False, "快照解密失败: %s" % str(e)[:120], "local")

    tok = _tv(auth, "accessToken", "access_token")
    if not tok:
        return _done(False, "快照里没有 accessToken", "local")

    exp = _jwt_exp_ms(tok) or _norm_ts(auth.get("expiresAt") or auth.get("expires_at")) or 0
    out["exp"] = exp
    now_ms = int(time.time() * 1000)
    if exp and exp <= now_ms:
        # access token 已过期：只有 refresh 还认这个号才算活，否则就是被注销的死快照
        out["source"] = "refresh"
        try:
            ok, nxt, err = refresh_token_of(auth)
        except Exception as e:
            ok, nxt, err = False, None, "%s: %s" % (type(e).__name__, str(e)[:100])
        if not ok:
            return _done(False, "凭证已过期且 refresh 被拒（%s）" % (err or "未知原因"), "refresh")
        try:
            update_backup_auth(uid, nxt)
            out["source"] = "refresh"
            return _done(True, "accessToken 已过期，refresh 成功并已回写快照", "refresh")
        except Exception as e:
            return _done(True, "refresh 成功（回写快照失败: %s）" % str(e)[:80], "refresh")

    c = cfg()
    if use_network is None:
        use_network = bool(c.get("switch_probe", True))
    if not use_network:
        return _done(None, "已关闭网络体检（switch_probe=false），按原逻辑放行", "skip")
    if timeout is None:
        try:
            timeout = float(c.get("switch_probe_timeout") or 10)
        except Exception:
            timeout = 10.0

    host = str(c.get("api_host") or "").rstrip("/")
    path = str(c.get("switch_probe_path") or "/v2/plugin/login/account")
    hdr = {"accept": "application/json", "authorization": "Bearer " + tok}
    dom = str(auth.get("domain") or "")
    if dom:
        hdr["x-domain"] = dom
    out["source"] = "http"
    try:
        req = urllib.request.Request(host + path, method="GET", headers=hdr)
        with _OPENER.open(req, timeout=timeout) as r:
            body = r.read(600).decode("utf-8", "replace")
            code = r.status
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read(600).decode("utf-8", "replace")
        except Exception:
            pass
        code = e.code
    except Exception as e:
        return _done(None, "%s: %s（不算证据，放行）" % (type(e).__name__, str(e)[:110]), "http")

    out["http"] = code
    if code in (401, 403):
        return _done(False, "上游拒绝该 token（HTTP %s）" % code, "http", code)
    if code == 200:
        # 200 里再兜一层：业务码要是 401 类，同样算死
        if ("401" in body and "code" in body):
            return _done(False, "上游回 200 但业务码判未授权", "http", code)
        return _done(True, "上游认这枚 token（HTTP 200）", "http", code)
    return _done(None, "HTTP %s 非鉴权类错误（不算证据，放行）" % code, "http", code)


# ---------------------------------------------------------------- 登录位快照与回滚（0.8.29 R2）
# 为什么要有快照：切号是「把另一份凭证原字节盖到活跃登录位上」的单点动作。写歪一次，
# 用户就是掉线 + 要重新扫码。指纹核对只能告诉你「写错了」，没法告诉你「原来长什么样」。
# 这里在每次真实写回前把当前登录位存一份带时间戳的快照，出问题一键写回去。
SNAPSHOT_DIR = os.path.join(DATA, "snapshots")
SNAPSHOT_KEEP_TOTAL = 20
SNAPSHOT_KEEP_PER_UID = 5
SNAPSHOT_MIN_BYTES = 256


def _snap_uid_of(raw):
    """从原始字节里读出 uid；读不出返回空串。"""
    try:
        o = json.loads(raw.decode("utf-8"))
        return str(((o or {}).get("account") or {}).get("uid") or "")
    except Exception:
        return ""


def _snap_usable(raw):
    """一段字节是不是一个「能用来回滚」的登录位内容。

    判据不是「看起来像 JSON」，而是「有 account.uid 且长度够」。半截文件长度对但 JSON
    解析一定失败，所以这两条能挡住强杀/掉电留下的残缺物。
    """
    return bool(raw) and len(raw) >= SNAPSHOT_MIN_BYTES and bool(_snap_uid_of(raw))


def _snap_meta_path(sid):
    return os.path.join(SNAPSHOT_DIR, sid, "meta.json")


def _snap_read_meta(sid):
    try:
        with open(_snap_meta_path(sid), encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _snap_write_meta(sid, meta):
    try:
        _atomic_write(_snap_meta_path(sid), json.dumps(meta, ensure_ascii=False, indent=2))
        return True
    except Exception:
        return False


def snapshot_auth(uid="", tag="auto", why="", raw=None, path=None, prune=True):
    """把登录位内容存一份带时间戳的快照，返回快照 id（失败返回空串）。

    设计取舍：
      - 只存原字节：不解密、不改写，回滚时原样写回，绕开所有加解密分支；
      - 不可用内容不存：宁可没有可回滚点，也不要给用户一个写着「恢复成功」的垃圾；
      - 超量不删：只打 archived 标记（一份几 KB，留着比删掉安全，用户想清可手动清）。
    """
    try:
        data = raw
        if data is None:
            src = path or auth_file()
            if not src or not os.path.exists(src):
                return ""
            with open(src, "rb") as f:
                data = f.read()
        if not _snap_usable(data):
            return ""
        u = uid or _snap_uid_of(data)
        now = time.time()
        sid = "%s_%s%s" % (time.strftime("%Y%m%d-%H%M%S", time.localtime(now)),
                           (u or "unknown")[:8], "-%d" % int(now * 1000 % 1000))
        d = os.path.join(SNAPSHOT_DIR, sid)
        os.makedirs(d, exist_ok=True)
        _atomic_write(os.path.join(d, "auth.info"), data)
        _snap_write_meta(sid, {
            "id": sid, "uid": u, "at": now,
            "at_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "tag": str(tag or "auto"), "why": str(why or "")[:200],
            "size": len(data), "sha1": hashlib.sha1(data).hexdigest(),
            "from": os.path.basename(path or auth_file() or ""),
            "archived": False,
        })
        if prune:
            try:
                snapshot_prune()
            except Exception:
                pass
        return sid
    except Exception as e:
        try:
            log("登录位快照失败（忽略，继续切号）：%s: %s" % (type(e).__name__, str(e)[:120]))
        except Exception:
            pass
        return ""


def list_snapshots(limit=20, include_archived=False):
    """列出快照，新的在前。每项含 id/uid/at/tag/size/usable/archived。"""
    out = []
    try:
        if not os.path.isdir(SNAPSHOT_DIR):
            return out
        for name in os.listdir(SNAPSHOT_DIR):
            d = os.path.join(SNAPSHOT_DIR, name)
            if not os.path.isdir(d):
                continue
            meta = _snap_read_meta(name) or {"id": name}
            if meta.get("archived") and not include_archived:
                continue
            fp = os.path.join(d, "auth.info")
            size = os.path.getsize(fp) if os.path.exists(fp) else 0
            out.append({"id": meta.get("id") or name,
                        "uid": meta.get("uid") or "",
                        "at": float(meta.get("at") or 0),
                        "at_text": meta.get("at_text") or "",
                        "tag": meta.get("tag") or "auto",
                        "why": meta.get("why") or "",
                        "size": size,
                        "archived": bool(meta.get("archived")),
                        "usable": size >= SNAPSHOT_MIN_BYTES})
        out.sort(key=lambda x: (x.get("at") or 0, x.get("id") or ""), reverse=True)
        return out[:max(1, int(limit))]
    except Exception:
        return out


def snapshot_prune(keep_total=SNAPSHOT_KEEP_TOTAL, keep_per_uid=SNAPSHOT_KEEP_PER_UID):
    """给超量快照打 archived 标记（不动文件）：全局留最近 keep_total 份，
    每个账号另保最近 keep_per_uid 份。标记过的默认不出现在列表里，也不会被自动挑来回滚。"""
    snaps = list_snapshots(limit=10000)
    keep = set(s["id"] for s in snaps[:keep_total])
    seen = {}
    for s in snaps:
        u = s.get("uid") or "unknown"
        seen[u] = seen.get(u, 0) + 1
        if seen[u] <= keep_per_uid:
            keep.add(s["id"])
    marked = []
    for s in snaps:
        if s["id"] in keep or s.get("archived"):
            continue
        meta = _snap_read_meta(s["id"])
        if not meta:
            continue
        meta["archived"] = True
        if _snap_write_meta(s["id"], meta):
            marked.append(s["id"])
    return marked


def rollback_auth(snap_id="", verify=True):
    """把某个快照原样写回活跃登录位；不给 id 就挑最近一份能用的。

    返回 {ok, msg, snap, uid, bytes, fp}，不抛异常 —— 回滚是救火动作，调用方要能拿到
    确定的失败原因，而不是一个 traceback。
    """
    try:
        snaps = [s for s in list_snapshots(limit=200) if s.get("usable")]
        if not snaps:
            return {"ok": False, "msg": "没有任何可用快照（先切一次号，或手动做一份快照）"}
        pick = None
        if snap_id:
            sid = str(snap_id).strip()
            for s in snaps:
                if s["id"] == sid:
                    pick = s
                    break
            if pick is None:
                # 0.8.30：允许按 uid / uid 前缀回滚。"切回原来那个号"是最常见的补救动作，
                # 以前只认完整快照 id，导致传 uid 时直接报"找不到可用快照"，误以为没快照可回。
                cands = [s for s in snaps
                         if len(sid) >= 8 and (s.get("uid") or "").startswith(sid)]
                if cands:
                    pick = cands[0]  # list_snapshots 已按时间倒序，取最新一份
            if pick is None:
                return {"ok": False,
                        "msg": "找不到可用快照 %s（按快照 id 与 uid 前缀都没匹配上）" % sid}
        else:
            pick = snaps[0]
        src = os.path.join(SNAPSHOT_DIR, pick["id"], "auth.info")
        with open(src, "rb") as f:
            raw = f.read()
        if not _snap_usable(raw):
            return {"ok": False, "msg": "快照 %s 内容不可用（长度 %d）" % (pick["id"], len(raw))}
        target = auth_file()
        if not target:
            return {"ok": False, "msg": "解析不到活跃登录位，回滚中止（不猜路径）"}
        # 覆盖前先把「现在这份」也存一份，否则回滚错了就彻底没退路
        snapshot_auth(tag="before_rollback", why="回滚 %s 之前" % pick["id"])
        _atomic_write(target, raw)
        # 方案A：回滚也要双写，否则回滚后换个版本启动又是「没登录」
        mir = []
        try:
            mir = mirror_auth_file(target, raw, tag="rollback", retire_marker=False)
            if mir:
                try:
                    retire_logout_marker(target)
                except Exception:
                    pass
        except Exception as e:
            log("回滚镜像异常（不阻塞）：%s: %s" % (type(e).__name__, str(e)[:100]))
        got_fp = _file_fingerprint(target) if verify else ""
        want_fp = "%d:%s" % (len(raw), hashlib.sha1(raw).hexdigest()[:16])
        ok_fp = (not verify) or (got_fp == want_fp)
        try:
            journal_append("auth_rollback", pick.get("uid") or "",
                           snap=pick["id"], file=os.path.basename(target),
                           want=want_fp, got=got_fp, ok=bool(ok_fp))
        except Exception:
            pass
        log("登录位回滚 → %s（快照 %s，%d 字节，指纹%s）"
            % (os.path.basename(target), pick["id"], len(raw),
               "一致" if ok_fp else "不一致：want=%s got=%s" % (want_fp, got_fp)))
        return {"ok": bool(ok_fp), "snap": pick["id"], "uid": pick.get("uid") or "",
                "bytes": len(raw), "fp": got_fp,
                "mirror": [{"role": r.get("role"), "path": r.get("path"),
                            "ok": bool(r.get("ok"))} for r in mir],
                "msg": ("已回滚到 %s（%s，%d 字节）" % (pick["at_text"] or pick["id"],
                                                      (pick.get("uid") or "")[:8], len(raw))
                        if ok_fp else "已写入但指纹不符（want=%s got=%s），建议再刷一次" % (want_fp, got_fp))}
    except Exception as e:
        return {"ok": False, "msg": "回滚异常：%s: %s" % (type(e).__name__, str(e)[:160])}


def write_login_from_backup(uid, force=False, probe=None):
    """把备份文件原字节写回登录文件（真正的换号动作）。

    0.5.8 起写回前先体检快照：上游判 401 就抛 SnapshotStaleError 拒绝写回，
    把「切一下就连锁掉线、号还可能被注销」变成「一句话拦住，让你去重登」。
    force=True 时跳过体检（面板上确认过要硬上，或命令行 --force）。
    """
    if auth_write_disabled():
        raise AuthWriteDisabled("写回登录位已被硬闸关闭（auth_write_disabled=true）："
                                "WB 5.12.3 检测到登录存储被外部改写会立刻强制登出，"
                                "请直接在 WB 里人工登录")
    # 根治：写回前先把「登录位上客户端刚换出来的票」收回各自快照。
    # 切号前 backup_current() 只保当前号，restart 那条兜底路径连它都没有，
    # 漏一次的代价就是那个号的 refresh 被上游 revoke、从此 401。
    try:
        harvest_client_tokens(reason="pre_write", log_fn=log)
    except Exception as _he:
        log("写回前回收凭证异常（忽略，继续写回）：%s: %s"
            % (type(_he).__name__, str(_he)[:100]))
    src = backup_path(uid)
    if not os.path.exists(src):
        raise RuntimeError("账号备份不存在: %s" % uid)
    with open(src, "rb") as f:
        raw = f.read()
    obj = json.loads(raw.decode("utf-8"))
    got = str(((obj or {}).get("account") or {}).get("uid") or "")
    if got and got != uid:
        raise RuntimeError("备份文件 uid 不匹配（%s != %s）" % (got[:8], uid[:8]))

    if probe is None:
        try:
            probe = bool(cfg().get("switch_probe", True))
        except Exception:
            probe = True
    if probe and not force:
        r = probe_backup_token(uid)
        if r.get("alive") is False:
            reason = str(r.get("msg") or "上游 401")[:160]
            try:
                update_meta(uid, stale=True, stale_reason=reason, stale_at=int(time.time()))
            except Exception:
                pass
            log("拒绝写回 %s：快照登录态已失效（%s）" % (uid[:8], reason))
            raise SnapshotStaleError(
                "该账号快照登录态已失效（%s）。写回去会让客户端当场掉登录，已拦住；"
                "请重新登录这个号再切。" % reason)
        if r.get("alive") is None:
            log("快照 %s 体检没结论（%s），按原逻辑继续写回" % (uid[:8], r.get("msg")))
        else:
            try:
                update_meta(uid, stale=False, stale_reason="")
            except Exception:
                pass
            log("快照 %s 体检通过（%s，%sms）" % (uid[:8], r.get("msg"), r.get("ms")))

    # A2：写回目标必须动态解析出来，解析不出唯一目标就拒绝，绝不猜着写
    target, target_why = resolve_auth_target(uid, strict=True, refresh=True)
    if not target:
        raise RuntimeError("没找到该账号对应的登录位文件：%s" % target_why)

    # A4（0.8.25）：活跃登录位校正。
    # 2026-12-10 实测事故：36c70d2d 的 meta.authFileName 指向历史遗留的
    # Tencent-Cloud.coding-copilot.info，写回字节回读校验全过、reload 也跑满 45 秒，
    # 但 WB 5.12.3 只读 workbuddy-desktop.info，现象就是「切完还是旧号、fp_after 与
    # fp_before 一模一样」。单实例 WB 只认自己那一个活跃登录位，写别的文件必然白跑，
    # 所以这里强制校正为活跃位；校正成功后下面的 update_meta 会把 meta 一并修好，
    # 下次 A2 解析直接命中，不再绕路。
    try:
        live, live_why = resolve_auth_target("", strict=False)
    except Exception:
        live, live_why = "", ""
    if live and os.path.abspath(live) != os.path.abspath(target):
        live_ok = False
        try:
            with open(live, "rb") as f:
                live_raw = f.read()
            live_obj = json.loads(live_raw.decode("utf-8"))
            lu = str(((live_obj or {}).get("account") or {}).get("uid") or "")
            live_ok = bool(lu) and len(live_raw) >= 256
        except Exception:
            live_ok = False
        if live_ok:
            log("写回目标校正：%s → %s（活跃登录位；原依据：%s / %s）"
                % (os.path.basename(target), os.path.basename(live),
                   target_why, live_why))
            try:
                journal_append("write_target_corrected", uid,
                               from_file=os.path.basename(target),
                               to_file=os.path.basename(live),
                               why=str(target_why)[:120])
            except Exception:
                pass
            target, target_why = live, "活跃登录位校正（原 %s）" % target_why
        else:
            log("活跃登录位 %s 不可用，仍按解析结果写入 %s"
                % (os.path.basename(live), os.path.basename(target)))
    log("写回目标登录位 → %s（依据：%s）" % (os.path.basename(target), target_why))

    cur = target
    # 0.8.29 R2：真写之前先留快照。覆盖不可逆，而 .prev 只有一份，多切两次就被顶掉了；
    # 带时间戳 + 账号的快照才是「回到上一个可用登录位」的唯一依据。
    try:
        old_raw = None
        if os.path.exists(cur):
            with open(cur, "rb") as f:
                old_raw = f.read()
        _snap = snapshot_auth(uid=_snap_uid_of(old_raw or b""), tag="before_switch",
                              why="切到 %s 之前（当前登录位 %s）"
                                  % ((uid or "")[:8], os.path.basename(cur)),
                              raw=old_raw, path=cur)
        if _snap:
            log("切号前已存快照 %s（旧号 %s）" % (_snap, (_snap_uid_of(old_raw or b"") or "-")[:8]))
    except Exception as e:
        log("切号前快照失败（不阻塞切号）：%s: %s" % (type(e).__name__, str(e)[:100]))
    try:
        if os.path.exists(cur):
            _atomic_write(cur + ".prev", open(cur, "rb").read())
    except Exception:
        pass
    _atomic_write(cur, raw)
    # A3：写完回读复核字节，防「写了但没落盘 / 落了半截」被当成切号成功
    try:
        with open(cur, "rb") as f:
            back = f.read()
        if hashlib.sha1(back).hexdigest() != hashlib.sha1(raw).hexdigest():
            raise RuntimeError("写回后回读校验不一致（目标 %s）" % os.path.basename(cur))
    except RuntimeError:
        raise
    except Exception as e:
        log("写回后回读校验跳过（%s: %s）" % (type(e).__name__, str(e)[:100]))
    # 方案A（0.9.6）：把同一份字节镜像到另一个认证目录（5.13.1 新目录 ↔ 5.12.x 旧目录）。
    # 时机放在主位写完并回读校验之后、清登出标记之前：主位是正牌写入，镜像只是保险；
    # 镜像失败不回滚主位、也不抛错，只留 journal 证据。
    mirror_rows = []
    try:
        mirror_rows = mirror_auth_file(cur, raw, tag="switch", retire_marker=False)
    except Exception as e:
        log("登录位镜像异常（不阻塞切号）：%s: %s" % (type(e).__name__, str(e)[:100]))
    # 记下这个号实际用的是哪个登录位文件，下次 A2 解析时它就是最强证据
    try:
        update_meta(uid, authFileName=os.path.basename(cur))
    except Exception:
        pass

    # 写回完成后立刻退役登出标记（顺序不能反）：标记存在期间 WB 会忽略登录文件，
    # 先削减标记再写会出现「无标记 + 旧登录文件」的窗口，WB 若正好读就是登出态。
    try:
        retired, why = retire_logout_marker(cur)
        if retired:
            log("写回 %s 后已清登出标记（%s）" % (uid[:8], why))
        elif "不存在" not in why:
            log("写回 %s 后清登出标记失败（%s），刷新大概率仍是旧号" % (uid[:8], why))
    except Exception as e:
        log("清登出标记异常（忽略，继续刷新）：%s: %s" % (type(e).__name__, str(e)[:120]))
    # A5（0.8.25）：写完立刻核对「活跃登录位」的指纹，别等 reload 白跑 45 秒才发现写歪了。
    # 判据：活跃位内容的 sha1 指纹必须等于刚写入的字节指纹；不等就说明要么写错文件，
    # 要么 WB 已抢先覆盖（它自己刷新 token 时也会写），两种都必须留证据。
    try:
        want_fp = "%d:%s" % (len(raw), hashlib.sha1(raw).hexdigest()[:16])
        got_fp = _file_fingerprint(auth_file())
        if got_fp and got_fp != want_fp:
            try:
                journal_append("write_mismatch", uid, want=want_fp, got=got_fp,
                               file=os.path.basename(auth_file()))
            except Exception:
                pass
            log("写回后活跃登录位指纹不符（want=%s got=%s，活跃位=%s），"
                "WB 可能已覆盖或写歪，reload 大概率白跑"
                % (want_fp, got_fp, os.path.basename(auth_file())))
        elif got_fp:
            log("写回后活跃登录位指纹一致（%s）" % got_fp)
    except Exception as e:
        log("写回后指纹核对跳过（%s: %s）" % (type(e).__name__, str(e)[:80]))
    # 方案A：镜像位同样逐份核对，两份全局一致才算「换版本也能切号」
    try:
        if mirror_rows:
            bad = [r for r in mirror_rows if not r.get("ok")]
            if bad:
                log("镜像登录位核对异常：%s" % "；".join(
                    "%s/%s=%s" % (r.get("role"), os.path.basename(r.get("path") or ""),
                                  r.get("why") or "未知") for r in bad))
            else:
                log("镜像登录位已核对：%s" % "；".join(
                    "%s/%s=%s" % (r.get("role"), os.path.basename(r.get("path") or ""),
                                  "内容已一致" if not r.get("backup") else "已覆盖写入")
                    for r in mirror_rows))
    except Exception:
        pass
    _RAW_CACHE.update({"path": None, "plain": None, "mtime": 0.0, "size": -1})
    return True


# ---- CDP 刷新（自研，不依赖任何外部工具）---------------------------------
PROFILE_JS = r"""(async function () {
  try {
    var a = globalThis.wb && globalThis.wb.account;
    if (a && typeof a.profile === 'function') {
      var p = await a.profile();
      if (p) return { uid: String(p.uid || ''), nickname: String(p.nickname || ''),
                      isPro: !!p.isPro, href: String(location.href) };
    }
  } catch (e) {}
  return null;
})()"""

CLEAR_SNAPSHOT_JS = r"""(function () {
  try {
    var url = new URL(location.href);
    url.searchParams.delete('accountSnapshot');
    history.replaceState(history.state, '', url.href);
    return !new URL(location.href).searchParams.has('accountSnapshot');
  } catch (e) { return false; }
})()"""


def _page_ws(timeout=8):
    c = cfg()
    url = "http://127.0.0.1:%d/json" % int(c["cdp_port"])
    with _OPENER.open(url, timeout=timeout) as r:
        targets = json.loads(r.read().decode("utf-8", "replace"))
    pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    if not pages:
        raise RuntimeError("CDP 里没有可用页面（客户端启动时带 --remote-debugging-port=%d 吗？）"
                           % c["cdp_port"])
    pages.sort(key=lambda t: 1 if "index.html" in (t.get("url") or "") else 0, reverse=True)
    return pages[0]["webSocketDebuggerUrl"]


class _Cdp(object):
    def __init__(self, ws_url, timeout=20):
        import websocket
        self.ws = websocket.create_connection(ws_url, timeout=timeout, max_size=16 * 1024 * 1024,
                                              skip_utf8_validation=True, suppress_origin=True)
        self.mid = 0

    def call(self, method, params=None, timeout=15):
        self.mid += 1
        mid = self.mid
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}},
                                ensure_ascii=False))
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self.ws.recv()
            if not raw:
                raise RuntimeError("CDP 连接被关闭")
            msg = json.loads(raw)
            if msg.get("id") != mid:
                continue
            if "error" in msg:
                raise RuntimeError("CDP error: %s" % json.dumps(msg["error"], ensure_ascii=False)[:300])
            res = msg.get("result", {}) or {}
            if res.get("exceptionDetails"):
                d = res["exceptionDetails"].get("exception", {}).get("description")
                raise RuntimeError("页面 JS 异常: %s" % str(d or res["exceptionDetails"])[:300])
            return (res.get("result", {}) or {}).get("value")
        raise RuntimeError("CDP %s 超时" % method)

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def wb_profile(timeout=12):
    c = _Cdp(_page_ws())
    try:
        return c.call("Runtime.evaluate",
                      {"expression": PROFILE_JS, "awaitPromise": True, "returnByValue": True},
                      timeout) or {}
    finally:
        c.close()


def _file_fingerprint(path):
    """登录位文件的指纹（大小+sha1 前 16 位），用来发现「刷新期间 WB 又覆盖了登录位」。"""
    try:
        with open(path, "rb") as f:
            raw = f.read()
        return "%d:%s" % (len(raw), hashlib.sha1(raw).hexdigest()[:16])
    except Exception:
        return ""


def reload_wb_page(uid="", wait=45):
    """让 WB 重新读登录位：预检 CDP → 前置闸登出标记 → 清 accountSnapshot → reload → 双采样确认。

    A3 硬化（0.8.17）：
      1) CDP 连不上就直接返回，不刷——「刷了根本没读新文件」比不刷更难排查；
      2) 登出标记还在时先清，清不掉就中止刷新，因为此时刷出来只会是登出页；
      3) 成功判据从「采到一次目标 uid」改成「连续两次采样一致」，排除刷新过渡态误判；
      4) 记写回时的文件指纹，刷新期间文件被改写会在结果里标 auth_file_changed。
    """
    uid = str(uid or "")
    # 1) CDP 预检
    try:
        ws = _page_ws()
    except Exception as e:
        return False, {"error": "CDP 不可用（%s），没做刷新：WB 还没机会读到新登录文件"
                                % str(e)[:120], "cdp_down": True}
    # 2) 登出标记前置闸
    try:
        st = logout_marker_state()
    except Exception:
        st = {}
    if st.get("exists"):
        done, why = retire_logout_marker()
        if not done:
            return False, {"error": "登出标记清不掉（%s），已放弃刷新：此时刷新只会刷出登出页"
                                    % why, "marker_blocked": True}
        log("刷新前发现登出标记，已清理（%s）" % why)
    # 3) 记录目标登录位指纹
    tgt = auth_file()
    fp0 = _file_fingerprint(tgt)
    try:
        c = _Cdp(ws)
        try:
            c.call("Runtime.evaluate", {"expression": CLEAR_SNAPSHOT_JS, "returnByValue": True}, 10)
            c.call("Page.reload", {"ignoreCache": False}, 15)
        finally:
            c.close()
    except Exception as e:
        return False, {"error": "CDP 刷新失败：%s: %s" % (type(e).__name__, str(e)[:120])}
    time.sleep(3)
    deadline = time.time() + wait
    err = "刷新后没读到目标账号 profile"
    hit = 0
    last_uid = ""
    while time.time() < deadline:
        p = {}
        try:
            p = wb_profile()
        except Exception as e:
            err = "%s: %s" % (type(e).__name__, str(e)[:120])
        pu = str((p or {}).get("uid") or "")
        if pu:
            last_uid = pu
            if not uid or pu == uid:
                hit += 1
                if hit >= 2:      # 双采样：隔一次轮询再确认，躲开刷新过渡态
                    info = {"uid": pu, "nickname": p.get("nickname", ""),
                            "isPro": p.get("isPro"), "samples": hit}
                    fp1 = _file_fingerprint(tgt)
                    if fp0 and fp1 and fp0 != fp1:
                        info["auth_file_changed"] = True
                        log("注意：刷新期间登录位被改写（%s → %s），WB 可能回写了自己的登录态"
                            % (fp0, fp1))
                    return True, info
                time.sleep(1.2)
                continue
            hit = 0
            err = "刷新后仍是 %s（目标 %s）" % (pu[:8], uid[:8] or "-")
        time.sleep(1.5)
    return False, {"error": err, "last_uid": last_uid}



def wd_api_switch(uid, timeout=180):
    """可选退路：外部切号服务 daemon 在跑时借它的 /api/switch（它内部也带 CDP 刷新）。"""
    wd = cfg().get("wd_dir") or ""
    tok = ""
    appdata = os.environ.get("APPDATA") or ""
    local = os.environ.get("LOCALAPPDATA") or ""
    for p in (os.path.join(appdata, "WorkDaddy", ".api-token"),
              os.path.join(local, "WorkDaddy", ".api-token")):
        try:
            with open(p, encoding="utf-8") as f:
                t = (f.read() or "").strip()
            if len(t) == 64:
                tok = t
                break
        except Exception:
            continue
    if not tok:
        return False, {"error": "外部切号服务 daemon 不可用（无 token）"}
    for port in (47832, 47833, 47834, 47835):
        base = "http://127.0.0.1:%d" % port
        try:
            req = urllib.request.Request(base + "/api/accounts",
                                         headers={"X-WorkDaddy-Token": tok})
            with _OPENER.open(req, timeout=3) as r:
                if not json.loads(r.read().decode("utf-8", "replace")).get("ok"):
                    raise RuntimeError("not ok")
        except Exception:
            continue
        try:
            body = json.dumps({"uid": uid, "reload": True}).encode("utf-8")
            req = urllib.request.Request(base + "/api/switch", data=body, method="POST",
                                         headers={"X-WorkDaddy-Token": tok,
                                                  "Content-Type": "application/json"})
            with _OPENER.open(req, timeout=timeout) as r:
                d = json.loads(r.read().decode("utf-8", "replace"))
            if d.get("ok") and str(d.get("uid") or "") == uid:
                return True, {"mode": "wd-api", "nickname": d.get("nickname"), "reloaded": d.get("reloaded")}
            return False, {"error": str(d.get("error") or d.get("hint") or "切换未成功")[:160]}
        except Exception as e:
            return False, {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    return False, {"error": "外部切号服务 daemon 未监听"}


def seamless_switch(uid, reload=True, allow_restart=False, force=False, source="auto"):
    """无感切号总入口（A1）：全程持有跨进程切号锁。

    锁覆盖「备份当前 → 写回登录位 → 清登出标记 → CDP 刷新 → 收尾」整条链路，
    面板点击、guard 自动换号、命令行调用三者并发时只有一个能进，其余拿到 busy 立刻返回。
    """
    uid = str(uid or "").strip()
    # selfheal v1：切号的第二道总闸。凡非人工来源（auto/guard/rhythm/quota/heal…）
    # 一律受开关 A 约束，只有面板点击/命令行/用户明确要求才放行。
    try:
        if not auto_switch_allowed(source):
            log("!! 自动切号已被自愈开关 A 关闭（source=%s），拒绝切到 %s" % (source, uid[:8]))
            return False, {"skip": "auto_switch_disabled", "source": source,
                           "uid": uid, "why": "自愈开关 A 生效：非人工来源的切号一律不做"}
    except Exception:
        pass
    with switch_guard("seamless_switch:%s" % (uid[:8] or "-")) as (got, why):
        if not got:
            return False, {"error": why, "busy": True}
        return _seamless_switch_impl(uid, reload=reload,
                                     allow_restart=allow_restart, force=force)


# ---------------------------------------------------------------- 切号节律（风控对抗）
# 上游风控对「同一出口 IP 短时间内连续登录多个账号」最敏感，判定特征就是
# 切换间隔过短、一轮里连切多个不同号。这里把切号当成有成本的动作来治理：
#   1) 最小间隔：两次真实切号之间至少 min_gap（再加 0~jitter 的随机抖动，
#      避免出现机械等间隔这种更明显的机器特征）；
#   2) 小时频次上限：窗口内切号次数超过 hourly_cap 直接熔断到下一个窗口；
#   3) 连切惩罚：窗口内出现过多不同账号时，追加 burst_penalty 冷却，
#      把「一轮扫 5 个号」这种最危险的行为按下去。
# 状态落盘 data/switch_rhythm.json，面板与 guard 共用同一份，跨进程一致。
RHYTHM_FILE = os.path.join(DATA, "switch_rhythm.json")
_RHYTHM_LOCK = threading.Lock()
RHYTHM_KEEP = 200


def _rhythm_cfg():
    c = cfg()
    def _num(key, dft):
        try:
            v = float(c.get(key, dft))
            return v if v >= 0 else dft
        except Exception:
            return dft
    return {
        "min_gap_sec": _num("switch_min_gap_sec", 20.0),
        "jitter_sec": _num("switch_jitter_sec", 8.0),
        "hourly_cap": int(_num("switch_hourly_cap", 12)),
        "window_sec": _num("switch_rhythm_window_sec", 3600.0),
        "burst_distinct": int(_num("switch_burst_distinct", 3)),
        "burst_penalty_sec": _num("switch_burst_penalty_sec", 120.0),
    }


def _rhythm_load():
    """读节律状态；坏了就当空的，绝不因为一个状态文件把切号卡死。"""
    try:
        with open(RHYTHM_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            if not isinstance(d.get("hist"), list):
                d["hist"] = []
            return d
    except Exception:
        pass
    return {"last_at": 0, "last_uid": "", "hist": []}


def _rhythm_save(st):
    try:
        os.makedirs(os.path.dirname(RHYTHM_FILE), exist_ok=True)
        _atomic_write(RHYTHM_FILE, json.dumps(st, ensure_ascii=False).encode("utf-8"))
        return True
    except Exception as e:
        log("!! 写切号节律状态失败（不影响本次切号）：%s" % str(e)[:120])
        return False


def _rhythm_window(st, win):
    now = time.time()
    hist = []
    for row in st.get("hist") or []:
        try:
            ts = float(row[0])
            u = str(row[1] or "")
        except Exception:
            continue
        if now - ts <= win:
            hist.append([ts, u])
    return hist


def switch_rhythm_state():
    """只读：当前节律状态 + 下一次允许切号的时间（给面板/health 看）。"""
    rc = _rhythm_cfg()
    st = _rhythm_load()
    win = _rhythm_window(st, rc["window_sec"])
    now = time.time()
    last_at = float(st.get("last_at") or 0)
    gap_need = rc["min_gap_sec"] + rc["jitter_sec"] / 2.0
    if len(set(u for _t, u in win)) >= rc["burst_distinct"]:
        gap_need += rc["burst_penalty_sec"]
    return {
        "last_at": int(last_at) if last_at else 0,
        "last_uid": st.get("last_uid") or "",
        "since_last_sec": int(now - last_at) if last_at else -1,
        "min_gap_sec": rc["min_gap_sec"],
        "gap_need_sec": int(gap_need),
        "next_ok_in_sec": max(0, int(gap_need - (now - last_at))) if last_at else 0,
        "window_sec": int(rc["window_sec"]),
        "window_count": len(win),
        "window_distinct": len(set(u for _t, u in win)),
        "hourly_cap": rc["hourly_cap"],
        "advice": ("切太勤了，等 %ds 再切" % max(0, int(gap_need - (now - last_at))))
                  if last_at and (now - last_at) < gap_need else "",
    }


def switch_rhythm_check(uid="", reason="", advance=False):
    """切号节律闸。返回 {ok, wait_s, why, ...}；advance=True 时通过即记账。

    advance 记录的是「尝试」，不是「成功」——被风控看见的是登录动作本身，
    切失败也一样算一次登录，所以失败也要占额度。
    """
    rc = _rhythm_cfg()
    uid = str(uid or "")
    with _RHYTHM_LOCK:
        st = _rhythm_load()
        now = time.time()
        win = _rhythm_window(st, rc["window_sec"])
        last_at = float(st.get("last_at") or 0)
        distinct = len(set(u for _t, u in win))
        # 抖动：按 uid + 上次时间派生，同一目标同一时刻结果稳定，便于复现与测试
        jit = 0.0
        if rc["jitter_sec"] > 0:
            seed = ("%s|%s" % (uid, int(last_at))).encode("utf-8")
            jit = (int(hashlib.sha1(seed).hexdigest()[:8], 16) % 1000) / 1000.0 * rc["jitter_sec"]
        need = rc["min_gap_sec"] + jit
        burst = distinct >= rc["burst_distinct"]
        if burst:
            need += rc["burst_penalty_sec"]
        out = {"ok": True, "wait_s": 0, "min_gap_sec": rc["min_gap_sec"],
               "gap_need_sec": int(need), "window_count": len(win),
               "window_distinct": distinct, "burst": burst}
        if rc["hourly_cap"] > 0 and len(win) >= rc["hourly_cap"]:
            out.update(ok=False, wait_s=max(1, int(rc["window_sec"] - (now - win[0][0]))),
                       why="1 小时内已切 %d 次，到上限 %d 次，先停手" % (len(win), rc["hourly_cap"]))
            return out
        if last_at and (now - last_at) < need:
            out.update(ok=False, wait_s=max(1, int(need - (now - last_at))),
                       why="离上次切号才 %ds，至少隔 %ds（防连切被上游判批量登录）"
                           % (int(now - last_at), int(need)))
            return out
        if advance:
            win.append([now, uid])
            st["last_at"] = now
            st["last_uid"] = uid
            st["hist"] = win[-RHYTHM_KEEP:]
            st["last_reason"] = str(reason or "")[:40]
            _rhythm_save(st)
            journal_append("note", uid, event="rhythm_pass", reason=str(reason or "")[:40],
                           gap=int(now - last_at) if last_at else -1, burst=burst)
        return out


SWITCH_ROLLBACK_PROBE_SECS = 3.0


def post_switch_verify(uid, fp_before="", wait_s=None, extra_wait=0.0):
    """切号成功后的「回落检测」：等几秒再回读，看 WB 有没有把我们写进去的登录位又改掉。

    典型被回滚的场景：WB 自己那次 session 过期回写、或另一路动作（daemon / guard）
    在我们后面又写了一次登录位。出现回落不等于「这次切号失败」（当下页面确实是新号），
    但必须记账 + 告警 —— 否则后续所有判断都建立在一个已经不存在的前提上。
    """
    if wait_s is None:
        try:
            wait_s = float(cfg().get("switch_rollback_probe_secs", SWITCH_ROLLBACK_PROBE_SECS))
        except Exception:
            wait_s = SWITCH_ROLLBACK_PROBE_SECS
    if wait_s <= 0:
        return {"probed": False}
    time.sleep(max(0.0, float(wait_s) + float(extra_wait or 0)))
    out = {"probed": True, "uid": "", "rollback": False,
           "fp": "", "fp_before": fp_before, "marker": {}}
    try:
        out["uid"] = str(current_uid() or "")
    except Exception:
        pass
    try:
        path, _why = resolve_auth_target(uid, strict=False)
        out["fp"] = _file_fingerprint(path) if path else ""
    except Exception:
        pass
    try:
        out["marker"] = logout_marker_state()
    except Exception:
        pass
    if out["uid"] and out["uid"] != uid:
        out["rollback"] = True
        log("切号回落检测：切到 %s 后 %.1fs 当前 uid 变成 %s（被 WB 或另一路动作覆盖）"
            % (uid[:8], wait_s, out["uid"][:8]))
        journal_append("rollback", uid, current=out["uid"],
                       fp=out["fp"], fp_before=fp_before)
    elif fp_before and out["fp"] and out["fp"] != fp_before and out["uid"] == uid:
        # 登录位字节变了但号还是对的：多半是 WB 自己把令牌刷了，属于正常，仅记录
        try:
            journal_append("relogin_rewrite", uid, fp=out["fp"], fp_before=fp_before)
        except Exception:
            pass
    return out


def _seamless_switch_impl(uid, reload=True, allow_restart=False, force=False):
    """无感切号总入口：自研写文件 + 自研 CDP 刷新；daemon 退路；不默认重启。

    force=True 跳过写回前的快照体检（面板上二次确认过的强制切号走这里）。
    快照被判死时返回 need_relogin=True，调用方据此提示「去重登」，不要重试。
    P0：全程写切号流水账，成功后再做一次回落检测。
    """
    uid = str(uid or "").strip()
    if not uid:
        return False, {"error": "缺少 uid"}
    if auth_write_disabled():
        journal_append("abort", uid, stage="gate", error="auth_write_disabled")
        return False, {"error": "切号已被硬闸关闭（auth_write_disabled=true），"
                                "WB 5.12.3 会因登录位被改写而强制登出，请人工登录",
                       "disabled": True}
    try:
        cur0 = str(current_uid() or "")
    except Exception:
        cur0 = ""
    if uid == cur0:
        journal_append("skipped", uid, why="already_current")
        return True, {"uid": uid, "skipped": True, "nickname": current_account().get("nickname", "")}
    # 节律闸：强制切号（force，面板二次确认过）放行，其余一律按节律排队。
    # 记账记的是「尝试」，切失败也算一次登录，别让连点把账号送进风控。
    if not force:
        rc = switch_rhythm_check(uid, reason="switch", advance=True)
        if not rc.get("ok"):
            journal_append("skipped", uid, why="rhythm", wait_s=rc.get("wait_s"))
            log("切号节律拦下 %s：%s" % (uid[:8], rc.get("why")))
            return False, {"uid": uid, "error": rc.get("why"), "rhythm": True,
                           "wait_s": rc.get("wait_s"), "gap_need_sec": rc.get("gap_need_sec")}
    t0 = time.time()
    fp_before = ""
    try:
        fp_before = _file_fingerprint(auth_file())
    except Exception:
        pass
    journal_append("intent", uid, prev=cur0, force=bool(force),
                   reload=bool(reload), fp_before=fp_before)
    try:
        backup_current()
        journal_append("backup_done", uid)
        journal_append("writing", uid)
        write_login_from_backup(uid, force=force)
        fp_written = ""
        try:
            fp_written = _file_fingerprint(auth_file())
        except Exception:
            pass
        journal_append("written", uid, fp_after=fp_written)
        # A5（0.8.30）：写回成功立刻退役登出标记，顺序不能反。
        # WB 的 restore() 是「标记优先」：只要 marker 还在，登录文件写得再对也按未登录处理。
        # 之前只在刷新失败分支才清，等于把整套无感切号最关键的收尾动作压在失败路径上。
        try:
            retired, rwhy = retire_logout_marker()
            if retired:
                log("写回后已退役登出标记（%s）" % rwhy)
                journal_append("marker_retired", uid, why=str(rwhy)[:120])
        except Exception as e:
            log("退役登出标记失败（不阻塞切号）：%s: %s" % (type(e).__name__, str(e)[:100]))
    except SnapshotStaleError as e:
        journal_append("abort", uid, stage="snapshot", error=str(e)[:200])
        log("拒绝切号 %s：%s" % (uid[:8], e))
        nm = ""
        try:
            nm = str(account_summary(uid).get("nickname") or "")
        except Exception:
            nm = ""
        return False, {"uid": uid, "error": str(e), "need_relogin": True,
                       "stale": True, "nickname": nm}
    except Exception as e:
        journal_append("abort", uid, stage="write", error=("%s: %s" % (type(e).__name__, e))[:200])
        log("写登录文件失败: %s" % e)
        return False, {"error": "写登录文件失败: %s" % str(e)[:160]}
    if not reload:
        journal_append("done", uid, reloaded=False, secs=round(time.time() - t0, 1))
        return True, {"uid": uid, "reloaded": False, "secs": round(time.time() - t0, 1)}
    journal_append("reloading", uid)
    ok, info = reload_wb_page(uid)
    if not ok:
        # 兜底：刷完还是旧号，最常见原因是写回之后 WB 又落了一次登出标记
        # （它自己那次 session 过期回写），或标记比我们清得更晚。
        # 这种情况只需要清标记再刷一轮，不用重启 WB。
        cur_uid = ""
        try:
            cur_uid = str(wb_profile().get("uid") or "")
        except Exception:
            cur_uid = ""
        if cur_uid != uid:
            retired2, why2 = retire_logout_marker()
            if retired2:
                log("刷新后仍是 %s，清掉登出标记（%s）后再刷一轮"
                    % (str(cur_uid)[:8] or "未知", why2))
                journal_append("retry_reload", uid, why=str(why2)[:120])
                ok, info = reload_wb_page(uid)
    if ok:
        log("无感切号完成 → %s (%s) 用时 %.1fs" % (info.get("nickname"), uid[:8], time.time() - t0))
        update_meta(uid, nickname=info.get("nickname"))
        pv = post_switch_verify(uid, fp_before)
        # A6（0.8.30）：第五路——WB 内部认账校验。回落检测刚等过一轮，
        # 账本通常在这段时间里被 WB 改写，所以这里只补等 2s；回落检测没跑时才用默认等待。
        ack = verify_observation_ack(uid, since_ms=int(t0 * 1000),
                                     wait_s=2.0 if pv.get("probed") else None)
        if ack.get("acked"):
            journal_append("obs_acked", uid, updated_at=ack.get("updated_at"),
                           waited=ack.get("waited"))
            log("第五路校验通过：WB 账本已认 %s（updatedAt=%s，等 %ss）"
                % (uid[:8], ack.get("updated_at"), ack.get("waited")))
        else:
            # 0.8.30 实测修正：账本是 loss 归因账本，只在 establish()/判定丢登录时才落盘，
            # 正常切号后即使 WB 认了新号也不会刷新它。账本没跟上 != 切号失败，
            # 必须用 renderer 实际登录账号（wb_profile）交叉判定，否则会把成功误报成失败。
            live_uid = ""
            try:
                live_uid = str(wb_profile().get("uid") or "")
            except Exception:
                live_uid = ""
            ack["renderer_uid"] = live_uid
            if live_uid == uid:
                ack["acked_renderer"] = True
                journal_append("obs_lag", uid, verdict=ack.get("verdict"),
                               renderer_uid=live_uid,
                               why="账本未刷新但 renderer 已认新号")
                log("第五路：账本仍停在 %s（滞后属正常），但 renderer 已是 %s，判定切号成立"
                    % (str(ack.get("uid") or "")[:8] or "旧号", uid[:8]))
            else:
                journal_append("obs_not_acked", uid, verdict=ack.get("verdict"),
                               renderer_uid=live_uid, why=str(ack.get("why"))[:160])
                log("! 第五路校验未通过（%s）：%s；renderer 当前 %s"
                    % (ack.get("verdict"), ack.get("why"), live_uid[:8] or "未知"))
        # 根治：WB 刚用登录位里的 refresh 换过新票（旧 refresh 已被上游作废），
        # 等它落盘再把新票收回 accounts/<uid>.info，否则这份快照下一轮必 401。
        hv = {}
        try:
            hv = harvest_after_switch(uid, wait_s=6.0)
        except Exception as _he:
            log("切号后回收新票异常（不影响切号结果）：%s: %s"
                % (type(_he).__name__, str(_he)[:100]))
        journal_append("done", uid, fallback="self", rollback=bool(pv.get("rollback")),
                       ack=bool(ack.get("acked") or ack.get("acked_renderer")),
                       secs=round(time.time() - t0, 1))
        out = dict(info, reloaded=True, secs=round(time.time() - t0, 1),
                   post_verify=pv, obs_ack=ack)
        if pv.get("rollback"):
            out["rollback"] = True
            out["warn"] = ("切过去了但几秒后又被改回 %s，多半 WB 自己把登录位覆盖了，"
                           "建议重登该号后再切" % str(pv.get("uid") or "")[:8])
        elif not (ack.get("acked") or ack.get("acked_renderer")) and ack.get("verdict") != "unknown":
            out["obs_warn"] = ("文件层已经是 %s，但 WB 内部没认账（renderer 还停在 %s，%s）；"
                               "先别拿这个号干活，重登该号或重启 WB 再看"
                               % (uid[:8], str(ack.get("renderer_uid") or "")[:8] or "未知",
                                  ack.get("why")))
        return True, out
    log("自研 CDP 刷新未成（%s），试外部切号服务 daemon 退路" % str(info.get("error"))[:120])
    journal_append("reload_failed", uid, error=str(info.get("error"))[:200])
    ok2, info2 = wd_api_switch(uid)
    if ok2:
        try:
            harvest_after_switch(uid, wait_s=3.0)
        except Exception:
            pass
        journal_append("done", uid, fallback="wd-api", secs=round(time.time() - t0, 1))
        return True, dict(info2, fallback="wd-api", secs=round(time.time() - t0, 1))
    if allow_restart:
        log("两条无感路都失败，兜底重启客户端")
        if restart_wb():
            try:
                harvest_after_switch(uid, wait_s=8.0)
            except Exception:
                pass
            journal_append("done", uid, fallback="restart-wb", secs=round(time.time() - t0, 1))
            return True, {"uid": uid, "mode": "restart-wb", "secs": round(time.time() - t0, 1)}
    journal_append("abort", uid, stage="all_paths",
                   error=str(info.get("error") or info2.get("error") or "切换失败")[:200])
    return False, {"error": info.get("error") or info2.get("error") or "切换失败", "fallback_tried": True}


# -------------------------------------------------- 客户端进程归属（防互杀）
_WB_PORT_RE = re.compile(r"--remote-debugging-port(?:=|\s+)(\d+)", re.I)
_WB_PS_ARGS = ["powershell", "-NoProfile", "-NonInteractive", "-Command"]


def _wb_processes():
    """枚举客户端进程并解析各自的调试端口。

    返回 [{"pid": int, "port": int|None, "cmd": str, "is_main": bool, "port_known": bool}]。
    is_main=False 的是 Electron 的 --type= 子进程；port_known=False 表示拿不到命令行
    （PowerShell 被策略禁用等），这时无法判断归属，只能按"无端口实例"处理。
    """
    # 5.12.x 起安装目录变成 launcher + versions\<ver>\客户端-app.exe 结构：
    # 真正在跑的是 WorkBuddy-app.exe，只按 WorkBuddy.exe 找会永远返回空（(none)），
    # 于是 kill 无从下手 → 重启必然 wb_exited → CDP 9226 永远起不来。
    ps = ("@(Get-CimInstance Win32_Process | "
          "Where-Object { $_.Name -eq 'WorkBuddy.exe' -or $_.Name -eq 'WorkBuddy-app.exe' } | "
          "ForEach-Object { [pscustomobject]@{ pid=[int]$_.ProcessId; cmd=[string]$_.CommandLine } }) "
          "| ConvertTo-Json -Compress -Depth 3")
    raw = ""
    try:
        r = subprocess.run(_WB_PS_ARGS + [ps], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30, creationflags=0x08000000)
        raw = (r.stdout or "").strip()
    except Exception:
        raw = ""
    items = []
    if raw:
        try:
            d = json.loads(raw)
        except Exception:
            d = None
        if isinstance(d, dict):
            d = [d]
        if isinstance(d, list):
            for it in d:
                try:
                    pid = int((it or {}).get("pid") or 0)
                except Exception:
                    continue
                if pid <= 0:
                    continue
                cmd = str((it or {}).get("cmd") or "")
                m = _WB_PORT_RE.search(cmd)
                low = cmd.lower()
                # Electron 渲染/GPU 等子进程带 --type=；app.asar 里的 daemon / sidecar 入口
                # 是同一实例的附属进程（不带独立调试端口），都不算独立实例，
                # 否则同一份客户端永远被判成 mixed
                is_main = ("--type=" not in cmd) and ("app.asar" not in low)
                items.append({"pid": pid, "cmd": cmd,
                              "port": int(m.group(1)) if m else None,
                              "is_main": is_main,
                              "port_known": bool(cmd)})
        if items:
            return items
    # 退路：PowerShell 不可用时 tasklist 只能给 PID，端口未知
    for img in ("WorkBuddy.exe", "WorkBuddy-app.exe"):
        try:
            r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq %s" % img, "/NH"],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=15, creationflags=0x08000000)
            for ln in (r.stdout or "").splitlines():
                ln = ln.strip()
                if not ln.lower().startswith(img.lower()):
                    continue
                pid = 0
                for tok in ln.split()[1:]:
                    t = tok.replace(",", "")
                    if t.isdigit():
                        pid = int(t)
                        break
                if pid:
                    items.append({"pid": pid, "cmd": "", "port": None,
                                  "is_main": True, "port_known": False})
        except Exception:
            pass
    return items


def _fmt_procs(items, limit=5):
    out = ["%d@%s" % (p["pid"], p["port"] if p["port"] else "-") for p in items[:limit]]
    if len(items) > limit:
        out.append("+%d" % (len(items) - limit))
    return ",".join(out) if out else "(none)"


def wb_instances(port=None):
    """按端口归属给当前客户端主进程分类，返回 (state, items)。

    state ∈ none / self / portless / foreign / mixed：
    self=只有本应用端口的实例；foreign=只有别家端口的实例；
    portless=只有不带调试端口的普通实例；mixed=几种混在一起。
    """
    c = {}
    try:
        c = cfg() if port is None else {}
        port = int(port if port is not None else (c.get("cdp_port") or 9226))
    except Exception:
        port = 9226
    mains = [p for p in _wb_processes() if p["is_main"]]
    if not mains:
        return "none", []
    mine = [p for p in mains if p["port"] == port]
    plain = [p for p in mains if p["port"] is None]
    other = [p for p in mains if p["port"] not in (None, port)]
    if sum(1 for g in (mine, plain, other) if g) > 1:
        return "mixed", mains
    if mine:
        return "self", mains
    if other:
        return "foreign", mains
    return "portless", mains


def restart_state():
    """读兜底重启的最近一次结果（含 restart_fail_reason）。"""
    try:
        with open(RESTART_STATE_FILE, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _save_restart_state(ok, reason="", detail="", port=None):
    """落盘兜底重启结果：成功清空 restart_fail_reason，失败写具体原因。"""
    rec = {"at": int(time.time()),
           "at_text": time.strftime("%Y-%m-%d %H:%M:%S"),
           "ok": bool(ok),
           "port": int(port) if port else None,
           "restart_fail_reason": "" if ok else str(reason or "unknown"),
           "detail": str(detail or "")[:400]}
    try:
        ensure_dirs()
        _atomic_write(RESTART_STATE_FILE, json.dumps(rec, ensure_ascii=False, indent=2))
    except Exception as e:
        log("写 restart-state.json 失败: %s" % e)
    return rec


def kill_workbuddy(port=None, kill_foreign=None, kill_portless=None, wait=25):
    """按端口归属安全终止客户端，返回 (ok, detail)。

    只杀属于本应用 CDP 端口的实例，以及默认允许接管的无端口实例；带别家调试端口的
    实例默认不碰，避免外部切号服务(9222) 与 workmom(9226) 互杀。taskkill 返回码与进程
    复查都检查，杀不死就如实返回失败而不是当成功。
    """
    c = cfg()
    try:
        port = int(port if port is not None else (c.get("cdp_port") or 9226))
    except Exception:
        port = 9226
    if kill_foreign is None:
        kill_foreign = bool(c.get("restart_kill_foreign", False))
    if kill_portless is None:
        kill_portless = bool(c.get("restart_kill_portless", True))
    state, mains = wb_instances(port)
    if state == "none":
        return True, "no-process"
    mine = [p for p in mains if p["port"] == port]
    plain = [p for p in mains if p["port"] is None]
    other = [p for p in mains if p["port"] not in (None, port)]
    targets = list(mine)
    if kill_portless:
        targets += plain
    if kill_foreign:
        targets += other
    if not targets:
        return False, ("检测到 WorkBuddy 由别家端口占用（%s），不属于本应用端口 %d，未终止；"
                       "确需接管请在 config.json 置 restart_kill_foreign=true"
                       % (_fmt_procs(other + plain), port))
    unknown_port = any(not p["port_known"] for p in targets)
    for p in targets:
        try:
            r = subprocess.run(["taskkill", "/F", "/T", "/PID", str(p["pid"])],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=30, creationflags=0x08000000)
            out = ((r.stdout or "") + (r.stderr or "")).strip()
            if r.returncode != 0 and "not found" not in out.lower() \
                    and "找不到" not in out and "没有" not in out:
                log("!! taskkill PID %d 返回码 %s: %s" % (p["pid"], r.returncode, out[:160]))
        except Exception as e:
            log("!! taskkill PID %d 异常: %s: %s" % (p["pid"], type(e).__name__, e))
    # 复查：目标 PID 必须全部消失，否则不能当成功
    deadline = time.time() + max(int(wait), 5)
    while True:
        alive = {q["pid"] for q in _wb_processes()}
        left = [p for p in targets if p["pid"] in alive]
        if not left:
            return True, "killed %s%s" % (_fmt_procs(targets),
                                          "（端口未知，按无端口实例处理）" if unknown_port else "")
        if time.time() >= deadline:
            return False, "taskkill 后仍未退出: %s" % _fmt_procs(left)
        time.sleep(1)


def restart_wb(config=None, force=False):
    """兜底：重启客户端（带 CDP 端口）。正常切号不需要。

    config 允许 guard 传入自己的配置；force=True 跳过失败冷却。只杀属于本应用端口的
    实例；杀不死 / 起不来都写进 data/restart-state.json 的 restart_fail_reason。
    """
    c = dict(config) if config else cfg()
    exe = str(c.get("wb_exe") or "")
    try:
        port = int(c.get("cdp_port") or 9226)
    except Exception:
        port = 9226
    try:
        wait_sec = int(c.get("cdp_wait") or 120)
    except Exception:
        wait_sec = 120
    if not exe or not os.path.exists(exe):
        detail = "WorkBuddy.exe 不存在: %s" % (exe or "(未配置)")
        _save_restart_state(False, "exe_missing", detail, port)
        log("!! 重启客户端中止：%s" % detail)
        return False
    # 失败冷却：上一次没成，冷却期内不再重复杀+重启，避免和别家守护拉锯
    # （guard 传进来的配置若没这几个键，一律回落到 DEF，不再默默退化成 0）
    try:
        cool = int(c.get("restart_fail_cooldown",
                         DEF.get("restart_fail_cooldown") or 0) or 0)
    except Exception:
        cool = 0
    st = restart_state()
    if st and not st.get("ok") and cool > 0 and not force:
        left = int(st.get("at") or 0) + cool - int(time.time())
        if left > 0:
            log("!! 上次重启失败（%s: %s），冷却中还剩 %ds，本次跳过"
                % (st.get("restart_fail_reason"), str(st.get("detail"))[:120], left))
            return False
    ok, detail = kill_workbuddy(port)
    if not ok:
        _save_restart_state(False, "kill_blocked", detail, port)
        log("!! 重启客户端中止：%s" % detail)
        return False
    # 必须用真正的 Electron 主体启动：launcher（WorkBuddy.exe，仅 0.5MB）会把
    # --remote-debugging-port 整个吞掉，CDP 端口根本开不出来（和 0.8.5 修密钥探针
    # 是同一个坑）。_probe_bin 往 versions\<最新版本>\ 里找客户端-app.exe，
    # 找不到才退回原始 exe。
    launch = _probe_bin(exe)
    log("   旧实例处理完成（%s），拉起 %s --remote-debugging-port=%d"
        % (detail, os.path.basename(launch), port))
    time.sleep(1.5)
    DETACHED = 0x00000008 | 0x00000200
    try:
        subprocess.Popen([launch, "--remote-debugging-port=%d" % port],
                         close_fds=True, creationflags=DETACHED,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        detail = "%s: %s" % (type(e).__name__, str(e)[:160])
        _save_restart_state(False, "spawn_failed", detail, port)
        log("!! 启动客户端失败: %s" % detail)
        return False
    t0 = time.time()
    next_proc_check = t0 + 20
    while True:
        try:
            with _OPENER.open("http://127.0.0.1:%d/json/version" % port, timeout=3) as r:
                r.read()
            secs = time.time() - t0
            _save_restart_state(True, "", "cdp ready in %.1fs" % secs, port)
            log("客户端已重启，CDP %d 就绪（%.1fs）" % (port, secs))
            return True
        except Exception:
            pass
        now = time.time()
        if now - t0 > wait_sec:
            detail = "拉起后 %ds 内 CDP %d 未就绪" % (wait_sec, port)
            _save_restart_state(False, "cdp_timeout", detail, port)
            log("!! %s" % detail)
            return False
        # 启动 20s 后开始查进程：进程自己没了就别干等到超时
        if now >= next_proc_check:
            next_proc_check = now + 10
            alive = [p for p in _wb_processes() if p["is_main"]]
            if not any(p["port"] in (port, None) for p in alive):
                detail = ("拉起后 %ds 进程已消失（当前实例 %s），未监听 CDP %d"
                          % (int(now - t0), _fmt_procs(alive), port))
                _save_restart_state(False, "wb_exited", detail, port)
                log("!! 客户端启动后立即退出：%s" % detail)
                return False
        time.sleep(1)


# ------------------------------------------------------------------ 凭证保活
def _norm_ts(v):
    try:
        n = float(v)
    except Exception:
        return None
    if n <= 0:
        return None
    return int(n * 1000) if n < 1e11 else int(n)


def _tv(d, *names):
    for n in names:
        v = (d or {}).get(n)
        if v not in (None, ""):
            return str(v)
    return ""


def refresh_token_of(auth):
    """用 refreshToken 换新凭证，返回 (ok, new_auth_dict, err)。"""
    c = cfg()
    host = str(c["api_host"]).rstrip("/")
    rt = _tv(auth, "refreshToken", "refresh_token")
    if not rt:
        return False, auth, "缺少 refresh token"
    at = _tv(auth, "accessToken", "access_token")
    headers = {"accept": "application/json", "content-type": "application/json",
               "X-Refresh-Token": rt}
    if at:
        headers["authorization"] = "Bearer " + at
    req = urllib.request.Request(host + "/v2/plugin/auth/token/refresh",
                                 data=b"{}", method="POST", headers=headers)
    try:
        with _OPENER.open(req, timeout=30) as r:
            payload = json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        return False, auth, "HTTP %s %s" % (e.code, txt[:160])
    except Exception as e:
        return False, auth, "%s: %s" % (type(e).__name__, str(e)[:160])
    code = payload.get("code")
    if not (code in (0, 200, None)):
        return False, auth, str(payload.get("msg") or payload.get("message") or "刷新失败")[:160]
    data = payload.get("data") or {}
    n_at = _tv(data, "accessToken", "access_token")
    if not n_at:
        return False, auth, "刷新响应缺 accessToken"
    now = int(time.time() * 1000)
    nxt = dict(auth)
    nxt["accessToken"] = n_at
    nxt["refreshToken"] = _tv(data, "refreshToken", "refresh_token") or rt
    nxt["lastRefreshTime"] = now
    exp = _norm_ts(data.get("expiresAt") or data.get("expires_at"))
    if exp is None:
        try:
            ei = float(data.get("expiresIn") or data.get("expires_in") or 0)
            exp = now + int(ei * 1000) if ei > 0 else _norm_ts(auth.get("expiresAt") or auth.get("expires_at"))
        except Exception:
            exp = None
    if exp:
        nxt["expiresAt"] = exp
        nxt["expiresIn"] = max(0, int((exp - now) / 1000))
    rexp = _norm_ts(data.get("refreshExpiresAt") or data.get("refresh_expires_at"))
    if rexp is None:
        # 上游只回 refreshExpiresIn（相对秒），必须据此重算，否则 refresh 到期时间不会顺延
        try:
            _ri = float(data.get("refreshExpiresIn") or data.get("refresh_expires_in") or 0)
            rexp = now + int(_ri * 1000) if _ri > 0 else None
        except Exception:
            rexp = None
    if rexp:
        nxt["refreshExpiresAt"] = rexp
        nxt["refreshExpiresIn"] = max(0, int((rexp - now) / 1000))
    for k in ("tokenType", "domain", "scope", "sessionState", "idToken"):
        if data.get(k) is not None:
            nxt[k] = data[k]
    return True, nxt, ""


class StaleBackupError(RuntimeError):
    """备份文件在「读」和「写」之间被别人改过，本次回写必须作废重来。"""


def update_backup_auth(uid, new_auth, expect_sha=None):
    """把刷新后的 auth 密文回写进备份文件（用备份自身结构作模板）。

    P0 CAS：expect_sha 是调用方读备份时记下的原始字节 sha1。写前复核，不一致说明
    别的进程已经改过这份备份（多半也在刷 token），这时绝不能拿自己那份旧结构覆盖 ——
    上游 refresh_token 是一次一换的，覆盖等于把别人刚换到的新凭证作废，直接把号踢下线。
    """
    p = backup_path(uid)
    with open(p, "rb") as f:
        raw_b = f.read()
    cur_sha = hashlib.sha1(raw_b).hexdigest()
    if expect_sha and str(expect_sha) != cur_sha:
        raise StaleBackupError("备份已被其他进程更新（%s → %s），本次回写作废"
                               % (str(expect_sha)[:8], cur_sha[:8]))
    # read_raw() 返回的是已解析 dict，这里的 CAS 指纹必须基于原始字节，
    # 因此本函数自己按二进制读，再单独解析出结构给解密/加密用。
    try:
        raw = json.loads(raw_b.decode("utf-8"))
    except Exception as e:
        raise RuntimeError("备份不是合法 JSON，拒绝回写: %s" % str(e)[:120])
    plain = decrypt_tree(raw)
    if not isinstance(plain, dict):
        raise RuntimeError("备份解密后结构异常（%s），拒绝回写" % type(plain).__name__)
    plain["auth"] = new_auth
    sealed = encrypt_tree(plain, raw)
    body = json.dumps(sealed, ensure_ascii=False, indent=2).encode("utf-8")
    _atomic_write(p, body)
    # 写完回读校验：防「写了半截 / rename 假成功」被当成刷新成功
    try:
        with open(p, "rb") as f:
            back = f.read()
        if hashlib.sha1(back).hexdigest() != hashlib.sha1(body).hexdigest():
            raise RuntimeError("回写后回读校验不一致（%s）" % os.path.basename(p))
    except RuntimeError:
        raise
    except Exception as e:
        log("备份回写后回读校验跳过（%s: %s）" % (type(e).__name__, str(e)[:100]))
    _RAW_CACHE.update({"path": None, "plain": None, "mtime": 0.0, "size": -1})
    return True


# ---------------------------------------------------------------- 客户端新票回收
#
# 事故模型（2026-12-17 实测取证，不是猜的）：
#   切号 = 把快照字节写进登录位 → WB reload → WB 自己 auth:login，拿登录位里的
#   refresh_token 去换新票。上游 refresh 是「一次一换」，旧 refresh 当场 revoked。
#   WB 换出来的新票只会落在它自己写的地方（登录位 / .prev / .bak-*），从来不回流
#   accounts/<uid>.info。于是快照永远停在切号那一刻的旧 refresh，下一轮 probe 或
#   refresh 就是 HTTP 401 code 12153 "invalid_grant: refresh token revoked"，
#   面板再把它标成「快照登录态被服务端注销」—— 号是活的，死的是我们手里那张票。
#
#   铁证：12-17 20:31:36 切「新手机号」之前，workbuddy-desktop.info.prev 里躺着
#   raymond 20:30:47 签发的新票（rt bd414af0f7），而 accounts/ef50ca27.info 还停在
#   12-16 19:42（rt ce96084d93）。中间那 49 秒，客户端刚换出来的票被下一个人顶掉了。
#
# 治法：把「客户端写出来的每一份凭证」都当回收源，exp 比快照新就收进快照。
#   边界三条，一条都不许松：
#     1) 只写 data/accounts/，绝不写登录位（WB 5.12.3 见 storage_changed 就强制
#        登出，写登录位等于亲手制造掉线，这里一步都不碰）；
#     2) 候选必须 uid 命中已有快照，且 exp 严格更新，拿不到 exp 一律不收；
#     3) 回写走 update_backup_auth 的 CAS，和 token 刷新共用 token:<uid> 键控锁，
#        绝不覆盖别人刚刷新落盘的新票。

HARVEST_FILE = os.path.join(DATA, "harvest.json")
HARVEST_MIN_INTERVAL = 240
_HARVEST = {"last_at": 0.0, "last_ok_at": 0.0, "adopted_total": 0,
            "last_reason": "", "last_rows": []}
_HARVEST_CACHE = {}
_HARVEST_SIDE_RE = re.compile(r"^.+\.info(?:\.prev|\.(?:bak|retired|stale|logged-out)[-.].*)$")
_HARVEST_SKIP_RE = re.compile(r"\.tmp-|\.tmp$", re.I)


def _harvest_save():
    try:
        _atomic_write(HARVEST_FILE, json.dumps(_HARVEST, ensure_ascii=False, indent=2))
    except Exception:
        pass


def harvest_sources():
    """所有可能存着「客户端新票」的文件：登录位主文件 + .prev + .bak-* + 切号快照。"""
    out = []
    try:
        dirs = auth_dirs()
    except Exception:
        dirs = []
    for d in dirs:
        try:
            names = os.listdir(d)
        except Exception:
            continue
        for n in names:
            if _HARVEST_SKIP_RE.search(n):
                continue
            if n.endswith(".info") or _HARVEST_SIDE_RE.match(n):
                out.append(os.path.join(d, n))
    try:
        for sid in os.listdir(SNAPSHOT_DIR):
            p = os.path.join(SNAPSHOT_DIR, sid, "auth.info")
            if os.path.isfile(p):
                out.append(p)
    except Exception:
        pass
    return out


def _harvest_read(path):
    """读一份文件里的 (uid, auth, exp)；不是登录位/解不开返回 None。按 mtime+size 缓存。"""
    try:
        st = os.stat(path)
    except Exception:
        return None
    ck = (st.st_mtime, st.st_size)
    hit = _HARVEST_CACHE.get(path)
    if hit and hit.get("ck") == ck:
        return hit.get("val")
    val = None
    try:
        with open(path, "rb") as f:
            raw = f.read()
        if len(raw) >= SNAPSHOT_MIN_BYTES:
            obj = json.loads(raw.decode("utf-8"))
            u = str(((obj or {}).get("account") or {}).get("uid") or "")
            plain = decrypt_tree(obj) or {}
            auth = dict(plain.get("auth") or {})
            if u and (_tv(auth, "accessToken", "access_token")
                      or _tv(auth, "refreshToken", "refresh_token")):
                val = {"uid": u, "auth": auth, "exp": _auth_exp_key({"auth": auth}),
                       "mtime": st.st_mtime, "path": path}
    except Exception:
        val = None
    _HARVEST_CACHE[path] = {"ck": ck, "val": val}
    return val


def _harvest_newer(a, b):
    """a 的凭证是否比 b 新（先比 exp，拿不到 exp 退回文件 mtime）。"""
    ea, eb = a.get("exp"), b.get("exp")
    if ea and eb and ea[0] == eb[0]:
        try:
            return float(ea[1]) > float(eb[1])
        except Exception:
            return str(ea[1]) > str(eb[1])
    if ea and not eb:
        return True
    if eb and not ea:
        return False
    return float(a.get("mtime") or 0) > float(b.get("mtime") or 0)


def harvest_client_tokens(uid=None, dry_run=False, reason="", log_fn=None):
    """把客户端新换出来的凭证收回 accounts/<uid>.info（只动快照，不碰登录位）。

    返回 {"ok","adopted","rows","reason"}；dry_run=True 只报不写。
    """
    say = log_fn or log
    want = str(uid or "")
    have = set()
    try:
        have = set(list_backups())
    except Exception:
        pass
    best = {}
    for p in harvest_sources():
        v = _harvest_read(p)
        if not v:
            continue
        u = v["uid"]
        if want and u != want:
            continue
        if u not in have:
            # 没有快照的号不建盘：绝不把别号的票凭空写进库里
            continue
        cur = best.get(u)
        if cur is None or _harvest_newer(v, cur):
            best[u] = v
    rows = []
    adopted = 0
    for u, v in best.items():
        dst = backup_path(u)
        try:
            with open(dst, "rb") as f:
                raw_b = f.read()
            plain = decrypt_tree(json.loads(raw_b.decode("utf-8"))) or {}
            cur_auth = dict(plain.get("auth") or {})
        except Exception as e:
            rows.append({"uid": u, "ok": False, "src": os.path.basename(v["path"]),
                         "why": "快照解不开: %s" % str(e)[:80]})
            continue
        cur_exp = _auth_exp_key({"auth": cur_auth})
        old_rt = _tv(cur_auth, "refreshToken", "refresh_token")
        new_rt = _tv(v["auth"], "refreshToken", "refresh_token")
        row = {"uid": u, "src": os.path.basename(v["path"]), "ok": False, "why": "",
               "rt_old": old_rt[-8:], "rt_new": new_rt[-8:]}
        if not v.get("exp"):
            # 客户端那份取不到过期时间，没法判断新旧，宁可不收
            continue
        if cur_exp and not _harvest_newer(v, {"exp": cur_exp, "mtime": 0}):
            continue
        if old_rt and new_rt and old_rt == new_rt and cur_exp == v.get("exp"):
            continue
        if dry_run:
            row.update({"ok": True, "why": "dry_run 待回收"})
            rows.append(row)
            continue
        try:
            with keyed_guard("token:%s" % u[:8], owner="harvest:%s" % u[:8], wait=15) as (got, why):
                if not got:
                    row.update({"why": "拿不到 token 锁（%s）" % why})
                    rows.append(row)
                    continue
                update_backup_auth(u, v["auth"], expect_sha=hashlib.sha1(raw_b).hexdigest())
            try:
                update_meta(u, stale=False, stale_reason="", stale_at=0,
                            tokenSrc=os.path.basename(v["path"]), tokenAt=int(time.time()))
            except Exception:
                pass
            adopted += 1
            row.update({"ok": True, "why": "已收回客户端新票（%s）" % (reason or "手动")})
            say("回收新票 %s ← %s（rt %s → %s）"
                % (u[:8], os.path.basename(v["path"]), old_rt[-8:] or "-", new_rt[-8:] or "-"))
            try:
                journal_append("harvest_token", u, src=os.path.basename(v["path"]),
                               reason=reason or "manual", rt_old=old_rt[-8:], rt_new=new_rt[-8:])
            except Exception:
                pass
        except StaleBackupError as e:
            row.update({"why": "CAS 冲突（%s）" % str(e)[:100]})
        except Exception as e:
            row.update({"why": "%s: %s" % (type(e).__name__, str(e)[:100])})
        rows.append(row)
    now = time.time()
    _HARVEST.update({"last_at": now, "last_reason": reason or "manual", "last_rows": rows[-40:]})
    if adopted:
        _HARVEST["last_ok_at"] = now
        _HARVEST["adopted_total"] = int(_HARVEST.get("adopted_total") or 0) + adopted
    if not dry_run:
        _harvest_save()
    return {"ok": True, "adopted": adopted, "rows": rows, "reason": reason or "manual"}


def harvest_after_switch(uid, wait_s=6.0, log_fn=None):
    """切号 reload 成功后等几秒，把 WB 刚换出来的新票收回该号快照。

    为什么必须等：WB 读完登录位才去 auth:login，login 回来的新票要等它落盘。
    等 6 秒是实测值（20:31:38 写登录位 → 20:31:47 切号返回，中间票已换完）。
    """
    say = log_fn or log
    try:
        if wait_s and float(wait_s) > 0:
            time.sleep(float(wait_s))
        r = harvest_client_tokens(uid=uid, reason="after_switch", log_fn=say)
        if r.get("adopted"):
            say("切号后已回收 %s 的客户端新票（%d 份）" % (str(uid)[:8], r["adopted"]))
        return r
    except Exception as e:
        say("切号后回收新票异常（不影响切号结果）：%s: %s" % (type(e).__name__, str(e)[:100]))
        return {"ok": False, "adopted": 0, "rows": [], "err": str(e)[:120]}


def _harvest_last_at():
    """跨进程节流依据：优先读落盘的 last_at（内存那份各进程各算，不算数）。"""
    try:
        with open(HARVEST_FILE, encoding="utf-8") as f:
            return float((json.load(f) or {}).get("last_at") or 0)
    except Exception:
        return float(_HARVEST.get("last_at") or 0)


def harvest_tick(interval_s=HARVEST_MIN_INTERVAL, force=False, log_fn=None):
    """常驻钩子：每隔 interval_s 收一次客户端新票。闲置号被 WB 轮换后靠这个续命。"""
    now = time.time()
    last = max(_harvest_last_at(), float(_HARVEST.get("last_at") or 0))
    if not force and (now - last) < float(interval_s):
        return {"ok": True, "skipped": True, "adopted": 0, "rows": []}
    return harvest_client_tokens(reason="tick", log_fn=log_fn)


# ---- token 刷新单飞（P0）------------------------------------------------------
# 事故模型：一批请求同时 401，wm_transport / guard / extras / 面板各调一次
# ensure_fresh_token，几条线程拿同一个 refresh_token 并发去打 /token/refresh。
# 上游刷新是「一次一换」，先回来的那条把 refresh_token 轮换掉，后面的全部失败，
# 极端情况直接把账号踢成需要重登 —— 这正是那几个死号的成因之一。
# 两道闸：进程内 single-flight（同 uid 只让一个线程真刷，其余等结果）
#        + 跨进程键控锁（guard / server / 面板 三个进程之间也只让一个真刷）。
_TOKEN_FLIGHT = {}
_TOKEN_FLIGHT_LOCK = threading.Lock()


def _token_now(uid, min_ttl_h=20):
    """只读：取备份里当前的 accessToken（不刷新）。"""
    p = backup_path(uid)
    if not os.path.exists(p):
        return False, "", "备份不存在"
    try:
        plain = decrypt_tree(read_raw(p))
    except Exception as e:
        return False, "", "备份解密失败: %s" % str(e)[:120]
    auth = dict(plain.get("auth") or {})
    at = _tv(auth, "accessToken", "access_token")
    exp = _norm_ts(auth.get("expiresAt") or auth.get("expires_at")) or 0
    fresh = bool(exp and (exp - int(time.time() * 1000)) > int(min_ttl_h) * 3600 * 1000)
    if not at:
        return False, "", "备份里没有 accessToken"
    return True, at, ("" if fresh else "仍将到期")


def _refresh_with_cas(uid, force=False, min_ttl_h=20):
    """跨进程锁内真刷：双检 → 刷新 → CAS 回写。"""
    p = backup_path(uid)
    if not os.path.exists(p):
        return False, "", "备份不存在"
    with open(p, "rb") as f:
        raw_b = f.read()
    sha0 = hashlib.sha1(raw_b).hexdigest()
    try:
        plain = decrypt_tree(json.loads(raw_b.decode("utf-8")))
    except Exception as e:
        return False, "", "备份解密失败: %s" % str(e)[:120]
    if not isinstance(plain, dict):
        return False, "", "备份结构异常（%s），不做刷新" % type(plain).__name__
    auth = dict(plain.get("auth") or {})
    at = _tv(auth, "accessToken", "access_token")
    exp = _norm_ts(auth.get("expiresAt") or auth.get("expires_at")) or 0
    fresh = bool(exp and (exp - int(time.time() * 1000)) > int(min_ttl_h) * 3600 * 1000)
    if at and fresh and not force:
        # 双检：等锁期间别人已经刷过了，直接用他的，别再刷一次把凭证轮换掉
        return True, at, ""
    ok, nxt, err = refresh_token_of(auth)
    if not ok:
        return (bool(at) and not force), at, err
    try:
        update_backup_auth(uid, nxt, expect_sha=sha0)
    except StaleBackupError as e:
        # 别人抢先写了更新的凭证：以他写的为准，本次不覆盖
        ok2, tok2, _e2 = _token_now(uid, min_ttl_h)
        log("刷新 CAS 冲突，改用已落盘的新凭证（%s）" % str(e)[:140])
        return (ok2, tok2, "")
    except Exception as e:
        return True, _tv(nxt, "accessToken", "access_token"), "回写备份失败: %s" % str(e)[:100]
    return True, _tv(nxt, "accessToken", "access_token"), ""


def ensure_fresh_token(uid, force=False, min_ttl_h=20):
    """凭证保活：临期（默认 <20h）或 force 时刷新备份里的 accessToken。

    P0：进程内 single-flight + 跨进程键控锁，保证同一 uid 同一时刻只有一条线程真刷。
    非 leader 线程等 leader 出结果后直接读盘，不做第二次刷新。
    """
    uid = str(uid or "").strip()
    if not uid:
        return False, "", "缺少 uid"
    key = uid[:8]
    with _TOKEN_FLIGHT_LOCK:
        ev = _TOKEN_FLIGHT.get(key)
        if ev is None:
            ev = threading.Event()
            _TOKEN_FLIGHT[key] = ev
            leader = True
        else:
            leader = False
    if not leader:
        try:
            ev.wait(timeout=90)
        except Exception:
            pass
        ok, tok, why = _token_now(uid, min_ttl_h)
        return ok, tok, why
    try:
        try:
            with keyed_guard("token:%s" % key, owner="refresh:%s" % key, wait=90) as (got, why):
                if not got:
                    log("拿不到 token 刷新锁（%s），本轮沿用现有 token：%s" % (key, why))
                    ok, tok, w2 = _token_now(uid, min_ttl_h)
                    return ok, tok, "" if ok else w2
                # selfheal v1 闸门（2026-12-19）：客户端在线时，反代/签到/额度这些旁路
                # 一律不许自己打上游 refresh —— 上游 refresh_token 一次一换，谁先刷谁把另一方的
                # 票顶成死票，客户端随即 401 → session_expired → 写 .logged-out → 502 no_account。
                # 所以这里先收客户端产出的新票，收到就用；收不到就把「等客户端」如实返回。
                try:
                    if client_running() and not selfheal_cfg().get("d_allow_client_refresh"):
                        try:
                            harvest_client_tokens(reason="pre_refresh_gate")
                        except Exception as he:
                            log("闸门回收客户端票失败（%s）：%s" % (key, str(he)[:100]))
                        okg, tokg, whyg = _token_now(uid, min_ttl_h)
                        if okg and tokg:
                            log("客户端在线，已用客户端票，不代刷（%s）" % key)
                            return True, tokg, ""
                        log("客户端在线且回收不到新鲜票，放弃代刷交回客户端（%s）：%s" % (key, whyg))
                        return False, tokg or "", "客户端在线，等待客户端自行刷新（反代不代刷，避免顶掉客户端凭证）"
                except Exception as e:
                    log("代刷闸门判断异常，按原逻辑继续（%s）：%s: %s" % (key, type(e).__name__, str(e)[:100]))
                okr, tokr, whyr = _refresh_with_cas(uid, force=force, min_ttl_h=min_ttl_h)
                if okr and tokr and selfheal_cfg().get("B", True):
                    # 代刷成功必须回流登录位，否则客户端下次启动拿着旧 rt 直接 401。
                    # 放后台线程执行：此刻我们还攥着 token 锁，回写链路里也会碰同一把键控锁，
                    # 同步调用会自己等自己。
                    def _bg_push(_uid=uid):
                        try:
                            push_token_to_login_slot(_uid, reason="idle_refresh")
                        except Exception as e2:
                            log("代刷后回写登录位失败（%s）：%s" % (_uid[:8], str(e2)[:120]))
                    try:
                        threading.Thread(target=_bg_push, daemon=True).start()
                    except Exception:
                        pass
                return okr, tokr, whyr
        except Exception as e:
            # 刷新层是凭证链路里最容易出岔子的一环（解密结构变化、CAS 冲突、
            # 锁模块异常……）。这里的任何异常都不许把上层取数 / 保活整批带崩：
            # 一律降级为「沿用现有 token」，把真实错误写进日志和返回值里。
            log("刷新层异常，降级沿用现有 token（%s）：%s: %s"
                % (key, type(e).__name__, str(e)[:120]))
            ok, tok, w2 = _token_now(uid, min_ttl_h)
            if ok:
                return ok, tok, ""
            return False, "", "刷新异常且无可用旧 token：%s" % (str(e)[:100] or w2)
    finally:
        with _TOKEN_FLIGHT_LOCK:
            _TOKEN_FLIGHT.pop(key, None)
        try:
            ev.set()
        except Exception:
            pass


# ------------------------------------------------------------------ 自动领积分
def load_checkin():
    try:
        with open(CHECKIN_FILE, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def save_checkin(d):
    ensure_dirs()
    _atomic_write(CHECKIN_FILE, json.dumps(d, ensure_ascii=False, indent=2))


def _jwt_iss_origin(token):
    try:
        part = str(token or "").split(".")[1]
        if not part:
            return None
        pad = "=" * ((4 - len(part) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(part.replace("-", "+").replace("_", "/") + pad))
        iss = str(payload.get("iss") or "")
        if not iss:
            return None
        from urllib.parse import urlparse
        u = urlparse(iss)
        return "%s://%s" % (u.scheme, u.netloc)
    except Exception:
        return None


ISSUER_HOSTS = {"https://www.workbuddy.ai", "https://www.workbuddy.cn",
                "https://www.codebuddy.cn", "https://www.codebuddy.ai"}
CHECKIN_PATHS = ["/billing/meter/daily-checkin", "/v2/billing/meter/daily-checkin"]
INACTIVE_RE = ("未开始", "未开放", "已过期", "暂无活动", "活动结束", "活动关闭", "活动暂停")
ALREADY_RE = ("已签到", "已领取", "已经签到", "重复签到", "already")


def checkin_endpoints(token):
    c = cfg()
    host = _jwt_iss_origin(token)
    hosts = [host] if host in ISSUER_HOSTS else [str(c["api_host"]).rstrip("/")]
    if not (host in ISSUER_HOSTS):
        for h in ("https://www.codebuddy.cn", "https://www.workbuddy.cn"):
            if h not in hosts:
                hosts.append(h)
    return [h + p for h in hosts for p in CHECKIN_PATHS]


def classify_checkin(http_ok, code, message):
    text = str(message or "")
    inactive = any(w in text for w in INACTIVE_RE)
    try:
        cnum = int(code)
    except Exception:
        cnum = None
    already = (cnum == 10001) and (not inactive) and any(w in text.lower() for w in ALREADY_RE)
    ok = (not inactive) and ((cnum == 0 and http_ok) or already)
    return {"ok": ok, "already": already, "inactive": inactive, "code": cnum, "message": text}


def daily_checkin(token, uid, domain=""):
    last = ""
    first401 = None
    for url in checkin_endpoints(token):
        origin = "/".join(url.split("/")[:3])
        headers = {
            "accept": "application/json, text/plain, */*",
            "content-type": "application/json",
            "x-client-platform": "web",
            "origin": origin,
            "referer": origin + "/profile/plans-usage",
            "authorization": "Bearer " + token,
            "x-user-id": str(uid or ""),
            "x-domain": str(domain or ""),
            "user-agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"),
        }
        req = urllib.request.Request(url, data=b"{}", method="POST", headers=headers)
        try:
            with _OPENER.open(req, timeout=20) as r:
                body = r.read().decode("utf-8", "replace")
                status = r.status
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            status = e.code
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, str(e)[:100])
            continue
        try:
            o = json.loads(body or "{}")
        except Exception:
            o = {}
        msg = o.get("msg") or o.get("message") or ("ok" if status == 200 else "HTTP %s" % status)
        res = classify_checkin(status == 200, o.get("code"), msg)
        res.update({"status": status, "url": url, "httpOk": status == 200})
        if res["ok"]:
            return res
        if status == 401:
            first401 = res
            last = "登录身份过期（401）"
            continue
        if 400 <= status < 500 and status != 404:
            return res
        if status == 200 and status != 404:
            return res
        last = str(msg)[:120]
    if first401:
        return first401
    return {"ok": False, "already": False, "inactive": False, "code": None,
            "message": last or "签到失败", "status": None}


def _record_claim(r):
    """把单次领取结果落盘（data/checkin.json，按 uid 记当天状态）。"""
    try:
        uid = str(r.get("uid") or "")
        if not uid:
            return
        store = load_checkin()
        m = store.get(uid) if isinstance(store.get(uid), dict) else {}
        m = dict(m)
        m["date"] = time.strftime("%Y-%m-%d")
        m["ok"] = bool(r.get("ok"))
        m["already"] = bool(r.get("already"))
        m["message"] = str(r.get("message") or "")[:160]
        m["at"] = r.get("at") or int(time.time())
        store[uid] = m
        save_checkin(store)
    except Exception as e:
        log("签到结果落盘失败: %s" % e)


def claim_one(uid, force_refresh=False):
    """给单个账号领今日积分（token 临期自动保活，401 自动强刷一次）。"""
    okr, token, err = ensure_fresh_token(uid, force=force_refresh)
    if not token:
        out = {"uid": uid, "ok": False, "already": False, "inactive": False,
               "message": err or "没有可用凭证", "at": int(time.time())}
        _record_claim(out)
        return out
    res = daily_checkin(token, uid)
    if (not res.get("ok")) and res.get("status") == 401:
        ok2, token2, err2 = ensure_fresh_token(uid, force=True)
        if token2 and token2 != token:
            res = daily_checkin(token2, uid)
    out = {"uid": uid, "ok": bool(res.get("ok")), "already": bool(res.get("already")),
           "inactive": bool(res.get("inactive")), "message": str(res.get("message") or "")[:160],
           "at": int(time.time())}
    _record_claim(out)
    return out


def claim_all(uids=None, concurrency=3):
    """批量领积分，结果落 data/checkin.json（按 uid 记当天状态）。"""
    uids = uids or list_backups()
    try:
        concurrency = max(1, int(concurrency))
    except Exception:
        concurrency = 3
    results = []
    lock = threading.Lock()
    queue = list(uids)

    def worker():
        while True:
            with lock:
                if not queue:
                    return
                uid = queue.pop(0)
            try:
                r = claim_one(uid)
            except Exception as e:
                r = {"uid": uid, "ok": False, "message": str(e)[:160], "at": int(time.time())}
            with lock:
                results.append(r)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(min(concurrency, len(uids) or 1))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    today = time.strftime("%Y-%m-%d")
    # 单个结果已由 claim_one→_record_claim 落盘，这里只补并发里异常中断的那几条
    store = load_checkin()
    for r in results:
        if store.get(r["uid"], {}).get("date") == today:
            continue
        m = store.get(r["uid"]) if isinstance(store.get(r["uid"]), dict) else {}
        m = dict(m)
        m["date"] = today
        m["ok"] = bool(r.get("ok"))
        m["already"] = r.get("already", False)
        m["message"] = r.get("message", "")
        m["at"] = r.get("at", int(time.time()))
        store[r["uid"]] = m
    save_checkin(store)
    ok_n = sum(1 for r in results if r["ok"])
    log("自动领积分：%d/%d 成功" % (ok_n, len(results)))
    return results


def checkin_state(uid):
    """面板展示用：今日状态。"""
    m = load_checkin().get(uid) or {}
    today = time.strftime("%Y-%m-%d")
    if m.get("date") != today:
        return {"today": False, "text": "-", "ok": False}
    if m.get("ok"):
        return {"today": True, "text": "已领", "ok": True, "message": m.get("message", "")}
    return {"today": True, "text": "失败", "ok": False, "message": m.get("message", "")}


# ------------------------------------------------------------------ 无感登录（OAuth）
def _http_json(url, method="GET", body=None, headers=None, timeout=25):
    h = {"accept": "application/json", "user-agent": "workmom/1.0"}
    if body is not None:
        h["content-type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    else:
        data = None
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            txt = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
    try:
        return json.loads(txt or "{}")
    except Exception:
        return {"code": -1, "message": txt[:300]}


def oauth_start():
    """第一步：申请 state + 授权链接（不退出、不打断当前客户端）。"""
    c = cfg()
    host = str(c["api_host"]).rstrip("/")
    platform = c.get("oauth_platform") or "workbuddy"
    resp = _http_json("%s/v2/plugin/auth/state?platform=%s" % (host, platform), "POST", {})
    d = resp.get("data") or {}
    state = str(d.get("state") or "")
    if not state:
        raise RuntimeError("auth/state 无 state: %s" % json.dumps(resp, ensure_ascii=False)[:200])
    url = (d.get("authUrl") or d.get("auth_url") or d.get("url")
           or "%s/login/started?platform=%s&state=%s" % (host, platform, state))
    return state, url


def oauth_poll_once(state):
    """轮询一次：未完成返回 done=False；完成则把账号写入 accounts/<uid>.info。"""
    c = cfg()
    host = str(c["api_host"]).rstrip("/")
    tr = _http_json("%s/v2/plugin/auth/token?state=%s" % (host, state), "GET")
    code = tr.get("code")
    if code not in (0, 200):
        return {"done": False}
    data = tr.get("data") or {}
    at = _tv(data, "accessToken", "access_token")
    if not at:
        return {"done": False}
    h = {"authorization": "Bearer " + at}
    if data.get("domain"):
        h["x-domain"] = str(data["domain"])
    ar = _http_json("%s/v2/plugin/login/account?state=%s" % (host, state), "GET", None, h)
    acc = ar.get("data") or {}
    uid = str(acc.get("uid") or "")
    if not uid:
        return {"done": True, "ok": False, "error": "官方接口未返回 uid"}
    saved = save_oauth_account(data, acc)
    return {"done": True, "ok": True, "result": saved}


def build_session(token_data, acc_data):
    """拼官方 workbuddy-desktop.info 结构（account / auth / accounts / allAccounts）。"""
    now = int(time.time() * 1000)
    raw = dict(token_data or {})
    exp = _norm_ts(raw.get("expiresAt") if raw.get("expiresAt") is not None else raw.get("expires_at"))
    if exp is None:
        try:
            ei = float(raw.get("expiresIn") if raw.get("expiresIn") is not None else raw.get("expires_in"))
            exp = now + int(ei * 1000) if ei > 0 else None
        except Exception:
            exp = None
    rexp = _norm_ts(raw.get("refreshExpiresAt") if raw.get("refreshExpiresAt") is not None
                    else raw.get("refresh_expires_at"))
    if rexp is None:
        try:
            ri = float(raw.get("refreshExpiresIn") if raw.get("refreshExpiresIn") is not None
                       else raw.get("refresh_expires_in"))
            rexp = now + int(ri * 1000) if ri > 0 else None
        except Exception:
            rexp = None

    acc = dict(acc_data or {})
    acc.update({
        "uid": str(acc.get("uid") or ""),
        "nickname": str(acc.get("nickname") or ""),
        "uin": acc.get("uin") or "",
        "phoneNumber": acc.get("phoneNumber") or "",
        "type": acc.get("type") or "personal",
        "lastLogin": True,
        "pluginEnabled": True,
    })
    auth = dict(raw)
    auth.update({
        "accessToken": _tv(raw, "accessToken", "access_token"),
        "refreshToken": _tv(raw, "refreshToken", "refresh_token"),
        "tokenType": _tv(raw, "tokenType", "token_type") or "Bearer",
        "domain": str(raw.get("domain") or ""),
        "lastRefreshTime": now,
        "scope": raw.get("scope") or "openid profile offline_access email",
        "notBeforePolicy": raw.get("notBeforePolicy", 0),
        "sessionState": raw.get("sessionState") or "",
    })
    if exp:
        auth["expiresAt"] = exp
        auth["expiresIn"] = max(0, int((exp - now) / 1000))
        auth["refreshExpiresAt"] = rexp or exp
        auth["refreshExpiresIn"] = max(0, int(((rexp or exp) - now) / 1000))
    else:
        auth["expiresIn"] = 0
        auth["refreshExpiresIn"] = 0

    others = []
    try:
        cur = read_plain() or {}
        arr = cur.get("allAccounts") or cur.get("accounts") or []
        if isinstance(arr, list):
            others = [dict(a) for a in arr if isinstance(a, dict)]
    except Exception:
        pass
    others = [a for a in others if str(a.get("uid") or "") != acc["uid"]]
    others.append(acc)
    return {"account": acc, "auth": auth, "accounts": others, "allAccounts": others}


def save_oauth_account(token_data, acc_data):
    uid = str(acc_data.get("uid") or "")
    if not uid:
        raise RuntimeError("没有 uid，无法入库")
    session = build_session(token_data, acc_data)
    p = backup_path(uid)
    written = "plain"
    try:
        template = read_raw(auth_file())          # 借当前登录文件当加密模板
        if _contains_env(template):
            obj = encrypt_tree(session, template)
            _atomic_write(p, json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"))
            written = "encrypted"
        else:
            _atomic_write(p, json.dumps(session, ensure_ascii=False, indent=2).encode("utf-8"))
    except Exception as e:
        log("新账号加密写入失败（退明文）: %s" % e)
        _atomic_write(p, json.dumps(session, ensure_ascii=False, indent=2).encode("utf-8"))
    update_meta(uid, nickname=str(acc_data.get("nickname") or ""),
                phone=str(acc_data.get("phoneNumber") or ""),
                uin=str(acc_data.get("uin") or ""), domain=str(token_data.get("domain") or ""),
                # 无感登录拿到的是刚签发的新 token，旧快照那次 401 的「死号」判决必须当场撤销。
                # 不清它的话，面板会继续挂着 ⚠ + 「上游拒绝该 token」的理由，
                # seamless_switch 也会被 stale 保护拦下不切号（Liuzizi 12-12 就是这么卡住的）。
                stale=False, stale_reason="", stale_at=0)
    log("无感登录入库账号 %s (%s) [%s]" % (acc_data.get("nickname"), uid[:8], written))
    return {"uid": uid, "nickname": str(acc_data.get("nickname") or ""),
            "phone": str(acc_data.get("phoneNumber") or ""), "written": written}


def open_url(url):
    try:
        os.startfile(url)
        return True
    except Exception as e:
        log("打开浏览器失败: %s" % e)
        return False


# ------------------------------------------------------------------ 模型状态（与账号解耦）
_MODEL_CACHE = {"mtime": 0.0, "model": None}


def active_model():
    c = cfg()
    default = c.get("default_model") or "kimi-k3.1-pro"
    try:
        st = os.stat(MODEL_FILE)
    except Exception:
        return default
    if _MODEL_CACHE["model"] and _MODEL_CACHE["mtime"] == st.st_mtime:
        return _MODEL_CACHE["model"]
    try:
        with open(MODEL_FILE, encoding="utf-8") as f:
            d = json.load(f) or {}
        m = str(d.get("model") or "").strip() or default
    except Exception:
        m = default
    _MODEL_CACHE.update({"mtime": st.st_mtime, "model": m})
    return m


def set_active_model(model):
    ensure_dirs()
    model = str(model or "").strip()
    if not model:
        raise RuntimeError("模型名不能为空")
    payload = {"model": model, "updated_at": int(time.time())}
    _atomic_write(MODEL_FILE, json.dumps(payload, ensure_ascii=False, indent=2))
    _MODEL_CACHE.update({"mtime": 0.0, "model": model})
    log("当前模型切换为 %s（与账号无关）" % model)
    return model


def known_models():
    return list(cfg().get("known_models") or [])


# ------------------------------------------------------------------ 模型存活自检
# 起因：hy4-free 被上游下线后，面板把它锁死在 current_model.json 里，于是"填什么模型都
# 报同一个 11102"，而反代的 fallback_models 形同虚设、守护也毫无知觉。
# 这里给模型加一份"体检台账"：谁活着、谁已经下线、什么时候查的，全部落盘可见。
MODEL_HEALTH_FILE = os.path.join(DATA, "model_health.json")
MODEL_HEALTH_LOCK = os.path.join(DATA, "model_health.lock")
_MH_LOCK = threading.Lock()

# 上游亲口说"这模型不存在"的痕迹（11102 = service info not found）
_DEAD_CODES = ("11102",)
_DEAD_WORDS = ("service info not found", "model not found", "model not exist",
               "model does not exist", "no such model", "invalid model",
               "unsupported model", "模型不存在", "模型未找到", "模型不可用")


def is_model_missing(code=None, http=None, message=None):
    """判断一个上游错误是不是「这个模型已经没了」。404 与业务码 11102 同罪。"""
    c = str(code or "").strip()
    if c in _DEAD_CODES:
        return True
    try:
        if int(http or 0) == 404:
            return True
    except Exception:
        pass
    m = str(message or "").lower()
    return any(w in m for w in _DEAD_WORDS)


def _relay_base():
    try:
        port = int(cfg().get("relay_port") or 18793)
    except Exception:
        port = 18793
    return "http://127.0.0.1:%d" % port


def _mh_load():
    try:
        with open(MODEL_HEALTH_FILE, encoding="utf-8") as f:
            d = json.load(f) or {}
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    if not isinstance(d.get("models"), dict):
        d["models"] = {}
    return d


def _mh_save(d):
    try:
        ensure_dirs()
        _atomic_write(MODEL_HEALTH_FILE, json.dumps(d, ensure_ascii=False, indent=2))
    except Exception:
        pass


@contextlib.contextmanager
def _mh_file_lock(timeout=3.0):
    """跨进程锁：反代 / 守护 / 面板三方都会写同一份台账，光靠线程锁会互相盖掉。

    用 sidecar 锁文件 + 建议锁（Windows 走 msvcrt，其它平台走 fcntl）。
    超时也放行，宁可偶发不串行，也不要把调用方卡死。
    """
    ensure_dirs()
    f = None
    locked = False
    try:
        f = open(MODEL_HEALTH_LOCK, "a+b")
        deadline = time.time() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except Exception:
                if time.time() >= deadline:
                    break
                time.sleep(0.02)
    except Exception:
        if f is not None:
            try:
                f.close()
            except Exception:
                pass
            f = None
    try:
        yield
    finally:
        if f is not None:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
            try:
                f.close()
            except Exception:
                pass


def _mh_update(fn):
    """读-改-写台账：进程内线程锁 + 跨进程文件锁双保险。fn(d) 返回 False 表示不用写盘。"""
    with _MH_LOCK:
        with _mh_file_lock():
            d = _mh_load()
            if fn(d) is False:
                return d
            _mh_save(d)
            return d


def _norm_model(name):
    """模型名归一：去空白、去 provider 前缀，避免台账里出现两个看起来一样的键。"""
    return str(name or "").strip().split("/")[-1].strip()

def model_health():
    """读模型体检台账（只读盘，不发请求）。"""
    with _MH_LOCK:
        return _mh_load()


# ---------------------------------------------------------------- 省钱模型（巡检 / 保活专用）
# 0.7.4：额度巡检、逐号保活都只是「发一句废话换 1 个 token」，用当前对话模型
# （kimi-k3.1-pro 这类最贵的）纯属烧钱。这两条链路单独走便宜链路：
# 显式配了 quota_probe_model / keepchat.model 就优先用它，否则按 cheap_model_chain
# 依次挑第一个没被体检判死的；全死光才退回链路头，让上层自己撞上游错误码。
CHEAP_CHAIN_DEF = ["deepseek-v4.1-flash", "deepseek-v4-flash", "glm-5.3-flash", "wb-lite"]


def cheap_chain(kind="probe", limit=0):
    """0.7.5：返回巡检 / 保活的候选模型列表（首选在前，体检判死的剔除）。

    给「首选模型被限流/5xx」时的自动降级用，limit>0 时只取前 N 个。
    """
    cfg_ = cfg()
    chain = [str(x).strip() for x in (cfg_.get("cheap_model_chain") or CHEAP_CHAIN_DEF)
             if str(x).strip()]
    if not chain:
        chain = list(CHEAP_CHAIN_DEF)
    if kind == "keepchat":
        want = str(((cfg_.get("keepchat") or {}).get("model")) or "").strip()
    else:
        want = str(cfg_.get("quota_probe_model") or "").strip()
    if want:
        chain = [want] + [m for m in chain if m != want]
    health = (model_health() or {}).get("models") or {}
    alive = []
    for m in chain:
        rec = health.get(m) or {}
        if isinstance(rec, dict) and rec.get("alive") is False:
            continue
        alive.append(m)
    alive = alive or chain[:1]
    return alive[:int(limit)] if limit else alive


def cheap_model(kind="probe"):
    """给巡检 / 保活挑便宜模型：kind=probe（额度巡检）或 keepchat（逐号保活）。"""
    cfg_ = cfg()
    chain = [str(x).strip() for x in (cfg_.get("cheap_model_chain") or CHEAP_CHAIN_DEF)
             if str(x).strip()]
    if not chain:
        chain = list(CHEAP_CHAIN_DEF)
    if kind == "keepchat":
        want = str(((cfg_.get("keepchat") or {}).get("model")) or "").strip()
    else:
        want = str(cfg_.get("quota_probe_model") or "").strip()
    if want:
        chain = [want] + [m for m in chain if m != want]
    health = (model_health() or {}).get("models") or {}
    for m in chain:
        rec = health.get(m) or {}
        if isinstance(rec, dict) and rec.get("alive") is False:
            continue
        return m
    return chain[0]


def model_alive(model, max_age=None):
    """查缓存里某模型的状态：True 活 / False 已下线 / None 没记录或记录过期猜不出来。"""
    model = str(model or "").strip()
    if not model:
        return None
    d = model_health()
    rec = (d.get("models") or {}).get(model)
    if not isinstance(rec, dict):
        return None
    if max_age:
        try:
            if time.time() - int(rec.get("at") or 0) > float(max_age):
                return None
        except Exception:
            pass
    return rec.get("alive")


def note_model_dead(model, code="", message="", source="relay", http=None):
    """反代/守护发现某模型上游已下线时记一笔（同模型 60 秒内只写一次，避免刷盘）。"""
    model = _norm_model(model)
    if not model:
        return
    now = int(time.time())

    def _apply(d):
        cur = d["models"].get(model) or {}
        try:
            fresh = now - int(cur.get("at") or 0) < 60
        except Exception:
            fresh = False
        if cur.get("alive") is False and fresh:
            return False
        d["models"][model] = {"alive": False, "code": str(code or ""), "http": http,
                              "msg": str(message or "")[:200], "at": now,
                              "source": source}
        d["checked_at"] = now
        return True

    _mh_update(_apply)
    log("模型 %s 已确认不可用（%s %s）" % (model, code or "", str(message or "")[:80]))


def _err_fields(raw):
    """从上游错误响应里抠出业务码和中文说明。"""
    code, msg = "", ""
    try:
        d = json.loads(raw)
    except Exception:
        return "", str(raw or "")[:200]
    if isinstance(d, dict):
        e = d.get("error") if isinstance(d.get("error"), dict) else d
        for k in ("code", "status", "type"):
            v = e.get(k)
            if v not in (None, ""):
                code = str(v)
                break
        for k in ("message", "msg", "detail", "error_description"):
            v = e.get(k)
            if isinstance(v, str) and v.strip():
                msg = v.strip()
                break
        if not msg and isinstance(e, str):
            msg = e
    return code, msg


def probe_model(model, timeout=None):
    """极简探活：走本地反代 + X-WM-Model 头，绕开"面板当前模型"这个入口。

    返回 {"model","alive","http","code","msg","ms","at"}：
      alive=True  还活着（哪怕被限流，只要能排到队就算活）
      alive=False 上游明确说这个模型不存在（11102 / 404）
      alive=None  说不清（反代没起、超时、5xx 之类），别拿它当证据
    """
    model = str(model or "").strip()
    t0 = time.time()
    out = {"model": model, "alive": None, "http": None, "code": "", "msg": "",
           "ms": 0, "at": int(time.time()), "used": ""}
    if not model:
        out["msg"] = "模型名为空"
        return out
    if timeout is None:
        try:
            timeout = float(cfg().get("model_probe_timeout") or 45)
        except Exception:
            timeout = 45.0
    body = json.dumps({"model": model,
                       "messages": [{"role": "user", "content": "ping"}],
                       "max_tokens": 1, "stream": False}).encode("utf-8")
    req = urllib.request.Request(_relay_base() + "/v1/chat/completions",
                                 data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "X-WM-Model": model})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            out["http"] = r.status
            used = ""
            body_txt = ""
            try:
                body_txt = r.read(8000).decode("utf-8", "replace")
            except Exception:
                body_txt = ""
            try:
                used = str((json.loads(body_txt) or {}).get("model") or "").strip()
            except Exception:
                used = ""
            if not used:
                # 没回显就看响应头（0.5.5 起流式/非流式都带 X-WM-Model-Used）
                used = str(r.headers.get("X-WM-Model-Used") or "").strip()
        out["used"] = used
        if used and _norm_model(used) != _norm_model(model):
            # 反代自己能降级，死了的模型也会被它偷偷换成别人再回 200。
            # 所以"200"不等于"这个模型活着"，必须核对实际用的到底是不是它。
            out["alive"] = False
            out["code"] = "fallback"
            out["msg"] = "请求被静默降级到 %s（本模型不可用）" % used
        else:
            out["alive"] = True
            out["used"] = used or model
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read(4000).decode("utf-8", "replace")
        except Exception:
            pass
        code, msg = _err_fields(raw)
        out["http"] = e.code
        out["code"] = code
        out["msg"] = msg or raw[:200]
        if is_model_missing(code, e.code, raw):
            out["alive"] = False
        elif not out["msg"]:
            out["msg"] = "HTTP %s" % e.code
    except Exception as e:
        out["msg"] = "%s: %s" % (type(e).__name__, str(e)[:120])
    out["ms"] = int((time.time() - t0) * 1000)
    return out


def _mh_probe_gap_sec():
    """两发模型探活之间的最小间隔（秒），配置项 probe_gap_ms，默认 400ms。"""
    try:
        v = cfg().get("probe_gap_ms")
        return max(0.0, (400.0 if v is None else float(v)) / 1000.0)
    except Exception:
        return 0.4


def _mh_probe_reuse_sec():
    """同模型上一次探活结论的复用窗口（秒），配置项 probe_reuse_sec，默认 90s。"""
    try:
        v = cfg().get("probe_reuse_sec")
        return max(0.0, 90.0 if v is None else float(v))
    except Exception:
        return 90.0


def _probe_series(cands, must=None):
    """串行探活：复用近期结论 + 逐发节流。

    为什么改：原来是 `[probe_model(m) for m in cands]` 连珠炮，几十发在秒级砸向同一个
    登录账号，网关/风控顺手就把会话判掉（2026-12-04 那次掉登录就是这么来的）。现在：
      1) probe_reuse_sec 内已经探过的模型直接复用台账结论，重复第二发不再发出；
      2) must 里的模型（当前模型 / 已判死的）永远真探，不吃复用；
      3) 每发之间隔 probe_gap_ms（默认 400ms），匀速放行。
    """
    gap = _mh_probe_gap_sec()
    reuse = _mh_probe_reuse_sec()
    mustset = {_norm_model(m) for m in (must or ())}
    try:
        book = (model_health() or {}).get("models") or {}
    except Exception:
        book = {}
    now = int(time.time())
    out = []
    total = len(cands)
    for i, m in enumerate(cands):
        key = _norm_model(m)
        prev = book.get(key) if isinstance(book, dict) else None
        if reuse > 0 and key not in mustset and isinstance(prev, dict) and prev.get("source") == "probe":
            try:
                if now - int(prev.get("at") or 0) <= reuse:
                    out.append({"model": m, "alive": prev.get("alive"),
                                "code": prev.get("code") or "", "http": prev.get("http"),
                                "msg": prev.get("msg") or "", "ms": 0,
                                "at": int(prev.get("at") or now), "reused": True})
                    continue
            except Exception:
                pass
        out.append(probe_model(m))
        if gap > 0 and i < total - 1:
            time.sleep(gap)
    return out


def refresh_model_health(models=None, allow_switch=True, reason="manual", limit=0):
    """探测并刷新模型体检台账；当前模型已下线时不声不响地回退到还能用的那个。

    models 为空时按「当前模型 → 台账里已判死/最久没复探的 → known_models
    → default_model → fallback_models」自己排队。
    allow_switch=False 只体检不换模型（给面板做"切之前先验一下"用）。
    limit<=0（默认）表示不设上限，全量探；正数只作兜底上限，但当前模型与台账里
    已判死的模型永远必探，不会被截掉——0.5.4 那版 limit=6 硬截断，排在第 9 位的
    hy4-free 永远轮不到复探，这是"hy4 明明又免费了却一直没被重新探到"的根因。
    返回 {"checked_at","current","current_alive","switched_to","results"}
    """
    c = cfg()
    cur = active_model()
    cands = []
    must = set()

    def _add(m):
        m = str(m or "").strip().split("/")[-1].strip()
        if m and m not in cands:
            cands.append(m)
        return m

    _add(cur)
    must.add(_norm_model(cur))
    if models:
        for m in models:
            _add(m)
    else:
        # 台账里 alive=False 的、以及最久没探过的，插到队首附近优先复探：
        # 死模型不该因为"排在 known_models 第 N 位"就永远轮不到。
        try:
            ms = (model_health() or {}).get("models") or {}
        except Exception:
            ms = {}
        stale = sorted(
            [(k, v if isinstance(v, dict) else {}) for k, v in ms.items()],
            key=lambda kv: (0 if kv[1].get("alive") is False else 1,
                            kv[1].get("at") or 0))
        for k, v in stale:
            m = _add(k)
            if m and v.get("alive") is False:
                must.add(_norm_model(m))     # 判死的必须复探，不能因为名额被砍
        for m in (c.get("known_models") or []):
            _add(m)
        _add(c.get("default_model"))
        for m in (c.get("fallback_models") or []):
            _add(m)
        _add("kimi-k3.1-pro")
        _add("kimi-k3-2")
    if limit and limit > 0 and len(cands) > limit:
        keep = [m for m in cands if _norm_model(m) in must]
        rest = [m for m in cands if _norm_model(m) not in must]
        cands = (keep + rest)[:max(int(limit), len(keep))]

    results = _probe_series(cands, must)
    now = int(time.time())
    def _apply(d):
        for r in results:
            d["models"][_norm_model(r["model"])] = {
                "alive": r["alive"], "code": r["code"], "http": r["http"],
                "msg": (r["msg"] or "")[:200], "at": r["at"], "ms": r["ms"],
                "source": "probe"}
        d["checked_at"] = now
        d["reason"] = reason
        d["current"] = cur
        d["relay"] = _relay_base()
        return True

    _mh_update(_apply)

    cur_res = next((r for r in results if r["model"] == cur), None)
    cur_alive = cur_res["alive"] if cur_res else None
    switched = ""
    if allow_switch and cur_alive is False:
        dflt = str(c.get("default_model") or "").strip()
        alive = [r["model"] for r in results if r["alive"] is True]
        pick = dflt if dflt in alive else (alive[0] if alive else "")
        if pick and pick != cur:
            set_active_model(pick)
            switched = pick
            log("模型自检：%s 已下线，自动回退到 %s（reason=%s）" % (cur, pick, reason))
        elif not pick:
            log("模型自检：%s 已下线，但没探到任何可用模型（reason=%s），保持不动" % (cur, reason))
    elif cur_res:
        log("模型自检：当前模型 %s %s（reason=%s，%dms）"
            % (cur, {True: "存活", False: "已下线", None: "状态未知"}.get(cur_alive, "?"),
               reason, cur_res["ms"]))
    return {"checked_at": now, "current": cur, "current_alive": cur_alive,
            "switched_to": switched, "results": results}


# ------------------------------------------------------------------ 自检

# ---------------------------------------------------------------- 实时余额（官方接口）
CREDIT_PATH = "/v2/billing/meter/get-user-resource"
CREDIT_LIVE_FILE = os.path.join(DATA, "credit-live-cache.json")
CREDIT_LIVE_TTL = 60


def credit_endpoints(token):
    """余额接口地址：优先用 token 自带签发域，回落到配置域。"""
    c = cfg()
    host = _jwt_iss_origin(token)
    hosts = [host] if host in ISSUER_HOSTS else [str(c["api_host"]).rstrip("/")]
    if host not in ISSUER_HOSTS:
        for h in ("https://www.codebuddy.cn", "https://www.workbuddy.cn"):
            if h not in hosts:
                hosts.append(h)
    return [h + CREDIT_PATH for h in hosts]


def _credit_data(payload):
    """下钻到真正装 Accounts 的那层：data.Response.Data。"""
    d = (payload or {}).get("data") or payload or {}
    for _ in range(4):
        if not isinstance(d, dict):
            return {}
        if d.get("Accounts") or d.get("accounts"):
            return d
        nxt = None
        for k in ("Response", "Data", "data"):
            if isinstance(d.get(k), dict):
                nxt = d[k]
                break
        if nxt is None:
            return d
        d = nxt
    return d if isinstance(d, dict) else {}


def parse_credits(payload):
    """解析 get-user-resource 响应，返回剩余额度合计（各资源包精确余量求和）。"""
    data = _credit_data(payload)
    accs = data.get("Accounts") or data.get("accounts") or []
    total = 0.0
    hit = False
    unlimited = False
    for a in accs:
        if not isinstance(a, dict):
            continue
        if a.get("IsUnlimited") or a.get("isUnlimited"):
            unlimited = True
        for k in ("CycleCapacityRemainPrecise", "CycleCapacityRemain",
                  "cycleCapacityRemainPrecise", "cycleCapacityRemain"):
            v = a.get(k)
            if v in (None, ""):
                continue
            try:
                total += float(v)
                hit = True
            except Exception:
                continue
            break
    if unlimited and not hit:
        return None
    return round(total, 2) if hit else None


# ================================================================ 积分有效期（0.6.0）
# 口径对齐外部切号服务 scripts/credit-segments.js：一个账号下可能挂着多个资源包，
# 每包的余量 / 总额 / 到期时间各自独立。过期时间取候选字段里"最早的非空值"——
# 月度基础包同时有扣费有效期（DeductionEndTime）和计费周期结束（CycleEndTime），
# 积分只在两者交集内可用，取最早才不会被月底清零坑到。

SEG_REMAIN_KEYS = (
    "SlicePeriodCapacityRemainPrecise", "SlicePeriodCapacityRemain",
    "CycleCapacityRemainPrecise", "CycleCapacityRemain",
    "CapacityRemainPrecise", "CapacityRemain",
    "RemainPrecise", "Remain", "Remaining", "Balance",
)
SEG_TOTAL_KEYS = (
    "SlicePeriodCapacitySizePrecise", "SlicePeriodCapacitySize",
    "CycleCapacitySizePrecise", "CycleCapacitySize",
    "CycleCapacityPrecise", "CycleCapacity",
    "CapacityPrecise", "Capacity",
    "TotalCapacityPrecise", "TotalCapacity", "PackageCapacity", "Quota", "Amount",
)
SEG_EXPIRY_KEYS = (
    "DeductionEndTime", "ExpiredTime", "SlicePeriodEndTime", "PackageEndTime",
    "EndTime", "CycleEndTime", "ExpireTime", "ExpirationTime",
    "ValidEndTime", "ValidPeriodEndTime", "EndAt", "ExpireAt",
)
SEG_CODE_KEYS = (
    "PackageCode", "packageCode", "PackageName", "packageName",
    "ResourceID", "resourceId", "ResourceCode", "ProductCode",
    "SlicePeriodID", "slicePeriodId",
)


def parse_timestamp(v):
    """把后端各种形态的时间戳统一成毫秒。数字按秒/毫秒自适应，字符串按本地时间解析。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        n = float(v)
        if n <= 0:
            return None
        return int(n * 1000) if n < 1e12 else int(n)
    s = str(v).strip()
    if not s or s.lower() in ("0", "-", "null", "none", "nan"):
        return None
    if s.replace(".", "", 1).isdigit():
        try:
            n = float(s)
        except Exception:
            return None
        if n <= 0:
            return None
        return int(n * 1000) if n < 1e12 else int(n)
    t = s.replace("/", "-").strip()
    if "T" in t:
        base = t.split("+")[0].rstrip("Z").split(".")[0]
        fmts = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M")
    else:
        base = t
        fmts = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d")
    for f in fmts:
        try:
            return int(time.mktime(time.strptime(base, f)) * 1000)
        except Exception:
            continue
    return None


def _first_number(item, keys):
    for k in keys:
        v = item.get(k) if isinstance(item, dict) else None
        if v in (None, "", "-"):
            continue
        try:
            return float(v)
        except Exception:
            continue
    return None


def _first_text(item, keys):
    for k in keys:
        v = item.get(k) if isinstance(item, dict) else None
        if v in (None, "", "-"):
            continue
        return str(v)
    return ""


def _earliest_timestamp(item, keys):
    best = None
    for k in keys:
        ts = parse_timestamp((item or {}).get(k))
        if ts is None:
            continue
        if best is None or ts < best:
            best = ts
    return best


def _credit_accounts(payload):
    data = _credit_data(payload)
    accs = data.get("Accounts") or data.get("accounts") or []
    return accs if isinstance(accs, list) else []


def _credit_unlimited(payload):
    for a in _credit_accounts(payload):
        if isinstance(a, dict) and (a.get("IsUnlimited") or a.get("isUnlimited")):
            return True
    return False


def _credit_bodies():
    """余额查询的请求体候选：先资源明细体，再空体兜底。"""
    out = []
    try:
        if cfg().get("credit_segment_body", True):
            now = time.localtime()
            end = time.localtime(time.time() + 101 * 365 * 86400)
            body = {
                "PageNumber": 1,
                "PageSize": 100,
                "ProductCode": "p_tcaca",
                "Status": [0, 3],
                "PackageEndTimeRangeBegin": time.strftime("%Y-%m-%d %H:%M:%S", now),
                "PackageEndTimeRangeEnd": time.strftime("%Y-%m-%d %H:%M:%S", end),
            }
            out.append(json.dumps(body).encode("utf-8"))
    except Exception:
        pass
    out.append(b"{}")
    return out


def extract_credit_segments(accounts, source="meter"):
    """把一个账号下的资源包展开成积分段：每段带余量、总额、到期毫秒。"""
    out = []
    for acc in accounts or []:
        if not isinstance(acc, dict):
            continue
        details = acc.get("SlicePeriodUsageDetails") or acc.get("slicePeriodUsageDetails") or []
        items = []
        if isinstance(details, list) and details:
            for d in details:
                if isinstance(d, dict):
                    merged = dict(acc)
                    merged.update(d)
                    items.append(merged)
        else:
            items.append(acc)
        for it in items:
            remain = _first_number(it, SEG_REMAIN_KEYS)
            if remain is None or remain <= 0:
                continue
            total = _first_number(it, SEG_TOTAL_KEYS)
            out.append({
                "remaining": round(float(remain), 2),
                "total": round(float(total), 2) if total is not None else None,
                "expiresAt": _earliest_timestamp(it, SEG_EXPIRY_KEYS),
                "source": source,
                "packageCode": _first_text(it, SEG_CODE_KEYS),
            })
    return out


def sort_credit_segments(segments):
    """按到期时间升序，到期时间未知的排最后（这种段无法判断新旧，只能垫底）。"""
    segs = [s for s in (segments or []) if isinstance(s, dict)]
    return sorted(segs, key=lambda s: (
        1 if s.get("expiresAt") is None else 0,
        s.get("expiresAt") or 0,
        -(s.get("remaining") or 0)))


def merge_credit_segments(segments):
    """同包同到期时间的多行合并成一行，避免面板上同一天到期被拆成七八段。"""
    buckets = {}
    order = []
    for s in sort_credit_segments(segments):
        key = (s.get("packageCode") or s.get("source") or "", s.get("expiresAt"))
        if key not in buckets:
            buckets[key] = {"remaining": 0.0, "total": 0.0, "hasTotal": False,
                            "expiresAt": s.get("expiresAt"),
                            "source": s.get("source") or "",
                            "packageCode": s.get("packageCode") or ""}
            order.append(key)
        b = buckets[key]
        b["remaining"] = round(b["remaining"] + float(s.get("remaining") or 0), 2)
        if s.get("total") is not None:
            b["total"] = round(b["total"] + float(s.get("total") or 0), 2)
            b["hasTotal"] = True
    out = []
    for k in order:
        b = buckets[k]
        if not b["hasTotal"]:
            b["total"] = None
        b.pop("hasTotal", None)
        if b["remaining"] > 0:
            out.append(b)
    return sort_credit_segments(out)


def nearest_expiry(segments):
    """最近一次会有积分蒸发的时刻（毫秒）；全是无限期/未知则返回 None。"""
    best = None
    for s in segments or []:
        ts = s.get("expiresAt") if isinstance(s, dict) else None
        if ts is None:
            continue
        if (s.get("remaining") or 0) <= 0:
            continue
        if best is None or ts < best:
            best = ts
    return best


def credit_expiry_days(expires_at, now_ms=None):
    """距到期还有几天（浮点，可为负）；未知返回 None。"""
    if not expires_at:
        return None
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    return (int(expires_at) - now_ms) / 86400000.0


def summarize_credit_days(entries, now_ms=None):
    """把一批账号的积分段按剩余天数分桶：{已到期, 24小时内, 7天内, 30天内, 更久, 未知}。

    entries 可以是 fetch_credits_many() 的返回值（uid -> {segments,...}），
    也可以是 [{segments:[...]}, ...] 这样的列表。
    """
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    buckets = {"expired": 0.0, "h24": 0.0, "d7": 0.0, "d30": 0.0, "later": 0.0, "unknown": 0.0}
    rows = entries.values() if isinstance(entries, dict) else (entries or [])
    for ent in rows:
        if not isinstance(ent, dict):
            continue
        segs = ent.get("segments") or []
        if not segs:
            continue
        for s in segs:
            try:
                rem = float(s.get("remaining") or 0)
            except Exception:
                continue
            if rem <= 0:
                continue
            days = credit_expiry_days(s.get("expiresAt"), now_ms)
            if days is None:
                buckets["unknown"] += rem
            elif days <= 0:
                buckets["expired"] += rem
            elif days <= 1:
                buckets["h24"] += rem
            elif days <= 7:
                buckets["d7"] += rem
            elif days <= 30:
                buckets["d30"] += rem
            else:
                buckets["later"] += rem
    return {k: round(v, 2) for k, v in buckets.items()}


def load_credit_live():
    try:
        with open(CREDIT_LIVE_FILE, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def save_credit_live(d):
    ensure_dirs()
    _atomic_write(CREDIT_LIVE_FILE, json.dumps(d, ensure_ascii=False, indent=2).encode("utf-8"))


# ---------------------------------------------------------------- 账号侧弹性层
# 0.8.20：实测「缓存过期 + 账号被上游判死」时一次手动刷新最长 121 秒。
# 根因是 fetch_credits 里 endpoint × body 两层循环各 20 秒超时，一个死号能连撞好几次，
# 4 个死号再并发也顶不住；面板 tk 主线程等着，表现出来就是点了刷新没反应。
# 这一层做三件事：每个「账号 × 接口」一个熔断器、给整批取数一个超时预算、网络类失败立刻停手。
# 原则：宁可给旧数据并标 stale，也不让刷新没有上限。
CIRCUIT_FILE = os.path.join(DATA, "circuit.json")
_CB = {}
_CB_LOCK = threading.Lock()
_CB_SAVE_AT = {"at": 0.0}
CB_CREDIT = "credit"
CB_BUDDY = "buddy"
# 最近一次批量取数的统计（给 /health 用，不掺进返回值，免得当账号遍历）
LAST_FETCH_META = {}


def cb_cfg():
    """熔断与预算参数，全部可在 config.json 覆盖。"""
    c = cfg()

    def _f(k, d):
        try:
            v = c.get(k)
            return float(v) if v is not None else float(d)
        except Exception:
            return float(d)

    return {
        "threshold": max(1, int(_f("cb_fail_threshold", 3))),
        "open_sec": max(5.0, _f("cb_open_sec", 45)),
        "open_max_sec": max(30.0, _f("cb_open_max_sec", 900)),
        "jitter": max(0.0, min(0.5, _f("cb_jitter", 0.2))),
        "budget": max(3.0, _f("refresh_budget_sec", 25)),
        "probe_hold_sec": max(1.0, _f("cb_probe_hold_sec", 60)),
        # 0.8.22：401/403 是「凭证/权限不可用」，重试没有任何意义（业界共识：
        # 认证类错误不重试，直接停手换凭证）。给它一个远长于普通退避的静默期，
        # 既省掉无意义的连续撞墙，也避免对上游形成"死号反复打"的异常指纹。
        "auth_sec": max(60.0, _f("cb_auth_sec", 1800)),
        # 单号单轮最多可占用的时间份额，防止一个慢号吃光整批预算
        "per_account_sec": max(3.0, _f("cb_per_account_sec", 6)),
        # 单次 HTTP 请求超时上限（实测正常响应 0.03~0.04s，没必要等 20s）
        "req_timeout": max(3.0, _f("cb_req_timeout", 8)),
        # 0.8.29 R3：429 限流走「固定短冷却」，不参与指数退避。
        # 原实现把 429 当普通失败累加，凑满阈值才开闸，一开就从 45s 起步——
        # 明明 5 秒就恢复的事，白等 45 秒。限流不等于账号坏了，故不累加 streak。
        "rate_sec": max(1.0, _f("cb_rate_sec", 5)),
        # 0.8.29 R3：失败率维度。连续失败 3 次看不出「30 次里败 16 次」这种烂到底的号，
        # 补一个滑动窗口失败率，超阈值立刻开闸（借 litellm 的判据）。
        "win_n": max(5, int(_f("cb_rate_window", 20))),
        "win_min": max(3, int(_f("cb_rate_window_min", 10))),
        "win_ratio": max(0.1, min(1.0, _f("cb_rate_trigger", 0.5))),
    }


def _cb_key(uid, key):
    return "%s|%s" % (str(uid or "")[:8], key)


def _cb_load():
    if _CB:
        return
    try:
        with open(CIRCUIT_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            _CB.update(d)
    except Exception:
        pass


def _cb_save(force=False):
    """节流落盘，最多 5 秒写一次，失败只当没写，绝不影响取数。"""
    now = time.time()
    if not force and (now - float(_CB_SAVE_AT.get("at") or 0)) < 5.0:
        return
    _CB_SAVE_AT["at"] = now
    try:
        with _CB_LOCK:
            if len(_CB) > 200:
                items = sorted(_CB.items(),
                               key=lambda kv: float((kv[1] or {}).get("last_fail_at") or 0),
                               reverse=True)[:200]
                _CB.clear()
                _CB.update(dict(items))
            payload = json.dumps(_CB, ensure_ascii=False, indent=1).encode("utf-8")
        _atomic_write(CIRCUIT_FILE, payload)
    except Exception:
        pass


def cb_state(uid, key=CB_CREDIT):
    """只读：某账号某接口的熔断状态（open 到期就显示 half_open，等探针）。"""
    _cb_load()
    k = _cb_key(uid, key)
    ent = dict(_CB.get(k) or {})
    now = time.time()
    state = ent.get("state") or "closed"
    open_until = float(ent.get("open_until") or 0)
    if state == "open" and now >= open_until:
        state = "half_open"
    return {
        "uid": str(uid or ""),
        "key": key,
        "state": state,
        "fail_streak": int(ent.get("fail_streak") or 0),
        "opens": int(ent.get("opens") or 0),
        "open_until": open_until,
        "open_for_sec": max(0, int(open_until - now)) if state == "open" else 0,
        "last_err": str(ent.get("last_err") or "")[:120],
        "last_ok_at": float(ent.get("last_ok_at") or 0),
        "last_fail_at": float(ent.get("last_fail_at") or 0),
        # 0.8.29 R3：让面板能区分「429 短冷却 / 凭证静默 / 退避」三类开闸原因
        "open_kind": str(ent.get("open_kind") or ""),
        "last_code": int(ent.get("last_code") or 0),
        "rate_hits": int(ent.get("rate_hits") or 0),
        "fail_rate": _cb_fail_rate(ent),
        # 0.8.29 R7：最近一次「被误判成凭证问题」的时钟漂移时间，面板要看得出
        "clock_fault_at": float(ent.get("clock_fault_at") or 0),
        "fatal_at": float(ent.get("fatal_at") or 0),
    }


def _cb_fail_rate(ent):
    """滑动窗口失败率（0~1）。样本不足返回 -1，表示"还看不出"。"""
    win = list((ent or {}).get("win") or [])
    if not win:
        return -1.0
    return round(1.0 - float(sum(win)) / len(win), 3)


def cb_allow(uid, key=CB_CREDIT, probe=False):
    """这一枪能不能打。返回 (ok, why)。probe=True 表示半开时可以放一个探针出去。

    注意 half_open 也必须受探针占位约束：否则 open 到期后所有并发线程会同时冲上去，
    等于「熔断失效 + 惊群」，比不熔断更糟糕。
    """
    _cb_load()
    k = _cb_key(uid, key)
    c = cb_cfg()
    now = time.time()
    with _CB_LOCK:
        ent = dict(_CB.get(k) or {})
    state = ent.get("state") or "closed"
    if state == "closed":
        return True, "closed"
    open_until = float(ent.get("open_until") or 0)
    if state == "open" and now < open_until:
        return False, "熔断中，还有 %.0fs" % (open_until - now)
    # 已到期，或本来就处于 half_open：允许试探，但同一时刻只放一个探针
    hold = float(ent.get("probe_at") or 0)
    if hold and (now - hold) < c["probe_hold_sec"]:
        if probe:
            return False, "半开探针还在路上"
        return True, "half_open"
    with _CB_LOCK:
        e = dict(_CB.get(k) or {})
        e["probe_at"] = now
        e["state"] = "half_open"
        _CB[k] = e
    _cb_save()
    return True, "half_open"


def cb_report(uid, key=CB_CREDIT, ok=False, err="", fatal=False, code=0, clock_ok=True):
    """把一次真实请求结果记进熔断器。按错误类型分档冷却（0.8.29 R3）。

    分档依据是「这个错误反映的是什么」：
      - 429 限流：上游只是让你慢点，几秒就恢复 → 固定短冷却 cb_rate_sec(5s)，
        且不计入 fail_streak（账号没坏，别把好号打进冷宫）。
      - 401/403：凭证/权限废了，重试纯属撞墙 → 立刻开闸 + cb_auth_sec(1800s) 长静默。
      - 5xx/网络/未知：真·不稳定 → 走原有指数退避 + 抖动，累加 streak。
      - 滑动窗口失败率 >= cb_rate_trigger(50%)：连续失败 3 次看不出的"烂号"由这一维兜住，
        样本够了就按退避档开闸。
    指数退避（open_sec 翻倍到 open_max_sec）+ 抖动的优势必须保留，不能退回固定冷却。
    """
    _cb_load()
    k = _cb_key(uid, key)
    c = cb_cfg()
    now = time.time()
    opened = False
    kind = ""
    with _CB_LOCK:
        ent = dict(_CB.get(k) or {})
        # 滑动窗口：1=成功 0=失败，只留最近 win_n 个
        win = list(ent.get("win") or [])
        win.append(1 if ok else 0)
        if len(win) > c["win_n"]:
            win = win[-c["win_n"]:]
        ent["win"] = win
        if code:
            ent["last_code"] = int(code)

        def _open_with_backoff(tag):
            """走指数退避 + 抖动开闸，返回实际冷却秒数。"""
            opens = int(ent.get("opens") or 0) + 1
            base = min(c["open_max_sec"], c["open_sec"] * (2 ** min(opens - 1, 6)))
            h = int(hashlib.sha1(("%s%d" % (k, opens)).encode("utf-8")).hexdigest()[:8], 16)
            jit = 1.0 + ((h % 1000) / 500.0 - 1.0) * c["jitter"]
            ent["state"] = "open"
            ent["opens"] = opens
            ent["open_until"] = now + max(5.0, base * jit)
            ent["probe_at"] = 0.0
            ent["open_kind"] = tag
            return max(0.0, float(ent["open_until"]) - now)

        if ok:
            ent.update({"state": "closed", "fail_streak": 0, "open_until": 0.0,
                        "last_ok_at": now, "probe_at": 0.0, "last_err": "",
                        "open_kind": ""})
        else:
            is_rate = int(code or 0) == 429 or ("429" in (str(err) or ""))
            is_auth = bool(fatal) or int(code or 0) in (401, 403)
            # R7：时钟漂移造成的伪 401 —— 号是好的，是本机时间歪了。
            # 这种情况绝不能按 auth 长静默处理，否则改一下系统时间就把所有号全国禁闭。
            if is_auth and not bool(clock_ok):
                is_auth = False
                ent["clock_fault_at"] = now
            ent["last_fail_at"] = now
            ent["last_err"] = str(err or "")[:120]
            if is_rate:
                # 短冷却：不改 fail_streak、不加 opens（限流不是坏号，别污染退避曲线）
                ent["state"] = "open"
                ent["open_until"] = now + c["rate_sec"]
                ent["probe_at"] = 0.0
                ent["open_kind"] = "rate429"
                ent["rate_hits"] = int(ent.get("rate_hits") or 0) + 1
                opened = True
                kind = "rate429"
            elif is_auth:
                opens = int(ent.get("opens") or 0) + 1
                ent["state"] = "open"
                ent["opens"] = opens
                ent["open_until"] = now + c["auth_sec"]
                ent["probe_at"] = 0.0
                ent["fatal_at"] = now
                ent["open_kind"] = "auth"
                opened = True
                kind = "auth"
            else:
                streak = int(ent.get("fail_streak") or 0) + 1
                ent["fail_streak"] = streak
                if streak >= c["threshold"]:
                    _open_with_backoff("streak")
                    opened = True
                    kind = "streak"
                else:
                    ent["state"] = ent.get("state") or "closed"
                    # 失败率维度：样本够且失败率超线，不等连续计数，直接开闸
                    n = len(win)
                    fails = n - sum(win)
                    if n >= c["win_min"] and (float(fails) / n) >= c["win_ratio"]:
                        _open_with_backoff("failrate")
                        opened = True
                        kind = "failrate"
        _CB[k] = ent
    if opened:
        try:
            reason = {"rate429": "429 限流，短冷却",
                      "auth": "凭证类硬失败(%s)" % (err or code or "401/403"),
                      "streak": "连续失败 %d 次" % int(ent.get("fail_streak") or 0),
                      "failrate": "滑动窗口失败率 %.0f%%（%d 次样本）" % (
                          100.0 * (len(ent.get("win") or []) - sum(ent.get("win") or [])) /
                          max(1, len(ent.get("win") or [])), len(ent.get("win") or []))
                      }.get(kind, kind)
            log("[cb] %s/%s %s，冷却 %.1fs（第 %d 次开闸）：%s"
                % (str(uid or "")[:8], key, reason,
                   max(0.0, float(ent.get("open_until") or 0) - now),
                   int(ent.get("opens") or 0), str(err or "")[:80]))
        except Exception:
            pass
    _cb_save(force=True)
    return dict(ent)
def cb_reset(uid="", key=""):
    """手动复位熔断（运维用）：uid 为空则全清。"""
    _cb_load()
    n = 0
    with _CB_LOCK:
        if not uid:
            n = len(_CB)
            _CB.clear()
        else:
            for kk in list(_CB.keys()):
                if kk.startswith(str(uid or "")[:8] + "|") and (not key or kk.endswith("|" + key)):
                    _CB.pop(kk, None)
                    n += 1
    _cb_save(force=True)
    return n


def cb_snapshot():
    """只读汇总：/health 与面板都用这个。"""
    _cb_load()
    out = {"open": [], "half_open": [], "closed_count": 0, "stale": False}
    with _CB_LOCK:
        items = list(_CB.items())
    for k, ent in items:
        if not isinstance(ent, dict):
            continue
        uid, _sep, key = k.partition("|")
        st = cb_state(uid, key)
        if st["state"] == "open":
            out["open"].append({"uid": uid, "key": key, "for_sec": st["open_for_sec"],
                                "err": st["last_err"]})
        elif st["state"] == "half_open":
            out["half_open"].append({"uid": uid, "key": key, "err": st["last_err"]})
        else:
            out["closed_count"] += 1
    out["open_count"] = len(out["open"])
    out["budget_sec"] = cb_cfg()["budget"]
    return out


# ============================================================== 故障九分类（R6）
# 以前所有失败都只是「错了」：日志里一句 msg，台账一个 invalid/limited。
# 结果就是排障全靠人肉翻日志，也分不清「该切号」「该等」「该改本机时间」「该换模型」。
# 这里把失败归成 9 类，每类给一个固定自愈动作，落一份 24 小时分布给面板看。
FAULTS_FILE = os.path.join(DATA, "faults.json")
_FAULTS_LOCK = threading.Lock()
FAULT_KEEP = 4000

FAULT_KINDS = {
    "quota":      ("额度耗尽", "换号", "号上没额度了，交给守护换下一个号"),
    "rate":       ("限流 429", "短冷却后重试", "上游只是让你慢点，短冷却、不封号"),
    "auth":       ("凭证失效", "长静默 + 刷新凭证", "401/403，先刷 token，再不行就把号静默一段时间"),
    "clock":      ("时钟漂移伪 401", "校准本机时钟", "本机时间和上游差太多，按伪 401 处理，不要封好号"),
    "model_gone": ("模型已下线", "跳过该模型", "11102/404，模型级问题，换模型别换号"),
    "network":    ("网络不可达", "换域名重试", "连不上上游，重试备用域名"),
    "upstream5xx": ("上游 5xx", "指数退避", "上游自己炸了，退避重试，别当账号问题"),
    "timeout":    ("超时", "退避 + 降级", "上游拖时间，退避重试，必要时降级模型"),
    "client":     ("客户端请求错误", "直接回给调用方", "请求本身有问题，重试多少次都一样"),
}

# 自愈动作用字符串表达，调用方按自己的位置决定怎么执行（server 里就是冷却/熔断/换模型）
FAULT_ACTIONS = {
    "quota": "switch_account",
    "rate": "cooldown_short",
    "auth": "silence_long",
    "clock": "resync_clock",
    "model_gone": "skip_model",
    "network": "retry_host",
    "upstream5xx": "backoff",
    "timeout": "backoff",
    "client": "pass_through",
}


def classify_fault(code=0, http=0, message="", clock_ok=True):
    """把一次失败归成 9 类之一，返回 (kind, 中文名, 自愈动作)。

    顺序有讲究：先看 401 是不是时钟歪了（假 401 不能按凭证问题封号），
    再看额度/限流，最后才看状态码区间。
    """
    msg = str(message or "")
    m = msg.lower()
    try:
        code = int(code or 0)
    except Exception:
        code = 0
    try:
        http = int(http or 0)
    except Exception:
        http = 0
    if http in (401, 403) or code in (401, 403):
        kind = "auth" if clock_ok else "clock"
    elif http == 429 or code == 429 or "too many requests" in m:
        # 额度真耗尽也会是 429，但带 reset/额度字样，优先归额度
        if "额度" in msg or "quota" in m or "insufficient" in m or "balance" in m:
            kind = "quota"
        else:
            kind = "rate"
    elif code == 6004 or "额度" in msg or "quota" in m:
        kind = "quota"
    elif code == 11102 or http == 404 or "model" in m and ("not found" in m or "不存在" in msg):
        kind = "model_gone"
    elif "timeout" in m or "timed out" in m or "超时" in msg:
        kind = "timeout"
    elif ("connect" in m or "connection" in m or "域名" in msg or "不可达" in msg
          or "unreachable" in m or http == 502):
        # 连不上上游（含 502 网关挂）：该试别的出口，不是上游算错
        kind = "network"
    elif http >= 500:
        kind = "upstream5xx"
    elif 400 <= http < 500:
        kind = "client"
    else:
        # 没有状态码的未知错误，一律按网络层处理（最保守：重试而不是封号）
        kind = "network"
    name, act_desc, note = FAULT_KINDS.get(kind, FAULT_KINDS["network"])
    return {"kind": kind, "name": name, "action": FAULT_ACTIONS.get(kind, "retry_host"),
            "text": act_desc, "why": note}


def _faults_load():
    try:
        with open(FAULTS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("rows"), list):
            return d
    except Exception:
        pass
    return {"rows": []}


def note_fault(kind, uid="", model="", code=0, http=0, msg=""):
    """记一次故障（轻量，环形只留最近 FAULT_KEEP 条）。失败不影响主流程。"""
    try:
        row = {"t": int(time.time()), "k": str(kind or ""), "uid": str(uid or "")[:40],
               "model": str(model or "")[:60], "code": str(code or "")[:16],
               "http": int(http or 0), "msg": str(msg or "")[:160]}
        with _FAULTS_LOCK:
            d = _faults_load()
            rows = d.get("rows") or []
            rows.append(row)
            if len(rows) > FAULT_KEEP:
                rows = rows[-FAULT_KEEP:]
            d["rows"] = rows
            _atomic_write(FAULTS_FILE, json.dumps(d, ensure_ascii=False).encode("utf-8"))
        return row
    except Exception:
        return None


def fault_stats(hours=24, limit_kinds=9):
    """最近 N 小时故障分布，面板/health 用。返回按次数倒序的列表 + 总计。"""
    try:
        hours = max(1, int(hours or 24))
    except Exception:
        hours = 24
    since = int(time.time()) - hours * 3600
    d = _faults_load()
    cnt, last, per_model, per_uid = {}, {}, {}, {}
    total = 0
    for r in (d.get("rows") or []):
        try:
            if int(r.get("t") or 0) < since:
                continue
        except Exception:
            continue
        k = str(r.get("k") or "network")
        cnt[k] = cnt.get(k, 0) + 1
        last[k] = max(last.get(k, 0), int(r.get("t") or 0))
        if r.get("model"):
            per_model[r["model"]] = per_model.get(r["model"], 0) + 1
        if r.get("uid"):
            per_uid[r["uid"]] = per_uid.get(r["uid"], 0) + 1
        total += 1
    rows = []
    for k, n in sorted(cnt.items(), key=lambda x: -x[1]):
        meta = FAULT_KINDS.get(k, ("未知", "重试", ""))
        rows.append({"kind": k, "name": meta[0], "count": n,
                     "share": round(100.0 * n / total, 1) if total else 0.0,
                     "action": FAULT_ACTIONS.get(k, "retry_host"),
                     "text": meta[1], "why": meta[2],
                     "last_at": time.strftime("%m-%d %H:%M:%S",
                                              time.localtime(last.get(k, 0)))})
    top_model = ""
    if per_model:
        top_model = sorted(per_model.items(), key=lambda x: -x[1])[0][0]
    top_uid = ""
    if per_uid:
        top_uid = sorted(per_uid.items(), key=lambda x: -x[1])[0][0]
    return {"hours": hours, "total": total, "rows": rows[:limit_kinds],
            "top_model": top_model, "top_uid": top_uid,
            "at": int(time.time())}


# ========================================================== 会话粘性绑定表（R5）
# 以前每个请求各自选号：同一个对话第 1 轮落在 A 号、第 2 轮可能落在 B 号。
# 上游按凭证做上下文归属，来回跳会掉缓存、拖慢首字、偶发「上下文丢失」。
# 这里给 session_id 绑一个 uid，同一会话在 TTL 内固定用这个号的凭证直连；
# 该号真挂了（额度耗尽/被熔断）才 repin 到别的号，并留迁移记录。
SESS_FILE = os.path.join(DATA, "sessions.json")
_SESS_LOCK = threading.Lock()
SESS_KEEP = 500


def sess_cfg():
    """会话粘性配置。session_sticky=0 可一键关掉，回到「每次自由选号」。"""
    c = cfg() or {}

    def _f(k, d):
        try:
            return float(c.get(k, d))
        except Exception:
            return float(d)

    return {"on": str(c.get("session_sticky", "1")).strip() not in ("0", "false", "off", ""),
            "ttl": max(60, int(_f("session_ttl_sec", 3600))),
            "repin_on_failover": str(c.get("session_repin_on_failover", "1")).strip()
            not in ("0", "false", "off", "")}


def _sess_load():
    try:
        with open(SESS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("map"), dict):
            return d
    except Exception:
        pass
    return {"map": {}, "log": []}


def _sess_save(d):
    try:
        _atomic_write(SESS_FILE, json.dumps(d, ensure_ascii=False).encode("utf-8"))
    except Exception:
        pass


def _sess_prune(d, ttl=None):
    """顺手清掉过期绑定和超量老会话，避免 sessions.json 无限膨胀。"""
    now = time.time()
    ttl = ttl or sess_cfg()["ttl"]
    m = d.get("map") or {}
    dead = [k for k, v in m.items() if now - float((v or {}).get("at") or 0) > ttl * 2]
    for k in dead:
        m.pop(k, None)
    if len(m) > SESS_KEEP:
        for k in sorted(m, key=lambda x: float((m[x] or {}).get("at") or 0))[:len(m) - SESS_KEEP]:
            m.pop(k, None)
    d["map"] = m
    _moves = d.get("log") or []
    if len(_moves) > 200:
        d["log"] = _moves[-200:]
    return d


def session_pick(sid):
    """查这个会话该落在哪个号。返回 {"uid","hits","at","model"}；未绑定返回 None。"""
    sid = str(sid or "").strip()
    if not sid or not sess_cfg()["on"]:
        return None
    with _SESS_LOCK:
        d = _sess_prune(_sess_load())
        rec = (d.get("map") or {}).get(sid)
        if not isinstance(rec, dict):
            return None
        if time.time() - float(rec.get("at") or 0) > sess_cfg()["ttl"]:
            (d.get("map") or {}).pop(sid, None)
            _sess_save(d)
            return None
        rec = dict(rec)
    # 绑定的号还能用吗：熔断开着就别粘了，粘住等于陪它一起死
    uid = str(rec.get("uid") or "")
    if uid:
        try:
            ok, _st = cb_allow(uid, "relay")
            if not ok:
                return {"uid": uid, "blocked": True, "why": "熔断中", "rec": rec}
        except Exception:
            pass
    return {"uid": uid, "rec": rec, "blocked": False}


def session_bind(sid, uid, model="", reason="first"):
    """把会话绑到某个 uid。已有不同绑定时记一条迁移日志（谁从哪迁到哪）。"""
    sid = str(sid or "").strip()
    uid = str(uid or "").strip()
    if not sid or not uid or not sess_cfg()["on"]:
        return None
    now = time.time()
    with _SESS_LOCK:
        d = _sess_prune(_sess_load())
        m = d.get("map") or {}
        old = m.get(sid) if isinstance(m.get(sid), dict) else {}
        old_uid = str((old or {}).get("uid") or "")
        moved = bool(old_uid and old_uid != uid)
        if moved and not sess_cfg()["repin_on_failover"]:
            # 关掉改绑 = 会话钉死在这个号上。只刷新时间戳，不做迁移。
            # 注意这是「用户主动选的极端策略」，代价是那个号挂了这条会话就一直挂着错的号。
            rec = dict(old)
            rec["at"] = now
            rec["model"] = str((old or {}).get("model") or model or "")[:60]
            rec["reason"] = "hold_repin_off"
            m[sid] = rec
            d["map"] = m
            _sess_save(d)
            log("会话粘性：%s 拒绝从 %s 迁到 %s（session_repin_on_failover=0，保持原绑定）"
                % (sid[:12], old_uid[:8], uid[:8]))
            return rec
        m[sid] = {"uid": uid, "at": now, "model": str(model or "")[:60],
                  "hits": int((old or {}).get("hits") or 0) + 1,
                  "from": old_uid if moved else str((old or {}).get("from") or ""),
                  "reason": str(reason or "first")[:40]}
        d["map"] = m
        if moved:
            _mv = d.get("log") or []
            _mv.append({"t": int(now), "sid": sid[:24], "from": old_uid[:40],
                        "to": uid[:40], "reason": str(reason or "")[:40]})
            d["log"] = _mv[-200:]
        _sess_save(d)
    if moved:
        log("会话粘性：%s 从 %s 迁移到 %s（%s）"
            % (sid[:12], old_uid[:8], uid[:8], reason))
    return m.get(sid)


def session_touch(sid):
    """命中一次（只更新时间和计数，不换绑）。"""
    sid = str(sid or "").strip()
    if not sid or not sess_cfg()["on"]:
        return
    with _SESS_LOCK:
        d = _sess_prune(_sess_load())
        rec = (d.get("map") or {}).get(sid)
        if not isinstance(rec, dict):
            return
        rec["at"] = time.time()
        rec["hits"] = int(rec.get("hits") or 0) + 1
        (d.get("map") or {})[sid] = rec
        _sess_save(d)


def session_release(sid):
    """解绑（用户手动要它重新选号时用）。"""
    sid = str(sid or "").strip()
    if not sid:
        return False
    with _SESS_LOCK:
        d = _sess_load()
        had = (d.get("map") or {}).pop(sid, None)
        _sess_save(d)
    return bool(had)


def session_holders(uid=""):
    """某 uid 上还挂着多少活跃会话 —— 守护换号前看这个，避免把正在干活的号切走。"""
    ttl = sess_cfg()["ttl"]
    now = time.time()
    with _SESS_LOCK:
        d = _sess_load()
        items = list((d.get("map") or {}).items())
    n, sids = 0, []
    for sid, rec in items:
        if not isinstance(rec, dict):
            continue
        if now - float(rec.get("at") or 0) > ttl:
            continue
        if uid and str(rec.get("uid") or "") != str(uid):
            continue
        n += 1
        if len(sids) < 12:
            sids.append(sid[:16])
    return {"uid": uid, "count": n, "sids": sids}


def session_snapshot(limit=30):
    """面板/health 用：当前活跃绑定 + 最近迁移记录。"""
    ttl = sess_cfg()["ttl"]
    now = time.time()
    with _SESS_LOCK:
        d = _sess_load()
        items = list((d.get("map") or {}).items())
        moves = list(d.get("log") or [])[-20:][::-1]
    rows = []
    for sid, rec in items:
        if not isinstance(rec, dict):
            continue
        age = int(now - float(rec.get("at") or 0))
        if age > ttl:
            continue
        rows.append({"sid": sid, "uid": str(rec.get("uid") or ""),
                     "age_sec": age, "hits": int(rec.get("hits") or 0),
                     "model": rec.get("model") or "", "reason": rec.get("reason") or "",
                     "from": rec.get("from") or "",
                     "at": time.strftime("%m-%d %H:%M:%S",
                                         time.localtime(float(rec.get("at") or 0)))})
    rows.sort(key=lambda x: -x["hits"])
    return {"ttl": ttl, "on": sess_cfg()["on"], "count": len(rows),
            "rows": rows[:max(1, int(limit))],
            "moves": [{"t": time.strftime("%m-%d %H:%M:%S", time.localtime(float(m.get("t") or 0))),
                       "sid": m.get("sid") or "", "frm": (m.get("from") or "")[:8],
                       "to": (m.get("to") or "")[:8], "reason": m.get("reason") or ""}
                      for m in moves]}


def fetch_credits(uid, force=False, ttl=CREDIT_LIVE_TTL, save=True, deadline=0.0):
    """实时查单个账号余额。返回 {credits, at, from, err}；ttl 秒内复用缓存。

    deadline：整批取数的截止时刻（time.time() 口径）。到了就别再打了，直接把失败交上去，
    让上层用旧缓存兜底。0 表示不限。
    """
    now = int(time.time())
    store = load_credit_live()
    ent = dict(store.get(uid) or {})
    if ((not force) and ent.get("at") and (now - int(ent["at"])) < ttl
            and ent.get("credits") is not None and "segments" in ent):
        ent["from"] = "cache"
        return ent
    ok_allow, cb_why = cb_allow(uid, CB_CREDIT)
    if not ok_allow:
        ent.update({"from": "short_circuit", "err": cb_why, "open": True,
                    "short_circuit": cb_state(uid, CB_CREDIT)})
        return ent
    ok, tok, err = ensure_fresh_token(uid)
    if not ok or not tok:
        ent.update({"err": err or "无可用凭证", "from": "token"})
        return ent
    last = ""
    net_fail = False
    fatal = False
    _cfg = cb_cfg()
    for url in credit_endpoints(tok):
        if net_fail or fatal:
            break
        if deadline and time.time() >= deadline:
            last = last or "超出本次刷新时间预算"
            break
        # 单次请求超时也跟着预算收；0.8.22 起默认上限从 20s 压到 cb_req_timeout(8s)，
        # 因为实测正常响应 0.03~0.04s，等 20 秒纯属把预算送给死号。
        _to = float(_cfg.get("req_timeout") or 8.0)
        if deadline:
            _to = max(2.0, min(_to, deadline - time.time()))
        origin = "/".join(url.split("/")[:3])
        headers = {
            "accept": "application/json, text/plain, */*",
            "content-type": "application/json",
            "x-client-platform": "web",
            "origin": origin,
            "referer": origin + "/profile/plans-usage",
            "authorization": "Bearer " + tok,
            "x-user-id": str(uid or ""),
            "user-agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"),
        }
        # 0.6.0：先带资源明细查询体（能拿到每段积分和到期日），拿不到再回退空 body
        for raw_body in _credit_bodies():
            req = urllib.request.Request(url, data=raw_body, method="POST", headers=headers)
            try:
                with _OPENER.open(req, timeout=_to) as r:
                    body = r.read().decode("utf-8", "replace")
                    status = r.status
            except urllib.error.HTTPError as e:
                last = "HTTP %s" % e.code
                # 0.8.22：401/403 属凭证/权限硬失败，换 endpoint、换 body 都不会好，
                # 继续试只会给上游刷一串死号请求；立刻停手并进长静默。
                if int(getattr(e, "code", 0) or 0) in (401, 403):
                    fatal = True
                    break
                continue
            except Exception as e:
                # 连不上 / 超时 / TLS 被断，这类错换 endpoint 也没用，直接停手交给上层兜旧值
                last = "%s: %s" % (type(e).__name__, str(e)[:80])
                net_fail = True
                break
            try:
                o = json.loads(body or "{}")
            except Exception:
                last = "非 JSON 响应"
                continue
            if o.get("code") not in (0, 200, None):
                last = str(o.get("msg") or o.get("message") or ("code=%s" % o.get("code")))[:120]
                continue
            cr = parse_credits(o)
            segs = merge_credit_segments(extract_credit_segments(_credit_accounts(o), "meter"))
            unlimited = _credit_unlimited(o)
            if cr is None and not segs and not unlimited:
                last = "响应无额度字段"
                continue
            if cr is None and segs:
                cr = round(sum(s["remaining"] for s in segs), 2)
            # 0.6.0：有余额但拆不出积分段时（接口偶尔只回汇总项），补一段“其他积分”，
            # 有效期留空，面板显示“有效期未知”，对齐外部切号服务 daemon.js 的 other-credit 兜底。
            if segs and cr is not None:
                try:
                    segs_sum = round(sum(s["remaining"] for s in segs), 2)
                    if cr - segs_sum > 0.01:
                        segs = merge_credit_segments(segs + [{
                            "remaining": round(cr - segs_sum, 2), "total": round(cr - segs_sum, 2),
                            "expiresAt": None, "source": "other", "packageCode": ""}])
                except Exception:
                    pass
            elif (not segs) and cr is not None and not unlimited and cr > 0:
                segs = [{"remaining": round(float(cr), 2), "total": round(float(cr), 2),
                         "expiresAt": None, "source": "other", "packageCode": ""}]
            res = {"credits": cr, "at": now, "from": "live", "url": url, "err": "",
                   "segments": segs, "nearestExpiry": nearest_expiry(segs),
                   "unlimited": bool(unlimited)}
            store[uid] = dict(res)
            if save:
                try:
                    save_credit_live(store)
                except Exception:
                    pass
            cb_report(uid, CB_CREDIT, True)
            return dict(res)
    cb_report(uid, CB_CREDIT, False, last or "查询失败", fatal=fatal)
    ent.update({"from": "fail", "err": last or "查询失败", "stale": True})
    return ent


# ---------------------------------------------------------------- 凭证保活（固定周期）
KEEPALIVE_FILE = os.path.join(DATA, "keepalive-state.json")
KEEPALIVE_DAYS = 10


def _auth_times(uid):
    """读备份里的凭证时间：at=access 到期，rt=refresh 到期（毫秒）。"""
    out = {"at": 0, "rt": 0}
    try:
        plain = decrypt_tree(read_raw(backup_path(uid)))
        auth = dict(plain.get("auth") or {})
        out["at"] = _norm_ts(auth.get("expiresAt") or auth.get("expires_at")) or 0
        out["rt"] = _norm_ts(auth.get("refreshExpiresAt") or auth.get("refresh_expires_at")) or 0
    except Exception:
        pass
    return out


def fetch_credits_many(uids, force=False, ttl=CREDIT_LIVE_TTL, concurrency=None, budget=None):
    """批量取余额：一次读缓存、一次落盘，只有过期项才真正打接口。

    0.8.13：过期项改并发请求（credit_concurrency，默认 4）。
    实测单号 0.49s、9 号串行 5.28s（面板自动刷新慢的主因），3 并发 2.0s、6 并发 1.2s。
    并发只压缩等待时间，不改任何取数语义；并发期间子线程不落盘（save=False），
    由本函数最后统一写一次，避免多线程抢写同一个 credit-live.json 互相覆盖。

    0.8.20：整批加超时预算（refresh_budget_sec，默认 25s），熔断中的号直接跳过。
    死号再也不会把一次刷新拖成两分钟，最坏情况就是少几个号的实时值、其余照常。
    """
    global LAST_FETCH_META
    now = int(time.time())
    store = load_credit_live()
    out = {}
    todo = []
    for uid in uids:
        ent = dict(store.get(uid) or {})
        if (not force) and ent.get("at") and (now - int(ent["at"])) < ttl \
                and ent.get("credits") is not None:
            ent["from"] = "cache"
            out[uid] = ent
            continue
        todo.append(uid)
    if not todo:
        return out

    _b = float(budget if budget is not None else cb_cfg()["budget"])
    deadline = time.time() + _b
    ready = []
    blocked = []
    for uid in todo:
        okk, why = cb_allow(uid, CB_CREDIT, probe=True)
        if okk:
            ready.append(uid)
        else:
            blocked.append(uid)
            ent = dict(store.get(uid) or {})
            ent.update({"from": "short_circuit", "err": why, "open": True, "stale": True})
            out[uid] = ent
    todo = ready
    _t0 = time.time()
    if not todo:
        LAST_FETCH_META = {"at": int(time.time()), "budget_sec": _b, "took_sec": 0.0,
                           "short_circuit": blocked, "asked": len(uids)}
        return out

    _per = float(cb_cfg().get("per_account_sec") or 6)
    # 0.8.22：公平份额。并发时每个账号只拿 2 倍单号份额当自己的硬截止，
    # 一个慢号最多吃掉 12 秒，剩下的预算留给别的号，而不是被它一个人吃掉 25 秒。
    _fair = max(4.0, _per * 2)

    def _one_credit(u, cap=None):
        try:
            _d = min(deadline, time.time() + cap) if cap else deadline
            return u, fetch_credits(u, force=True, ttl=0, save=False, deadline=_d)
        except Exception as e:
            return u, {"uid": u, "from": "fail",
                       "err": "%s: %s" % (type(e).__name__, str(e)[:80])}

    n = int(concurrency or cfg().get("credit_concurrency") or 8)
    n = max(1, min(n, len(todo)))
    if n <= 1:
        res = [_one_credit(u) for u in todo]
    else:
        try:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            ex = ThreadPoolExecutor(max_workers=n)
            done = {}
            try:
                futs = {ex.submit(_one_credit, u, _fair): u for u in todo}
                try:
                    for f in as_completed(list(futs.keys()),
                                          timeout=max(1.0, deadline - time.time())):
                        u = futs[f]
                        try:
                            # f.result() 是 (uid, payload)，这里只留 payload，
                            # 否则下面 res.append((u, got)) 会变成双层 tuple
                            done[u] = f.result()[1]
                        except Exception:
                            pass
                except Exception as _te:
                    # 到预算就收手，别把超时当异常再串行重跑一遍（那等于预算失效）
                    if type(_te).__name__ != "TimeoutError":
                        print("[cb] 取余额并发异常：%s" % _te)
            finally:
                # 到预算就不等了，剩下的标 stale 交旧值兜底
                ex.shutdown(wait=False)
            res = []
            for u in todo:
                got = done.get(u)
                if got is None:
                    got = {"uid": u, "from": "timeout", "err": "超出本次刷新时间预算",
                           "stale": True}
                res.append((u, got))
        except Exception:
            res = [_one_credit(u) for u in todo]

    dirty = False
    for u, one in res:
        if not isinstance(one, dict):
            one = {"uid": u, "from": "fail", "err": "返回结构异常：%s" % type(one).__name__}
        out[u] = one
        if one.get("credits") is not None:
            store[u] = dict(one)
            dirty = True
    if dirty:
        try:
            save_credit_live(store)
        except Exception:
            pass
    LAST_FETCH_META = {"at": int(time.time()), "budget_sec": _b,
                       "took_sec": round(time.time() - _t0, 2),
                       "asked": len(uids), "fetched": len(todo),
                       "short_circuit": blocked,
                       "over_budget": (time.time() - _t0) >= (_b - 0.5)}
    return out


def keepalive_all(force=True, min_ttl_h=20):
    """全账号轮刷凭证。force=True 时无视剩余有效期强制换新，实现滚动续期。"""
    rows = []
    for uid in list_backups():
        b = _auth_times(uid)
        ok, tok, err = ensure_fresh_token(uid, force=force, min_ttl_h=min_ttl_h)
        a = _auth_times(uid)
        rows.append({"uid": uid, "ok": bool(ok), "err": err or "",
                     "atBefore": b["at"], "atAfter": a["at"],
                     "rtBefore": b["rt"], "rtAfter": a["rt"]})
    try:
        ensure_dirs()
        _atomic_write(KEEPALIVE_FILE, json.dumps(
            {"last_at": int(time.time()), "last_rows": rows},
            ensure_ascii=False, indent=2).encode("utf-8"))
    except Exception:
        pass
    return rows


def keepalive_loaded():
    try:
        with open(KEEPALIVE_FILE, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def keepalive_tick(interval_days=KEEPALIVE_DAYS, log=None):
    """守护主循环调用：距上次成功保活超过 interval_days 天才执行一次。"""
    if auth_write_disabled():
        if log:
            log("凭证保活已被硬闸关闭（auth_write_disabled=true），跳过本轮")
        return None
    st = keepalive_loaded()
    last = int(st.get("last_at") or 0)
    if last and (time.time() - last) < interval_days * 86400:
        return None
    rows = keepalive_all()
    if log:
        bad = [r for r in rows if not r["ok"]]
        log("凭证保活 %d 个号，失败 %d 个%s" % (
            len(rows), len(bad),
            ("：" + ",".join(r["uid"][:8] for r in bad)) if bad else ""))
    return rows


# ================================================================ 派喵喵去旅游（0.6.0）
# 接口口径照外部切号服务 scripts/growth-daily.js + builtin/automations/buddy-travel.json：
#   GET  /activity/growth/buddy/travel/status     喵喵在不在家、回来没、今天还能派几次
#   GET  /activity/growth/buddy/info  /list       有没有领养、当前带的是哪只
#   POST /activity/growth/buddy/switch            没选 Buddy 时先选一只，body {instance_id}
#   GET  /v2/activity/growth/buddy/travel/config  可去的地点
#   POST /v2/activity/growth/buddy/travel/depart  派出去，body {location_id}
#   POST /activity/growth/buddy/travel/claim      回来了领礼物
GROWTH_HOST_CANDIDATES = ("https://www.workbuddy.cn", "https://www.codebuddy.cn")
BUDDY_STATE_FILE = os.path.join(DATA, "buddy-state.json")
_GROWTH_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36")
BUDDY_STATES = {
    "idle": "在家待着",
    "traveling": "旅行中",
    "arrived": "回来了（可领奖）",
    "needs_selection": "等着选喵",
    "locked": "未解锁",
    "unknown": "未知",
}


def buddy_state_text(state):
    return BUDDY_STATES.get(str(state or "unknown"), str(state or "未知"))


def _growth_hosts(tok="", host=None):
    """成长中心域名候选：配置项 > token issuer > 官方双域名。"""
    fixed = str(host or "").strip().rstrip("/")
    if not fixed:
        try:
            fixed = str(cfg().get("growth_host") or "").strip().rstrip("/")
        except Exception:
            fixed = ""
    out = []
    if fixed:
        out.append(fixed)
    iss = ""
    if tok:
        try:
            iss = _jwt_iss_origin(tok) or ""
        except Exception:
            iss = ""
    for h in (iss,) + GROWTH_HOST_CANDIDATES:
        h = str(h or "").strip().rstrip("/")
        if h and h not in out:
            out.append(h)
    return out


def _growth_json(uid, path, method="GET", payload=None, host=None, timeout=12):
    """成长中心通用请求：成功返回 (data, "")，失败返回 (None, 原因)。"""
    ok, tok, err = ensure_fresh_token(uid)
    if not ok or not tok:
        return None, (err or "无可用凭证")
    last = ""
    for base in _growth_hosts(tok, host):
        headers = {
            "accept": "application/json, text/plain, */*",
            "x-client-platform": "web",
            "origin": base,
            "referer": base + "/profile/growth-center",
            "authorization": "Bearer " + tok,
            "x-user-id": str(uid or ""),
            "user-agent": _GROWTH_UA,
        }
        data = None
        if str(method).upper() == "POST":
            headers["content-type"] = "application/json"
            data = json.dumps({} if payload is None else payload).encode("utf-8")
        req = urllib.request.Request(base + path, data=data,
                                     method=str(method).upper(), headers=headers)
        try:
            with _OPENER.open(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            # 403 不一定是凭证坏了：成长中心对业务态也用 403（如 not arrived yet）
            raw = ""
            try:
                raw = e.read().decode("utf-8", "replace")
            except Exception:
                raw = ""
            msg = ""
            try:
                o = json.loads(raw or "{}")
                msg = str(o.get("msg") or o.get("message") or "")
            except Exception:
                msg = ""
            low = msg.lower()
            auth_like = any(k in low for k in (
                "token", "auth", "expired", "login", "unauthor", "forbidden",
                "credential", "permission", "鉴权", "登录", "过期"))
            if e.code == 401 or (e.code == 403 and auth_like):
                return None, "凭证失效（HTTP %s），先在客户端里重新登录这个号" % e.code
            last = (msg[:120] if msg else "HTTP %s" % e.code)
            continue
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, str(e)[:80])
            continue
        try:
            o = json.loads(raw or "{}")
        except Exception:
            last = "非 JSON 响应"
            continue
        if o.get("code") not in (0, 200, None):
            last = str(o.get("msg") or o.get("message") or ("code=%s" % o.get("code")))[:120]
            continue
        d = o.get("data")
        return (d if isinstance(d, dict) else {}), ""
    return None, (last or "成长中心接口请求失败")


def _buddy_read():
    try:
        with open(BUDDY_STATE_FILE, encoding="utf-8") as f:
            d = json.load(f) or {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _buddy_write(d):
    ensure_dirs()
    try:
        _atomic_write(BUDDY_STATE_FILE,
                      json.dumps(d, ensure_ascii=False, indent=2).encode("utf-8"))
    except Exception:
        pass


def buddy_probe(uid, timeout=12):
    """查一个号的喵喵旅行状态，返回可直接给面板用的扁平结构。"""
    st, err = _growth_json(uid, "/activity/growth/buddy/travel/status", "GET", timeout=timeout)
    if st is None:
        st2, err2 = _growth_json(uid, "/v2/activity/growth/buddy/travel/status",
                                 "GET", timeout=timeout)
        if st2 is not None:
            st, err = st2, ""
        else:
            err = err2 or err
    info, _ = _growth_json(uid, "/activity/growth/buddy/info", "GET", timeout=timeout)
    lst, _ = _growth_json(uid, "/activity/growth/buddy/list", "GET", timeout=timeout)

    st = st or {}
    state = str(st.get("state") or "").strip().lower()
    arrive = parse_timestamp(st.get("arrive_at") or st.get("arriveAt"))
    try:
        daily_left = int(st.get("daily_left") or st.get("dailyLeft") or 0)
    except Exception:
        daily_left = 0
    limit_reached = bool(st.get("daily_limit_reached") in (True, 1, "1", "true"))
    available = st.get("available")
    available = True if available is None else bool(available)

    buddies = []
    rows = (lst or {}).get("buddies") or []
    if isinstance(rows, list):
        for b in rows:
            if not isinstance(b, dict):
                continue
            try:
                iid = int(b.get("instance_id") or b.get("instanceId") or 0)
            except Exception:
                iid = 0
            if iid <= 0:
                continue
            buddies.append({
                "instanceId": iid,
                "name": str(b.get("name") or "Buddy")[:60],
                "current": bool(b.get("current_buddy") in (True, 1, "1")),
            })
    has_buddy = bool((info or {}).get("buddy")) or bool(buddies)
    active = bool((info or {}).get("buddy")) or any(b["current"] for b in buddies)

    reward = {}
    for k in ("reward_credit", "reward_energy", "credit", "energy"):
        if k in st and st.get(k) not in (None, ""):
            reward[k] = st.get(k)

    snap = {
        "state": state or "unknown",
        "arriveAt": arrive,
        "dailyLeft": daily_left,
        "dailyLimitReached": limit_reached,
        "available": available,
        "hasBuddy": has_buddy,
        "activeBuddy": active,
        "buddies": buddies,
        "reward": reward,
        "err": "" if state else (err or ""),
        "at": int(time.time()),
    }
    return snap


def buddy_snapshot(uid, force=False, ttl=None):
    """带缓存地取一个号的旅行状态；ttl 秒内直接复用。"""
    try:
        ttl = int(ttl if ttl is not None else (cfg().get("buddy_ttl") or 600))
    except Exception:
        ttl = 600
    store = _buddy_read()
    ent = dict(store.get(uid) or {})
    if (not force) and ent.get("at") and (int(time.time()) - int(ent["at"])) < ttl and ent.get("state"):
        ent["from"] = "cache"
        return ent
    ok_allow, cb_why = cb_allow(uid, CB_BUDDY)
    if not ok_allow:
        ent.update({"uid": uid, "from": "short_circuit", "ok": False, "msg": cb_why,
                    "open": True, "state": ent.get("state") or "",
                    "at": ent.get("at") or int(time.time())})
        return ent
    snap = buddy_probe(uid)
    snap["from"] = "live"
    store[uid] = snap
    _buddy_write(store)
    cb_report(uid, CB_BUDDY, bool(snap.get("state")) or bool(snap.get("hasBuddy")),
              snap.get("err") or "")
    return snap


def _buddy_pool(uids, fn, concurrency=None, budget=None):
    """并发取 Buddy 状态。0.8.20：加整批预算，到点就不再等慢号，缺的补 pending 占位。"""
    uids = [u for u in (uids or []) if u]
    n = int(concurrency or cfg().get("buddy_concurrency") or 3)
    n = max(1, min(n, max(1, len(uids))))
    out = {}
    if not uids:
        return out
    _b = float(budget if budget is not None else cb_cfg()["budget"])
    try:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        ex = ThreadPoolExecutor(max_workers=n)
        try:
            futs = {ex.submit(fn, u): u for u in uids}
            try:
                for f in as_completed(list(futs.keys()), timeout=_b):
                    u = futs[f]
                    try:
                        out[u] = f.result()
                    except Exception as e:
                        out[u] = {"uid": u, "state": "", "ok": False,
                                  "msg": "%s: %s" % (type(e).__name__, e), "at": int(time.time())}
            except Exception as _te:
                if type(_te).__name__ != "TimeoutError":
                    print("[cb] 取 Buddy 并发异常：%s" % _te)
        finally:
            # 预算用完也不等剩下的慢号，交给下一轮；线程自己会收尾
            ex.shutdown(wait=False)
    except Exception:
        for u in uids:
            try:
                out[u] = fn(u)
            except Exception as e:
                out[u] = {"uid": u, "state": "", "ok": False,
                          "msg": "%s: %s" % (type(e).__name__, e), "at": int(time.time())}
    for u in uids:
        if u not in out:
            out[u] = {"uid": u, "state": "", "ok": False, "pending": True,
                      "msg": "超出本次刷新时间预算，下轮再取", "at": int(time.time())}
    return out


def buddy_snapshot_many(uids, force=False, concurrency=None, budget=None):
    return _buddy_pool(uids, lambda u: buddy_snapshot(u, force=force), concurrency, budget)


def buddy_claim(uid):
    """喵喵回来了，领礼物。"""
    d, err = _growth_json(uid, "/activity/growth/buddy/travel/claim", "POST", {})
    if d is None:
        low = str(err or "").lower()
        if ("not arrived" in low or "not arrive" in low or "未到达" in low or "还没到" in low
                or "no unclaimed" in low or "no travel" in low or "无待领" in low):
            snap = buddy_snapshot(uid, force=True)
            left = snap.get("arriveAt")
            tip = ("，预计 %s 回来" % time.strftime("%m-%d %H:%M", time.localtime(left / 1000.0))
                   if left else "")
            return {"uid": uid, "ok": False, "skip": True,
                    "msg": "还没回站，暂时没礼物可领" + tip}
        return {"uid": uid, "ok": False, "msg": "领礼物失败：%s" % err}
    return {"uid": uid, "ok": True, "msg": "礼物已领", "data": d}


def buddy_depart(uid):
    """派喵喵出门：没选喵先选，回来了先领奖，然后挑第一个地点出发。"""
    snap = buddy_probe(uid)
    if not snap.get("hasBuddy"):
        return {"uid": uid, "ok": False, "skip": True,
                "msg": "还没领养 Buddy，得先在成长中心同意领养协议"}
    if not snap.get("activeBuddy") and snap.get("buddies"):
        first = snap["buddies"][0]
        d, err = _growth_json(uid, "/activity/growth/buddy/switch", "POST",
                              {"instance_id": first["instanceId"]})
        if d is None:
            return {"uid": uid, "ok": False, "msg": "选 Buddy 失败：%s" % err}
        snap["activeBuddy"] = True
    state = str(snap.get("state") or "").lower()

    def _claim_then_depart():
        cfgd, err = _growth_json(uid, "/v2/activity/growth/buddy/travel/config", "GET")
        if cfgd is None:
            return {"uid": uid, "ok": False, "msg": "地点查询失败：%s" % err}
        locs = cfgd.get("locations") or []
        loc = None
        for it in locs:
            if isinstance(it, dict) and it.get("id") not in (None, ""):
                loc = it
                break
        if not loc:
            return {"uid": uid, "ok": False, "msg": "暂无可用地点"}
        d, err = _growth_json(uid, "/v2/activity/growth/buddy/travel/depart", "POST",
                              {"location_id": loc["id"]})
        if d is None:
            return {"uid": uid, "ok": False, "msg": "派出失败：%s" % err}
        nm = str(loc.get("name") or loc.get("title") or "").strip()
        return {"uid": uid, "ok": True, "msg": ("已派去 %s" % nm) if nm else "已派出旅行",
                "location": nm, "data": d}

    if state == "arrived":
        c = buddy_claim(uid)
        if not c.get("ok"):
            return c
        state = "idle"
    if state == "traveling":
        left = snap.get("arriveAt")
        tip = ("，预计 %s 回来" % time.strftime("%m-%d %H:%M", time.localtime(left / 1000.0))
               if left else "")
        return {"uid": uid, "ok": False, "skip": True, "msg": "正在旅行中" + tip}
    if snap.get("dailyLimitReached"):
        return {"uid": uid, "ok": False, "skip": True, "msg": "今日旅行次数已用完"}
    if state == "locked":
        return {"uid": uid, "ok": False, "skip": True, "msg": "旅行功能未解锁"}
    return _claim_then_depart()


def buddy_run_many(uids, mode="depart", concurrency=None):
    """批量派喵喵 / 批量领奖。mode: depart（派，含到站领奖）/ claim（只领奖）。"""
    if str(mode) == "claim":
        fn = buddy_claim
    else:
        fn = buddy_depart

    def work(u):
        try:
            return fn(u)
        except Exception as e:
            return {"uid": u, "ok": False, "msg": "%s: %s" % (type(e).__name__, e)}

    return _buddy_pool(uids, work, concurrency)


# ---------------------------------------------------------------- 自维护（0.8.22）
MAINT_STATE = os.path.join(DATA, "maintenance.json")


def maintenance(verbose=False, log_max_mb=8.0, log_keep_mb=2.0,
                stale_lock_hours=6, bak_keep=3, obs_keep_hours=24):
    """定期自维护：清残留、截日志、给目录瘦身。

    为什么需要它：这套东西是长期常驻跑的，日志/备份/陈旧锁一旦没人管，
    半年后就会出现「1.7GB 的 usage.jsonl」「半年没人删的 .logged-out 归档」
    「进程早死了但锁还在」这种慢性病，最后表现成面板卡、切号报错、启动变慢。
    原则：只删自己造的可再生文件，不碰 accounts/*.info 主备份和登录位。

    返回一份动作清单，供 /health 或面板查看。
    """
    actions = []
    now = time.time()

    # 1) 清切号锁残留（持有进程已死 / 文件太老）
    try:
        for name in os.listdir(DATA):
            if not name.startswith("switch.lock"):
                continue
            p = os.path.join(DATA, name)
            try:
                age_h = (now - os.path.getmtime(p)) / 3600.0
            except Exception:
                continue
            if age_h >= stale_lock_hours:
                try:
                    os.remove(p)
                    actions.append({"act": "remove_stale_lock", "file": name,
                                    "age_h": round(age_h, 1)})
                except Exception:
                    pass
    except Exception:
        pass

    # 2) 账号备份只留最近几份 .bak-*（主 .info 绝不动）
    try:
        baks = []
        for name in os.listdir(ACCOUNTS_DIR):
            if ".bak-" in name or name.endswith(".prev"):
                p = os.path.join(ACCOUNTS_DIR, name)
                try:
                    baks.append((os.path.getmtime(p), name, p))
                except Exception:
                    continue
        baks.sort(reverse=True)
        for _mt, name, p in baks[bak_keep:]:
            try:
                os.remove(p)
                actions.append({"act": "prune_account_bak", "file": name})
            except Exception:
                pass
    except Exception:
        pass

    # 3) 认证目录里的观察文件（WB 自己写的诊断残留），过老就清
    try:
        adir = os.path.dirname(auth_file())
        for name in os.listdir(adir):
            if not (name.endswith(".observation.json") or name.endswith(".retired")):
                continue
            p = os.path.join(adir, name)
            try:
                age_h = (now - os.path.getmtime(p)) / 3600.0
            except Exception:
                continue
            if age_h >= obs_keep_hours:
                try:
                    os.remove(p)
                    actions.append({"act": "prune_auth_obs", "file": name,
                                    "age_h": round(age_h, 1)})
                except Exception:
                    pass
    except Exception:
        pass

    # 4) 日志截断：超阈值就只留尾部，避免一个 log 吃满磁盘
    try:
        cap = int(log_max_mb * 1024 * 1024)
        keep = int(log_keep_mb * 1024 * 1024)
        for d in (LOGS_DIR, os.path.join(BASE, "logs")):
            if not os.path.isdir(d):
                continue
            for name in os.listdir(d):
                if not (name.endswith(".log") or name.endswith(".jsonl")):
                    continue
                p = os.path.join(d, name)
                try:
                    sz = os.path.getsize(p)
                except Exception:
                    continue
                if sz <= cap:
                    continue
                try:
                    with open(p, "rb") as f:
                        f.seek(max(0, sz - keep))
                        tail = f.read()
                    cut = tail.find(b"\n")
                    if cut >= 0:
                        tail = tail[cut + 1:]
                    _atomic_write(p, b"# [truncated by workmom maintenance @ %s]\n"
                                  % time.strftime("%Y-%m-%d %H:%M:%S").encode("utf-8") + tail)
                    actions.append({"act": "truncate_log", "file": name,
                                    "was_mb": round(sz / 1048576.0, 2)})
                except Exception:
                    pass
    except Exception:
        pass

    # 5) 熔断表清死条目：早已 closed 且很久没动的直接删
    try:
        _cb_load()
        dropped = []
        with _CB_LOCK:
            for k in list(_CB.keys()):
                ent = _CB.get(k) or {}
                last = float(ent.get("last_ok_at") or ent.get("last_fail_at") or 0)
                if ent.get("state") == "closed" and last and (now - last) > 7 * 86400:
                    _CB.pop(k, None)
                    dropped.append(k)
        if dropped:
            _cb_save(force=True)
            actions.append({"act": "prune_circuit", "count": len(dropped)})
    except Exception:
        pass

    out = {"at": int(now), "actions": actions, "count": len(actions)}
    try:
        ensure_dirs()
        _atomic_write(MAINT_STATE, json.dumps(out, ensure_ascii=False, indent=2).encode("utf-8"))
    except Exception:
        pass
    if verbose:
        for a in actions:
            log("[maint] %s" % json.dumps(a, ensure_ascii=False))
        log("[maint] 共 %d 项" % len(actions))
    return out


def maintenance_state():
    try:
        with open(MAINT_STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


# ============================================================ 自愈层 selfheal v1（2026-12-19）
# 事故模型（已逐行取证）：
#   上游 refresh_token 是一次一换的单链，relay 用 data/accounts/<uid>.info 里的 rt 自己刷新，
#   客户端用登录位文件里的 rt 自己刷新。两边各持一份，谁先刷谁把对方手里的 rt 顶成死票：
#     relay 先刷 → 客户端 401 → daemon 判 session_expired → 写 <name>.logged-out → relay 读不到 uid → 502 no_account
#     客户端先刷 → relay 401 → 熔断 1800s
#   再叠加 relay/guard 的自动切号写盘，就同时出现「掉线」和「界面账号被顶掉」两种现象。
#
# 治理原则（用户已授权 A/B/C 全开）：
#   A  关闭任何非人工来源的自动切号（guard/auto/tick/rhythm 一律拒绝）
#   B  客户端在线时 relay 绝不代刷；只有客户端离线且 AT 临近过期才代刷，代刷后回写登录位
#      —— 注意：原作者红线是「平时绝不写登录位」（WB 5.12.3 检测 changed 强制登出），
#         这里只在「rt 已经被代刷顶掉、客户端必然 401」这一种情况下写，是止损不是常态。
#   C  掉线（登录位缺失/uid 空/被 logged-out 冻结）且备份票仍可用 → 自动恢复登录位
SELFHEAL_FILE = os.path.join(DATA, "selfheal.json")
SELFHEAL_STATE_FILE = os.path.join(DATA, "selfheal_state.json")
SELFHEAL_JOURNAL = os.path.join(DATA, "selfheal_journal.jsonl")
_RELAY_STATE_URL = "http://127.0.0.1:18793/relay_state"
_SELFHEAL_DEFAULTS = {
    "A": True,                    # 关掉自动切号
    "B": True,                    # 代刷后回写登录位（且客户端在线时绝不代刷）
    "C": True,                    # 掉线自动恢复登录位
    "client_min_ttl_h": 0.0,      # 客户端在线时，relay 接受的最低 AT 剩余（0=只认未过期）
    "idle_refresh_min_ttl_h": 6.0,  # 客户端离线时，剩余低于这个才允许代刷
    "push_min_gap_s": 120,        # 同一 uid 回写登录位的节流
    "probe_gap_s": 600,           # 恢复前体检上游的节流
    "d_allow_client_refresh": False,  # D：客户端在线时也允许代刷（默认关；开了必然互踢掉线）
    "updated_at": 0,
}
_SELFHEAL_LOCK = threading.RLock()
_SELFHEAL_PUSH_AT = {}
_SELFHEAL_PROBE_AT = {}


def selfheal_cfg():
    out = dict(_SELFHEAL_DEFAULTS)
    try:
        with open(SELFHEAL_FILE, encoding="utf-8") as f:
            d = json.load(f) or {}
        if isinstance(d, dict):
            out.update({k: v for k, v in d.items() if k in _SELFHEAL_DEFAULTS})
    except Exception:
        pass
    return out


def selfheal_set(**kw):
    """面板/命令行改开关：selfheal_set(A=False) 之类。"""
    with _SELFHEAL_LOCK:
        cur = selfheal_cfg()
        for k in _SELFHEAL_DEFAULTS:
            if k in kw and kw[k] is not None:
                cur[k] = kw[k]
        cur["updated_at"] = int(time.time())
        try:
            ensure_dirs()
            _atomic_write(SELFHEAL_FILE, json.dumps(cur, ensure_ascii=False, indent=2))
        except Exception as e:
            log("[selfheal] 写 selfheal.json 失败：%s" % e)
        return cur


def client_running():
    """客户端桌面进程是否在跑。只要它在跑，它就一定会自己刷 rt，relay 必须让位。"""
    try:
        return bool(_wb_processes())
    except Exception:
        return False


# ------------------------------------------------------------------ 流式护栏
# 2026-12-19 P0：流式响应一旦开始吐字节，账号就不能再被换掉。
# 上游走的是 rotation（一次一换）凭据链，切号等于把当前活跃票作废，正在读的
# 那一轮当场断；而且客户端已经把增量渲染出去了，切号救不回来，只会让这轮报废。
# 标记落在 DATA 下的共享文件里：relay（server.py，独立进程）写，guard/watchdog 读，
# 跨进程生效。多路并发用 sid 分槽，谁清的谁自己那槽。
STREAM_GUARD_FILE = os.path.join(DATA, "stream_active.json")
STREAM_GUARD_TTL = 600.0


def _stream_marks():
    try:
        with open(STREAM_GUARD_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _stream_marks_write(d):
    try:
        os.makedirs(DATA, exist_ok=True)
        tmp = STREAM_GUARD_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, STREAM_GUARD_FILE)
        return True
    except Exception:
        return False


def mark_stream_active(sid=""):
    """relay 开始吐流时打标：这期间拒绝一切自动切号。"""
    key = str(sid or ("pid%d" % os.getpid()))[:64]
    d = _stream_marks()
    now = time.time()
    for k in list(d.keys()):
        try:
            if now - float((d.get(k) or {}).get("at") or 0) > STREAM_GUARD_TTL:
                d.pop(k, None)
        except Exception:
            d.pop(k, None)
    d[key] = {"at": now, "pid": os.getpid()}
    return _stream_marks_write(d)


def clear_stream_active(sid=""):
    """流结束（含异常断开）时清自己那槽，不清别人的。"""
    key = str(sid or ("pid%d" % os.getpid()))[:64]
    d = _stream_marks()
    if key in d:
        d.pop(key, None)
    return _stream_marks_write(d)


def stream_inflight(max_age=None):
    """有没有正在吐的流；有则返回一条活的标记（过期的不算，进程已死的也不算）。

    2026-12-19：relay 被强杀时来不及清标记，这里顺手按 pid 存活判定做残留回收，
    否则一条残标记能把自动自愈挡到 TTL 到期。
    """
    ttl = float(max_age or STREAM_GUARD_TTL)
    now = time.time()
    live = {}
    dirty = False
    for k, v in (_stream_marks() or {}).items():
        try:
            at = float((v or {}).get("at") or 0)
            pid = int((v or {}).get("pid") or 0)
        except Exception:
            dirty = True
            continue
        if now - at > ttl:
            dirty = True
            continue
        if pid and not _pid_alive(pid):
            dirty = True
            continue
        live[k] = v
    if dirty:
        _stream_marks_write(live)
    if not live:
        return None
    k, v = sorted(live.items(), key=lambda x: -(float((x[1] or {}).get("at") or 0)))[0]
    out = dict(v or {})
    out["sid"] = k
    out["count"] = len(live)
    return out


def auto_switch_allowed(source="auto"):
    """A 开关：非人工来源的切号一律拒绝。

    2026-12-19 加第二道闸（P0）：relay 正在流式输出时，自动切号也一律拒绝 ——
    流已经开始就换不动了，换只换来一次断流。人工/面板来源不受这条限制。
    """
    src = str(source or "").strip().lower()
    if src in ("manual", "user", "panel", "panel_click", "cli", "dsh"):
        return True
    if bool(selfheal_cfg().get("A", True)):
        # 2026-12-19 修：A 的语义是「关掉自动切号」（_SELFHEAL_DEFAULTS 注释、guard 侧的
        # 报错文案、面板标签都是这个意思），但这里原来写成了 `if not A: return False`，
        # 等于 A=True 反而放行——实测 A=True 时 auto/rhythm 全部被允许切号，等于这道闸从来没关上。
        # 现在按语义改成：A=True 一律拒绝非人工来源，人工/面板/命令行照常放行。
        try:
            _selfheal_journal("switch_blocked_a", "", source=src)
        except Exception:
            pass
        log("拒绝自动切号（source=%s）：自愈开关 A 生效，非人工来源不切号" % src)
        return False
    inf = stream_inflight()
    if inf:
        log("拒绝自动切号（source=%s）：relay 正在流式输出（sid=%s，并行 %d 路），等这轮吐完再说"
            % (src, str(inf.get("sid") or "-")[:24], int(inf.get("count") or 1)))
        try:
            _selfheal_journal("switch_blocked_stream", "",
                              source=src, sid=str(inf.get("sid") or "")[:24])
        except Exception:
            pass
        return False
    return True


def _selfheal_journal(phase, uid="", **kw):
    try:
        line = {"at": int(time.time()),
                "at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
                "phase": str(phase), "uid": str(uid or "")[:8]}
        line.update(kw)
        os.makedirs(DATA, exist_ok=True)
        with open(SELFHEAL_JOURNAL, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ------------------------------------------------------------------ relay 取票
def token_for_relay(uid, force=False):
    """relay 专用取票路径（替代直接调 ensure_fresh_token）。

    优先级：
      1) 备份库里现成且未过期的 AT —— 直接用，不产生任何刷新
      2) 回收一次客户端新票（harvest 只读登录位/客户端旁证，写 accounts/，不动登录位）
      3) 客户端在线 → 到此为止，绝不代刷（代刷就是把客户端顶下线的那个动作）
      4) 客户端离线且 AT 剩余 < idle_refresh_min_ttl_h → 代刷一次，成功后回写登录位
    """
    uid = str(uid or "").strip()
    if not uid:
        return False, "", "缺少 uid"
    c = selfheal_cfg()
    ok, tok, why = _token_now(uid, min_ttl_h=float(c.get("client_min_ttl_h") or 0))
    if ok and tok and not force:
        return True, tok, ""
    try:
        hv = harvest_client_tokens(reason="relay_need", log_fn=log) or {}
        if hv.get("adopted"):
            log("[selfheal] relay 取票时回收客户端新票 %s 条" % hv.get("adopted"))
            _selfheal_journal("relay_harvest", uid, adopted=hv.get("adopted"))
    except Exception as e:
        log("[selfheal] harvest 失败（忽略）：%s: %s" % (type(e).__name__, str(e)[:120]))
    ok, tok, why = _token_now(uid, min_ttl_h=float(c.get("client_min_ttl_h") or 0))
    if ok and tok and not force:
        return True, tok, ""
    if client_running():
        _selfheal_journal("relay_need_client", uid, why=str(why or "")[:80])
        return False, "", "客户端在线，等客户端自己刷新（relay 不代刷，避免顶掉客户端凭证）：%s" % (why or "凭证临期")
    ok, tok, why = _token_now(uid, min_ttl_h=float(c.get("idle_refresh_min_ttl_h") or 6))
    if ok and tok and not force:
        return True, tok, ""
    if not c.get("B", True):
        return (True, tok, "") if tok else (False, "", why or "凭证不可用（B 关闭，不代刷）")
    ok2, tok2, why2 = ensure_fresh_token(uid, force=bool(force))
    if ok2 and tok2:
        _selfheal_journal("relay_idle_refresh", uid, why=str(why or "")[:60])
        try:
            r = push_token_to_login_slot(uid, reason="idle_refresh")
            if not r.get("ok"):
                log("[selfheal] 代刷后回写登录位未完成：%s" % str(r.get("why"))[:140])
        except Exception as e:
            log("[selfheal] 代刷后回写登录位异常：%s: %s" % (type(e).__name__, str(e)[:140]))
        return True, tok2, ""
    return False, "", why2 or why or "凭证不可用"


# ------------------------------------------------------------------ 回写登录位
def _push_cas_check(uid):
    """回写前的真 CAS：登录位上的票是否已经比备份新。

    2026-12-19 P0 落地。老实现只有「登录位 uid 一致」这一道（写进去别顶别人的号），
    但同号也有先后：客户端自己刚用 refresh 换过票、登录位已经是更新的一代，
    这时拿备份旧票覆盖就是顶掉它刚换到手的票。上游是 rotation（一次一换），
    旧票一写、客户端手上的新票就被判重放 → 吊销活跃票 → 当场掉线。
    判据：同 uid + rt 不同 + 登录位 exp 不早于备份 exp。读不到就一律不跳，交原逻辑兜底。
    返回 {"skip":bool,"why":str,...}。
    """
    out = {"skip": False, "why": "", "login_rt": "", "backup_rt": "",
           "login_exp": None, "backup_exp": None}
    uid = str(uid or "")
    if not uid:
        return out
    try:
        lplain = decrypt_tree(read_raw(auth_file())) or {}
        if not isinstance(lplain, dict):
            lplain = {}
        luid = str(((lplain or {}).get("account") or {}).get("uid") or "")
        lauth = dict((lplain or {}).get("auth") or {})
        lrt = _tv(lauth, "refreshToken", "refresh_token")
        lexp = _auth_exp_key(lplain)
    except Exception as e:
        out["why"] = "读登录位失败（%s）" % type(e).__name__
        return out
    if not luid or luid != uid:
        return out
    try:
        bplain = decrypt_tree(read_raw(backup_path(uid))) or {}
        if not isinstance(bplain, dict):
            bplain = {}
        bauth = dict((bplain or {}).get("auth") or {})
        brt = _tv(bauth, "refreshToken", "refresh_token")
        bexp = _auth_exp_key(bplain)
    except Exception as e:
        out["why"] = "读备份失败（%s）" % type(e).__name__
        return out
    out.update({"login_rt": (lrt or "")[-8:], "backup_rt": (brt or "")[-8:],
                "login_exp": lexp, "backup_exp": bexp})
    if not lrt or not brt or lrt == brt:
        return out
    newer = False
    if lexp and bexp and lexp[0] == bexp[0]:
        try:
            newer = float(lexp[1]) >= float(bexp[1])
        except Exception:
            newer = str(lexp[1]) >= str(bexp[1])
    elif lexp and not bexp:
        newer = True
    if newer:
        out["skip"] = True
        out["why"] = ("登录位已是最新一代票（rt …%s exp=%s ≥ 备份 …%s exp=%s），"
                      "客户端刚自己刷过，覆盖等于顶掉它的新票"
                      % (out["login_rt"], lexp[1] if lexp else "-",
                         out["backup_rt"], bexp[1] if bexp else "-"))
    return out


def push_token_to_login_slot(uid, reason="", min_gap=None, force=False):
    """把备份里最新的票写回登录位。

    只在「登录位当前就是这个 uid」时才写：登录位是别的号时写进去就是顶号，绝对不干。
    写前留快照、写前清掉 logged-out 冻结标记（客户端是标记优先语义），写后记账。
    """
    uid = str(uid or "").strip()
    if not uid:
        return {"ok": False, "why": "缺少 uid"}
    c = selfheal_cfg()
    if not c.get("B", True) and not force:
        return {"ok": False, "why": "B 开关关闭"}
    try:
        cur = current_uid()
    except Exception:
        cur = ""
    if cur and cur != uid:
        return {"ok": False, "why": "登录位是别的号（%s），拒绝覆盖" % cur[:8]}
    gap = float(min_gap if min_gap is not None else (c.get("push_min_gap_s") or 120))
    now = time.time()
    if not force and (now - float(_SELFHEAL_PUSH_AT.get(uid) or 0)) < gap:
        return {"ok": True, "skipped": True, "why": "节流中"}
    with switch_guard("selfheal_push:%s" % uid[:8]) as (got, why):
        if not got:
            return {"ok": False, "busy": True, "why": why}
        # 2026-12-19 P0：真 CAS。回写前比对「登录位上的票」与「备份里的票」：
        # 同 uid、rt 不同、且登录位 exp >= 备份 exp，说明客户端自己刚刷出了更新的一代票。
        # 这时再拿备份旧票覆盖，就是顶掉客户端刚换到手的票 —— 上游 rotation（一次一换）
        # 会吊销活跃票，客户端当场掉线、还可能触发风控。所以直接放弃本次回写。
        cas = _push_cas_check(uid)
        if cas.get("skip"):
            _selfheal_journal("push_skip_newer", uid, why=str(cas.get("why") or "")[:80],
                              reason=str(reason or "")[:40])
            log("[selfheal] 跳过回写 %s：%s" % (uid[:8], cas.get("why")))
            return {"ok": True, "skipped": True, "why": cas.get("why"), "cas": cas}
        snap = {}
        try:
            snap = snapshot_auth(uid, tag="selfheal_push", why="代刷后回写登录位") or {}
        except Exception as e:
            snap = {"error": "%s: %s" % (type(e).__name__, str(e)[:100])}
        try:
            retire_logout_marker()
        except Exception as e:
            log("[selfheal] 清登出标记失败（忽略继续）：%s: %s" % (type(e).__name__, str(e)[:100]))
        try:
            write_login_from_backup(uid, force=False, probe=False)
        except Exception as e:
            msg = "%s: %s" % (type(e).__name__, str(e)[:180])
            _selfheal_journal("push_fail", uid, why=msg, reason=str(reason or "")[:40])
            log("[selfheal] 回写登录位失败：%s" % msg)
            return {"ok": False, "why": msg, "snapshot": snap}
        _SELFHEAL_PUSH_AT[uid] = time.time()
        _selfheal_journal("push_back", uid, reason=str(reason or "")[:40],
                          snapshot=str((snap or {}).get("snap_id") or "")[:40])
        log("[selfheal] 已把 %s 的最新票回写登录位（reason=%s）" % (uid[:8], reason or "-"))
        return {"ok": True, "snapshot": snap}


# ------------------------------------------------------------------ 身份快照
def _relay_state_http(timeout=2.5):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(_RELAY_STATE_URL, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace") or "{}")
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}


def identity_snapshot(deep=False):
    """五方身份快照：登录位 / 备份库 / 客户端进程 / relay / 冻结标记 / 迁移状态。"""
    out = {"at": int(time.time()),
           "at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
           "client_running": client_running(),
           "client_version": "",
           "login": {}, "backup": {}, "relay": {}, "markers": {}, "dirs": [],
           "verdict": "", "actions": []}
    try:
        out["client_version"] = wb_running_version(refresh=True) or ""
    except Exception:
        pass
    # 登录位
    try:
        lf = auth_file()
        out["login"]["path"] = lf
        out["login"]["exists"] = os.path.exists(lf) if lf else False
        out["login"]["uid"] = ""
        out["login"]["exp"] = 0
        out["login"]["mtime"] = 0
        if lf and os.path.exists(lf):
            out["login"]["mtime"] = int(os.path.getmtime(lf))
            raw = read_raw(lf)
            acc = (raw or {}).get("account") or {}
            out["login"]["uid"] = str(acc.get("uid") or "")
            auth = (raw or {}).get("auth") or {}
            out["login"]["exp"] = _norm_ts(auth.get("expiresAt") or auth.get("expires_at")) or 0
            out["login"]["rt_exp"] = _norm_ts(auth.get("refreshExpiresAt")) or 0
    except Exception as e:
        out["login"]["error"] = "%s: %s" % (type(e).__name__, str(e)[:100])
    # 备份库
    uid = out["login"].get("uid") or ""
    out["backup"]["uid"] = uid
    if uid:
        try:
            bp = backup_path(uid)
            out["backup"]["path"] = bp
            out["backup"]["exists"] = os.path.exists(bp)
            out["backup"]["exp"] = 0
            out["backup"]["mtime"] = 0
            if os.path.exists(bp):
                out["backup"]["mtime"] = int(os.path.getmtime(bp))
                plain = decrypt_tree(read_raw(bp)) or {}
                auth = dict(plain.get("auth") or {})
                out["backup"]["exp"] = _norm_ts(auth.get("expiresAt") or auth.get("expires_at")) or 0
                out["backup"]["rt_exp"] = _norm_ts(auth.get("refreshExpiresAt")) or 0
                out["backup"]["lastRefresh"] = int(auth.get("lastRefreshTime") or 0)
        except Exception as e:
            out["backup"]["error"] = "%s: %s" % (type(e).__name__, str(e)[:100])
    # 冻结标记
    try:
        mk = logout_marker_state()
        out["markers"]["logged_out"] = bool(mk.get("exists"))
        out["markers"]["size"] = mk.get("size") or 0
    except Exception as e:
        out["markers"]["error"] = str(e)[:80]
    try:
        out["dirs"] = auth_dirs_state()
    except Exception:
        pass
    # relay
    if deep:
        st = _relay_state_http()
        out["relay"] = {"uid": str((st or {}).get("uid") or "")[:8],
                        "error": (st or {}).get("error") or "",
                        "auth_file": str(((st or {}).get("auth") or {}).get("file") or "")}
    return out


def _pick_recover_uid():
    """决定掉线后该恢复哪个号：优先 meta 里 fresh 且最近刷新的快照。"""
    try:
        rows = list_accounts() or []
    except Exception:
        return ""
    best, best_exp = "", 0
    for r in rows:
        try:
            if r.get("stale"):
                continue
            exp = int(r.get("expiresAt") or 0)
            if exp > best_exp and r.get("uid"):
                best, best_exp = r["uid"], exp
        except Exception:
            continue
    return best


# ------------------------------------------------------------------ 自愈主循环
def selfheal_tick(deep=True, log_fn=None):
    """一次自愈巡检。返回 {ok, verdict, actions, snapshot}，动作全部记账。"""
    lg = log_fn or log
    c = selfheal_cfg()
    snap = identity_snapshot(deep=deep)
    actions = []
    login = snap.get("login") or {}
    backup = snap.get("backup") or {}
    uid = login.get("uid") or ""
    login_ok = bool(login.get("exists")) and bool(uid)

    # ---- 1) 登录位缺失/读不出 uid：典型的 502 no_account 现场 → C 自愈
    if not login_ok:
        if not c.get("C", True):
            actions.append({"action": "noop", "why": "登录位不可用，C 开关关闭"})
        else:
            rec = _pick_recover_uid()
            if not rec:
                actions.append({"action": "noop", "why": "登录位不可用且没有可用快照"})
            else:
                probe_ok, pw = True, "未体检"
                now = time.time()
                if (now - float(_SELFHEAL_PROBE_AT.get(rec) or 0)) > float(c.get("probe_gap_s") or 600):
                    try:
                        pr = probe_backup_token(rec) or {}
                        _SELFHEAL_PROBE_AT[rec] = now
                        probe_ok = pr.get("alive") is not False
                        pw = str(pr.get("msg") or "")[:80]
                    except Exception as e:
                        probe_ok, pw = True, "体检异常(%s)" % type(e).__name__
                if probe_ok:
                    try:
                        retire_logout_marker()
                    except Exception:
                        pass
                    try:
                        write_login_from_backup(rec, force=False, probe=False)
                        actions.append({"action": "restore_login", "uid": rec[:8], "why": pw})
                        _selfheal_journal("restore_login", rec, why=pw)
                        lg("[selfheal] 登录位不可用 → 已从备份恢复 %s（%s）" % (rec[:8], pw))
                    except Exception as e:
                        actions.append({"action": "restore_fail", "uid": rec[:8],
                                        "why": "%s: %s" % (type(e).__name__, str(e)[:140])})
                else:
                    actions.append({"action": "noop", "uid": rec[:8],
                                    "why": "快照登录态已死（%s），不写回，等重新登录" % pw})
        snap["actions"] = actions
        snap["verdict"] = "login_slot_broken"
        return {"ok": not any(a["action"].endswith("fail") for a in actions),
                "verdict": snap["verdict"], "actions": actions, "snapshot": snap}

    # ---- 2) 登录位正常，但备份里没有这个号 → 立刻备份，避免「切过去没票可用」
    if not backup.get("exists"):
        try:
            r = backup_current()
            actions.append({"action": "backup_current", "uid": uid[:8], "why": str(r)[:80]})
            _selfheal_journal("backup_current", uid)
            lg("[selfheal] 登录位有号但备份缺失 → 已补备份 %s" % uid[:8])
        except Exception as e:
            actions.append({"action": "backup_fail", "why": "%s: %s" % (type(e).__name__, str(e)[:120])})

    # ---- 3) 被 logged-out 冻结，但备份票还新鲜 → 解冻恢复（客户端标记优先语义）
    if snap["markers"].get("logged_out") and c.get("C", True):
        bexp = int(backup.get("exp") or 0)
        lext = int(login.get("exp") or 0)
        if bexp and bexp > int(time.time() * 1000) and bexp >= lext:
            try:
                retire_logout_marker()
                actions.append({"action": "clear_logout_marker", "uid": uid[:8],
                                "why": "备份票未过期（exp=%s）" % bexp})
                _selfheal_journal("clear_logout_marker", uid, exp=bexp)
            except Exception as e:
                actions.append({"action": "clear_marker_fail", "why": str(e)[:120]})

    # ---- 4) 备份票比登录位新 → 说明被代刷过，回写登录位对齐（B）
    bexp = int(backup.get("exp") or 0)
    lexp = int(login.get("exp") or 0)
    if c.get("B", True) and bexp and lexp and bexp > lexp + 60 * 1000:
        r = push_token_to_login_slot(uid, reason="watchdog_align")
        actions.append({"action": "align_push", "uid": uid[:8],
                        "ok": bool(r.get("ok")), "why": str(r.get("why") or "")[:100]})

    # ---- 5) 版本迁移：新目录已被 5.13.x 接管但首选名登录位缺失 → 双写补齐
    try:
        newd = _auth_dir_new()
        if _has_migrated_marker(newd):
            pref = _dir_preferred_name(newd)
            if pref and not os.path.exists(os.path.join(newd, pref)):
                lf = auth_file()
                if lf and os.path.exists(lf):
                    mirror_auth_file(lf, tag="selfheal_migrate", retire_marker=True)
                    actions.append({"action": "mirror_migrate", "file": pref})
                    _selfheal_journal("mirror_migrate", uid, file=pref)
                    lg("[selfheal] 迁移目录缺 %s → 已镜像补齐" % pref)
    except Exception as e:
        actions.append({"action": "mirror_check_fail", "why": str(e)[:120]})

    # ---- 6) relay 视角与登录位不一致 → 只告警不写盘
    if deep and snap.get("relay", {}).get("uid") and uid:
        if not uid.startswith(snap["relay"]["uid"]):
            actions.append({"action": "warn_relay_uid", "login": uid[:8],
                            "relay": snap["relay"]["uid"], "why": "relay 缓存 uid 与登录位不一致（下轮自动重读）"})

    verdict = "healthy" if not [a for a in actions if "fail" in a["action"]] else "degraded"
    snap["actions"] = actions
    snap["verdict"] = verdict
    try:
        ensure_dirs()
        _atomic_write(SELFHEAL_STATE_FILE, json.dumps(snap, ensure_ascii=False, indent=2))
    except Exception:
        pass
    if actions and [a for a in actions if a["action"] not in ("warn_relay_uid",)]:
        lg("[selfheal] %s %s" % (verdict, json.dumps(actions, ensure_ascii=False)[:400]))
    return {"ok": verdict == "healthy", "verdict": verdict, "actions": actions, "snapshot": snap}


if __name__ == "__main__":
    ensure_dirs()
    import_external_backups()
    print("auth_file:", auth_file())
    print("current_uid:", current_uid())
    print("wb_running_version:", wb_running_version(refresh=True) or "-（进程探不到）",
          "已迁移标记:", _has_migrated_marker(_auth_dir_new()))
    for _d in auth_dirs_state():
        print("auth_dir[%s]: %s  存在=%s 已落定=%s 活跃=%s 首选名=%s 候选=%s" % (
            "new" if _d["dir"] == _auth_dir_new() else "legacy", _d["dir"],
            _d["exists"], _d["settled"], _d["active"], _d["preferred"] or "-",
            ", ".join(_d["names"]) or "-"))
    for _m in auth_mirror_state():
        print("mirror[%s]: %s 存在=%s size=%s uid=%s fp=%s%s" % (
            "new" if _m["dir"] == _auth_dir_new() else "legacy", _m["name"],
            _m["exists"], _m["size"], _m["uid"] or "-", _m["fp"] or "-",
            (" 与 %s 相同" % _m["same_as"]) if _m["same_as"] else ""))
    print("active_model:", active_model())
    ks = secret_key()
    print("secret_key ok, len=%d" % len(ks))
    _mk = logout_marker_state()
    print("logout_marker:", ("存在 %d bytes @ %s" % (
        _mk["size"], time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(_mk["mtime"]))))
        if _mk["exists"] else "无（正常）")
    rows = list_accounts()
    print("accounts: %d" % len(rows))
    for r in rows:
        print("  %s %-10s %-12s cur=%s exp=%s%s" % (
            r["uid"][:8], r.get("nickname") or "-", r.get("phone") or "-",
            r["is_current"], r.get("expiresAt"),
            ("  ERR:" + r["error"]) if r.get("error") else ""))
