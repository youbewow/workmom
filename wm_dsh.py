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
                            encoding="gbk", errors="replace")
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


def probe_model(model_id, base_url="http://127.0.0.1:18793/v1", api_key=None, timeout=40):
    """打一发最小请求，判断模型在 relay 上是否真的能用。

    重点：workmom relay 遇到不认识的模型名不会报错，而是静默回落成当前模型
    并照样返回 200。所以判断标准是「响应里的 model == 请求的 model」，
    只看 HTTP 状态码会被骗。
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
                                text=True, timeout=20, encoding="gbk", errors="replace")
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
        DETACHED = 0x00000008
        NEWGRP = 0x00000200
        subprocess.Popen([exe], cwd=os.path.dirname(exe), close_fds=True,
                         creationflags=DETACHED | NEWGRP)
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
