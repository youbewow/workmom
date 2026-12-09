#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
workmom core  —— WorkBuddy 账号/模型控制核心（纯自研，不依赖 WorkDaddy）

能力：
  1) 无感登录 WorkBuddy 账号（官方 OAuth state 轮询，全程不退出 WorkBuddy）
  2) 无感切换账号（自研写登录文件 + CDP 刷新，不重启 WorkBuddy）
  3) 自动领积分（每日签到，多域名兜底、幂等去重）
  4) 凭证保活（refresh_token 换新 accessToken，密文原位回写）
  5) 模型状态（当前模型独立持久化，与账号完全解耦）

加密：WorkBuddy 5.6+ 的 workbuddy-desktop.info 里凭据字段是 $wbEncrypted 信封，
      内层 AES-256-GCM（sym-v1 帧 + 自定义 AAD），密钥 = SHA256(atRestSecretKey)，
      atRestSecretKey 只能通过 WorkBuddy 自身的 electron binding 取（ELECTRON_RUN_AS_NODE 探针）。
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
    """从注册表找 WorkBuddy：App Paths → 卸载信息 DisplayIcon / InstallLocation。

    WorkBuddy 允许自定义安装目录（D:\\xxx 这类），靠枚举常见路径必然漏，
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
    """从正在运行的 WorkBuddy 进程取 exe 路径。最准，但要拉起 PowerShell，放最后兜底。"""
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
    """探测 WorkBuddy 主程序路径；探测不到返回空串。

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
    "restart_kill_foreign": False,    # 存在别的调试端口实例（如 WorkDaddy 的 9222）时也一起杀
    "restart_kill_portless": True,    # 无调试端口的普通启动实例（手动双击起的）允许接管
    "restart_fail_cooldown": 600,     # 重启失败后多少秒内不再重试，避免两个守护互相拉锯
    # ---- 切号前快照体检（0.5.8）：失效快照一律拒绝写回，避免把官方登录位怼成掉线 ----
    "switch_probe": True,             # 写回登录文件前先验快照 token 还活着没
    "switch_probe_timeout": 10,       # 体检请求超时（秒）
    # 体检端点：有效 token 返回 200（业务码 12151 属正常），失效 token 直接被网关打 401；
    # 不耗额度、不发消息、不轮换凭证，是当前能找到的最轻的活性判据
    "switch_probe_path": "/v2/plugin/login/account",
    # ---- 积分有效期（0.6.0）：按资源包解析每段积分的到期日，跟 WorkDaddy 一个口径 ----
    "credit_expiry_warn_days": 7,     # 多少天内到期算"快过期"，面板高亮 + 优先消耗排序用
    "credit_segment_body": True,      # 查余额时带上资源明细查询体（不带只能拿到总余额，看不到到期日）
    # ---- 派喵喵去旅游（0.6.0）：成长中心 Buddy 旅行，接口口径照 WorkDaddy ----
    "growth_host": "",                # 成长中心域名，留空则按 token issuer + 官方双域名自动探测
    "buddy_ttl": 90,                  # 旅行状态缓存秒数
    "buddy_concurrency": 3,           # 批量查/批量派时的并发数
}

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_LOG_LOCK = threading.Lock()
KEY_CACHE = {"key": None, "fail_at": 0.0, "reason": ""}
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
    """应急硬闸（2026-12-10 事故）：config.json 里 auth_write_disabled=true 时，
    禁止任何写回官方登录位的动作，并让自动保活空转。

    事故链路：WorkBuddy 5.12.3 会校验认证存储，检测到被外部改写即
    detection_source=authentication.storage_changed 强制登出
    （logout-origin: reason=session_expired / trigger=renderer.auth_expired）。
    切号写回是唯一的外部改写源，出问题时用这个开关一键封死，不动其它语义。
    """
    try:
        return bool(cfg().get("auth_write_disabled"))
    except Exception:
        return False


def auth_file():
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    return os.path.join(local, "CodeBuddyExtension", "Data", "Public", "auth",
                        "workbuddy-desktop.info")


