# -*- coding: utf-8 -*-
"""workmom · DSH 反代桥（0.9.7 起）

把 workmom 反代（127.0.0.1:18793）里的模型，点几下就写进 DeepSeek Harness(DSH)
的 provider 模型清单，让 DSH 里随时能选到 workmom 的模型。

为什么要有这个模块
------------------
以前给 DSH 加/换模型得手改 `~/.dsh/profiles/<profile>/cordis.patch.yml`：
缩进错一格整份配置就崩，glm-5.3 那坨 compat / thinkingFormat 还得照抄，
换一个模型抄一遍，非常容易抄错。这里把它变成面板上的几次点击。

三条硬底线
----------
1. **只做文本级手术**：cordis.patch.yml 是 patch 层，含注释、含用户手写内容、
   含 `!!js` 表达式。绝不整文件 yaml.dump 重写（会丢注释、改顺序、毁格式），
   只替换目标 provider 下 models 列表那一段字节，其它一个字符都不动。
2. **改前必备份，改后必校验，校验不过自动回滚**。备份留在 data/dsh_backup/。
3. **探测不看 HTTP 200 就下结论**：workmom relay 对未知模型名会静默回落成当前
   模型并照样返回 200（实测 glm-5.4 → 响应里 model 是 kimi-k3.1-pro）。所以必须
   比对响应体里的 model 字段，不等就是「回落」，等于白加。

对外函数
--------
list_profiles()                     列所有 DSH profile
snapshot(profile=None)              面板要的全部状态（配置/模型/进程/备份）
apply_models(...)                   加 / 换 / 删 模型（唯一写盘入口）
probe_model(model_id, base_url)     测某个模型在 relay 上是否真能打到
restart_dsh()                       重启 DSH 客户端
list_backups() / restore_backup()   备份列表 / 一键回滚
"""
import json
import os
import re
import shutil
import subprocess
import time
import traceback
import urllib.error
import urllib.request

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


def _hidden_kwargs():
    """控制台子进程（tasklist / taskkill …）的无窗口启动参数。

    本模块由面板（pythonw，无控制台）调用。父进程没有控制台时，Windows 会给
    任何新建的控制台程序**新分配一个可见的控制台窗口**，表现就是重启 DSH 的
    几秒里连闪好几个黑框（dsh_pids() 在等待循环里被反复 tasklist）。统一加
    CREATE_NO_WINDOW + STARTUPINFO(wShowWindow=0) 兜底，别只加其中一个。
    """
    kw = {}
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kw["creationflags"] = CREATE_NO_WINDOW
        kw["startupinfo"] = si
    return kw


BASE = os.path.dirname(os.path.abspath(__file__))
DATADIR = os.path.join(BASE, "data")
BACKUP_DIR = os.path.join(DATADIR, "dsh_backup")
STATE_FILE = os.path.join(DATADIR, "dsh_state.json")
LOGDIR = os.path.join(BASE, "logs")
LOG_FILE = os.path.join(LOGDIR, "panel_html.log")

USER_HOME = os.path.expanduser("~")
DSH_HOME = os.path.join(USER_HOME, ".dsh")
PROFILES_DIR = os.path.join(DSH_HOME, "profiles")
DEFAULT_EXE = r"D:\DSH\DeepSeek Harness.exe"
EXE_NAME = "DeepSeek Harness.exe"

MAX_BACKUPS = 20


class DshError(Exception):
    pass


def log(msg):
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("[%s] [dsh] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), str(msg)[:4000]))
    except Exception:
        pass


# ------------------------------------------------------------------ 小工具

def _now_tag():
    return time.strftime("%Y%m%d-%H%M%S")


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _read_lines(path):
    """读文件成行列表，记住原换行风格（CRLF / LF）。"""
    with open(path, "rb") as f:
        raw = f.read()
    txt = raw.decode("utf-8-sig") if raw[:3] == b"\xef\xbb\xbf" else raw.decode("utf-8")
    crlf = "\r\n" in txt
    lines = [ln.rstrip("\r") for ln in txt.split("\n")]
    return lines, crlf, (raw[:3] == b"\xef\xbb\xbf")


def _write_lines(path, lines, crlf, bom=False):
    """原子写：先写 .tmp 再 replace，中途断电也不会留半份配置。"""
    nl = "\r\n" if crlf else "\n"
    txt = nl.join(lines)
    data = txt.encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    tmp = path + ".wm.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_state(**kw):
    d = _state()
    d.update(kw)
    d["at"] = int(time.time())
    try:
        os.makedirs(DATADIR, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass


# ------------------------------------------------------------------ profile

def list_profiles():
    """列出所有 DSH profile：名字 + 配置文件路径 + 是否已存在 patch 文件。"""
    out = []
    if not os.path.isdir(PROFILES_DIR):
        return out
    for name in sorted(os.listdir(PROFILES_DIR)):
        d = os.path.join(PROFILES_DIR, name)
        if not os.path.isdir(d):
            continue
        p = os.path.join(d, "cordis.patch.yml")
        out.append({"name": name, "dir": d, "file": p, "exists": os.path.isfile(p),
                    "mtime": int(os.path.getmtime(p)) if os.path.isfile(p) else 0,
                    "size": os.path.getsize(p) if os.path.isfile(p) else 0})
    return out


def resolve_profile(name=None):
    """定 profile：显式给名字 > 上次用的 > desktop > 第一个。

    name 也接受一个 .yml 绝对路径（沙盘自测用：拿副本跑流程，不碰真实配置）。
    """
    if name and os.path.isfile(str(name)) and str(name).lower().endswith((".yml", ".yaml")):
        p = os.path.abspath(str(name))
        return {"name": os.path.basename(os.path.dirname(p)), "dir": os.path.dirname(p),
                "file": p, "exists": True, "mtime": int(os.path.getmtime(p)),
                "size": os.path.getsize(p)}
    profs = list_profiles()
    if not profs:
        raise DshError("没找到 DSH profile 目录：%s" % PROFILES_DIR)
    names = [p["name"] for p in profs]
    cand = [name, _state().get("last_profile"), "desktop", names[0]]
    for c in cand:
        if c and c in names:
            for p in profs:
                if p["name"] == c:
                    return p
    return profs[0]


# --------------------------------------------------- YAML 文本定位（不重写全文件）

def _find_key(lines, key, indent=None, start=0, end=None):
    end = len(lines) if end is None else end
    for i in range(start, end):
        s = lines[i].strip()
        if not s or s.startswith("#"):
            continue
        if indent is not None and _indent(lines[i]) != indent:
            continue
        if s == key + ":":
            return i, _indent(lines[i])
    return None, None


def _block_end(lines, idx, indent, limit=None):
    limit = len(lines) if limit is None else limit
    j = idx + 1
    while j < limit:
        if lines[j].strip() and _indent(lines[j]) <= indent:
            break
        j += 1
    return j


def _providers_span(lines):
    i, ind = _find_key(lines, "providers")
    if i is None:
        raise DshError("配置里没找到 providers 段（这份 patch 里没有 llm-pi-ai 配置？）")
    return i, ind, _block_end(lines, i, ind)


def _provider_spans(lines):
    i, ind, end = _providers_span(lines)
    kid = ind + 2
    out = []
    j = i + 1
    while j < end:
        l = lines[j]
        s = l.strip()
        if s and not s.startswith("-") and not s.startswith("#") and _indent(l) == kid and s.endswith(":"):
            key = s[:-1].strip().strip("\"'")
            kend = j + 1
            while kend < end:
                if lines[kend].strip() and _indent(lines[kend]) <= kid:
                    break
                kend += 1
            out.append({"key": key, "start": j, "end": kend, "indent": kid})
            j = kend
        else:
            j += 1
    return out


def _provider_attr(lines, span, attr):
    kid = span["indent"] + 2
    for i in range(span["start"] + 1, span["end"]):
        l = lines[i]
        s = l.strip()
        if s and _indent(l) == kid and s.startswith(attr + ":"):
            return s[len(attr) + 1:].strip().strip("\"'")
    return ""


def _pick_span(lines, spans, provider=None):
    """选 provider：显式指定 > 指向 workmom 反代(18793)的那个 > 第一个。"""
    if not spans:
        return None
    if provider:
        for s in spans:
            if s["key"] == provider:
                return s
    for s in spans:
        if "18793" in _provider_attr(lines, s, "baseURL"):
            return s
    return spans[0]


def _models_span(lines, span):
    """返回 (models 行号, models 缩进, 列表结束行号)；没有 models 返回 None。"""
    kid = span["indent"]
    for i in range(span["start"] + 1, span["end"]):
        l = lines[i]
        if l.strip() and _indent(l) == kid + 2 and l.strip() == "models:":
            mid, mind = i, kid + 2
            return mid, mind, _block_end(lines, mid, mind, span["end"])
    return None


def _item_id_name(item_lines):
    mid = name = ""
    for l in item_lines:
        s = l.strip()
        m = re.match(r"^- id:\s*(.+)$", s)
        if m and not mid:
            mid = m.group(1).strip().strip("\"'")
            continue
        m = re.match(r"^name:\s*(.+)$", s)
        if m and not name:
            name = m.group(1).strip().strip("\"'")
    return mid, (name or mid)


def _model_items(lines, mid, mind, mend):
    """把 models 列表切成「每个模型的原始文本块」，保留用户手写的字段。"""
    items, cur = [], None
    for i in range(mid + 1, mend):
        l = lines[i]
        if l.strip().startswith("- ") and _indent(l) == mind + 2:
            if cur:
                items.append(cur)
            cur = {"lines": [l]}
        elif cur is not None:
            cur["lines"].append(l)
    if cur:
        items.append(cur)
    out = []
    for it in items:
        while it["lines"] and not it["lines"][-1].strip():
            it["lines"].pop()
        mid_, name_ = _item_id_name(it["lines"])
        if not mid_:
            continue
        it["id"], it["name"] = mid_, name_
        out.append(it)
    return out


def _guess_thinking(model_id):
    s = (model_id or "").lower()
    if "glm" in s:
        return "zai"
    if "deepseek" in s:
        return "deepseek"
    return "openai"


def _template(indent, model_id, name=None, thinking=None, image=True,
              ctx=None, maxtok=None, minimalist=False):
    """造一个新模型条目。默认照 workmom 里 wb 段现有条目的风格来，字段不省略。"""
    pad = " " * indent
    pad2 = " " * (indent + 2)
    pad3 = " " * (indent + 4)
    name = name or model_id
    lines = ["%s- id: %s" % (pad, model_id), "%sname: %s" % (pad2, name)]
    if ctx:
        lines.append("%scontextWindow: %s" % (pad2, ctx))
    if maxtok:
        lines.append("%smaxTokens: %s" % (pad2, maxtok))
    if not minimalist:
        lines += [
            "%sreasoningEfforts:" % pad2,
            "%slow: low" % pad3,
            "%shigh: high" % pad3,
            "%smax: max" % pad3,
            "%sreasoningEffortsAutofilled: 0" % pad2,
            "%scompat:" % pad2,
            "%sthinkingFormat: %s" % (pad3, thinking or _guess_thinking(model_id)),
            "%ssupportsReasoningEffort: true" % pad3,
            "%sthinkingTokenBudgetField: thinking_token_budget" % pad3,
            "%ssupportsDeveloperRole: false" % pad3,
        ]
    lines.append("%sinput:" % pad2)
    lines.append("%s- text" % pad3)
    if image:
        lines.append("%s- image" % pad3)
    return lines


# ------------------------------------------------------------------ 读快照

def read_provider(profile=None, provider=None):
    """读某个 provider 的模型清单（纯读，不写）。"""
    prof = resolve_profile(profile)
    if not prof["exists"]:
        raise DshError("这个 profile 还没有 cordis.patch.yml：%s" % prof["file"])
    lines, crlf, bom = _read_lines(prof["file"])
    spans = _provider_spans(lines)
    if not spans:
        raise DshError("providers 段是空的")
    span = _pick_span(lines, spans, provider)
    if span is None:
        raise DshError("没找到可用的 provider")
    ms = _models_span(lines, span)
    items = _model_items(lines, ms[0], ms[1], ms[2]) if ms else []
    return {
        "profile": prof["name"], "file": prof["file"],
        "provider": span["key"],
        "providers": [{
            "key": s["key"],
            "displayName": _provider_attr(lines, s, "displayName"),
            "baseURL": _provider_attr(lines, s, "baseURL"),
            "api": _provider_attr(lines, s, "api"),
            "apiKeyEnv": _provider_attr(lines, s, "apiKeyEnv"),
            "n_models": len(_model_items(lines, *_models_span(lines, s))) if _models_span(lines, s) else 0,
        } for s in spans],
        "displayName": _provider_attr(lines, span, "displayName"),
        "baseURL": _provider_attr(lines, span, "baseURL"),
        "apiKeyEnv": _provider_attr(lines, span, "apiKeyEnv"),
        "models": [{"id": it["id"], "name": it["name"]} for it in items],
        "models_indent": ms[1] if ms else None,
    }


def dsh_exe():
    exe = str(_state().get("exe") or "")
    if exe and os.path.isfile(exe):
        return exe
    if os.path.isfile(DEFAULT_EXE):
        return DEFAULT_EXE
    return ""


def dsh_pids():
    """查 DSH 客户端进程 PID 列表（同名进程有多个子进程，全列出来）。"""
    pids = []
    try:
        cp = subprocess.run(["tasklist", "/FI", "IMAGENAME eq " + EXE_NAME, "/FO", "CSV", "/NH"],
                            capture_output=True, text=True, timeout=15,
                            encoding="gbk", errors="replace", **_hidden_kwargs())
        for ln in (cp.stdout or "").splitlines():
            parts = [p.strip('"') for p in ln.split('","')]
            if len(parts) >= 2 and parts[0].strip('"').lower() == EXE_NAME.lower():
                try:
                    pids.append(int(parts[1].strip('"')))
                except Exception:
                    pass
    except Exception:
        pass
    return pids


def list_backups(limit=20):
    out = []
    if not os.path.isdir(BACKUP_DIR):
        return out
    for fn in sorted(os.listdir(BACKUP_DIR), reverse=True):
        if not fn.endswith(".yml"):
            continue
        p = os.path.join(BACKUP_DIR, fn)
        try:
            st = os.stat(p)
        except Exception:
            continue
        out.append({"file": fn, "path": p, "size": st.st_size, "mtime": int(st.st_mtime)})
        if len(out) >= limit:
            break
    return out


def snapshot(profile=None, provider=None):
    """面板首屏要的全部状态。任何一项失败都不影响其它项。"""
    out = {"ok": True, "profiles": list_profiles(), "backups": list_backups(8),
           "dsh_home": DSH_HOME, "exe": dsh_exe(), "pids": dsh_pids(),
           "running": False, "error": ""}
    out["running"] = bool(out["pids"])
    try:
        info = read_provider(profile, provider)
        out.update(info)
        _save_state(last_profile=info["profile"])
    except Exception as e:
        out["ok"] = False
        out["error"] = "%s: %s" % (type(e).__name__, e)
        out.setdefault("providers", [])
        out.setdefault("models", [])
    return out


# ------------------------------------------------------------------ 写盘

def _backup(path):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    prof = os.path.basename(os.path.dirname(path))
    dst = os.path.join(BACKUP_DIR, "%s__%s.yml" % (prof, _now_tag()))
    shutil.copy2(path, dst)
    # 只留最近 MAX_BACKUPS 份
    files = [os.path.join(BACKUP_DIR, f) for f in os.listdir(BACKUP_DIR) if f.endswith(".yml")]
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    for p in files[MAX_BACKUPS:]:
        try:
            os.remove(p)
        except Exception:
            pass
    return dst


def _verify(path, provider, expect_ids):
    """写完立刻复核：能不能解析、模型 id 是不是正好是期望的那批。"""
    problems = []
    try:
        import yaml
        with open(path, encoding="utf-8-sig") as f:
            doc = yaml.safe_load(f)
        if not isinstance(doc, list):
            problems.append("整份文件解析出来不是 YAML 数组")
        else:
            found = None
            for ent in doc:
                if not isinstance(ent, dict):
                    continue
                cfg = ent.get("config")
                if isinstance(cfg, dict) and isinstance(cfg.get("providers"), dict):
                    pv = cfg["providers"].get(provider)
                    if isinstance(pv, dict):
                        found = [str((m or {}).get("id") or "") for m in (pv.get("models") or [])
                                 if isinstance(m, dict)]
            if found is None:
                problems.append("YAML 解析后没找到 providers.%s" % provider)
            elif found != expect_ids:
                problems.append("YAML 解析出的模型 %s 与期望 %s 不一致" % (found, expect_ids))
    except ImportError:
        pass
    except Exception as e:
        problems.append("YAML 解析失败：%s: %s" % (type(e).__name__, str(e)[:200]))
    # 文本级复核（不依赖 yaml 库）
    try:
        lines, _c, _b = _read_lines(path)
        spans = _provider_spans(lines)
        span = next((s for s in spans if s["key"] == provider), None)
        if span is None:
            problems.append("复读时找不到 provider %s" % provider)
        else:
            ms = _models_span(lines, span)
            ids = [it["id"] for it in (_model_items(lines, ms[0], ms[1], ms[2]) if ms else [])]
            if ids != expect_ids:
                problems.append("复读出的模型 %s 与期望 %s 不一致" % (ids, expect_ids))
    except Exception as e:
        problems.append("复读失败：%s: %s" % (type(e).__name__, str(e)[:200]))
    return problems


def apply_models(profile=None, provider=None, add=None, replace=None, remove=None,
                 dry_run=False, keep_template=True):
    """唯一写盘入口。

    add     [{'id','name','image','thinking','ctx','maxtok'}]  新增
    replace [{'old','new','name'}]                             替换（沿用旧条目其它字段）
    remove  ['model-id']                                        删除
    """
    add = list(add or [])
    replace = list(replace or [])
    remove = list(remove or [])
    if not (add or replace or remove):
        return {"ok": False, "msg": "没有要改的东西"}

    prof = resolve_profile(profile)
    if not prof["exists"]:
        return {"ok": False, "msg": "这个 profile 还没有 cordis.patch.yml：%s" % prof["file"]}
    lines, crlf, bom = _read_lines(prof["file"])

    spans = _provider_spans(lines)
    span = _pick_span(lines, spans, provider)
    if span is None:
        return {"ok": False, "msg": "providers 段是空的，没有可写的 provider"}
    want = span["key"]
    ms = _models_span(lines, span)
    if not ms:
        return {"ok": False, "msg": "provider %s 下没有 models 列表，先手动建一个再来自动化" % want}
    mid, mind, mend = ms
    items = _model_items(lines, mid, mind, mend)
    item_indent = mind + 2

    before = [it["id"] for it in items]
    changes = []

    # 1) 删
    for rid in remove:
        hit = [it for it in items if it["id"] == rid]
        if not hit:
            changes.append({"type": "remove", "id": rid, "ok": False, "note": "原来就没有"})
            continue
        items = [it for it in items if it["id"] != rid]
        changes.append({"type": "remove", "id": rid, "ok": True})

    # 2) 换
    for r in replace:
        old, new = str(r.get("old") or ""), str(r.get("new") or "").strip()
        if not old or not new:
            continue
        hit = next((it for it in items if it["id"] == old), None)
        if not hit:
            changes.append({"type": "replace", "id": old, "ok": False, "note": "原来就没有"})
            continue
        if old == new:
            changes.append({"type": "replace", "id": old, "ok": False, "note": "同一个名字"})
            continue
        if any(it["id"] == new for it in items):
            changes.append({"type": "replace", "id": old, "ok": False,
                            "note": "新模型 %s 已经在清单里了" % new})
            continue
        newlines = []
        for l in hit["lines"]:
            s = l.strip()
            if s.startswith("- id:"):
                newlines.append(re.sub(r"(- id:\s*).*$", r"\g<1>" + new, l))
            elif re.match(r"^name:", s) and (r.get("name") or hit["name"] in (old, hit["id"])):
                newlines.append(re.sub(r"(\s*name:\s*).*$", lambda m: m.group(1) + (r.get("name") or new), l))
            else:
                newlines.append(l)
        hit["lines"] = newlines
        hit["id"] = new
        changes.append({"type": "replace", "id": old, "ok": True, "new": new})

    # 3) 加
    for a in add:
        aid = str(a.get("id") or "").strip()
        if not aid:
            continue
        if any(it["id"] == aid for it in items):
            changes.append({"type": "add", "id": aid, "ok": False, "note": "已经在清单里了"})
            continue
        tpl = _template(item_indent, aid, a.get("name"), a.get("thinking"),
                        image=bool(a.get("image", True)),
                        ctx=a.get("ctx"), maxtok=a.get("maxtok"),
                        minimalist=not keep_template)
        items.append({"lines": tpl, "id": aid, "name": a.get("name") or aid})
        changes.append({"type": "add", "id": aid, "ok": True})

    after = [it["id"] for it in items]
    if after == before:
        return {"ok": False, "msg": "改动没有实际生效（检查模型名是否写错）",
                "changes": changes, "before": before, "after": after}

    # 拼回去：models 行之后到列表结束之间，换成新条目
    body = []
    for it in items:
        body.extend(it["lines"])
    new_lines = lines[:mid + 1] + body + lines[mend:]

    if dry_run:
        return {"ok": True, "msg": "演练：%s → %s" % (",".join(before), ",".join(after)),
                "changes": changes, "before": before, "after": after, "dry_run": True}

    backup = _backup(prof["file"])
    try:
        _write_lines(prof["file"], new_lines, crlf, bom)
    except Exception as e:
        return {"ok": False, "msg": "写盘失败：%s: %s" % (type(e).__name__, e), "changes": changes}

    problems = _verify(prof["file"], want, after)
    if problems:
        try:
            shutil.copy2(backup, prof["file"])
            log("校验不过，已回滚到备份 %s：%s" % (backup, "；".join(problems)))
            return {"ok": False, "changes": changes, "rolled_back": True,
                    "msg": "改完校验不过，已自动回滚（配置没坏）：%s" % "；".join(problems)[:300]}
        except Exception as e:
            return {"ok": False, "changes": changes,
                    "msg": "校验不过且回滚失败！请手动从 %s 还原：%s" % (backup, e)}

    log("DSH 配置已更新：%s / %s  %s → %s" % (prof["name"], want, before, after))
    return {"ok": True, "changes": changes, "before": before, "after": after,
            "backup": backup, "file": prof["file"], "provider": want,
            "msg": "%s 的 %s 模型：%d 个 → %d 个，已写入（备份 %s）"
                   % (prof["name"], want, len(before), len(after), os.path.basename(backup))}


def restore_backup(backup_file, profile=None):
    """把某个备份原样还原回 profile。"""
    prof = resolve_profile(profile)
    if not os.path.isfile(backup_file):
        cand = os.path.join(BACKUP_DIR, backup_file)
        if os.path.isfile(cand):
            backup_file = cand
        else:
            return {"ok": False, "msg": "备份文件不存在：%s" % backup_file}
    if not os.path.isfile(prof["file"]):
        return {"ok": False, "msg": "目标配置不存在：%s" % prof["file"]}
    try:
        cur = _backup(prof["file"])  # 回滚前也留一份现状
        shutil.copy2(backup_file, prof["file"])
        log("DSH 配置已回滚到 %s（回滚前现状存 %s）" % (backup_file, cur))
        return {"ok": True, "msg": "已回滚到 %s（回滚前的现状另存为 %s）"
                                   % (os.path.basename(backup_file), os.path.basename(cur))}
    except Exception as e:
        return {"ok": False, "msg": "回滚失败：%s: %s" % (type(e).__name__, e)}


# ------------------------------------------------------------------ 探测

def _chat_url(base_url):
    b = (base_url or "http://127.0.0.1:18793/v1").rstrip("/")
    if b.endswith("/v1"):
        return b + "/chat/completions"
    if "/v1/" in b:
        return b
    return b + "/v1/chat/completions"


def probe_model(model_id, base_url="http://127.0.0.1:18793/v1", api_key=None, timeout=40,
                force=False):
    """打一发最小请求，判断模型在 relay 上是否真的能用。

    重点：workmom relay 遇到不认识的模型名不会报错，而是静默回落成当前模型
    并照样返回 200。所以判断标准是「响应里的 model == 请求的 model」，
    只看 HTTP 状态码会被骗。

    force=True 时带上 `X-WM-Model` 头强制点名（server.py 的 resolve_model 对请求头
    不做「已判死」检查）。作用是：模型刚被写进白名单、但体检台账里还留着旧的死标记时，
    普通过滤会把它跳过，探活只能看到回落、看不到上游真正的错；带头就能直接问到上游，
    拿到 11102（没接这个模型）/ 11150（思考档位不支持）这类准确原因。
    """
    model_id = str(model_id or "").strip()
    if not model_id:
        return {"id": model_id, "ok": False, "state": "skip", "note": "模型名为空"}
    body = json.dumps({
        "model": model_id,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1, "stream": False,
    }).encode()
    headers = {"Content-Type": "application/json"}
    key = api_key or os.environ.get("WB_RELAY_API_KEY") or "x"
    headers["Authorization"] = "Bearer " + key
    if force:
        headers["X-WM-Model"] = model_id
    req = urllib.request.Request(_chat_url(base_url), data=body, headers=headers)
    t0 = time.time()
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        raw = resp.read()
        ms = int((time.time() - t0) * 1000)
        try:
            d = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return {"id": model_id, "ok": False, "state": "bad", "ms": ms,
                    "note": "返回不是 JSON：%s" % raw[:120]}
        used = str(d.get("model") or "")
        if used and used != model_id:
            return {"id": model_id, "ok": False, "state": "fallback", "ms": ms, "used": used,
                    "note": "回落成 %s（反代没有 %s，加了也等于没用）" % (used, model_id)}
        return {"id": model_id, "ok": True, "state": "ok", "ms": ms, "used": used or model_id,
                "note": "可用（%dms）" % ms}
    except urllib.error.HTTPError as e:
        ms = int((time.time() - t0) * 1000)
        try:
            txt = e.read()[:300].decode("utf-8", "replace")
        except Exception:
            txt = ""
        return {"id": model_id, "ok": False, "state": "http", "ms": ms, "status": e.code,
                "note": "HTTP %s：%s" % (e.code, txt[:160])}
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        return {"id": model_id, "ok": False, "state": "err", "ms": ms,
                "note": "%s: %s" % (type(e).__name__, str(e)[:160])}


def probe_many(ids, base_url=None, gap=0.3):
    """串行探多个（relay 上游对并发很敏感，串行慢一点但不会把会话打挂）。"""
    out = []
    for mid in ids:
        out.append(probe_model(mid, base_url or "http://127.0.0.1:18793/v1"))
        time.sleep(gap)
    return out


# ------------------------------------------------------------------ 反代白名单
#
# 客户端一上新模型，反代（server.py 的 _model_whitelist）认不出这个名字 →
# resolve_model() 静默回落成面板当前模型 → 客户端看到的还是老模型的回复，且
# HTTP 200，光看状态码永远发现不了。以前每加一个模型都要人肉：改 config.json
# 的 known_models → 重启 relay → 手测 → 写 DSH 配置。
#
# 这里把这套流程做成一次调用：写进 known_models → 等白名单缓存自然过期（5 秒，
# 不用重启 relay）→ 经反代实测 → 响应 model 不等于请求名就算失败 → 自动撤回。
# 「探测通过才留下」是硬约束：只加名字不验证，等于给客户端埋一个永远回落的坑。

CONFIG_FILE = os.path.join(BASE, "config.json")
WL_CACHE_TTL = 5.0  # server.py _WL_CACHE 的 TTL，改完 config 等它过期即可


def config_path():
    return CONFIG_FILE


def _load_config():
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_config(cfg):
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_FILE)


def relay_whitelist():
    """反代 config.json 里的 known_models（只读）。"""
    try:
        cfg = _load_config()
    except Exception as e:
        return {"ok": False, "msg": "读 config.json 失败：%s: %s" % (type(e).__name__, e)}
    ids = [str(x) for x in (cfg.get("known_models") or [])]
    return {"ok": True, "models": ids, "count": len(ids), "file": CONFIG_FILE,
            "default_model": cfg.get("default_model") or ""}


def wb_catalog():
    """客户端 product.json 里的 chat 模型（点选候选源）。

    只读不改；找不到就返回空列表，面板据此退回「手工输入模型名」。
    WorkBuddy 是版本化安装（D:\\Nworkbuddy\\versions\\5.12.3\\resources\\...），
    所以除了固定相对路径，还要按版本号倒序扫 versions/*/。
    """
    try:
        cfg = _load_config()
    except Exception:
        cfg = {}
    roots = []
    exe = str(cfg.get("wb_exe") or "")
    if exe:
        d = os.path.dirname(exe)
        roots += [d, os.path.dirname(d)]
    roots += [r"D:\Nworkbuddy", r"C:\Program Files\WorkBuddy",
              r"C:\Program Files (x86)\WorkBuddy"]

    rel = [r"resources\app.asar.unpacked\cli\product.json",
           r"resources\app.asar.unpacked\@genie\agent-harness\cli\product.json",
           r"resources\app.asar.unpacked\renderer\product.json",
           r"resources\product.json", r"product.json"]

    bases = []
    for d in roots:
        if not d or not os.path.isdir(d):
            continue
        bases.append(d)
        vdir = os.path.join(d, "versions")
        if os.path.isdir(vdir):
            def _vt(n):
                return [int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", n)]
            vs = sorted((x for x in os.listdir(vdir) if os.path.isdir(os.path.join(vdir, x))),
                        key=_vt, reverse=True)
            bases += [os.path.join(vdir, v) for v in vs]

    skip = ("codewise", "completion", "image", "video", "kling", "sora",
            "tts", "embed", "rerank", "default-", "vision-alpha")
    ids, src = [], ""
    for b in bases:
        for r in rel:
            p = os.path.join(b, r)
            if not os.path.isfile(p):
                continue
            try:
                with open(p, "r", encoding="utf-8-sig", errors="replace") as f:
                    doc = json.load(f)
            except Exception:
                continue
            got = []
            for m in ((doc.get("models") or []) if isinstance(doc, dict) else []):
                if not isinstance(m, dict):
                    continue
                mid = str(m.get("id") or "").strip()
                low = mid.lower()
                if not mid or mid in ("default", "auto") or any(s in low for s in skip):
                    continue
                if mid not in got:
                    got.append(mid)
            if got:
                for x in got:
                    if x not in ids:
                        ids.append(x)
                src = src or p
        if ids:
            break
    return {"ok": bool(ids), "models": ids, "source": src}


def _norm_id(s):
    """归一模型名：去前缀/后缀、转小写。客户端 UI 显示 GLM-5.4，上游只认 glm-5.4。"""
    t = str(s or "").strip().split("/")[-1].split(":")[-1].strip()
    return t.lower()


def whitelist_gaps():
    """客户端有、但反代白名单里还没有的模型（一键补齐的候选，只读）。"""
    wl = relay_whitelist()
    if not wl.get("ok"):
        return wl
    lower = [m.lower() for m in wl["models"]]
    cat = wb_catalog()
    gaps = [m for m in (cat.get("models") or []) if m.lower() not in lower]
    return {"ok": True, "gaps": gaps, "catalog_count": len(cat.get("models") or []),
            "catalog_source": cat.get("source") or "", "whitelist_count": len(wl["models"])}


def clear_dead(ids):
    """把模型在「模型体检台账」里的已判死记录清掉。

    必须做这一步：一个模型在进白名单之前被探过一次，反代认不出这名字就会回落到
    当前模型，探活判失败 → 台账记 alive=False（30 分钟内有效）。之后即使刚把它写进
    白名单，resolve_model() 仍会用 _model_known_dead() 把它跳过、继续回落，探活必然
    假失败，自动加白名单就时好时坏。这里在探活前先把这些死标记清干净。
    """
    tgt = set()
    for x in (ids or []):
        n = _norm_id(x)
        if n:
            tgt.add(n.lower())
    if not tgt:
        return {"ok": True, "cleared": []}
    try:
        import workmom_core as WM
    except Exception as e:
        return {"ok": False, "cleared": [], "msg": "导入 workmom_core 失败：%s" % e}
    cleared = []

    def fn(d):
        ms = d.get("models") or {}
        for k in list(ms.keys()):
            if str(k).strip().split("/")[-1].lower() in tgt:
                cleared.append(k)
                ms.pop(k, None)
        return True

    try:
        WM._mh_update(fn)
    except Exception as e:
        return {"ok": False, "cleared": cleared, "msg": "清台账失败：%s" % e}
    return {"ok": True, "cleared": cleared}


def _book_rec(m):
    """读体检台账里这个模型的记录（relay 亲自记的上游错误码）。"""
    try:
        import workmom_core as WM
        ms = (WM.model_health() or {}).get("models") or {}
    except Exception:
        return None
    rec = ms.get(_norm_id(m))
    return rec if isinstance(rec, dict) else None


def probe_strict(m, tries=5, need=4, timeout=45, gap=0.8, force=True):
    """探活可信化：多次探测 + 台账交叉验证。

    单次探活会被上游偶发骗过去。实测踩到的坑：`minimax-m2.5` 十次里九次回落，
    但偶尔一次返回 200 且 model 字段就是它，单次探测就"通过"了，写进白名单后客户端
    天天看到别的模型在回话。所以这里两道关：
    1) 台账交叉验证：relay 在上游报错时会把 alive=False + 错误码写进 model_health.json，
       只要探测期间出现该模型的新死记录，直接判失败并带上上游原始错误（11102 等）；
    2) 命中率：tries 次里至少 need 次响应 model 真的是它。
    """
    t0 = time.time()
    att = []
    hits = 0
    for i in range(max(1, int(tries))):
        r = probe_model(m, timeout=timeout, force=force)
        ok = bool(r.get("ok"))
        if ok:
            hits += 1
        att.append({"ok": ok, "state": r.get("state"),
                    "note": str(r.get("note") or "")[:160]})
        if i + 1 < max(1, int(tries)):
            time.sleep(gap)

    rec = _book_rec(m)
    if rec and rec.get("alive") is False:
        try:
            at = int(rec.get("at") or 0)
        except Exception:
            at = 0
        if at >= int(t0) - 2:
            code = str(rec.get("code") or "")
            msg = str(rec.get("msg") or rec.get("err") or "")[:160]
            return {"ok": False, "state": "dead",
                    "note": "上游报错 %s：%s" % (code or "?", msg), "attempts": att,
                    "code": code}

    if hits >= min(int(need), max(1, int(tries))):
        return {"ok": True, "state": "ok", "note": "%d/%d 次真实命中" % (hits, tries),
                "attempts": att}
    return {"ok": False, "state": "flaky",
            "note": "只 %d/%d 次真实命中，剩下都被回落成别的模型（不稳定，别加）"
                    % (hits, tries), "attempts": att}


def ensure_whitelist(ids, dry_run=False, wait=WL_CACHE_TTL + 1.0, timeout=45):
    """把一个或多个模型名加进反代白名单，并用反代实测确认真的能用。

    ids        : 模型名列表（大小写随便，内部统一转小写）
    dry_run    : 只报「会加什么 / 已有什么」，不写盘不探测
    返回       : {ok, added[], kept[], already[], failed[], before, after, backup, msg}
    """
    if isinstance(ids, str):
        ids = [ids]
    want_all = []
    for x in (ids or []):
        n = _norm_id(x)
        if n and n not in want_all:
            want_all.append(n)
    if not want_all:
        return {"ok": False, "msg": "没给模型名"}

    info = relay_whitelist()
    if not info.get("ok"):
        return info
    before = list(info["models"])
    lower_before = [m.lower() for m in before]
    already = [m for m in want_all if m in lower_before]
    todo = [m for m in want_all if m not in lower_before]

    if dry_run:
        return {"ok": True, "dry_run": True, "before": before,
                "to_add": todo, "already": already,
                "after": before + todo,
                "msg": "演练：%d 个已在白名单，%d 个待加入" % (len(already), len(todo))}
    if not todo:
        return {"ok": True, "before": before, "after": before, "added": [],
                "already": already, "failed": [],
                "msg": "这 %d 个模型本来就在白名单里" % len(already)}

    # 1) 备份 + 先写进去（不写就探不出来：反代会把陌生名字回落成当前模型）
    try:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        os.makedirs(DATADIR, exist_ok=True)
        backup = os.path.join(DATADIR, "config.bak_before_wl_%s.json" % stamp)
        shutil.copy2(CONFIG_FILE, backup)
    except Exception as e:
        return {"ok": False, "msg": "备份 config.json 失败，没敢动：%s: %s" % (type(e).__name__, e)}

    cfg = _load_config()
    cur = [str(x) for x in (cfg.get("known_models") or [])]
    for m in todo:
        if m not in [c.lower() for c in cur]:
            cur.append(m)
    cfg["known_models"] = cur
    try:
        _save_config(cfg)
    except Exception as e:
        return {"ok": False, "msg": "写 config.json 失败：%s: %s" % (type(e).__name__, e),
                "backup": backup}
    log("白名单预写入：%s → 现 %d 个（备份 %s）" % (todo, len(cur), os.path.basename(backup)))

    # 2) 先清体检台账里这些模型的死标记（不清就会被 resolve_model 跳过，探活假失败）
    cl = clear_dead(todo)
    log("清体检台账死标记：%s" % cl.get("cleared"))

    # 3) 等反代白名单缓存过期（5 秒），不重启 relay
    time.sleep(wait)

    # 4) 逐个实测：连续 3 次响应 model 都必须等于请求名才算过
    passed, failed = [], []
    for m in todo:
        r = probe_strict(m, timeout=timeout)
        if r.get("ok"):
            passed.append(m)
        else:
            note = str(r.get("note") or "")
            st = r.get("state")
            # 11150 = 模型名被上游认了，但这号当前「思考强度」档位它不吃。
            # 这种模型可以留在白名单（换档位/换号就能用），但不能算「探活通过」，
            # 否则等于骗自己。这里单独标出来，人看得懂。
            code = str(r.get("code") or "")
            if st in ("dead", "flaky") and code == "11150":
                st, note = "reasoning", "模型名有效，但当前账号思考档位不支持（11150）"
            elif st in ("dead", "flaky") and code == "11128":
                st, note = "channel", "上游随机渠道拦截（11128），重试一般能过"
            elif st in ("dead", "flaky") and code:
                st, note = ("notfound" if code == "11102" else st), note
            if "11102" in note or "service info not found" in note:
                st = "notfound"
                note = "上游根本没接这个模型（11102），加了也是回落"
            elif "11150" in note or "思考强度" in note:
                st = "reasoning"
                note = "模型名有效，但当前账号思考档位不支持（11150）"
            elif "11128" in note or "渠道校验" in note:
                st = "channel"
                note = "上游随机渠道拦截（11128），重试一般能过"
            failed.append({"id": m, "state": st, "note": note,
                           "attempts": r.get("attempts") or []})

    # 4) 没通的撤回，config 恢复成「原样 + 通过的」
    keep = [c for c in (before + passed)]
    if failed:
        cfg = _load_config()
        cfg["known_models"] = keep
        try:
            _save_config(cfg)
        except Exception as e:
            return {"ok": False, "msg": "回滚失败的模型写盘出错，请用备份还原：%s（%s）"
                                       % (backup, e), "backup": backup,
                    "added": passed, "failed": failed}

    msg = "白名单：加入 %d 个通过实测的模型" % len(passed)
    if already:
        msg += "，%d 个本来就有" % len(already)
    if failed:
        msg += "，%d 个没通过已撤回（%s）" % (
            len(failed), "；".join("%s:%s" % (f["id"], f["state"]) for f in failed))
    return {"ok": bool(passed) or not failed, "before": before, "after": keep,
            "added": passed, "already": already, "failed": failed,
            "backup": backup, "msg": msg}



# ------------------------------------------------------------------ 重启 DSH

def restart_dsh(wait_close=8):
    exe = dsh_exe()
    pids = dsh_pids()
    if not exe:
        return {"ok": False, "msg": "没找到 DSH 程序，请在面板里先设置路径（默认 %s）" % DEFAULT_EXE}
    killed = []
    if pids:
        try:
            cp = subprocess.run(["taskkill", "/IM", EXE_NAME, "/F"], capture_output=True,
                                text=True, timeout=20, encoding="gbk", errors="replace",
                                **_hidden_kwargs())
            killed = pids
            log("重启 DSH：已结束 %s，rc=%s" % (pids, cp.returncode))
        except Exception as e:
            return {"ok": False, "msg": "结束 DSH 失败：%s: %s" % (type(e).__name__, e)}
        t0 = time.time()
        while time.time() - t0 < wait_close:
            if not dsh_pids():
                break
            time.sleep(0.5)
    try:
        # DETACHED_PROCESS：不继承父进程控制台；CREATE_NO_WINDOW 再兜一层，
        # 免得 exe 带控制台子系统时又被分配可见窗口（用户看到的黑框之一）。
        subprocess.Popen([exe], cwd=os.path.dirname(exe), close_fds=True,
                         creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW,
                         startupinfo=_hidden_kwargs()["startupinfo"])
    except Exception as e:
        return {"ok": False, "msg": "启动 DSH 失败：%s: %s" % (type(e).__name__, e)}
    t0 = time.time()
    while time.time() - t0 < 25:
        if dsh_pids():
            break
        time.sleep(0.8)
    now = dsh_pids()
    if not now:
        return {"ok": False, "msg": "DSH 已关闭但没起来（可能被杀软/权限挡了），手动开一下：%s" % exe}
    log("重启 DSH 完成：新 PID %s" % now)
    return {"ok": True, "msg": "DSH 已重启（结束 %s，新 PID %s）" % (killed or "无", now[0]), "pids": now}


# ------------------------------------------------------------------ 自检

if __name__ == "__main__":
    print("=== profiles ===")
    for p in list_profiles():
        print(" ", p["name"], p["file"], "exists" if p["exists"] else "缺失", p["size"])
    print("=== exe ===", dsh_exe(), "pids:", dsh_pids())
    print("=== snapshot ===")
    s = snapshot()
    print(json.dumps({k: s.get(k) for k in ("ok", "error", "profile", "provider", "displayName",
                                            "baseURL", "apiKeyEnv", "running", "exe")},
                     ensure_ascii=False, indent=2))
    print("providers:", [(p["key"], p["displayName"], p["baseURL"], p["n_models"]) for p in s.get("providers") or []])
    print("models:", s.get("models"))