# ---------------------------------------------------------- 登出标记生命周期
# WorkBuddy 是「标记优先冻结」语义：只要 <auth>.logged-out 还在，它一律忽略登录文件。
# 所以只把备份原字节写回登录位、不清这个标记，WB 刷新/重启后仍按未登录处理，
# 表现就是「切完还停在旧号」或者「一下被踢去登录页」——而不是登录文件写错了。
# 2026-12-10 对照 WorkDaddy switchTo() 才看清：它写完登录位紧跟 retireLogoutMarker()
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
    """清掉 WorkBuddy 的登出标记，返回 (是否清过, 说明)。

    side_files=True 时顺带归档 logout-origin.json 与 *.observation.json：
    这两个是事故归因记录，留着不影响登录，但会污染下一次排查的判据。
    """
    marker = logout_marker_path(authfile)
    done, why = _retire_one(marker)
    detail = ["%s=%s" % (LOGOUT_MARKER_SUFFIX, "已清" if done else why)]
    if side_files:
        d = os.path.dirname(authfile or auth_file() or "")
        try:
            names = os.listdir(d)
        except Exception:
            names = []
        for n in names:
            if n == "logout-origin.json" or n.endswith(".observation.json"):
                ok1, why1 = _retire_one(os.path.join(d, n), ".retired")
                detail.append("%s=%s" % (n, "已清" if ok1 else why1))
    return done, "；".join(detail)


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

    WorkBuddy 5.12.3 起安装目录变成「launcher + versions\\<版本>\\WorkBuddy-app.exe」：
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


def secret_key(force=False):
    """取 AES-256 主密钥（32 字节）。失败缓存 60 秒，避免反复拉进程。"""
    if KEY_CACHE["key"] and not force:
        return KEY_CACHE["key"]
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
                           text=False, timeout=25)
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


def decrypt_tree(node, key=None, stats=None):
    """原地语义解密：把所有 $wbEncrypted 信封替换成明文值；失败保留原值。"""
    if stats is None:
        stats = {"ok": 0, "fail": 0}
    if isinstance(node, list):
        return [decrypt_tree(x, key, stats) for x in node]
    if isinstance(node, dict):
        if _is_env(node):
            try:
                k = key or secret_key()
                stats["ok"] += 1
                return open_envelope(_parse_env(node), k)
            except Exception as e:
                stats["fail"] += 1
                log("解密失败: %s" % str(e)[:120])
                return node
        return {k2: decrypt_tree(v, key, stats) for k2, v in node.items()}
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
        delay = 0.05
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(delay)
                delay = min(delay * 2.0, 1.0)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def current_uid():
    """当前登录账号 uid（account.uid 是明文字段，不需要解密）。"""
    try:
        obj = read_raw()
    except Exception:
        return ""
    return str(((obj or {}).get("account") or {}).get("uid") or "")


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
                uin=info.get("uin"), domain=info.get("domain"))
    return uid


def import_external_backups():
    """首次运行把 WorkDaddy 的历史备份导入本应用（只补缺，不覆盖本地）。"""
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

    为什么要有这个异常：写回一个服务端已注销的快照，等于当场把 WorkBuddy 踢下线；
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
                "该账号快照登录态已失效（%s）。写回去会让 WorkBuddy 当场掉登录，已拦住；"
                "请重新登录这个号再切。" % reason)
        if r.get("alive") is None:
            log("快照 %s 体检没结论（%s），按原逻辑继续写回" % (uid[:8], r.get("msg")))
        else:
            try:
                update_meta(uid, stale=False, stale_reason="")
            except Exception:
                pass
            log("快照 %s 体检通过（%s，%sms）" % (uid[:8], r.get("msg"), r.get("ms")))

    cur = auth_file()
    try:
        if os.path.exists(cur):
            _atomic_write(cur + ".prev", open(cur, "rb").read())
    except Exception:
        pass
    _atomic_write(cur, raw)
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
        raise RuntimeError("CDP 里没有可用页面（WorkBuddy 启动时带 --remote-debugging-port=%d 吗？）"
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


def reload_wb_page(uid="", wait=45):
    """清 URL accountSnapshot → Page.reload → 等 profile 变目标号。全程不重启 WB。"""
    c = _Cdp(_page_ws())
    try:
        c.call("Runtime.evaluate", {"expression": CLEAR_SNAPSHOT_JS, "returnByValue": True}, 10)
        c.call("Page.reload", {"ignoreCache": False}, 15)
    finally:
        c.close()
    time.sleep(3)
    deadline = time.time() + wait
    err = "刷新后没读到目标账号 profile"
    while time.time() < deadline:
        try:
            p = wb_profile()
            if p.get("uid"):
                if not uid or p["uid"] == uid:
                    return True, {"uid": p["uid"], "nickname": p.get("nickname", ""),
                                  "isPro": p.get("isPro")}
                err = "刷新后仍是 %s" % str(p["uid"])[:8]
        except Exception as e:
            err = "%s: %s" % (type(e).__name__, str(e)[:120])
        time.sleep(2)
    return False, {"error": err}


def wd_api_switch(uid, timeout=180):
    """可选退路：WorkDaddy daemon 在跑时借它的 /api/switch（它内部也带 CDP 刷新）。"""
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
        return False, {"error": "WorkDaddy daemon 不可用（无 token）"}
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
    return False, {"error": "WorkDaddy daemon 未监听"}


def seamless_switch(uid, reload=True, allow_restart=False, force=False):
    """无感切号总入口：自研写文件 + 自研 CDP 刷新；daemon 退路；不默认重启。

    force=True 跳过写回前的快照体检（面板上二次确认过的强制切号走这里）。
    快照被判死时返回 need_relogin=True，调用方据此提示「去重登」，不要重试。
    """
    uid = str(uid or "").strip()
    if not uid:
        return False, {"error": "缺少 uid"}
    if auth_write_disabled():
        return False, {"error": "切号已被硬闸关闭（auth_write_disabled=true），"
                                "WB 5.12.3 会因登录位被改写而强制登出，请人工登录",
                       "disabled": True}
    if uid == current_uid():
        return True, {"uid": uid, "skipped": True, "nickname": current_account().get("nickname", "")}
    t0 = time.time()
    try:
        backup_current()
        write_login_from_backup(uid, force=force)
    except SnapshotStaleError as e:
        log("拒绝切号 %s：%s" % (uid[:8], e))
        nm = ""
        try:
            nm = str(account_summary(uid).get("nickname") or "")
        except Exception:
            nm = ""
        return False, {"uid": uid, "error": str(e), "need_relogin": True,
                       "stale": True, "nickname": nm}
    except Exception as e:
        log("写登录文件失败: %s" % e)
        return False, {"error": "写登录文件失败: %s" % str(e)[:160]}
    if not reload:
        return True, {"uid": uid, "reloaded": False, "secs": round(time.time() - t0, 1)}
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
                ok, info = reload_wb_page(uid)
    if ok:
        log("无感切号完成 → %s (%s) 用时 %.1fs" % (info.get("nickname"), uid[:8], time.time() - t0))
        update_meta(uid, nickname=info.get("nickname"))
        return True, dict(info, reloaded=True, secs=round(time.time() - t0, 1))
    log("自研 CDP 刷新未成（%s），试 WorkDaddy daemon 退路" % str(info.get("error"))[:120])
    ok2, info2 = wd_api_switch(uid)
    if ok2:
        return True, dict(info2, fallback="wd-api", secs=round(time.time() - t0, 1))
    if allow_restart:
        log("两条无感路都失败，兜底重启 WorkBuddy")
        if restart_wb():
            return True, {"uid": uid, "mode": "restart-wb", "secs": round(time.time() - t0, 1)}
    return False, {"error": info.get("error") or info2.get("error") or "切换失败", "fallback_tried": True}


# -------------------------------------------------- WorkBuddy 进程归属（防互杀）
_WB_PORT_RE = re.compile(r"--remote-debugging-port(?:=|\s+)(\d+)", re.I)
_WB_PS_ARGS = ["powershell", "-NoProfile", "-NonInteractive", "-Command"]


def _wb_processes():
    """枚举 WorkBuddy 进程并解析各自的调试端口。

    返回 [{"pid": int, "port": int|None, "cmd": str, "is_main": bool, "port_known": bool}]。
    is_main=False 的是 Electron 的 --type= 子进程；port_known=False 表示拿不到命令行
    （PowerShell 被策略禁用等），这时无法判断归属，只能按"无端口实例"处理。
    """
    # 5.12.x 起安装目录变成 launcher + versions\<ver>\WorkBuddy-app.exe 结构：
    # 真正在跑的是 WorkBuddy-app.exe，只按 WorkBuddy.exe 找会永远返回空（(none)），
    # 于是 kill 无从下手 → 重启必然 wb_exited → CDP 9226 永远起不来。
    ps = ("@(Get-CimInstance Win32_Process | "
          "Where-Object { $_.Name -eq 'WorkBuddy.exe' -or $_.Name -eq 'WorkBuddy-app.exe' } | "
          "ForEach-Object { [pscustomobject]@{ pid=[int]$_.ProcessId; cmd=[string]$_.CommandLine } }) "
          "| ConvertTo-Json -Compress -Depth 3")
    raw = ""
    try:
        r = subprocess.run(_WB_PS_ARGS + [ps], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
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
                # 否则同一份 WorkBuddy 永远被判成 mixed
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
                               errors="replace", timeout=15)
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
    """按端口归属给当前 WorkBuddy 主进程分类，返回 (state, items)。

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
    """按端口归属安全终止 WorkBuddy，返回 (ok, detail)。

    只杀属于本应用 CDP 端口的实例，以及默认允许接管的无端口实例；带别家调试端口的
    实例默认不碰，避免 WorkDaddy(9222) 与 workmom(9226) 互杀。taskkill 返回码与进程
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
                               errors="replace", timeout=30)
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
    """兜底：重启 WorkBuddy（带 CDP 端口）。正常切号不需要。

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
        log("!! 重启 WorkBuddy 中止：%s" % detail)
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
        log("!! 重启 WorkBuddy 中止：%s" % detail)
        return False
    # 必须用真正的 Electron 主体启动：launcher（WorkBuddy.exe，仅 0.5MB）会把
    # --remote-debugging-port 整个吞掉，CDP 端口根本开不出来（和 0.8.5 修密钥探针
    # 是同一个坑）。_probe_bin 往 versions\<最新版本>\ 里找 WorkBuddy-app.exe，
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
        log("!! 启动 WorkBuddy 失败: %s" % detail)
        return False
    t0 = time.time()
    next_proc_check = t0 + 20
    while True:
        try:
            with _OPENER.open("http://127.0.0.1:%d/json/version" % port, timeout=3) as r:
                r.read()
            secs = time.time() - t0
            _save_restart_state(True, "", "cdp ready in %.1fs" % secs, port)
            log("WorkBuddy 已重启，CDP %d 就绪（%.1fs）" % (port, secs))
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
                log("!! WorkBuddy 启动后立即退出：%s" % detail)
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


def update_backup_auth(uid, new_auth):
    """把刷新后的 auth 密文回写进备份文件（用备份自身结构作模板）。"""
    p = backup_path(uid)
    raw = read_raw(p)
    plain = decrypt_tree(raw)
    plain["auth"] = new_auth
    sealed = encrypt_tree(plain, raw)
    _atomic_write(p, json.dumps(sealed, ensure_ascii=False, indent=2).encode("utf-8"))
    return True


def ensure_fresh_token(uid, force=False, min_ttl_h=20):
    """凭证保活：临期（默认 <20h）或 force 时刷新备份里的 accessToken。"""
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
    now = int(time.time() * 1000)
    fresh = exp and (exp - now) > min_ttl_h * 3600 * 1000
    if at and fresh and not force:
        return True, at, ""
    ok, nxt, err = refresh_token_of(auth)
    if not ok:
        return (bool(at) and not force), at, err
    try:
        update_backup_auth(uid, nxt)
    except Exception as e:
        return True, nxt.get("accessToken", at), "回写备份失败: %s" % str(e)[:100]
    return True, _tv(nxt, "accessToken", "access_token"), ""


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
    """第一步：申请 state + 授权链接（不退出、不打断当前 WorkBuddy）。"""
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
                uin=str(acc_data.get("uin") or ""), domain=str(token_data.get("domain") or ""))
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
# 口径对齐 WorkDaddy scripts/credit-segments.js：一个账号下可能挂着多个资源包，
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


def fetch_credits(uid, force=False, ttl=CREDIT_LIVE_TTL, save=True):
    """实时查单个账号余额。返回 {credits, at, from, err}；ttl 秒内复用缓存。"""
    now = int(time.time())
    store = load_credit_live()
    ent = dict(store.get(uid) or {})
    if ((not force) and ent.get("at") and (now - int(ent["at"])) < ttl
            and ent.get("credits") is not None and "segments" in ent):
        ent["from"] = "cache"
        return ent
    ok, tok, err = ensure_fresh_token(uid)
    if not ok or not tok:
        ent.update({"err": err or "无可用凭证", "from": "token"})
        return ent
    last = ""
    for url in credit_endpoints(tok):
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
                with _OPENER.open(req, timeout=20) as r:
                    body = r.read().decode("utf-8", "replace")
                    status = r.status
            except urllib.error.HTTPError as e:
                last = "HTTP %s" % e.code
                continue
            except Exception as e:
                last = "%s: %s" % (type(e).__name__, str(e)[:80])
                continue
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
            # 有效期留空，面板显示“有效期未知”，对齐 WorkDaddy daemon.js 的 other-credit 兜底。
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
            return dict(res)
    ent.update({"from": "fail", "err": last or "查询失败"})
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


def fetch_credits_many(uids, force=False, ttl=CREDIT_LIVE_TTL, concurrency=None):
    """批量取余额：一次读缓存、一次落盘，只有过期项才真正打接口。

    0.8.13：过期项改并发请求（credit_concurrency，默认 4）。
    实测单号 0.49s、9 号串行 5.28s（面板自动刷新慢的主因），3 并发 2.0s、6 并发 1.2s。
    并发只压缩等待时间，不改任何取数语义；并发期间子线程不落盘（save=False），
    由本函数最后统一写一次，避免多线程抢写同一个 credit-live.json 互相覆盖。
    """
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

    def _one_credit(u):
        try:
            return u, fetch_credits(u, force=True, ttl=0, save=False)
        except Exception as e:
            return u, {"uid": u, "from": "fail",
                       "err": "%s: %s" % (type(e).__name__, str(e)[:80])}

    n = int(concurrency or cfg().get("credit_concurrency") or 4)
    n = max(1, min(n, len(todo)))
    if n <= 1:
        res = [_one_credit(u) for u in todo]
    else:
        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=n) as ex:
                res = list(ex.map(_one_credit, todo))
        except Exception:
            res = [_one_credit(u) for u in todo]

    dirty = False
    for u, one in res:
        out[u] = one
        if one.get("credits") is not None:
            store[u] = dict(one)
            dirty = True
    if dirty:
        try:
            save_credit_live(store)
        except Exception:
            pass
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
# 接口口径照 WorkDaddy scripts/growth-daily.js + builtin/automations/buddy-travel.json：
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
                return None, "凭证失效（HTTP %s），先在 WorkBuddy 里重新登录这个号" % e.code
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
        ttl = int(ttl if ttl is not None else (cfg().get("buddy_ttl") or 90))
    except Exception:
        ttl = 90
    store = _buddy_read()
    ent = dict(store.get(uid) or {})
    if (not force) and ent.get("at") and (int(time.time()) - int(ent["at"])) < ttl and ent.get("state"):
        ent["from"] = "cache"
        return ent
    snap = buddy_probe(uid)
    snap["from"] = "live"
    store[uid] = snap
    _buddy_write(store)
    return snap


def _buddy_pool(uids, fn, concurrency=None):
    uids = [u for u in (uids or []) if u]
    n = int(concurrency or cfg().get("buddy_concurrency") or 3)
    n = max(1, min(n, max(1, len(uids))))
    out = {}
    if not uids:
        return out
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=n) as ex:
            futs = {ex.submit(fn, u): u for u in uids}
            for f, u in futs.items():
                try:
                    out[u] = f.result()
                except Exception as e:
                    out[u] = {"uid": u, "state": "unknown", "ok": False,
                              "msg": "%s: %s" % (type(e).__name__, e), "at": int(time.time())}
    except Exception:
        for u in uids:
            try:
                out[u] = fn(u)
            except Exception as e:
                out[u] = {"uid": u, "state": "unknown", "ok": False,
                          "msg": "%s: %s" % (type(e).__name__, e), "at": int(time.time())}
    return out


def buddy_snapshot_many(uids, force=False, concurrency=None):
    return _buddy_pool(uids, lambda u: buddy_snapshot(u, force=force), concurrency)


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


if __name__ == "__main__":
    ensure_dirs()
    import_external_backups()
    print("auth_file:", auth_file())
    print("current_uid:", current_uid())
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
