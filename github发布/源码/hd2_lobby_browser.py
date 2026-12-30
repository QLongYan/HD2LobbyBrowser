# -*- coding: utf-8 -*-
"""HD2 大厅搜索器 V34

游戏外进程用 Steam 的公共大厅列表（ISteamMatchmaking）列出《绝地潜兵2》的公开房间，
点「加入」通过 steam://joinlobby 让正在运行的游戏进房。

不读写游戏进程、不注入、不碰 EAC —— 只和 Steam 客户端说话。
依赖：Windows + Python 3.8+（只用标准库 ctypes / http.server）。
"""
import ctypes as C
import ctypes.wintypes as W
import io
import json
import os
import launch_helper
import memopt as MEMOPT
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import urllib.parse
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, urljoin

APP_ID = 553850
VERSION = 37
STEAMID_MIN = 76561197960265728
STEAMID_MAX = 76561202255233023

if getattr(sys, "frozen", False):
    HERE = os.path.dirname(os.path.abspath(sys.executable))     # exe 所在目录：可写文件放这
    RES = getattr(sys, "_MEIPASS", HERE)                        # 打包进去的只读数据
else:
    HERE = RES = os.path.dirname(os.path.abspath(__file__))
PLANETS = []
PLANETS_ZH = {}
FACTIONS = {}
for name, target in (("planets.json", "PLANETS"), ("planets_zh.json", "PLANETS_ZH"),
                     ("factions.json", "FACTIONS")):
    try:
        with open(os.path.join(RES, name), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if target == "PLANETS":
            PLANETS = data
        elif target == "PLANETS_ZH":
            PLANETS_ZH = {int(k): v for k, v in data.items()}
        else:
            FACTIONS = {int(k): v.get("f") for k, v in data.items()}
    except Exception:
        pass
SECTORS_ZH = {}
try:
    with open(os.path.join(RES, "sectors_zh.json"), "r", encoding="utf-8") as fh:
        SECTORS_ZH = json.load(fh)
except Exception:
    SECTORS_ZH = {}

GITHUB_REPO = "QLongYan/HD2LobbyBrowser"
GITHUB_PAGE = "https://github.com/" + GITHUB_REPO
GITHUB_API = "https://api.github.com/repos/" + GITHUB_REPO + "/releases/latest"
GITHUB_DL = GITHUB_PAGE + "/releases/latest/download/HD2LobbyBrowser.exe"
GITHUB_MIRRORS = ("https://ghproxy.net/", "https://gh-proxy.com/")   # 国内直连不通时兜底

# checked: 本次启动是否真的问过服务器；latest: 服务器上的最新版本号；error: 失败原因（空 = 正常）
VER_INFO = {"latest": None, "url": GITHUB_PAGE, "file": "", "checked": False,
            "name": "", "notes": "", "size": 0, "asset": "", "published": "",
            "error": "", "source": ""}
VER_DONE = threading.Event()


def _ver_json(url, timeout=6):
    """读自定义版本 JSON：{"latest":N,"url":"公告页","file":"exe 直链"}。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": "HD2LobbyBrowser", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def custom_update_source():
    """update_url.txt 里若配了 JSON 地址，返回它的内容；否则 None。"""
    try:
        with open(os.path.join(HERE, "update_url.txt"), "r", encoding="utf-8") as fh:
            lines = [x.strip() for x in fh.read().splitlines()]
    except Exception:
        return None
    urls = [x for x in lines if x and not x.startswith("#")]
    if not urls:
        return None
    try:
        data = _ver_json(urls[0])
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    return data


def fetch_github_release():
    """读 GitHub 最新 Release。返回 (最新版本号, exe 直链, 发布页)；没有 Release 时返回 (None, '', 仓库页)。"""
    req = urllib.request.Request(GITHUB_API, headers={
        "User-Agent": "HD2LobbyBrowser", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    tag = str(data.get("tag_name") or "")
    m = re.match(r"[vV]?\s*(\d+)", tag)          # 只认开头的版本号：v21 / 21 / V21.1
    latest = int(m.group(1)) if m else None
    # 附件优先取 zip（整包带数据文件），没有 zip 再退回单个 exe
    asset = ""
    asset_name, asset_size = "", 0
    for want in (".zip", ".exe"):
        for item in data.get("assets") or []:
            if str(item.get("name", "")).lower().endswith(want):
                asset = item.get("browser_download_url") or ""
                asset_name = str(item.get("name") or "")
                asset_size = int(item.get("size") or 0)
                break
        if asset:
            break
    body = str(data.get("body") or "").strip()
    VER_INFO.update({"name": str(data.get("name") or ""), "notes": body[:4000],
                     "size": asset_size, "asset": asset_name,
                     "published": str(data.get("published_at") or "")[:10]})
    return latest, asset, data.get("html_url") or GITHUB_PAGE


def check_update():
    """启动时检查最新版：优先 update_url.txt 自定义源，其次 GitHub Release。"""
    custom = custom_update_source()
    if custom:
        try:
            latest = int(custom.get("latest"))
        except Exception:
            latest = None
        VER_INFO.update({"latest": latest, "checked": True, "error": "",
                         "url": custom.get("url") or GITHUB_PAGE,
                         "file": custom.get("file") or "", "source": "custom"})
        VER_DONE.set()
        return
    try:
        latest, asset, page = fetch_github_release()
        VER_INFO.update({"latest": latest, "url": page, "file": asset,
                         "checked": True, "error": "", "source": "github"})
    except urllib.error.HTTPError as exc:
        # 404 = 仓库还没有 Release：当作"已是最新"，不吓用户
        VER_INFO.update({"latest": None, "checked": True,
                         "error": "" if exc.code == 404 else "HTTP %s" % exc.code,
                         "source": "github"})
    except Exception as exc:
        VER_INFO.update({"latest": None, "checked": True, "error": str(exc)[:120],
                         "source": "github"})
    finally:
        VER_DONE.set()


MISSION_HASH = {}
try:
    with open(os.path.join(RES, "mission_names.json"), "r", encoding="utf-8") as fh:
        MISSION_HASH = {str(k).lower(): v for k, v in json.load(fh).items()}
except Exception:
    MISSION_HASH = {}

# mission_hash -> 英文任务名（界面切到 EN 时用）
MISSION_HASH_EN = {}
try:
    with open(os.path.join(RES, "mission_names_en.json"), "r", encoding="utf-8") as fh:
        MISSION_HASH_EN = {str(k).lower(): v for k, v in json.load(fh).items()}
except Exception:
    MISSION_HASH_EN = {}

# 用户自建任务名：游戏更新新增任务后，界面上点「未识别任务」直接命名。
# 存在 exe 同目录，升级包不会覆盖（见 PKG_DENY）。
MISSION_CUSTOM_FILE = "mission_names_custom.json"


def mission_custom_path():
    return os.path.join(HERE, MISSION_CUSTOM_FILE)


def mission_custom_load():
    """把用户自建表合并进内置表；返回条数。文件不存在/损坏都当空表。"""
    try:
        with open(mission_custom_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return 0
    if not isinstance(data, dict):
        return 0
    n = 0
    for key, target in (("zh", MISSION_HASH), ("en", MISSION_HASH_EN)):
        table = data.get(key)
        if not isinstance(table, dict):
            continue
        for h, name in table.items():
            h = str(h).lower()
            if len(h) == 8 and isinstance(name, str) and name.strip():
                target[h] = name.strip()
                n += 1
    return n


def mission_custom_save(hash_hex, zh_name, en_name=""):
    """写入一条 任务哈希 -> 名称，原子替换；同时更新内存表。"""
    hash_hex = str(hash_hex or "").lower()
    zh_name = str(zh_name or "").strip()[:40]
    en_name = str(en_name or "").strip()[:60]
    if len(hash_hex) != 8 or any(c not in "0123456789abcdef" for c in hash_hex):
        return False
    if not zh_name:
        return False
    path = mission_custom_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    zh = data.get("zh") if isinstance(data.get("zh"), dict) else {}
    en = data.get("en") if isinstance(data.get("en"), dict) else {}
    zh[hash_hex] = zh_name
    if en_name:
        en[hash_hex] = en_name
    data["zh"], data["en"] = zh, en
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except Exception:
        return False
    MISSION_HASH[hash_hex] = zh_name
    if en_name:
        MISSION_HASH_EN[hash_hex] = en_name
    return True


mission_custom_load()

# 主目标 -> 任务名（930 房实测里唯一对应、且出现 >=3 次的才收）。
# 用途：游戏更新后同一任务换了环境/目标组合 → mission_hash 变新，但主目标不变，
# 这时用主目标把名字接上，避免整批显示「未识别」。
OBJ_NAME_FALLBACK = {
    "0291dd0a": ("启用石油开采", "Enable Oil Extraction"),
    "0794a7c5": ("核平育巢", "Nuke Nursery"),
    "1ffd39ea": ("潜入光能者巢穴", "Infiltrate Illuminate Lair"),
    "47d16d95": ("传播民主", "Spread Democracy"),
    "4c10b12e": ("终止非法广播", "Terminate Illegal Broadcast"),
    "4c3c2dc1": ("摧毁传送门", "Destroy Warp Gateways"),
    "53a9a016": ("歼灭机器人部队", "Eradicate Automaton Forces"),
    "64714d87": ("占领工业综合体", "Seize Industrial Complex"),
    "6c55ba02": ("消灭巨型者", "Eliminate Automaton Hulks"),
    "6e1bdc64": ("破坏空军基地", "Sabotage Air Base"),
    "7997522c": ("取回侦察机情报", "Retrieve Recon Craft Intel"),
    "89d44533": ("进行地质勘探", "Conduct Geological Survey"),
    "92944663": ("闪电战：摧毁光能者跃迁舰", "Blitz: Destroy Illuminate Warp Ships"),
    "9c3c8ba7": ("歼灭终结族虫群", "Eradicate Terminid Swarm"),
    "a0157c21": ("提取711元素", "Extract E-711"),
    "a79c3dcf": ("摧毁指挥地堡", "Destroy Command Bunkers"),
    "b469db1c": ("发射洲际弹道导弹", "Launch ICBM"),
    "c458cd4c": ("取回宝贵数据", "Retrieve Valuable Data"),
    "ca82b4ab": ("净化孵化巢", "Purge Hatcheries"),
    "cb37de71": ("搜寻并摧毁", "Search and Destroy"),
    "cd25868f": ("进行移动式 E-711 提取", "Conduct Mobile E-711 Extraction"),
    "ce493e55": ("击落主宰舰", "Take Down Overship"),
    "cf958efa": ("潜入光能者巢穴", "Infiltrate Illuminate Lair"),
    "d333e28d": ("破坏补给基地", "Sabotage Supply Bases"),
    "e4d3d6fa": ("搜寻并摧毁", "Search and Destroy"),
    "e54877fa": ("撤离高价值资产", "Evacuate High-Value Assets"),
    "fdab51c3": ("上传逃生舱数据", "Upload Escape Pod Data"),
    "ff976e5a": ("破坏有机等离子合成", "Sabotage Orgo-Plasma Synthesis"),
}

# 地图类型（场景）：mission_hash -> 唯一类型 1–5；部分任务有多种可能，单独存列表。
# 数据来自 Lobby-Browser 0.8.14 的游戏内任务表（野外/殖民地/城市/虫窝世界/巨型工厂）。
ENV_LABELS = {1: ("野外", "Wilderness"), 2: ("殖民地", "Colony"), 3: ("城市", "City"),
              4: ("虫窝世界", "Hive World"), 5: ("巨型工厂", "Megafactory")}
ENV_EXACT = {}     # hash -> 1..5（只有一个可能）
ENV_OPTIONS = {}   # hash -> [1,2,...]（多个可能，外部无法确定具体是哪个）
try:
    with open(os.path.join(RES, "env_types.json"), "r", encoding="utf-8") as fh:
        _env = json.load(fh)
    ENV_LABELS = {int(k): tuple(v) for k, v in (_env.get("labels") or {}).items()} or ENV_LABELS
    ENV_EXACT = {str(k).lower(): int(v) for k, v in (_env.get("exact") or {}).items()}
    ENV_OPTIONS = {str(k).lower(): [int(x) for x in (v or [])]
                   for k, v in (_env.get("options") or {}).items()}
except Exception:
    pass

# 变种类型：星球效果 galacticEffectId -> 变种 key。变种是星球级（不是房间级），
# 数据来自战争状态接口的 planetActiveEffects，名称表见 hd2api 的 planetEffects。
VAR_LABELS = {}     # key -> (中文, English)
EFFECT_VARIANT = {}  # "1243" -> "predator"
try:
    with open(os.path.join(RES, "variant_types.json"), "r", encoding="utf-8") as fh:
        _var = json.load(fh)
    VAR_LABELS = {k: tuple(v) for k, v in (_var.get("types") or {}).items()}
    EFFECT_VARIANT = {str(k): v for k, v in (_var.get("effects") or {}).items()}
except Exception:
    pass

# 星球 buff / 额外战备 / DSS / 行动变量效果名称表（社区表 helldivers-2/json 整理）：
# id -> {kind, zh, en, desc, desc_zh}；hazards：环境效果英文名 -> {zh, desc, desc_zh}
# trials：武器试验 type32 的 values[0] 哈希 -> 被试验的战备中文名（GWE 只给哈希，游戏里显示的「武器试验：xxx」靠这张表）
PLANET_EFFECTS = {}
PLANET_HAZARDS = {}
PLANET_TRIALS = {}
PLANET_WEATHER_BUILTIN = {}   # 星球 index -> [天气效果 key]（极暑/极寒/暴雨…，来自 community planets.json 的 weather_effects）
PLANET_WEATHER = {}
try:
    with open(os.path.join(RES, "planet_effects.json"), "r", encoding="utf-8") as fh:
        _pe = json.load(fh) or {}
    PLANET_EFFECTS = _pe.get("effects") or {}
    PLANET_HAZARDS = _pe.get("hazards") or {}
    PLANET_TRIALS = {str(k): dict(v) for k, v in (_pe.get("trials") or {}).items() if isinstance(v, dict)}
except Exception:
    PLANET_EFFECTS = {}
    PLANET_HAZARDS = {}
    PLANET_TRIALS = {}
try:
    with open(os.path.join(RES, "planet_weather.json"), "r", encoding="utf-8") as fh:
        _pw = json.load(fh) or {}
    PLANET_WEATHER_BUILTIN = {str(k): [str(x) for x in (v or [])]
                              for k, v in (_pw.get("weather") or {}).items()}
except Exception:
    PLANET_WEATHER_BUILTIN = {}
PLANET_WEATHER = {k: list(v) for k, v in PLANET_WEATHER_BUILTIN.items()}

# 天气效果 key（community 的 weather_effects）-> hazards 表里的英文名（中文名 / 说明都复用 hazards 表）
WEATHER_HAZARD = {
    "intense_heat": "Intense Heat", "extreme_cold": "Extreme Cold",
    "rainstorms": "Rainstorms", "thick_fog": "Thick Fog",
    "sandstorms": "Sandstorms", "blizzards": "Blizzards",
    "acid_storms": "Acid Storms",
}

# ---- 行动变量 / 效果名称目录：自动更新，不随 exe 更新 ----
# 内置 planet_effects.json 只是兜底；运行时还会自动拉三份数据并合并：
#   1) 官方 GalacticWarEffects（effectType 分类）→ 官方新增的效果 id 也能自动识别成 武器试验 / DSS 临时装备 等；
#   2) 社区英文效果表（helldivers-2/json，含中文说明）→ 补新 id 的英文名/说明；
#   3) 本仓库 github发布/源码/planet_effects.json（可选）→ 中文名热更新层，改 JSON 即可，不用重打 exe。
PLANET_EFFECTS_BUILTIN = {k: dict(v) for k, v in PLANET_EFFECTS.items()}
PLANET_HAZARDS_BUILTIN = {k: dict(v) for k, v in PLANET_HAZARDS.items()}
PLANET_TRIALS_BUILTIN = {k: dict(v) for k, v in PLANET_TRIALS.items()}
EFFECT_CATALOG_FILE = "effect_catalog_cache.json"
EFFECT_CATALOG_TTL = 6 * 3600
GWE_URL = "https://api.live.prod.thehelldiversgame.com/api/WarSeason/GalacticWarEffects"
COMMUNITY_FX_URLS = (
    "https://cdn.jsdelivr.net/gh/helldivers-2/json@master/effects/planetEffects.json",
    "https://raw.githubusercontent.com/helldivers-2/json/master/effects/planetEffects.json",
    "https://ghproxy.net/https://raw.githubusercontent.com/helldivers-2/json/master/effects/planetEffects.json",
)
# 社区星球表：里面 weather_effects 是「极暑 / 极寒 / 暴雨 …」这套天气效果（官方 /api/v1/planets 只给环境灾害，不给天气）
COMMUNITY_PLANET_URLS = (
    "https://cdn.jsdelivr.net/gh/helldivers-2/json@master/planets/planets.json",
    "https://raw.githubusercontent.com/helldivers-2/json/master/planets/planets.json",
    "https://ghproxy.net/https://raw.githubusercontent.com/helldivers-2/json/master/planets/planets.json",
)
_REMOTE_FX_REL = "github发布/源码/planet_effects.json"
REMOTE_FX_URLS = (
    "https://raw.githubusercontent.com/" + GITHUB_REPO + "/main/" + urllib.parse.quote(_REMOTE_FX_REL),
    "https://cdn.jsdelivr.net/gh/" + GITHUB_REPO + "@main/" + urllib.parse.quote(_REMOTE_FX_REL),
    "https://ghproxy.net/https://raw.githubusercontent.com/" + GITHUB_REPO + "/main/" + urllib.parse.quote(_REMOTE_FX_REL),
)
EFFECT_CATALOG = {"at": 0.0, "gwe": {}, "community": {}, "overlay_effects": {},
                  "overlay_hazards": {}, "trials": {}, "weather": {}, "src": ""}
EFFECT_LOCK = threading.RLock()
_MOD_TYPES = {1, 5, 12, 21, 23, 25, 45, 47, 48, 49, 51, 54, 55, 56, 59, 61, 63, 67, 69, 73, 76, 80, 83, 92}
_DSS_TYPES = {36, 87, 88, 89}
_AUG_TYPES = {32}


def _gwe_generic(eid, etype, name_hash=0):
    """官方 GWE 目录里新出现、本地/社区都还没有名字的 id：按 effectType 给通用中文分类。"""
    if etype in _AUG_TYPES:
        if int(name_hash or 0) == 1181673243:      # WEAPONS EXPERIMENTATION（武器试验）
            return {"kind": "mod", "en": "WEAPONS EXPERIMENTATION", "zh": "武器试验",
                    "desc": "High Command has authorized the temporary addition of a Stratagem to all Helldiver loadouts.",
                    "desc_zh": "完成指定战略配备的试验后，可供所有绝地潜兵使用。", "auto": 1}
        return {"kind": "aug", "en": "ARSENAL AUGMENTATION", "zh": "额外战备",
                "desc": "High Command has authorized the temporary addition of a Stratagem to all Helldiver loadouts.",
                "desc_zh": "额外战备：任务期间全员免费获得指定战略配备（不占战备栏位，可直接调用）。", "auto": 1}
    if etype in _DSS_TYPES:
        # 没名字的 DSS 类内部效果不编占位名（否则星球行动变量会多出游戏里没有的「DSS 临时装备」）
        return None
    if etype == 94:
        return {"kind": "mod", "en": "EXPERIMENTAL STRATAGEM MODIFIER", "zh": "战备变体",
                "desc": "An experimental variant of a stratagem is active on this planet.",
                "desc_zh": "该星球上的战略配备出现实验性变体。", "auto": 1}
    # 其余数值型修饰符（type 21/23/56/69/73/76…）没有可读名称时不硬造，直接跳过；
    # 等社区表 / 远程中文层收录了再显示。
    return None


def _apply_trial(item, values):
    """武器试验（GWE type 32 + nameHash=WEAPONS EXPERIMENTATION）：values[0] 是被试验战备的哈希，
    在 trials 表里查得到中文名时，把标题写成「武器试验：轨道裁纸秀」，说明按截图原文补全。"""
    try:
        th = int((values or [0])[0])
    except Exception:
        return item
    tr = (PLANET_TRIALS.get(str(th)) or {})
    zh = str(tr.get("zh") or "").strip()
    if not zh:
        return item
    en = str(tr.get("en") or zh).strip()
    item["zh"] = "武器试验：" + zh
    item["en"] = "WEAPONS EXPERIMENTATION: " + en
    item["desc_zh"] = zh + "：战略配备可供所有绝地潜兵使用。"
    item["desc"] = "High Command has authorized the temporary addition of the \"" + en + "\" Stratagem to all Helldiver loadouts."
    return item


def _rebuild_effect_tables():
    """内置表 ← 远程中文热更新层 ← 社区英文表 ← 官方 GWE 分类兜底，合并成当前生效表。"""
    global PLANET_EFFECTS, PLANET_HAZARDS, PLANET_TRIALS, PLANET_WEATHER
    eff = {k: dict(v) for k, v in PLANET_EFFECTS_BUILTIN.items()}
    hz = {k: dict(v) for k, v in PLANET_HAZARDS_BUILTIN.items()}
    trials = {k: dict(v) for k, v in PLANET_TRIALS_BUILTIN.items()}
    weather = {k: list(v) for k, v in PLANET_WEATHER_BUILTIN.items()}
    cat = EFFECT_CATALOG
    for k, v in (cat.get("overlay_effects") or {}).items():
        if isinstance(v, dict) and (v.get("zh") or v.get("en")):
            item = dict(v)
            item["kind"] = item.get("kind") or "mod"
            eff[str(k)] = item
    for k, v in (cat.get("overlay_hazards") or {}).items():
        if isinstance(v, dict) and v.get("zh"):
            hz[str(k)] = dict(v)
    for k, v in (cat.get("trials") or {}).items():
        if isinstance(v, dict) and v.get("zh"):
            trials[str(k)] = dict(v)
    for k, v in (cat.get("weather") or {}).items():
        if isinstance(v, list) and v:
            weather[str(k)] = [str(x) for x in v if x and x != "normal_temp"]
    gwe = cat.get("gwe") or {}
    for k, v in (cat.get("community") or {}).items():
        if k in eff or not isinstance(v, dict):
            continue
        name = str(v.get("name") or "").strip()
        if not name:
            continue
        info = gwe.get(k) or {}
        etype = int(info.get("type") or 0)
        upper = name.upper()
        if upper.startswith("ARSENAL AUGMENTATION"):
            kind = "aug"
        elif etype in _AUG_TYPES:
            kind = "mod" if int(info.get("name_hash") or 0) == 1181673243 else "aug"
        elif etype in _DSS_TYPES:
            kind = "dss"
        elif etype in _MOD_TYPES or etype == 94:
            kind = "mod"
        else:
            continue                         # 敌情 / 地标等 presence 不进行动变量
        eff[k] = {"kind": kind, "en": name, "zh": name,
                  "desc": str(v.get("description") or ""), "desc_zh": "", "auto": 1}
        if kind == "mod" and etype in _AUG_TYPES and int(info.get("name_hash") or 0) == 1181673243:
            _apply_trial(eff[k], info.get("values"))
    with EFFECT_LOCK:
        PLANET_TRIALS = trials
        PLANET_WEATHER = weather
    for k, v in gwe.items():
        if not isinstance(v, dict):
            continue
        etype = int(v.get("type") or 0)
        nsh = int(v.get("name_hash") or 0)
        item = eff.get(k)
        if item is None:
            item = _gwe_generic(k, etype, nsh)
            if not item:
                continue
            eff[k] = item
        # 内置 / 社区 / 热更新层里只写了通用「武器试验」的，按 GWE values[0] 补成「武器试验：轨道裁纸秀」
        if etype in _AUG_TYPES and nsh == 1181673243 and item.get("kind") == "mod" \
                and str(item.get("zh") or "") in ("武器试验", "WEAPONS EXPERIMENTATION", ""):
            _apply_trial(item, v.get("values"))
    with EFFECT_LOCK:
        PLANET_EFFECTS = eff
        PLANET_HAZARDS = hz


def _http_json(url, timeout=6):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _load_effect_catalog():
    try:
        with open(os.path.join(HERE, EFFECT_CATALOG_FILE), "r", encoding="utf-8") as fh:
            d = json.load(fh)
        if isinstance(d, dict):
            EFFECT_CATALOG.update({k: d.get(k) if d.get(k) is not None else EFFECT_CATALOG.get(k)
                                   for k in ("at", "gwe", "community", "overlay_effects",
                                             "overlay_hazards", "trials", "weather", "src")})
            _rebuild_effect_tables()
    except Exception:
        pass


def _save_effect_catalog():
    try:
        path = os.path.join(HERE, EFFECT_CATALOG_FILE)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(EFFECT_CATALOG, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def refresh_effect_catalog(force=False):
    """拉官方 GWE + 社区英文表 + 远程中文热更新层（失败各自忽略，保留旧数据）。"""
    now = time.time()
    if not force and EFFECT_CATALOG.get("at") and now - float(EFFECT_CATALOG.get("at") or 0) < EFFECT_CATALOG_TTL:
        return False
    if not EFFECT_LOCK.acquire(blocking=False):
        return False
    try:
        now = time.time()
        if not force and EFFECT_CATALOG.get("at") and now - float(EFFECT_CATALOG.get("at") or 0) < EFFECT_CATALOG_TTL:
            return False
        gwe, community, overlay_e, overlay_h, overlay_t, overlay_w = {}, {}, {}, {}, {}, {}
        weather = {}
        src = []
        try:
            data = _http_json(GWE_URL, timeout=6)
            if isinstance(data, list):
                for x in data:
                    if not isinstance(x, dict):
                        continue
                    try:
                        gwe[str(int(x.get("id")))] = {"type": int(x.get("effectType") or 0),
                                                      "name_hash": int(x.get("nameHash") or 0),
                                                      "values": list(x.get("values") or [])[:2]}
                    except Exception:
                        continue
                if gwe:
                    src.append("gwe")
        except Exception:
            pass
        for url in COMMUNITY_FX_URLS:
            try:
                d = _http_json(url, timeout=6)
                if isinstance(d, dict) and d:
                    community = {str(k): {"name": str((v or {}).get("name") or ""),
                                          "description": str((v or {}).get("description") or "")}
                                 for k, v in d.items() if isinstance(v, dict)}
                    src.append("community")
                    break
            except Exception:
                continue
        for url in COMMUNITY_PLANET_URLS:
            try:
                d = _http_json(url, timeout=8)
                if isinstance(d, dict) and d:
                    for k, v in d.items():
                        if not isinstance(v, dict):
                            continue
                        ws = [str(x) for x in (v.get("weather_effects") or []) if x and x != "normal_temp"]
                        if ws:
                            weather[str(k)] = ws
                    if weather:
                        src.append("planets")
                    break
            except Exception:
                continue
        for url in REMOTE_FX_URLS:
            try:
                d = _http_json(url, timeout=5)
                if isinstance(d, dict) and isinstance(d.get("effects"), dict):
                    overlay_e = d.get("effects") or {}
                    overlay_h = d.get("hazards") or {}
                    overlay_t = d.get("trials") or {}
                    overlay_w = d.get("weather") or {}
                    src.append("overlay")
                    break
            except Exception:
                continue
        upd = {}
        if gwe:
            upd["gwe"] = gwe
        if community:
            upd["community"] = community
        if overlay_e:
            upd["overlay_effects"] = overlay_e
        if overlay_h:
            upd["overlay_hazards"] = overlay_h
        if overlay_t:
            upd["trials"] = overlay_t
        if overlay_w:
            upd["weather"] = overlay_w
        if weather:
            upd["weather"] = weather
        if src:
            upd.update({"at": time.time(), "src": "+".join(src)})
        else:
            upd["at"] = time.time() - EFFECT_CATALOG_TTL + 600      # 全失败：10 分钟后再试
        EFFECT_CATALOG.update(upd)
        _save_effect_catalog()
        _rebuild_effect_tables()
        if src:
            try:
                PLANET_STATE_CACHE.update({"at": 0.0, "data": None})   # 目录变了，星球状态缓存作废
            except Exception:
                pass
        return bool(src)
    finally:
        EFFECT_LOCK.release()


def warm_effect_catalog():
    """启动后台线程：先拉一次，之后每 6 小时刷一次（只更新名称目录，不重打 exe）。"""
    def run():
        while True:
            try:
                refresh_effect_catalog(force=True)
            except Exception:
                pass
            time.sleep(EFFECT_CATALOG_TTL)
    threading.Thread(target=run, daemon=True).start()


_load_effect_catalog()

PLANET_NAME = {p["i"]: p["n"] for p in PLANETS}
PLANET_SECTOR = {p["i"]: p["s"] for p in PLANETS}

FACTION_SHORT = {"Terminids": "虫族", "Automatons": "机器人", "Illuminate": "光能族"}
FACTION_SHORT_EN = {"Terminids": "Terminids", "Automatons": "Automatons", "Illuminate": "Illuminate"}
DIFF_CN = {
    1: "1 轻松", 2: "2 简单", 3: "3 中等", 4: "4 有挑战性", 5: "5 困难",
    6: "6 极端", 7: "7 自杀式任务", 8: "8 不可能", 9: "9 绝地潜兵", 10: "10 超级绝地潜兵",
}
DIFF_EN = {
    1: "1 Trivial", 2: "2 Easy", 3: "3 Medium", 4: "4 Challenging", 5: "5 Hard",
    6: "6 Extreme", 7: "7 Suicide Mission", 8: "8 Impossible", 9: "9 Helldive",
    10: "10 Super Helldive",
}
REGION_CN = {"AS": "亚洲", "NA": "北美", "EU": "欧洲", "SA": "南美", "OC": "大洋洲",
             "AF": "非洲", "ME": "中东"}
REGION_EN = {"AS": "Asia", "NA": "N. America", "EU": "Europe", "SA": "S. America",
             "OC": "Oceania", "AF": "Africa", "ME": "Middle East"}

KEY_PLANET = b"12"
KEY_DIFF = b"17"        # 难度 1–10（游戏自己的难度筛选键，旧 mod 也用它）；键 9 不是难度
KEY_REGION = b"21"
KEY_KIND = b"1"
KEY_PRIV = b"19"        # 匹配隐私：0=公开 1=好友 2=私密（实测可作 Steam 过滤器）
KEY_PACKET = b"10"      # 任务数据包（f3fb/f3fc… 十六进制）：含阵营/难度/mission_hash
KIND_STEAM = "f8c9037f96047f7a"   # 跨平台关闭（Steam 直连），此时键 3 是房主 SteamID
PACKET_FACTION = (20, 22)   # 包里字符下标（半开区间）：阵营 2/3/4
PACKET_DIFF = (22, 24)      # 难度 1–10
PACKET_HASH = (52, 60)      # mission_hash，8 位十六进制


def primary_objective(packet):
    """任务包里的第一个目标哈希（4 字节 8 位十六进制）。取不到返回 ""。

    第 63–64 位是目标个数，目标从第 65 位起每个 8 个十六进制字符；
    第一个目标就是这局任务的主目标，跨房间稳定（930 房实测）。
    """
    if not packet or len(packet) < 72 or not packet.startswith("f3"):
        return ""
    try:
        n = int(packet[62:64], 16)
    except ValueError:
        return ""
    if not 1 <= n <= 24 or len(packet) < 64 + n * 8:
        return ""
    obj = packet[64:72].lower()
    if len(obj) != 8 or any(c not in "0123456789abcdef" for c in obj):
        return ""
    return obj


def parse_packet(packet):
    """解析大厅键 10 的任务数据包 → (阵营, 难度, mission_hash)。

    非任务包 / 字段非法时对应项返回 None 或 ""，调用方自己兜底。
    """
    if not packet or len(packet) < 64 or not packet.startswith("f3"):
        return None, None, ""
    try:
        fac = int(packet[PACKET_FACTION[0]:PACKET_FACTION[1]], 16)
        dif = int(packet[PACKET_DIFF[0]:PACKET_DIFF[1]], 16)
    except ValueError:
        return None, None, ""
    h = packet[PACKET_HASH[0]:PACKET_HASH[1]].lower()
    if not 2 <= fac <= 4:
        fac = None
    if not 1 <= dif <= 10:
        dif = None
    if len(h) != 8 or any(c not in "0123456789abcdef" for c in h):
        h = ""
    return fac, dif, h


# ---------------------------------------------------------------- 界面文案
I18N = {
    "zh": {
        "title": "HD2 大厅搜索器",
        "state_ready": "准备中…",
        "state_query": "查询中…",
        "state_fail": "失败",
        "state_rooms": "个房间",
        "state_joined": "已进入房间",
        "mine": "你在房间 ",
        "no_mine": "游戏不在房间",
        "mine_clear": "点击取消高亮",
        "planet": "全部星球",
        "diff": "全部难度",
        "diff0": "未选任务",
        "front": "战线",
        "region": "地区",
        "plat": "平台",
        "region_btn": "地区选择",
        "r_tip": "可多选；不勾 = 全部地区",
        "plat_btn": "平台选择",
        "pl_tip": "可多选；不勾 = 全部平台",
        "refresh": "刷新",
        "save_preset": "保存预设",
        "preset_btn": "预设",
        "preset_ph": "预设名称（最多 16 字）",
        "preset_save_new": "保存当前",
        "preset_empty": "还没有预设，先起个名字保存一个",
        "preset_full": "最多存 9 个预设，先删掉一个",
        "preset_cur": "当前",
        "preset_del_confirm": "删除预设「{n}」？",
        "preset_need_name": "先填预设名称",
        "preset_switched": "已切换到「{n}」",
        "zoom_tip": "界面缩放（不同屏幕/分辨率可调）",
        "autoquit_btn": "随游戏关闭而自动关闭软件",
        "autoquit_tip": "默认开启：游戏进程结束时本软件自动关闭（游戏退出时弹出报错窗的话，等报错窗关闭、进程消失后才退）。关掉则软件常驻，手动关。",
        "side_title": "侧栏",
        "side_open": "高级 ▾",
        "side_close": "收起 ▸",
        "sec_update": "更新预览",
        "sec_planet": "星球状态",
        "upd_found": "发现新版本 V{n}",
        "upd_none": "已是最新版 V{n}",
        "upd_chk_fail": "检查更新失败",
        "upd_go": "一键更新并重启",
        "upd_gh": "前往 GitHub Release",
        "upd_later": "稍后提醒",
        "upd_later_done": "已延后提醒（V{n}）",
        "upd_notes_none": "（作者没有填写更新说明）",
        "upd_retry": "重试",
        "planet_tip": "统计三线各自游玩人数前 4 的星球（最多 12 颗）；列出变种、增益、额外战备与行动变量（天气如极暑、地震、武器试验：轨道裁纸秀等）；同一星区、效果相同的星球合并显示。每 10 分钟自动刷新一次。行动限制条件为行动级随机词条，公开接口不提供，需在游戏内查看。",
        "planet_no_data": "暂时取不到战争状态数据，稍后点「刷新」",
        "planet_buffs": "增益",
        "planet_augs": "额外战备",
        "planet_none": "无特殊增益 / 额外战备",
        "planet_merged": "{n} 颗同星区同效果，合并显示",
        "planet_dss": "民主空间站（DSS）",
        "planet_people": "{n} 人",
        "planet_load_fail": "星球状态读取失败",
        "planet_updated": "更新于 {t}",
        "planet_combat_n": "当前战斗星球 {n} 颗（已占领的星球不会有任务，查询只扫描这些星球）",
        "refreshing": "刷新中…",
        "planet_group_var": "变种",
        "planet_group_buff": "增益",
        "planet_group_aug": "额外战备",
        "planet_group_mod": "行动变量",
        "query_title": "查询星球",
        "query_tip": "帮房主快速找到想玩的关卡：选定条件后查询，找出对应星球与星区，去那颗星球建房间即可。",
        "query_front": "战线",
        "query_mission": "任务",
        "query_variant": "变种",
        "query_diff": "难度",
        "query_pick": "选择…",
        "query_selected": "已选 {n} 项",
        "query_search": "搜索…",
        "query_empty": "没有可选项",
        "query_go": "查询",
        "query_clear": "清空",
        "query_running": "正在扫描… {a}/{b}",
        "query_wait": "等待查询…",
        "query_details": "正在读取房间信息…",
        "query_done": "扫描 {n} 颗星球，找到 {m} 颗符合条件的星球",
        "query_done_war": "找到 {m} 颗符合条件的星球",
        "query_none": "没有找到符合条件的星球（可能当前没人开这个任务）",
        "query_none_war": "没有符合条件的星球",
        "query_need": "请至少选择一项条件",
        "query_busy": "上一次查询还没结束，请稍候",
        "query_no_steam": "Steam 未就绪：请确认 Steam 客户端已启动并登录",
        "query_fail": "查询失败，请重试",
        "query_scan_note": "选了任务或难度时，只统计当前有公开房的星球；没人开的任务可能扫不到。",
        "query_rooms": "{n} 个房间",
        "query_players": "{n} 人",
        "stat_planets": "按勾选条件扫了 {n} 个星球",
        "stat_got": "抓到 {n} 个房间",
        "stat_kept": "符合条件 {n} 个",
        "upgrade": "升级",
        "preset_saved": "预设已保存",
        "preset_fail": "预设保存失败",
        "upgrading": "正在下载更新包…",
        "upgrading_mb": "正在下载 {a} / {b} MB…",
        "slow_note": "下载已经 5 分钟没有进展了。可以继续等，也可以点上面的链接手动下载；弹窗不影响后台。",
        "dl_title": "正在下载更新包",
        "dl_links_tip": "下载慢或更新失败，可到这些地方手动下载：",
        "dl_link_bili": "B站个人主页",
        "dl_link_a": "A网下载链接",
        "dl_link_gh": "GitHub 下载",
        "dl_done_title": "更新包已下载并替换完成",
        "dl_done_note": "点「重启」完成更新。如果重启时弹出 python311.dll 找不到：关掉那个窗口，再手动打开一次即可，更新已经生效。",
        "dl_fail_title": "更新失败",
        "dl_fail_note": "可以点「重试」再来一次，或从上面的链接手动下载覆盖。",
        "dl_close": "关闭",
        "dl_retry": "重试",
        "share_btn": "分享与反馈",
        "attach_game": "依附游戏自动启动",
        "attach_tip": "开启后：从 Steam 启动游戏时，搜索器会自动打开",
        "adv_title": "快捷功能",
        "attach_title": "依附游戏自动启动",
        "attach_how": "在 Steam 里右键《绝地潜兵2》→ 属性 → 通用 → 启动选项，粘贴下面这一行（Steam 正在运行时代码无法自动写入，需先退出 Steam 再勾选，或直接手动粘贴）：",
        "attach_note": "之后每次从 Steam 启动游戏，搜索器都会自动打开；不想用了把这行删掉即可。",
        "th_follow": "关注",
        "follow": "关注",
        "followed": "已关注",
        "c_follow": "只看关注",
        "follows_btn": "关注列表",
        "follows_open": "打开本地关注文档",
        "tag_title": "添加到标签",
        "tag_empty": "未设置（点击新建）",
        "tag_new_prompt": "标签名称（最多 20 字）",
        "tag_unfollow": "取消关注",
        "tag_none": "还没有标签，点房主后面的「关注」新建",
        "tag_clear": "清空筛选",
        "tag_del_confirm": "删除标签 {n}？该标签下的关注会一起清掉。",
        "first_title": "建议先启动游戏，再打开搜索器",
        "first_body": "搜索器会占用《绝地潜兵2》的 Steam AppID。先开搜索器的话，Steam 会认为游戏已经在运行，从 Steam 点「开始游戏」就没有反应。\n\n推荐用法：① 先从 Steam 启动游戏 → ② 再打开搜索器；\n或者直接点右上角「启动游戏」，软件会短暂关闭搜索器让 Steam 启动游戏，游戏起来后再自动打开并刷新大厅。\n\n提示：「随游戏关闭而自动关闭软件」默认开启——关掉游戏后搜索器会一并自动退出；不想自动退出可在「启动游戏」窗口里关掉。",
        "first_launch": "启动游戏",
        "first_ok": "知道了",
        "attach_args": "附加启动参数",
        "attach_args_tip": "可留空。填了会拼在 %command% 后面传给游戏，例如 +connect_lobby -1（跳过开场动画）。",
        "rand_btn": "随机加入",
        "rand_title": "随机加入",
        "rand_desc": "按照当前已筛选的大厅列表加入房间：优先建立时间短、延迟低、人数少的；最短滑到最前 = 只看正在配装的房。",
        "rand_min": "最短",
        "rand_max": "最长",
        "rand_unit": "分钟",
        "rand_tip": "推荐设置建立时间为 1–15 分钟；建立时间越长，越容易进入已经结束战斗的房间。",
        "rand_loadout": "正在配装",
        "rand_tip_loadout": "正在配装：房主已选好任务、还没开始任务（正在选装备 / 落点），进去就是完整一局。",
        "rand_go": "加入",
        "rand_cancel": "取消",
        "rand_count": "符合条件：{n} 个房间",
        "rand_none": "没有符合条件的房间，请放宽建立时间。",
        "launching": "正在启动…",
        "launch_running": "游戏已启动",
        "launch_ok": "游戏已拉起，正在重新连接 Steam…",
        "launch_fail": "启动游戏失败",
        "launch_confirm": "启动游戏会先关闭搜索器（Steam 会把搜索器当成游戏本体，不关就拉不起游戏），"
                          "游戏起来后搜索器会自动重新打开。继续？",
        "launch_bye": "正在启动游戏，搜索器会自动重新打开…",
        "launch_btn": "启动游戏",
        "lg_title": "启动游戏",
        "lg_note": "将短暂关闭搜索器（让 Steam 释放《绝地潜兵2》的占用），再由 Steam 启动游戏；检测到游戏进程后再等 5 秒，搜索器会自动重新打开并刷新大厅。点右上角 ✕ 可在关闭前取消。",
        "lg_notice": "启动游戏时，本软件会短暂消失一下，游戏启动后会自动重新打开。",
        "lg_mem_title": "内存优化",
        "lg_mem_note": "已开启「启动游戏前自动优化内存」：先整理系统内存，再唤起游戏。",
        "lg_st_prep": "正在准备…",
        "lg_st_memopt_prep": "正在准备内存优化…",
        "lg_st_memopt_elev": "等待管理员授权并优化内存…",
        "lg_st_memopt_work": "正在整理系统内存…",
        "lg_st_memopt_done": "内存优化完成",
        "lg_st_memopt_fail": "内存优化未完成，继续启动游戏",
        "lg_st_stop": "正在暂停扫描…",
        "lg_st_switch": "正在切换 Steam 状态…",
        "lg_st_start": "正在唤起 Steam…",
        "lg_st_wait": "等待游戏进程…",
        "lg_st_grace": "已检测到游戏，{s} 秒后恢复 Steam 状态…",
        "lg_st_restarting": "即将关闭搜索器并启动游戏…（点右上角 ✕ 可取消）",
        "lg_st_exiting": "正在关闭搜索器并启动游戏…",
        "lg_err_spawn": "无法准备重启，请稍后重试",
        "lg_st_restore": "正在恢复 Steam 状态…",
        "lg_st_restored": "正在刷新大厅…",
        "lg_st_cancel": "正在取消并恢复状态…",
        "lg_canceled": "已取消启动",
        "lg_close": "关闭",
        "lg_err_running": "游戏已在运行",
        "lg_err_busy": "启动流程进行中，请稍候",
        "lg_err_steam": "Steam 未就绪，无法启动",
        "lg_err_scan": "扫描未能及时暂停，请稍后再试",
        "lg_err_switch": "切换 Steam 状态失败，已取消启动",
        "lg_err_start": "无法唤起 Steam，请从 Steam 手动启动",
        "lg_err_timeout": "未检测到游戏启动，请稍后从 Steam 手动启动",
        "lg_err_restore": "恢复 Steam 状态失败，请重启软件后再试",
        "memopt_btn": "内存优化",
        "memopt_tip": "整理系统内存，让《绝地潜兵2》启动更顺畅（需要管理员授权）",
        "memopt_title": "内存优化",
        "memopt_desc": "优点：一键整理系统内存，把闲置进程占着的工作集与备用文件缓存归还给系统，让《绝地潜兵2》等大型游戏在启动与加载时拥有更宽裕的可用内存，开局更从容、更顺畅。\n\n代价：清理瞬间可能带来短暂卡顿（机械硬盘上更明显）；被清掉的缓存之后会慢慢重建；未以管理员身份运行时，每次优化都需要在 Windows 弹窗里确认授权。\n\n说明：优化效果取决于当时的内存占用情况，并非每次都有明显变化。",
        "memopt_auto": "启动游戏前自动优化内存",
        "memopt_now": "立即优化",
        "memopt_close": "关闭",
        "memopt_working": "正在优化内存…",
        "memopt_elev": "请在系统弹窗中确认管理员授权…",
        "memopt_ok_add": "优化完成，可用内存增加约 {x}",
        "memopt_ok_same": "优化完成，当前可用内存已处于理想状态",
        "memopt_canceled": "已取消授权，未执行优化",
        "memopt_failed": "内存优化失败，请稍后重试",
        "memopt_busy": "内存优化正在进行，请稍候",
        "query_canceled": "查询已暂停",
        "share_title": "分享链接以及 bug 反馈",
        "share_bili": "B站视频",
        "share_a": "A网下载链接",
        "share_gh": "GitHub 下载链接",
        "share_copy": "复制链接",
        "share_copied": "已复制",
        "share_nomore": "不再提醒",
        "share_bug": "遇到 bug 或有建议，欢迎到 B站 留言。",
        "restarting": "正在重启…",
        "upd_ready": "更新包已下载并替换完成。点「重启」完成更新。",
        "upd_note": "如果重启时弹出 python311.dll 找不到：关闭那个窗口，再手动打开一次即可，更新已经生效。",
        "upd_restart": "重启",
        "upd_later": "稍后",
        "ok_got_it": "知道了",
        "f_term": "东线 虫族",
        "f_auto": "西线 机器人",
        "f_illu": "南线 光能族",
        "r_as": "亚洲", "r_na": "北美", "r_eu": "欧洲", "r_oc": "大洋洲",
        "r_sa": "南美", "r_me": "中东", "r_af": "非洲",
        "p_private": "私服",
        "p_pc": "PC", "p_ps": "PS", "p_xbox": "Xbox",
        "th_platform": "平台",
        "os_tip": "房主平台（Steam / PlayStation / Xbox）",
        "prog_platform": "查询房主平台 / 昵称 {a} / {b}",
        "map_btn": "地图类型",
        "map_all": "全部地图",
        "map_sel": "已选 {n} 项",
        "map_unknown": "未知",
        "map_multi": "多可能",
        "map_tip": "按任务哈希判定；一个房可能有多种场景时显示「A/B」，勾选任一所选即保留。",
        "map_cell_tip": "地图类型（按任务哈希）",
        "p_clear": "清空",
        "p_apply": "应用",
        "p_count": "已选 {n} 个星球",
        "d_tip": "可多选；不勾 = 全部难度",
        "diff_btn": "难度",
        "var_btn": "变种类型",
        "var_all": "全部变种",
        "var_sel": "已选 {n} 项",
        "var_empty": "当前结果里没有变种数据（战争状态接口不可用时会为空）",
        "var_tip": "变种是星球级效果；一个星球有多个变种时显示 A/B/C，勾选任一所选即保留。0 = 当前结果里没有这个变种。",
        "var_cell_tip": "变种类型（按星球效果）",
        "c_nosession": "隐藏无会话房",
        "c_hidefull": "隐藏满员",
        "c_hidefail": "隐藏进不去的房",
        "c_hidefail_tip": "隐藏「点过加入但游戏 12 秒内没进房」的房间（标记保留 2 小时）；误判可取消勾选让它重新显示。",
        "c_onlyname": "只看有房主名的房",
        "c_public": "只看公开房",
        "c_sos": "只看 SOS 房",
        "c_cross": "开启跨平台功能的房主",
        "cross_tip": "当房主开启 跨平台 功能之后，只允许同样开启 跨平台 功能的玩家进入，且不分辨客机和主机是否为同平台",
        "cross_only": "只看开启跨平台房间",
        "cross_exclude": "不看开启跨平台房间",
        "th_sos": "SOS",
        "newver": "有新版 V%s",
        "up_to_date": "已是最新版",
        "check_failed": "检查更新失败",
        "upgrade_tip": "点击升级到 V%s",
        "mission_btn": "任务",
        "m_search": "搜索任务名…",
        "m_all": "全部任务",
        "m_sel": "已选 {n} 项",
        "m_empty": "没有匹配的任务名",
        "m_select_all": "全选",
        "m_exclude": "反选",
        "m_exclude_sel": "已排除 {n} 项",
        "tip_exclude": "不再出现反选所选择的选项",
        "tip_follows": "当点击关注并添加到列表之后，勾选列表即可筛选关注房间",
        "m_clear": "清空",
        "m_foot": "只列出当前结果里出现过的任务；筛选在本地完成，不影响难度。",
        "mis_hash_tip": "任务哈希 {h}",
        "mis_unknown": "未识别任务",
        "mis_derived": "按主目标推断",
        "mis_unknown_tip": "任务哈希 {h} 不在本地名称表里（游戏新增任务），点一下即可命名",
        "nm_title": "给这个任务起个名字",
        "nm_tip": "哈希 {h} 不在内置表里。填好名字后保存在本地（mission_names_custom.json），以后一直有效，升级也不会丢。",
        "nm_zh": "中文名",
        "nm_en": "英文名（可空）",
        "nm_save": "保存",
        "nm_cancel": "取消",
        "nm_bad": "中文名不能为空",
        "nm_ok": "已保存",
        "diff_guess_tip": "无任务数据包，难度取自大厅键 17",
        "pv_public": "公开", "pv_friend": "好友", "pv_private": "私密", "pv_unknown": "—",
        "th_planet": "星球",
        "th_rank_tip": "序号：按当前排序从 1 开始编号", "th_front": "战线", "th_diff": "难度",
        "th_members": "人数", "th_priv": "隐私", "th_ping": "延迟", "th_mission": "任务", "th_region": "地区",
        "th_host": "房主", "th_age": "建立", "th_action": "",
        "join": "加入",
        "joining": "已发送…",
        "joined": "已进入",
        "you_here": "你在这里",
        "cross": "跨平台",
        "empty": "没有符合条件的房间，放宽筛选或换个星球",
        "loading": "正在查询…",
        "ago_s": " 秒前", "ago_m": " 分钟前", "ago_h": " 小时前",
        "loadout": "正在配装",
        "loadout_tip": "房主已选好任务，正在选武器装备 / 落点，任务还没开始；此时加入就是完整一局",
        "tip_delay": "由于 steam 端和箭头服务器之间有延迟，刷新后请等 4–5 秒再点「加入」，避免进错房间",
        "note": "延迟 = 本机到该房间所在区域 <b class=\"relay\">Steam 中继延迟</b>（不是到房主的真实 P2P 延迟）。",
        "note_scan": "按勾选条件扫了 {n} 个星球、抓到 {got} 个房间，符合条件 {kept} 个。",
        "no_planet": "未选星球",
        "err_join": "游戏没有响应（12 秒），这个房间已标记为「进不去的房」，下次刷新会隐藏。常见原因：房主把「匹配隐私」设成好友、房间已关闭、或你在任务中。换一个房间再试。",
        "lang_btn": "EN",
        "quit": "退出",
        "prog_start": "开始扫描…",
        "prog_list": "正在扫描星球 {a} / {b}",
        "prog_details": "读取房间详情…",
        "prog_names": "获取房主昵称…",
    },
    "en": {
        "title": "HD2 Lobby Browser",
        "state_ready": "Starting…",
        "state_query": "Searching…",
        "state_fail": "Failed",
        "state_rooms": "lobbies",
        "state_joined": "Joined lobby",
        "mine": "You are in ",
        "no_mine": "Not in a lobby",
        "mine_clear": "Click to clear",
        "planet": "All planets",
        "diff": "All difficulties",
        "diff0": "No mission",
        "front": "Front",
        "region": "Region",
        "plat": "Platform",
        "region_btn": "Region",
        "r_tip": "Multi-select; none = all regions",
        "plat_btn": "Platform",
        "pl_tip": "Multi-select; none = all platforms",
        "refresh": "Refresh",
        "save_preset": "Save preset",
        "preset_btn": "Presets",
        "preset_ph": "Preset name (max 16)",
        "preset_save_new": "Save current",
        "preset_empty": "No presets yet — name one and save below",
        "preset_full": "Up to 9 presets — delete one first",
        "preset_cur": "active",
        "preset_del_confirm": "Delete preset \"{n}\"?",
        "preset_need_name": "Enter a preset name first",
        "preset_switched": "Switched to \"{n}\"",
        "zoom_tip": "UI scale (for different screens / resolutions)",
        "autoquit_btn": "Close this app when the game exits",
        "autoquit_tip": "On by default: the app closes itself once the game process ends (if the game shows an error dialog on exit, it waits until the dialog closes and the process is gone). Turn it off to keep the app open.",
        "side_title": "Panel",
        "side_open": "Advanced ▾",
        "side_close": "Hide ▸",
        "sec_update": "Update preview",
        "sec_planet": "Planet status",
        "upd_found": "New version V{n} available",
        "upd_none": "Up to date (V{n})",
        "upd_chk_fail": "Update check failed",
        "upd_go": "Update & restart",
        "upd_gh": "Open GitHub Release",
        "upd_later": "Remind later",
        "upd_later_done": "Reminder postponed (V{n})",
        "upd_notes_none": "(No release notes)",
        "upd_retry": "Retry",
        "planet_tip": "Top 4 planets by players on each of the 3 fronts (max 12); shows variants, buffs, extra stratagems and operation modifiers (weather such as Intense Heat, tremors, weapon testing: Orbital Confetti…); planets in the same sector with identical effects are merged. Auto-refreshes every 10 minutes. Operation modifiers are random per operation and not exposed by any public API — check them in game.",
        "planet_no_data": "War status unavailable — hit Refresh later",
        "planet_buffs": "Buffs",
        "planet_augs": "Extra stratagems",
        "planet_none": "No special buffs / extra stratagems",
        "planet_merged": "{n} planets in the same sector with identical effects (merged)",
        "planet_dss": "Democracy Space Station",
        "planet_people": "{n} players",
        "planet_load_fail": "Failed to load planet status",
        "planet_updated": "Updated {t}",
        "planet_combat_n": "{n} planets in combat right now (captured planets have no missions; queries only scan these)",
        "refreshing": "Refreshing…",
        "planet_group_var": "Variants",
        "planet_group_buff": "Buffs",
        "planet_group_aug": "Extra stratagems",
        "planet_group_mod": "Modifiers",
        "query_title": "Find planet",
        "query_tip": "For hosts: pick the conditions you want, hit Query, and you'll get the matching planets and sectors — then go host your room there.",
        "query_front": "Front",
        "query_mission": "Mission",
        "query_variant": "Variant",
        "query_diff": "Difficulty",
        "query_pick": "Select…",
        "query_selected": "{n} selected",
        "query_search": "Search…",
        "query_empty": "No options",
        "query_go": "Query",
        "query_clear": "Clear",
        "query_running": "Scanning… {a}/{b}",
        "query_wait": "Waiting for query…",
        "query_details": "Reading lobby details…",
        "query_done": "Scanned {n} planets, {m} matched",
        "query_done_war": "{m} planets matched",
        "query_none": "No matching planet found (nobody may be hosting this mission now)",
        "query_none_war": "No matching planet",
        "query_need": "Select at least one condition",
        "query_busy": "Another query is still running",
        "query_no_steam": "Steam not ready — make sure Steam is running and signed in",
        "query_fail": "Query failed, please retry",
        "query_scan_note": "When missions or difficulty are selected, only planets with public lobbies are counted; unhosted missions may be missed.",
        "query_rooms": "{n} lobbies",
        "query_players": "{n} players",
        "stat_planets": "Scanned {n} planets",
        "stat_got": "{n} lobbies found",
        "stat_kept": "{n} matched",
        "upgrade": "Update",
        "preset_saved": "Preset saved",
        "preset_fail": "Could not save preset",
        "upgrading": "Downloading update…",
        "upgrading_mb": "Downloading {a} / {b} MB…",
        "slow_note": "No progress for 5 minutes. You can keep waiting, or download manually with the links above — the download continues in the background.",
        "dl_title": "Downloading update",
        "dl_links_tip": "Slow or failed? Download manually from:",
        "dl_link_bili": "Bilibili",
        "dl_link_a": "AyakaMods",
        "dl_link_gh": "GitHub",
        "dl_done_title": "Update downloaded and applied",
        "dl_done_note": "Click Restart to finish. If a python311.dll error appears, close it and open the app again — the update is already applied.",
        "dl_fail_title": "Update failed",
        "dl_fail_note": "Click Retry, or download manually from the links above.",
        "dl_close": "Close",
        "dl_retry": "Retry",
        "share_btn": "Share & Feedback",
        "attach_game": "Auto-start with game",
        "attach_tip": "When on, the browser opens automatically whenever the game starts from Steam",
        "adv_title": "Quick actions",
        "attach_title": "Auto-start with game",
        "attach_how": "In Steam: right-click Helldivers 2 → Properties → General → Launch Options, then paste the line below (cannot be written automatically while Steam is running — quit Steam first, or paste it manually):",
        "attach_note": "From then on the browser opens automatically whenever the game starts from Steam. Delete the line to undo.",
        "th_follow": "Follow",
        "follow": "Follow",
        "followed": "Following",
        "c_follow": "Following only",
        "follows_btn": "Follow list",
        "follows_open": "Open follows.json",
        "tag_title": "Add to tag",
        "tag_empty": "Empty (click to create)",
        "tag_new_prompt": "Tag name (max 20 chars)",
        "tag_unfollow": "Unfollow",
        "tag_none": "No tags yet — click Follow on a host to create one",
        "tag_clear": "Clear filter",
        "tag_del_confirm": "Delete tag {n}? Its hosts will be unfollowed.",
        "first_title": "Start the game first, then this tool",
        "first_body": "This tool claims the Helldivers 2 Steam AppID. If it runs first, Steam treats the game as already running and \"Play\" does nothing.\n\nRecommended: 1) start the game from Steam, 2) then open this tool; or click \"Launch Game\" at the top right: the tool briefly closes itself so Steam can launch the game, then reopens with fresh lobbies.\n\nNote: \"Close this app when the game exits\" is ON by default — the tool closes itself when the game closes. You can turn it off in the \"Launch Game\" window.",
        "first_launch": "Launch Game",
        "first_ok": "Got it",
        "attach_args": "Extra launch args",
        "attach_args_tip": "Optional. Appended after %command% and passed to the game, e.g. +connect_lobby -1 (skip intro).",
        "rand_btn": "Random join",
        "rand_title": "Random join",
        "rand_desc": "Joins a lobby from the currently filtered list, preferring recently created, low-ping, low-population rooms. Slide Min to the far left to target lobbies still in loadout.",
        "rand_min": "Min",
        "rand_max": "Max",
        "rand_unit": "min",
        "rand_tip": "1–15 minutes is recommended; older lobbies are more likely to be already finished.",
        "rand_loadout": "Loadout",
        "rand_tip_loadout": "Loadout: the host has picked a mission but hasn't started it yet (choosing weapons / drop point) — you get a full run.",
        "rand_go": "Join",
        "rand_cancel": "Cancel",
        "rand_count": "Matching: {n} rooms",
        "rand_none": "No room matches; widen the age range.",
        "launching": "Launching…",
        "launch_running": "Game is running",
        "launch_ok": "Game launched, reconnecting to Steam…",
        "launch_fail": "Failed to launch the game",
        "launch_confirm": "Launching the game closes the browser first (Steam treats it as the game itself), "
                          "and reopens it once the game is up. Continue?",
        "launch_bye": "Launching the game, the browser will reopen automatically…",
        "launch_btn": "Launch Game",
        "lg_title": "Launch Game",
        "lg_note": "The browser will briefly close so Steam releases Helldivers 2, then Steam launches the game. After the game process appears it waits 5 seconds and reopens the browser with fresh lobbies. Click ✕ at the top right to cancel before it closes.",
        "lg_notice": "When launching, this app will briefly disappear and reopen automatically once the game starts.",
        "lg_mem_title": "Memory Optimize",
        "lg_mem_note": "\"Optimize memory before launching\" is on: memory is tidied up before the game is launched.",
        "lg_st_prep": "Preparing…",
        "lg_st_memopt_prep": "Preparing memory optimization…",
        "lg_st_memopt_elev": "Waiting for administrator approval and optimizing memory…",
        "lg_st_memopt_work": "Tidying up system memory…",
        "lg_st_memopt_done": "Memory optimization finished",
        "lg_st_memopt_fail": "Memory optimization skipped, continuing to launch",
        "lg_st_stop": "Pausing the scan…",
        "lg_st_switch": "Switching Steam state…",
        "lg_st_start": "Asking Steam to launch the game…",
        "lg_st_wait": "Waiting for the game process…",
        "lg_st_grace": "Game detected, restoring Steam state in {s}s…",
        "lg_st_restarting": "Closing the browser and launching the game soon… (click ✕ to cancel)",
        "lg_st_exiting": "Closing the browser and launching the game…",
        "lg_err_spawn": "Could not prepare the restart, please try again",
        "lg_st_restore": "Restoring Steam state…",
        "lg_st_restored": "Refreshing lobbies…",
        "lg_st_cancel": "Canceling and restoring state…",
        "lg_canceled": "Launch canceled",
        "lg_close": "Close",
        "lg_err_running": "The game is already running",
        "lg_err_busy": "A launch is already in progress",
        "lg_err_steam": "Steam is not ready",
        "lg_err_scan": "Could not pause the scan in time, please try again",
        "lg_err_switch": "Failed to switch Steam state; launch canceled",
        "lg_err_start": "Could not ask Steam to launch; start the game from Steam manually",
        "lg_err_timeout": "Game process not detected; start the game from Steam manually",
        "lg_err_restore": "Failed to restore Steam state; please restart the app",
        "memopt_btn": "Memory Optimize",
        "memopt_tip": "Tidy up system memory so Helldivers 2 launches more smoothly (needs administrator approval)",
        "memopt_title": "Memory Optimization",
        "memopt_desc": "Pros: tidies up system memory in one click, returning idle working sets and standby file cache to Windows so large games like Helldivers 2 have more free memory and launch and load more smoothly.\n\nCosts: a brief stutter may occur right after the cleanup (more noticeable on HDDs); the cleared cache will rebuild over time; when not running as administrator, each optimization needs a Windows UAC confirmation.\n\nNote: the gain depends on current memory usage and may be small.",
        "memopt_auto": "Optimize memory before launching the game",
        "memopt_now": "Optimize Now",
        "memopt_close": "Close",
        "memopt_working": "Optimizing memory…",
        "memopt_elev": "Please confirm the administrator prompt in the Windows dialog…",
        "memopt_ok_add": "Finished; available memory +{x}",
        "memopt_ok_same": "Finished; available memory is already in good shape",
        "memopt_canceled": "Administrator prompt canceled; nothing was done",
        "memopt_failed": "Memory optimization failed, please try again",
        "memopt_busy": "Memory optimization is already running",
        "query_canceled": "Query paused",
        "share_title": "Share links & bug reports",
        "share_bili": "Bilibili video",
        "share_a": "A-site download",
        "share_gh": "GitHub download",
        "share_copy": "Copy link",
        "share_copied": "Copied",
        "share_nomore": "Don't remind again",
        "share_bug": "Found a bug or have a suggestion? Leave a comment on Bilibili.",
        "restarting": "Restarting…",
        "upd_ready": "The update has been downloaded and applied. Click Restart to finish.",
        "upd_note": "If a python311.dll error appears, close it and open the app again — the update is already applied.",
        "upd_restart": "Restart",
        "upd_later": "Later",
        "ok_got_it": "OK",
        "f_term": "East · Terminids",
        "f_auto": "West · Automatons",
        "f_illu": "South · Illuminate",
        "r_as": "Asia", "r_na": "N. America", "r_eu": "Europe", "r_oc": "Oceania",
        "r_sa": "S. America", "r_me": "Middle East", "r_af": "Africa",
        "p_private": "Private",
        "p_pc": "PC", "p_ps": "PS", "p_xbox": "Xbox",
        "th_platform": "Platform",
        "os_tip": "Host platform (Steam / PlayStation / Xbox)",
        "prog_platform": "Host platform / name {a} / {b}",
        "map_btn": "Map type",
        "map_all": "All maps",
        "map_sel": "{n} selected",
        "map_unknown": "Unknown",
        "map_multi": "Ambiguous",
        "map_tip": "Derived from the mission hash; lobbies with several scenes show \"A/B\" and match any selected type.",
        "map_cell_tip": "Map type (by mission hash)",
        "p_clear": "Clear",
        "p_apply": "Apply",
        "p_count": "{n} planets",
        "d_tip": "Multi-select; none = all difficulties",
        "diff_btn": "Difficulty",
        "var_btn": "Variant",
        "var_all": "All variants",
        "var_sel": "{n} selected",
        "var_empty": "No variant data in the current results (war status API unavailable).",
        "var_tip": "Variants are planet-level effects; a planet with several shows A/B/C and matches any selected one. 0 = not present in current results.",
        "var_cell_tip": "Variant (planet effect)",
        "c_nosession": "Hide no-session",
        "c_hidefull": "Hide full",
        "c_hidefail": "Hide unjoinable",
        "c_hidefail_tip": "Hide rooms where Join was clicked but the game did not enter within 12s (marks expire after 2h); untick to show them again.",
        "c_onlyname": "Named host only",
        "c_public": "Public only",
        "c_sos": "SOS only",
        "c_cross": "Crossplay enabled host",
        "cross_tip": "When the host enables Crossplay, only players who also enabled Crossplay can join, regardless of whether the host and guests are on the same platform.",
        "cross_only": "Only crossplay-enabled rooms",
        "cross_exclude": "Hide crossplay-enabled rooms",
        "th_sos": "SOS",
        "newver": "V%s available",
        "up_to_date": "Up to date",
        "check_failed": "Update check failed",
        "upgrade_tip": "Update to V%s",
        "mission_btn": "Mission",
        "m_search": "Search missions…",
        "m_all": "All missions",
        "m_sel": "{n} selected",
        "m_empty": "No matching mission",
        "m_select_all": "Select all",
        "m_exclude": "Exclude",
        "m_exclude_sel": "{n} excluded",
        "tip_exclude": "Hide the options selected in Exclude mode",
        "tip_follows": "After clicking Follow to add a host to the list, tick items in the list to filter followed rooms",
        "m_clear": "Clear",
        "m_foot": "Lists only missions found in the current results; filtering is local and does not change difficulty.",
        "mis_hash_tip": "Mission hash {h}",
        "mis_unknown": "Unknown mission",
        "mis_derived": "inferred from primary objective",
        "mis_unknown_tip": "Mission hash {h} is not in the local name table (new mission), click to name it",
        "nm_title": "Name this mission",
        "nm_tip": "Hash {h} is not in the built-in table. The name is saved locally (mission_names_custom.json) and kept across updates.",
        "nm_zh": "Chinese name",
        "nm_en": "English name (optional)",
        "nm_save": "Save",
        "nm_cancel": "Cancel",
        "nm_bad": "Chinese name is required",
        "nm_ok": "Saved",
        "diff_guess_tip": "No mission packet — difficulty taken from lobby key 17",
        "pv_public": "Public", "pv_friend": "Friends", "pv_private": "Private", "pv_unknown": "—",
        "th_planet": "Planet",
        "th_rank_tip": "Rank number in the current sort order", "th_front": "Front", "th_diff": "Difficulty",
        "th_members": "Players", "th_priv": "Privacy", "th_ping": "Ping", "th_mission": "Mission", "th_region": "Region",
        "th_host": "Host", "th_age": "Age", "th_action": "",
        "join": "Join",
        "joining": "Sent…",
        "joined": "Joined",
        "you_here": "You are here",
        "cross": "Crossplay",
        "empty": "No lobby matches — relax the filters or pick a planet",
        "loading": "Searching…",
        "ago_s": "s ago", "ago_m": "m ago", "ago_h": "h ago",
        "loadout": "Loadout",
        "loadout_tip": "The host has picked a mission and is still choosing weapons / drop point — the mission has not started yet; joining now gives you a full run",
        "tip_delay": "Steam and Arrowhead servers sync with a delay — wait 4–5 seconds after refreshing before clicking Join.",
        "note": "Ping = <b class=\"relay\">Steam relay latency</b> from this PC to the relay of that lobby's region (not the actual P2P latency to the host).",
        "note_scan": "Scanned {n} planet(s) per your filters, {got} lobbies found, {kept} matched.",
        "no_planet": "No planet",
        "err_join": "The game did not respond in 12s. This lobby is now marked unjoinable and will be hidden. Common causes: host set Matchmaking Privacy to Friends, lobby closed, or you are in a mission.",
        "lang_btn": "中",
        "quit": "Quit",
        "prog_start": "Starting…",
        "prog_list": "Scanning planets {a} / {b}",
        "prog_details": "Reading lobby details…",
        "prog_names": "Fetching host names…",
    },
}


def system_lang():
    """系统 UI 语言是中文就返回 zh，否则 en。"""
    try:
        lang = C.windll.kernel32.GetUserDefaultUILanguage()
        if (lang & 0x3FF) == 0x04:      # LANG_CHINESE
            return "zh"
    except Exception:
        pass
    try:
        import locale
        loc = (locale.getdefaultlocale()[0] or "").lower()
        if loc.startswith("zh"):
            return "zh"
    except Exception:
        pass
    return "en"


DEFAULT_LANG = (os.environ.get("HD2_LANG") or system_lang()).lower()[:2]
if DEFAULT_LANG not in ("zh", "en"):
    DEFAULT_LANG = system_lang()


# ---------------------------------------------------------------- ICMP 延迟
class Icmp:
    """IcmpSendEcho：不需要管理员权限，返回毫秒或 None。"""

    def __init__(self):
        self.ok = False
        try:
            self.api = C.WinDLL("iphlpapi")
            self.api.IcmpCreateFile.restype = C.c_void_p
            self.api.IcmpSendEcho.argtypes = [C.c_void_p, W.ULONG, C.c_char_p, W.USHORT,
                                              C.c_void_p, C.c_void_p, W.DWORD, W.DWORD]
            self.api.IcmpSendEcho.restype = W.DWORD
            self.api.IcmpCloseHandle.argtypes = [C.c_void_p]
            self.handle = self.api.IcmpCreateFile()
            self.ok = bool(self.handle)
        except Exception:
            self.ok = False

    def ping(self, ip, timeout_ms=900):
        if not self.ok:
            return None
        try:
            addr = struct.unpack("<I", bytes(int(x) for x in ip.split(".")))[0]
        except Exception:
            return None
        payload = b"hd2lobbybrowser1"
        buf = C.create_string_buffer(64)
        n = self.api.IcmpSendEcho(self.handle, addr, payload, len(payload),
                                  None, buf, 64, timeout_ms)
        if n == 0:
            return None
        status, rtt = struct.unpack_from("<II", buf.raw, 4)
        return rtt if status == 0 else None


class Latency:
    """按区域测到 Steam 中继的真实网络延迟（该区域最优节点），缓存 5 分钟。"""

    TTL = 300

    def __init__(self):
        self.icmp = Icmp()
        self.pops = {}
        try:
            with open(os.path.join(RES, "sdr_pops.json"), "r", encoding="utf-8") as fh:
                self.pops = json.load(fh)
        except Exception:
            self.pops = {}
        self.cache = {}
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=8)

    def _probe_one(self, ip):
        vals = [v for v in (self.icmp.ping(ip) for _ in range(2)) if v is not None]
        return min(vals) if vals else None

    def region_ping(self, region):
        if not region or region not in self.pops:
            return None
        now = time.time()
        hit = self.cache.get(region)
        if hit and now - hit[0] < self.TTL:
            return hit[1]
        nodes = self.pops.get(region) or []
        if not nodes:
            return None
        vals = list(self.pool.map(self._probe_one, [n["ip"] for n in nodes]))
        vals = [v for v in vals if v is not None]
        ms = min(vals) if vals else None
        with self.lock:
            self.cache[region] = (now, ms)
        return ms

    def warm(self):
        def run():
            for reg in ("AS", "NA", "EU", "SA", "OC"):
                if reg in self.pops:
                    self.region_ping(reg)
        threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------- 星球在线人数
class PlanetStats:
    URL = "https://api.helldivers2.dev/api/v1/planets"
    OFFICIAL = "https://api.live.prod.thehelldiversgame.com/api/WarSeason/%d/status"
    CACHE = os.path.join(HERE, "planet_counts.json")
    TTL = 180

    def __init__(self):
        self.counts = {}
        self.facs = {}
        self.owners = {}
        self.hazards = {}        # 星球 index -> [环境效果英文名, ...]（行动变量里的酸雨风暴等）
        self.at = 0
        self.lock = threading.Lock()
        self.fetching = False
        self.bad_until = 0
        self._load_cache()

    def _load_cache(self):
        try:
            with open(self.CACHE, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            counts = {int(k): int(v) for k, v in (d.get("counts") or {}).items()}
            owners = {int(k): str(v) for k, v in (d.get("owners") or {}).items()}
            hazards = {int(k): [str(x) for x in (v or [])] for k, v in (d.get("hazards") or {}).items()}
            if counts:
                self.counts, self.owners = counts, owners
                self.hazards = hazards
                self.at = float(d.get("at") or 0)
                self.facs = self._facs_from_owners(owners)
        except Exception:
            pass

    def _save_cache(self):
        try:
            with open(self.CACHE, "w", encoding="utf-8") as fh:
                json.dump({"at": self.at, "counts": self.counts, "owners": self.owners,
                           "hazards": {str(k): v for k, v in self.hazards.items()}},
                          fh, ensure_ascii=False)
        except Exception:
            pass

    @staticmethod
    def _facs_from_owners(owners):
        m = {"Terminid": "Terminids", "Terminids": "Terminids",
             "Automaton": "Automatons", "Automatons": "Automatons",
             "Illuminate": "Illuminate"}
        facs = {i: m.get(o) for i, o in owners.items() if m.get(o)}
        facs[0] = None
        return facs

    def get(self, block=False, force=False):
        with self.lock:
            if not force and self.counts and time.time() - self.at < self.TTL:
                return self.counts
            if self.fetching and not block:
                return self.counts
            self.fetching = True
        try:
            if not force and time.time() < self.bad_until:
                raise RuntimeError("community api recently failed")
            req = urllib.request.Request(self.URL, headers={
                "X-Super-Client": "hd2-lobby-browser", "X-Super-Contact": "local"})
            data = json.load(urllib.request.urlopen(req, timeout=4))
            counts = {}
            facs = {}
            owners = {}
            hazards = {}
            for p in data:
                st = p.get("statistics") or {}
                counts[p["index"]] = st.get("playerCount") or 0
                owner = p.get("currentOwner") or "Humans"
                owners[p["index"]] = owner
                hs = [str(h.get("name") or "") for h in (p.get("hazards") or [])
                      if isinstance(h, dict) and h.get("name") and h.get("name") != "None"]
                if hs:
                    hazards[p["index"]] = hs
                if owner in ("Terminid", "Terminids"):
                    facs[p["index"]] = "Terminids"
                elif owner in ("Automaton", "Automatons"):
                    facs[p["index"]] = "Automatons"
                elif owner == "Illuminate":
                    facs[p["index"]] = "Illuminate"
                else:
                    kills = {"Terminids": st.get("terminidKills") or 0,
                             "Automatons": st.get("automatonKills") or 0,
                             "Illuminate": st.get("illuminateKills") or 0}
                    best = max(kills, key=kills.get)
                    facs[p["index"]] = best if kills[best] > 0 else None
            facs[0] = None          # 超级地球：人类母星，没有战线
            with self.lock:
                self.counts, self.facs, self.owners, self.hazards, self.at = (
                    counts, facs, owners, hazards, time.time())
                self.bad_until = 0
                self._save_cache()
        except Exception:
            self.bad_until = time.time() + 300      # 5 分钟内不再等社区 API
            # 社区 API 不通时退回 Arrowhead 官方战争状态（只取人数/归属）
            try:
                wid = WAR.war if WAR else 801
                req = urllib.request.Request(self.OFFICIAL % wid,
                                             headers={"Accept-Language": "en-US"})
                data = json.load(urllib.request.urlopen(req, timeout=8))
                om = {1: "Humans", 2: "Terminids", 3: "Automatons", 4: "Illuminate"}
                counts, owners = {}, {}
                for p in data.get("planetStatus") or []:
                    idx = int(p.get("index"))
                    counts[idx] = int(p.get("players") or 0)
                    owners[idx] = om.get(int(p.get("owner") or 0), "")
                if counts:
                    with self.lock:
                        self.counts, self.owners = counts, owners
                        self.facs = self._facs_from_owners(owners)
                        self.at = time.time()
                        self._save_cache()
            except Exception:
                pass
        finally:
            with self.lock:
                self.fetching = False
        return self.counts

    def factions(self):
        with self.lock:
            return dict(self.facs)

    def owner_map(self):
        with self.lock:
            return dict(self.owners), self.at

    def hazard_map(self):
        with self.lock:
            return {k: list(v) for k, v in self.hazards.items()}

    def warm(self):
        threading.Thread(target=self.get, daemon=True).start()


# ---------------------------------------------------------------- 星球变种（战争状态）
class WarEffects:
    """从战争状态读 planetActiveEffects → 每个星球的变种列表。

    变种（掠食/孢裂/裂地/喷气旅…）是**星球级**效果，不在 Steam 大厅里；
    接口用社区 API 的原始代理，失败再退 Arrowhead 官方接口。
    不访问 helldiverscompanion.com —— 那份站点数据本身也是从这里来的。
    """

    TTL = 300
    COMMUNITY = "https://api.helldivers2.dev/raw/api/WarSeason/%d/status"
    OFFICIAL = "https://api.live.prod.thehelldiversgame.com/api/WarSeason/%d/status"

    def __init__(self):
        self.planets = {}        # planet index -> [variant key, ...]
        self.all_fx = {}         # planet index -> set(galacticEffectId) 全部效果
        self.stations = []       # [{"planet": i, "effects": [id, ...]}] 民主空间站
        self.combat = {}         # planet index -> 战线（当前有战役/战斗状态的星球；已占领的不会有任务）
        self.at = 0
        self.war = self._load_war()
        self.err = ""
        self.lock = threading.Lock()
        self.fetching = False

    def _load_war(self):
        try:
            with open(os.path.join(HERE, "war_id.txt"), "r", encoding="utf-8") as fh:
                n = int((fh.read() or "").strip())
            if 1 <= n <= 9999:
                return n
        except Exception:
            pass
        return 801

    def _save_war(self, n):
        try:
            with open(os.path.join(HERE, "war_id.txt"), "w", encoding="utf-8") as fh:
                fh.write(str(n))
        except Exception:
            pass

    def _fetch(self, wid):
        for url, extra in ((self.COMMUNITY, {"X-Super-Client": "hd2-lobby-browser",
                                            "X-Super-Contact": "local"}),
                           (self.OFFICIAL, {"Accept-Language": "en-US"})):
            try:
                req = urllib.request.Request(url % wid, headers=extra)
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict) and data.get("planetActiveEffects") is not None:
                    return data
            except Exception:
                continue
        return None

    def refresh(self):
        # 战争季 id 会随赛季变；从缓存的 id 往后试 4 个
        for wid in range(self.war, self.war + 4):
            data = self._fetch(wid)
            if not data:
                continue
            by = {}
            allfx = {}
            for e in data.get("planetActiveEffects") or []:
                try:
                    idx = int(e.get("index"))
                    eid = int(e.get("galacticEffectId"))
                except Exception:
                    continue
                allfx.setdefault(idx, set()).add(eid)
                key = EFFECT_VARIANT.get(str(eid))
                if not key:
                    continue
                lst = by.setdefault(idx, [])
                if key not in lst:
                    lst.append(key)
            stations = []
            for st in data.get("spaceStations") or []:
                try:
                    stations.append({"planet": int(st.get("planetIndex")), "effects": [int(x) for x in (st.get("activeEffectIds") or [])]})
                except Exception:
                    pass
            # 战斗状态星球：war status 里当前有 campaigns 的星球（含进攻与防守战役）；
            # 人类已解放、没有战役的星球不会有任务，查询时直接跳过。
            owners, ev_race = {}, {}
            for p in data.get("planetStatus") or []:
                try:
                    owners[int(p.get("index"))] = int(p.get("owner") or 0)
                except Exception:
                    pass
            for e in data.get("planetEvents") or []:
                try:
                    ev_race[int(e.get("planetIndex"))] = int(e.get("race") or 0)
                except Exception:
                    pass
            fac_map = {2: "Terminids", 3: "Automatons", 4: "Illuminate"}
            combat = {}
            for c in data.get("campaigns") or []:
                try:
                    idx = int(c.get("planetIndex"))
                except Exception:
                    continue
                fac = fac_map.get(owners.get(idx, 0))       # 进攻战役：星球归属即敌方
                if not fac:                                  # 防守战役：星球归属人类，按来袭阵营
                    fac = fac_map.get(ev_race.get(idx, 0)) or fac_map.get(int(c.get("race") or 0))
                if fac:
                    combat[idx] = fac
            with self.lock:
                self.planets, self.all_fx, self.stations, self.combat = by, allfx, stations, combat
                self.at, self.war, self.err = time.time(), wid, ""
            self._save_war(wid)
            return True
        with self.lock:
            self.err = "战争状态读取失败（变种筛选用不了）"
        return False

    def variants(self, planet):
        with self.lock:
            return list(self.planets.get(planet) or ())

    def all_effects(self):
        with self.lock:
            return {k: set(v) for k, v in self.all_fx.items()}

    def dss_list(self):
        with self.lock:
            return [dict(s) for s in self.stations]

    def combat_map(self):
        with self.lock:
            return dict(self.combat)

    def warm(self):
        def run():
            while True:
                self.refresh()
                time.sleep(self.TTL)
        threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------- Steam 路径
def find_steam_api():
    override = os.environ.get("HD2_STEAM_API")
    if override and os.path.isfile(override):
        return override
    cands = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            steam = winreg.QueryValueEx(k, "SteamPath")[0]
    except Exception:
        steam = None
    libs = []
    if steam:
        vdf = os.path.join(steam, "steamapps", "libraryfolders.vdf")
        try:
            text = open(vdf, "r", encoding="utf-8", errors="replace").read()
            import re
            libs = [m.replace("\\\\", "\\") for m in re.findall(r'"path"\s*"([^"]+)"', text)]
        except Exception:
            pass
        libs.insert(0, steam)
    for root in libs:
        cands.append(os.path.join(root, "steamapps", "common", "Helldivers 2", "bin", "steam_api64.dll"))
    for drive in "CDEFGH":
        cands.append(r"%s:\Steam\steamapps\common\Helldivers 2\bin\steam_api64.dll" % drive)
        cands.append(r"%s:\SteamLibrary\steamapps\common\Helldivers 2\bin\steam_api64.dll" % drive)
    for c in cands:
        if os.path.isfile(c):
            return c
    return None


# ---------------------------------------------------------------- Steam 大厅
class SteamLobbies:
    MAX_QUERIES = 20
    PER_FRONT = 4          # 每条战线扫几个活跃星球
    PER_FRONT_DIFF = 5     # 指定难度时多扫几个（过滤后每星球命中少）
    MAX_ROOMS = 900        # 安全上限
    SPLIT_AT = 50          # 单次查询的硬上限（Steam 最多 50 条），满了就分段补查

    def __init__(self):
        self.lock = threading.Lock()
        self.api_lock = threading.RLock()   # 保护 SteamAPI 调用与「切 AppID」互斥
        self.ok = False
        self.err = ""
        self.self_id = 0
        self.mm = None
        self.fr = None
        self.us = None
        self.ut = None
        self.dll_path = ""
        self.names = {}
        self.rooms = {}
        self._init()

    def _init(self):
        dll = find_steam_api()
        if not dll:
            self.err = "找不到 steam_api64.dll：请确认已安装《绝地潜兵2》，或用环境变量 HD2_STEAM_API 指定路径。"
            return
        self.dll_path = dll
        os.environ["SteamAppId"] = str(APP_ID)
        os.environ["SteamGameId"] = str(APP_ID)
        try:
            os.add_dll_directory(os.path.dirname(dll))
        except Exception:
            pass
        try:
            s = C.CDLL(dll)
        except Exception as exc:
            self.err = "加载 steam_api64.dll 失败：%s" % exc
            return
        self.s = s
        s.SteamAPI_InitFlat.restype = C.c_int
        s.SteamAPI_InitFlat.argtypes = [C.c_char_p]
        s.SteamAPI_Shutdown.restype = None
        s.SteamAPI_RunCallbacks.restype = None
        s.SteamAPI_SteamMatchmaking_v009.restype = C.c_void_p
        s.SteamAPI_SteamFriends_v018.restype = C.c_void_p
        s.SteamAPI_SteamUser_v023.restype = C.c_void_p
        s.SteamAPI_SteamUtils_v010.restype = C.c_void_p
        for name, at in (
            ("SteamAPI_ISteamMatchmaking_AddRequestLobbyListDistanceFilter", [C.c_void_p, C.c_int]),
            ("SteamAPI_ISteamMatchmaking_AddRequestLobbyListResultCountFilter", [C.c_void_p, C.c_int]),
            ("SteamAPI_ISteamMatchmaking_AddRequestLobbyListNumericalFilter",
             [C.c_void_p, C.c_char_p, C.c_int, C.c_int]),
        ):
            f = getattr(s, name)
            f.restype = None
            f.argtypes = at
        for name, rt, at in (
            ("SteamAPI_ISteamMatchmaking_RequestLobbyList", C.c_uint64, [C.c_void_p]),
            ("SteamAPI_ISteamMatchmaking_GetLobbyByIndex", C.c_uint64, [C.c_void_p, C.c_int]),
            ("SteamAPI_ISteamMatchmaking_GetNumLobbyMembers", C.c_int, [C.c_void_p, C.c_uint64]),
            ("SteamAPI_ISteamMatchmaking_GetLobbyMemberLimit", C.c_int, [C.c_void_p, C.c_uint64]),
            ("SteamAPI_ISteamMatchmaking_RequestLobbyData", C.c_bool, [C.c_void_p, C.c_uint64]),
            ("SteamAPI_ISteamMatchmaking_GetLobbyData", C.c_char_p, [C.c_void_p, C.c_uint64, C.c_char_p]),
            ("SteamAPI_ISteamUser_GetSteamID", C.c_uint64, [C.c_void_p]),
            ("SteamAPI_ISteamFriends_GetFriendPersonaName", C.c_char_p, [C.c_void_p, C.c_uint64]),
            ("SteamAPI_ISteamFriends_RequestUserInformation", C.c_bool, [C.c_void_p, C.c_uint64, C.c_bool]),
            ("SteamAPI_ISteamFriends_GetFriendRichPresence", C.c_char_p,
             [C.c_void_p, C.c_uint64, C.c_char_p]),
            ("SteamAPI_ISteamUtils_IsAPICallCompleted", C.c_bool,
             [C.c_void_p, C.c_uint64, C.POINTER(C.c_bool)]),
            ("SteamAPI_ISteamUtils_GetAPICallResult", C.c_bool,
             [C.c_void_p, C.c_uint64, C.c_void_p, C.c_int, C.c_int, C.POINTER(C.c_bool)]),
            ("SteamAPI_ISteamUser_GetAuthSessionTicket", C.c_uint32,
             [C.c_void_p, C.c_void_p, C.c_int, C.POINTER(C.c_uint32), C.c_void_p]),
        ):
            f = getattr(s, name)
            f.restype = rt
            f.argtypes = at
        err = C.create_string_buffer(1024)
        rc = s.SteamAPI_InitFlat(err)
        if rc != 0:
            msg = err.value.decode("utf-8", "replace") or "rc=%d" % rc
            self.err = ("Steam 初始化失败（%s）。请确认 Steam 客户端已启动并已登录。" % msg)
            return
        self.mm = s.SteamAPI_SteamMatchmaking_v009()
        self.fr = s.SteamAPI_SteamFriends_v018()
        self.us = s.SteamAPI_SteamUser_v023()
        self.ut = s.SteamAPI_SteamUtils_v010()
        self.self_id = s.SteamAPI_ISteamUser_GetSteamID(self.us)
        self.ok = True

    def _pump(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self.s.SteamAPI_RunCallbacks()
            if SCAN_CANCEL.is_set():
                break
            time.sleep(0.05)

    def _data(self, lid, key):
        raw = self.s.SteamAPI_ISteamMatchmaking_GetLobbyData(self.mm, lid, key)
        return raw.decode("utf-8", "replace") if raw else ""

    def persona(self, steamid):
        key = str(steamid)
        if key in self.names:
            return self.names[key]
        try:
            raw = self.s.SteamAPI_ISteamFriends_GetFriendPersonaName(self.fr, int(steamid))
            name = raw.decode("utf-8", "replace") if raw else ""
        except Exception:
            name = ""
        if name and name != "[unknown]":
            self.names[key] = name
            return name
        return ""

    def fetch_names(self, steamids, wait=1.6):
        pending = [i for i in steamids if str(i) not in self.names]
        if not pending:
            return
        for sid in pending:
            try:
                self.s.SteamAPI_ISteamFriends_RequestUserInformation(self.fr, int(sid), False)
            except Exception:
                pass
        self._pump(wait)
        for sid in pending:
            self.persona(sid)

    def _query(self, planet=None, diff=None, public_only=True, extra=None):
        s, mm = self.s, self.mm
        s.SteamAPI_ISteamMatchmaking_AddRequestLobbyListDistanceFilter(mm, 3)
        s.SteamAPI_ISteamMatchmaking_AddRequestLobbyListResultCountFilter(mm, 100)
        if planet is not None:
            s.SteamAPI_ISteamMatchmaking_AddRequestLobbyListNumericalFilter(mm, KEY_PLANET, int(planet), 0)
        if diff is not None:
            s.SteamAPI_ISteamMatchmaking_AddRequestLobbyListNumericalFilter(mm, KEY_DIFF, int(diff), 0)
        if public_only:
            s.SteamAPI_ISteamMatchmaking_AddRequestLobbyListNumericalFilter(mm, KEY_PRIV, 0, 0)
        if extra:                                  # (key, value, comparison)
            s.SteamAPI_ISteamMatchmaking_AddRequestLobbyListNumericalFilter(
                mm, extra[0], int(extra[1]), int(extra[2]))
        call = s.SteamAPI_ISteamMatchmaking_RequestLobbyList(mm)
        count = None
        if call:
            deadline = time.time() + 4.0
            completed = False
            while time.time() < deadline:
                s.SteamAPI_RunCallbacks()
                time.sleep(0.05)
                if SCAN_CANCEL.is_set():
                    break
                failed = C.c_bool(False)
                if s.SteamAPI_ISteamUtils_IsAPICallCompleted(self.ut, call, C.byref(failed)):
                    completed = True
                    break
            if completed:
                buf = C.create_string_buffer(8)
                failed = C.c_bool(False)
                if s.SteamAPI_ISteamUtils_GetAPICallResult(self.ut, call, buf, 4, 510, C.byref(failed)) \
                        and not failed.value:
                    count = struct.unpack("<I", buf.raw[:4])[0]
        else:
            self._pump(1.2)
        ids = []
        for i in range(120):
            lid = s.SteamAPI_ISteamMatchmaking_GetLobbyByIndex(mm, i)
            if not lid:
                break
            ids.append(lid)
            if count is not None and len(ids) >= count:
                break
        return ids

    @staticmethod
    def _match(room, fronts, regions, plats, hide_nosession, hide_full):
        if hide_nosession and not room["session"]:
            return False
        if hide_full and room["members"] >= (room["limit"] or 4):
            return False
        if fronts and room["faction"] not in fronts:
            return False
        if regions and room["region"] not in regions:
            return False
        if plats and room["kind"] not in plats:
            return False
        return True

    def pick_planets(self, fronts, diffs):
        """按战线平均分配搜索预算：每条勾选的线各取在线人数最高的 N 个星球。"""
        counts = STATS.get(block=True) if STATS else {}
        live = STATS.factions() if STATS else {}
        per = self.PER_FRONT_DIFF if diffs else self.PER_FRONT
        lines = fronts or ["Terminids", "Automatons", "Illuminate"]
        out = []
        for f in lines:
            cand = [p["i"] for p in PLANETS
                    if (live.get(p["i"]) or FACTIONS.get(p["i"])) == f and counts.get(p["i"], 0) > 0]
            cand.sort(key=lambda i: -counts.get(i, 0))
            out.extend(cand[:per])
        return out[:self.MAX_QUERIES]

    def query_planets(self, fronts, missions, variants, diffs, state):
        """侧栏「查询」：在候选星球里找满足条件（战线/变种/任务/难度）的星球。
        - 只按战线 / 变种（没选任务、没选难度）→ 不查 Steam，直接用战争状态算
        - 选了任务或难度 → 逐颗候选星球查大厅（只查一次，不做 50 条分段补查），按任务名 / 难度匹配
        state：共享进度 dict（QUERY），直接写进度与结果。"""
        if not self.ok:
            state.update({"running": False, "phase": "idle", "error": "no_steam", "results": []})
            return
        counts = STATS.get() if STATS else {}
        facs = STATS.factions() if STATS else {}
        mset, vset, dset = set(missions or []), set(variants or []), set(diffs or [])
        live_ok = bool(counts)
        combat = WAR.combat_map() if WAR else {}
        cand = []
        for p in PLANETS:
            i = p["i"]
            if i == 0:
                continue
            if combat:
                f = combat.get(i)
                if not f:                      # 非战斗状态（已占领/无战役）的星球不会有任务
                    continue
            else:
                f = facs.get(i) if live_ok else FACTIONS.get(i)
                if not f:
                    continue
            if fronts and f not in fronts:
                continue
            if vset:
                vv = set(WAR.variants(i)) if WAR else set()
                if not (vv & vset):
                    continue
            cand.append(i)

        def brief(i):
            vv = [VAR_LABELS.get(k, [k, k])[0] for k in (WAR.variants(i) if WAR else [])]
            f = combat.get(i) if combat else (facs.get(i) if live_ok else FACTIONS.get(i))
            return {"i": i, "name": PLANET_NAME.get(i, ""), "zh": PLANETS_ZH.get(i, ""),
                    "sector": PLANET_SECTOR.get(i, ""),
                    "sector_zh": SECTORS_ZH.get(PLANET_SECTOR.get(i, ""), ""),
                    "faction": f or "",
                    "variants": vv, "players": counts.get(i) or 0,
                    "count": 0, "missions": [], "diffs": []}

        if not mset and not dset:
            res = [brief(i) for i in cand]
            res.sort(key=lambda r: (-(r["players"] or 0), r["i"]))
            state.update({"running": False, "phase": "idle", "error": "", "scanned": 0,
                          "total": len(res), "results": res, "finished": time.time()})
            return
        cand = [i for i in cand if (counts.get(i) or 0) > 0]
        if not cand:
            state.update({"running": False, "phase": "idle", "error": "", "scanned": 0,
                          "total": 0, "results": [], "finished": time.time()})
            return
        state.update({"phase": "wait"})
        if not self.lock.acquire(timeout=25):
            state.update({"running": False, "phase": "idle", "error": "busy", "results": []})
            return
        try:
            state.update({"phase": "list", "scanned": 0, "total": len(cand)})
            by_planet = {}
            all_ids = []
            for planet in cand:
                if SCAN_CANCEL.is_set():
                    state.update({"running": False, "phase": "idle", "error": "canceled",
                                  "results": [], "finished": time.time()})
                    return
                batch = self._query(planet, None, True)
                by_planet[planet] = batch
                all_ids.extend(batch)
                state["scanned"] = state.get("scanned", 0) + 1
            state.update({"phase": "details"})
            if all_ids:
                for lid in all_ids:
                    self.s.SteamAPI_ISteamMatchmaking_RequestLobbyData(self.mm, lid)
                deadline = time.time() + 2.2
                while time.time() < deadline:
                    self.s.SteamAPI_RunCallbacks()
                    time.sleep(0.05)
                    if SCAN_CANCEL.is_set():
                        break
            if SCAN_CANCEL.is_set():
                state.update({"running": False, "phase": "idle", "error": "canceled",
                              "results": [], "finished": time.time()})
                return
            now = int(time.time())
            out = []
            for planet in cand:
                hits, diffs_hit = {}, set()
                for lid in by_planet.get(planet) or []:
                    r = self._room(lid, now)
                    mn, me = r.get("mission_name") or "", r.get("mission_name_en") or ""
                    if mset and not ((mn and mn in mset) or (me and me in mset)):
                        continue
                    if dset and r.get("diff") not in dset:
                        continue
                    key = mn or me or "—"
                    hits[key] = hits.get(key, 0) + 1
                    if r.get("diff"):
                        diffs_hit.add(int(r["diff"]))
                if hits:
                    b = brief(planet)
                    b["count"] = sum(hits.values())
                    b["missions"] = sorted(hits.keys()) if mset else []
                    b["diffs"] = sorted(diffs_hit)
                    out.append(b)
            out.sort(key=lambda r: (-r["count"], -(r["players"] or 0), r["i"]))
            state.update({"running": False, "phase": "idle", "error": "", "results": out,
                          "finished": time.time()})
        except Exception:
            state.update({"running": False, "phase": "idle", "error": "fail",
                          "results": [], "finished": time.time()})
        finally:
            try:
                self.lock.release()
            except Exception:
                pass

    def search(self, planets=None, fronts=None, regions=None, plats=None, diffs=None,
               hide_nosession=True, hide_full=False, target=None, public_only=True,
               platforms=None):
        """按战线平均分配、固定扫多个星球（Steam 每次最多 50 条），最后按条件筛。"""
        if not self.ok:
            return {"ok": False, "error": self.err or "Steam 未就绪"}
        if not self.lock.acquire(timeout=60):
            return {"ok": False, "error": "上一次查询还没结束"}
        try:
            if SCAN_CANCEL.is_set():
                return {"ok": False, "canceled": True, "error": "扫描已暂停"}
            if planets:
                targets = [int(p) for p in planets][:self.MAX_QUERIES]
            else:
                targets = self.pick_planets(fronts, diffs)
            if not targets:
                targets = [None]
            PROGRESS.update({"running": True, "scanned": 0, "total": len(targets),
                             "phase": "list", "started": time.time()})
            seen = set()
            ids = []
            for planet in targets:
                if SCAN_CANCEL.is_set():
                    raise _ScanCanceled()
                batch = self._query(planet, None, public_only)
                # 单次最多 50 条：满了就按难度分两段再查一次，把被截掉的房捞回来
                if len(batch) >= self.SPLIT_AT:
                    got = set(batch)
                    for comp, val in ((-2, 5), (2, 6)):      # key17 <= 5 / key17 >= 6
                        if SCAN_CANCEL.is_set():
                            raise _ScanCanceled()
                        for lid in self._query(planet, None, public_only, extra=(KEY_DIFF, val, comp)):
                            if lid not in got:
                                got.add(lid)
                                batch.append(lid)
                for lid in batch:
                    if lid in seen:
                        continue
                    seen.add(lid)
                    ids.append(lid)
                PROGRESS["scanned"] += 1
                if len(ids) >= self.MAX_ROOMS:
                    break
            PROGRESS["phase"] = "details"
            if ids:
                for lid in ids:
                    self.s.SteamAPI_ISteamMatchmaking_RequestLobbyData(self.mm, lid)
                deadline = time.time() + 2.0
                while time.time() < deadline:
                    self.s.SteamAPI_RunCallbacks()
                    time.sleep(0.05)
                    if SCAN_CANCEL.is_set():
                        raise _ScanCanceled()
                    if self._data(ids[0], KEY_PLANET) or self._data(ids[0], KEY_KIND):
                        break
            now = int(time.time())
            rooms = [self._room(lid, now) for lid in ids]
            matched = [r for r in rooms
                       if self._match(r, fronts, regions, plats, hide_nosession, hide_full)]
            if diffs:                                  # 用任务包/键17 复核一次，挡掉公布值过期的房
                matched = [r for r in matched if r["diff"] in diffs]
            hosts = [r["host"] for r in matched if r["host"]]
            if hosts:
                if SCAN_CANCEL.is_set():
                    raise _ScanCanceled()
                PROGRESS["phase"] = "names"
                self.fetch_names(hosts)
                for r in matched:
                    if r["host"]:
                        r["host_name"] = self.persona(r["host"])
            if platforms and PLATFORM:                # 勾了平台：必须先查完才能筛，同步跑
                todo = [r for r in matched if r.get("host_entity") and not r.get("platform")]
                if todo:
                    PROGRESS.update({"phase": "platform", "scanned": 0, "total": len(todo)})
                    # 要按平台筛就必须全查完（最多 900 个房），不能只查前 400 个
                    PLATFORM.enrich(matched, limit=len(matched), progress=PROGRESS, budget=600.0,
                                    stop=SCAN_CANCEL.is_set)
                matched = [r for r in matched if r["platform"] in platforms]
            matched.sort(key=lambda r: (-r["members"], r["planet"], r["diff"]))
            self.rooms = {r["lobby"]: r for r in matched}
            if PLATFORM and not platforms:            # 默认不筛平台：先出表，后台补平台/房主名
                todo = [r for r in matched if r.get("host_entity") and not r.get("platform")]
                if todo:
                    gen = ENRICH["gen"] + 1
                    ENRICH.update({"running": True, "scanned": 0, "total": len(todo), "gen": gen})
                    PLATFORM.login()              # 票据先在本线程取好，后台只发 HTTP
                    threading.Thread(target=self._enrich_bg, args=(todo, gen), daemon=True).start()
                else:
                    ENRICH.update({"running": False, "scanned": 0, "total": 0, "gen": ENRICH["gen"] + 1})
            if SCAN_CANCEL.is_set():
                raise _ScanCanceled()
            return {"ok": True, "rooms": matched, "count": len(matched), "self": str(self.self_id),
                    "queried": PROGRESS["scanned"], "scanned_ids": len(ids),
                    "war": bool(WAR and WAR.planets),
                    "planets": [p for p in targets if p is not None]}
        except _ScanCanceled:
            return {"ok": False, "canceled": True, "error": "扫描已暂停"}
        except Exception:
            return {"ok": False, "error": traceback.format_exc(limit=3)}
        finally:
            PROGRESS.update({"running": False, "phase": "idle"})
            self.lock.release()

    def _enrich_bg(self, todo, gen):
        """后台补平台/房主名：翻页/再刷新时能直接命中缓存，不拖慢出表。"""
        def stop():
            return gen != ENRICH["gen"]
        try:
            PLATFORM.enrich(todo, progress=ENRICH, budget=180.0, stop=stop)
        except Exception:
            pass
        finally:
            if gen == ENRICH["gen"]:
                ENRICH["running"] = False

    def _room(self, lid, now):
        s, mm = self.s, self.mm
        d = self._data(lid, KEY_PLANET)
        planet_idx = int(d) if d.lstrip("-").isdigit() else -1
        region = self._data(lid, KEY_REGION)
        kind = self._data(lid, KEY_KIND)
        host = self._data(lid, b"3")
        created = self._data(lid, b"18")
        packet = self._data(lid, KEY_PACKET)
        p_fac, p_diff, mhash = parse_packet(packet)
        sos = self._data(lid, b"8") == "1"
        fac = self._data(lid, b"16")
        live_fac = {"2": "Terminids", "3": "Automatons", "4": "Illuminate"}.get(fac)
        live_fac = {2: "Terminids", 3: "Automatons", 4: "Illuminate"}.get(p_fac) or live_fac
        # 难度：任务包是权威值；键 17 与包内一致，但可能未发布（0）
        d = self._data(lid, KEY_DIFF)
        diff17 = int(d) if d.isdigit() and 1 <= int(d) <= 10 else 0
        diff = p_diff or diff17
        mname = MISSION_HASH.get(mhash, "") if mhash else ""
        mname_en = MISSION_HASH_EN.get(mhash, "")
        mname_derived = False
        if mhash and not mname:
            # 表里没有：用主目标推断（新环境/新目标组合会让 mission_hash 变新，主目标不变）
            hit = OBJ_NAME_FALLBACK.get(primary_objective(packet))
            if hit:
                mname, mname_en, mname_derived = hit[0], hit[1], True
        # 地图类型：唯一值给一个；多可能给全部，显示「A/B」，筛选按"包含任一所选"算
        map_kind = ENV_EXACT.get(mhash, 0) if mhash else 0
        map_alts = [k for k in (ENV_OPTIONS.get(mhash) or []) if k] if (mhash and not map_kind) else []
        map_types = [map_kind] if map_kind else list(map_alts)
        # 变种：星球级，来自战争状态的 planetActiveEffects
        variants = WAR.variants(planet_idx) if WAR else []
        priv = self._data(lid, KEY_PRIV)
        privacy = int(priv) if priv.isdigit() else -1
        age = None
        if created.isdigit() and int(created) > 1500000000:
            age = now - int(created)
            if age < 0 or age > 172800:
                age = None
        # 正在配装：房主已选好任务（键 17 难度 > 0），任务还没开始（键 18 为 0）。
        # 实测状态机（2026-12-26 轮询 16 轮 / 1000+ 样本，零误判）：
        #   键5=1 键6=0 键17=0 键18=0 → 船内未选任务
        #   键5=1 键6=1 键17>0 键18=0 → 船内已选任务，正在选装备（配装）
        #   键5=3       键17>0 键18=0 → 已出发，正在选落点（空投）
        #   键5=2/4/5   键17>0 键18有值 → 任务进行中（键18 = 任务开始时间）
        loadout = created in ("", "0") and diff17 > 0
        crossplay = self._data(lid, b"20")
        platform, host_entity = "", ""
        if crossplay == "1":
            is_steam = True
            platform = "steam"                       # 跨平台关 = 只有 Steam，无需查询
        elif crossplay == "0":
            is_steam = False
            if host.isdigit() and len(host) >= 17:   # 键 3 = 房主 PlayFab 实体 id（十进制）
                host_entity = "%016X" % int(host)
        else:
            is_steam = kind == KIND_STEAM and host.isdigit() and STEAMID_MIN <= int(host) <= STEAMID_MAX
            if is_steam:
                platform = "steam"
        return {
            "lobby": str(lid),
            "planet": planet_idx,
            "planet_name": PLANET_NAME.get(planet_idx, ""),
            "planet_name_zh": PLANETS_ZH.get(planet_idx, ""),
            "sector": PLANET_SECTOR.get(planet_idx, ""),
            "sector_zh": SECTORS_ZH.get(PLANET_SECTOR.get(planet_idx, ""), ""),
            "faction": live_fac or FACTIONS.get(planet_idx) or "",
            "diff": diff,
            "diff_guess": bool(diff and not p_diff),      # 没有任务包，只有键 17
            "region": region,
            "kind": "steam" if is_steam else "cross",
            "host": host if is_steam else "",
            "host_name": "",
            "platform": platform,
            "host_entity": host_entity,
            "session": bool(packet),
            "crossplay": crossplay,
            "sos": sos,
            "privacy": privacy,
            "level": self._data(lid, b"13"),
            "mission_hash": mhash,
            "mission_name": mname,
            "mission_name_en": mname_en,
            "mission_derived": mname_derived,
            "map_kind": map_kind,
            "map_alts": map_alts,
            "map_types": map_types,
            "variants": variants,
            "ping": LATENCY.region_ping(region) if (LATENCY and region) else None,
            "members": s.SteamAPI_ISteamMatchmaking_GetNumLobbyMembers(mm, lid),
            "limit": s.SteamAPI_ISteamMatchmaking_GetLobbyMemberLimit(mm, lid),
            "age": age,
            "loadout": loadout,
        }

    def join_url(self, lobby, host=""):
        who = host or str(self.self_id or 0)
        return "steam://joinlobby/%d/%s/%s" % (APP_ID, lobby, who)

    def self_lobby(self):
        if not self.ok:
            return {}
        try:
            with self.api_lock:
                if SWITCHING or not self.ok:
                    return {}
                raw = self.s.SteamAPI_ISteamFriends_GetFriendRichPresence(
                    self.fr, self.self_id, b"connect")
            connect = raw.decode("utf-8", "replace") if raw else ""
            lobby = ""
            parts = connect.split()
            if len(parts) >= 2 and parts[0] == "+connect_lobby":
                lobby = parts[1]
            return {"lobby": lobby, "connect": connect}
        except Exception:
            return {}

    def shutdown(self):
        if self.ok:
            try:
                self.s.SteamAPI_Shutdown()
            except Exception:
                pass
            self.ok = False



class PlatformIndex:
    """查房主的平台：Steam / PS / Xbox。

    数据来源与旧 mod（Lobby-Browser）完全一致——都是 PlayFab 的公开资料对象
    `testament_backing_platform`（0=PSN / 1=Steam / 4=Xbox）。
    区别只在取数方式：旧 mod 注入游戏偷用游戏自己的会话；这里用本机 Steam 票据
    自己登录一次 PlayFab（标题 974A9，和游戏同一个标题），再按房主的实体 id 读同一个
    公开对象，不读游戏内存、不注入。

    只在用户勾了 PC/PS/Xbox 时才调用，结果按实体 id 缓存 30 分钟。
    """
    TITLE = "974A9"
    BASE = "https://974a9.playfabapi.com"
    NAMES = {0: "psn", 1: "steam", 4: "xbox"}
    TTL_OK = 1800
    TTL_BAD = 300
    WORKERS = 48            # 实测 64 并发不报错；留余量取 48，400 个房约 5–6 秒
    BUDGET = 8.0            # 单次刷新最多花在补平台上的秒数，超时剩下的下次刷新再补（有缓存）

    def __init__(self, steam):
        self.steam = steam
        self.lock = threading.Lock()
        self.cache = {}          # entity -> (ts, info|None)
        self.token = ""
        self.token_exp = 0
        self.dead_until = 0
        self.err = ""
        self.calls = 0

    # ---------------- PlayFab ----------------
    def _post(self, path, body, auth=None, timeout=8):
        data = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["X-EntityToken"] = auth
        req = urllib.request.Request(self.BASE + path, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _ticket(self):
        s = self.steam
        if SWITCHING or not s.ok:
            raise RuntimeError("Steam 正在切换")
        with s.api_lock:
            if SWITCHING or not s.ok:
                raise RuntimeError("Steam 正在切换")
            buf = C.create_string_buffer(4096)
            size = C.c_uint32(0)
            handle = s.s.SteamAPI_ISteamUser_GetAuthSessionTicket(
                s.us, buf, 4096, C.byref(size), None)
        if not handle or not size.value:
            raise RuntimeError("取 Steam 票据失败")
        return buf.raw[:size.value].hex().upper()

    def login(self, force=False):
        # 登录必须串行：并发登录会被 PlayFab 拒绝，且线程间共用同一票据
        with self.lock:
            now = time.time()
            if not force and self.token and now < self.token_exp - 60:
                return self.token
            if not force and now < self.dead_until:
                return ""                    # 刚失败过，冷却期内不再重试
            try:
                d = self._post("/Client/LoginWithSteam", {
                    "TitleId": self.TITLE, "SteamTicket": self._ticket(), "CreateAccount": False,
                    "InfoRequestParameters": {"GetUserAccountInfo": False}})
                et = ((d.get("data") or {}).get("EntityToken") or {})
                token = et.get("EntityToken") or ""
                exp = et.get("TokenExpiration") or et.get("Expiration") or ""
                ts = now + 3600
                if isinstance(exp, str) and len(exp) >= 19:
                    try:
                        ts = time.mktime(time.strptime(exp[:19], "%Y-%m-%dT%H:%M:%S")) + time.timezone
                    except Exception:
                        pass
                self.token, self.token_exp, self.err = token, ts, ""
                return token
            except Exception as exc:
                self.token, self.err = "", str(exc)[:160]
                self.dead_until = time.time() + 60
                return ""

    def _profile(self, token, entity):
        return self._post("/Profile/GetProfile", {
            "Entity": {"Id": entity, "Type": "title_player_account"},
            "IncludeStatistics": False, "DataAsObject": True}, auth=token)

    def lookup(self, entity):
        """返回 {"p": steam|psn|xbox, "name": 房主名} 或 None。"""
        if not entity:
            return None
        now = time.time()
        with self.lock:
            hit = self.cache.get(entity)
        if hit and now - hit[0] < (self.TTL_OK if hit[1] else self.TTL_BAD):
            return hit[1]
        token = self.login()
        if not token:
            return None                    # 登录失败属于临时错误，不写缓存
        d, code = None, 0
        try:
            d = self._profile(token, entity)
        except urllib.error.HTTPError as exc:
            code = exc.code
            if exc.code in (401, 403):
                token = self.login(force=True)
                if token:
                    try:
                        d = self._profile(token, entity)
                        code = 0
                    except urllib.error.HTTPError as exc2:
                        code = exc2.code
                    except Exception:
                        code = -1
        except Exception:
            code = -1
        if d is None and code not in (404,):
            return None                    # 网络抖动/限流：不缓存，下次重试
        info = None
        if d:
            objs = (((d.get("data") or {}).get("Profile") or {}).get("Objects") or {})
            plat = (objs.get("testament_backing_platform") or {}).get("DataObject")
            name = (objs.get("testament_platform_user_name") or {}).get("DataObject")
            if isinstance(plat, int) and plat in self.NAMES:
                info = {"p": self.NAMES[plat], "name": name if isinstance(name, str) else ""}
        with self.lock:
            self.cache[entity] = (now, info)
            self.calls += 1
        return info

    def enrich(self, rooms, limit=400, progress=None, budget=None, stop=None):
        """给房间补 platform / host_name（只补还没查过的）。返回命中数。

        分块跑并带时间预算：一次刷新查不完就留到下次（结果缓存 30 分钟），
        不会为了补全平台把刷新拖到几十秒。
        """
        todo = [r for r in rooms if r.get("host_entity") and not r.get("platform")][:limit]
        if not todo:
            return 0
        end = time.time() + (self.BUDGET if budget is None else budget)

        def one(room):
            info = self.lookup(room["host_entity"])
            if info:
                room["platform"] = info["p"]
                if info.get("name") and not room.get("host_name"):
                    room["host_name"] = info["name"]
            if progress is not None:
                progress["scanned"] = progress.get("scanned", 0) + 1

        for i in range(0, len(todo), self.WORKERS):
            if stop and stop():
                break
            chunk = todo[i:i + self.WORKERS]
            with ThreadPoolExecutor(max_workers=self.WORKERS) as pool:
                list(pool.map(one, chunk))
            if time.time() > end and i + self.WORKERS < len(todo):
                break
        return sum(1 for r in todo if r.get("platform"))


class JoinFailures:
    TTL = 7200
    FILE = "join_fail.json"
    LOG = "join_fail.log"

    def __init__(self):
        try:
            with open(os.path.join(HERE, self.FILE), "r", encoding="utf-8") as fh:
                self.items = json.load(fh)
        except Exception:
            self.items = {}
        self.lock = threading.Lock()

    def mark(self, lobby, room=None, reason=""):
        with self.lock:
            self.items[str(lobby)] = int(time.time())
            try:
                with open(os.path.join(HERE, self.FILE), "w", encoding="utf-8") as fh:
                    json.dump(self.items, fh)
            except Exception:
                pass
            try:
                with open(os.path.join(HERE, self.LOG), "a", encoding="utf-8") as fh:
                    r = room or {}
                    fh.write("%s\tlobby=%s planet=%s diff=%s members=%s/%s region=%s kind=%s "
                             "session=%s privacy=%s host=%s reason=%s\n" % (
                                 time.strftime("%Y-%m-%d %H:%M:%S"), lobby,
                                 r.get("planet"), r.get("diff"), r.get("members"), r.get("limit"),
                                 r.get("region"), r.get("kind"), r.get("session"),
                                 r.get("privacy"), r.get("host"), reason))
            except Exception:
                pass

    def failed(self, lobby):
        t = self.items.get(str(lobby))
        return bool(t and time.time() - t < self.TTL)


STEAM = None
LATENCY = None
STATS = None
FAILS = None
PROGRESS = {"running": False, "scanned": 0, "total": 0, "phase": "idle", "started": 0}
ENRICH = {"running": False, "scanned": 0, "total": 0, "gen": 0}   # 后台补平台/房主名的进度
WAR = None            # WarEffects，由入口脚本初始化
PLATFORM = None       # PlatformIndex，由入口脚本初始化
SCAN_CANCEL = threading.Event()   # 启动游戏要暂停当前扫描/查询时置位（整个启动流程期间保持）
SWITCHING = False                 # 兼容旧守卫：修订 12 起启动不再切换 AppID，恒为 False


class _ScanCanceled(Exception):
    """扫描被「启动游戏」主动暂停。"""


# ---------------------------------------------------------------- HTTP 服务
PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>HD2 大厅搜索器</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#1d2530;color:#f2f6fb;font:14px/1.5 "Microsoft YaHei",system-ui,sans-serif}
header{padding:10px 14px 8px;background:#27313e;border-bottom:1px solid #3a4759;position:sticky;top:0;z-index:5}
.row{display:flex;align-items:center;gap:7px;flex-wrap:wrap;margin-bottom:6px}
header .row button{padding-left:7px;padding-right:7px}
h1{font-size:16px;margin:0;font-weight:600;letter-spacing:.5px}
.tilde{display:flex;align-items:baseline;gap:8px}
.ver{font-size:11px;font-weight:700;color:#8fa0b4;letter-spacing:.5px}
.newver{font-size:11px;font-weight:600;color:#8fa0b4;letter-spacing:.3px;
  text-decoration:none;cursor:default;white-space:nowrap}
.newver.hot{font-weight:800;color:#0a1018;background:linear-gradient(180deg,#ffe27a,#e0a51e);
  padding:1px 7px;border-radius:9px;cursor:pointer;
  box-shadow:0 0 0 1px rgba(255,226,122,.35),0 0 10px rgba(224,165,30,.4)}
.newver.hot:hover{background:linear-gradient(180deg,#fff0a8,#f0b830)}
.newver.bad{color:#93a0b1;opacity:.85}
#upgrade[disabled]{opacity:.42;cursor:not-allowed;border-color:#3a4757;color:#95a1b2}
#upgrade.hot{background:linear-gradient(180deg,#ffe27a,#e0a51e);border-color:#fff0b8;
  color:#1a1206;font-weight:800;box-shadow:0 0 0 1px rgba(255,226,122,.4),0 0 13px rgba(224,165,30,.5);
  animation:upglow 1.9s ease-in-out infinite}
#upgrade.hot:hover{background:linear-gradient(180deg,#fff3b4,#eab52a);border-color:#fff7d6}
@keyframes upglow{
  0%,100%{box-shadow:0 0 0 1px rgba(255,226,122,.32),0 0 9px rgba(224,165,30,.35)}
  50%{box-shadow:0 0 0 2px rgba(255,226,122,.6),0 0 20px rgba(224,165,30,.62)}}
.tag{font-size:12px;color:#aeb9c8}
select,button{background:#2a3442;color:#eef3f9;border:1px solid #435166;border-radius:6px;padding:5px 9px;font-size:13px;font-family:inherit}
select:hover,button:hover{border-color:#6d839f}
button:active{background:#3a4a5e;border-color:#7591b3;color:#ffffff;transform:translateY(1px);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.16)}
.bybtns{display:flex;gap:6px;align-items:center}
#randjoin{padding:5px 12px;border-radius:8px;font-weight:600;
  background:#2f6fb5;border:1px solid #2f6fb5;color:#fff}
#randjoin:hover{background:#3d82cf;border-color:#3d82cf}
.rng{position:relative;height:34px;margin:14px 0 4px}
.rngtrack{position:absolute;left:0;right:0;top:13px;height:8px;background:#1b2330;
  border-radius:4px;border:1px solid #3a4759;overflow:hidden}
.rngtrack>i{position:absolute;top:0;bottom:0;background:#2f6fb5;border-radius:4px}
.rng input[type=range]{position:absolute;left:0;top:6px;width:100%;height:22px;margin:0;
  background:none;-webkit-appearance:none;pointer-events:none}
.rng input[type=range]::-webkit-slider-runnable-track{background:none;height:22px}
.rng input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;pointer-events:auto;
  width:16px;height:16px;margin-top:3px;border-radius:50%;background:#dceafd;
  border:2px solid #2f6fb5;cursor:pointer;box-shadow:0 2px 6px rgba(0,0,0,.55)}
.rngvals{display:flex;align-items:center;gap:14px;margin:10px 0 2px;font-size:13px;color:#aeb9c8}
.rngvals input{width:64px;background:#1d2530;border:1px solid #3a4759;border-radius:7px;
  color:#cfe2f5;font-size:13px;padding:4px 6px;text-align:center;outline:none}
.rngvals input:focus{border-color:#7db4ea}
.rngcnt{margin-left:auto;font-size:12.5px;color:#8fb3d9}
button.primary{background:#c8a13a;border-color:#c8a13a;color:#1a1a1a;font-weight:600}
button.primary:hover{background:#d9b24b}
button.primary:active{background:#f4dc92;border-color:#f4dc92;color:#12161c;transform:translateY(1px);
  box-shadow:0 0 12px rgba(244,220,146,.55),inset 0 1px 0 rgba(255,255,255,.55)}
.chip{display:inline-flex;align-items:center;gap:5px;font-size:12.5px;color:#cfd9e6;
  border:1px solid #4a5a70;border-radius:12px;padding:2.5px 10px;cursor:pointer;user-select:none;background:#2b3644;
  transition:background .12s,border-color .12s,color .12s}
.chip:hover{border-color:#7288a3;color:#ffffff}
.chip:active{background:#3a4a60;border-color:#7fa6cf;color:#ffffff;transform:translateY(1px)}
.chip.on{background:#2f6fb5;border-color:#7db4ea;color:#ffffff;font-weight:700;
  box-shadow:0 0 0 1px rgba(125,180,234,.45),0 0 12px rgba(64,138,214,.35)}
.chip.on::before{content:"\2713";font-size:11px;line-height:1;opacity:.95}
.chip.on:active{background:#3b83d0;border-color:#a8d2f5;color:#ffffff}
.chip.on.f-term{background:#8a6a1f;border-color:#e8bf5a;color:#fff8e3;
  box-shadow:0 0 0 1px rgba(232,191,90,.4),0 0 12px rgba(196,150,40,.35)}
.chip.on.f-auto{background:#8f3232;border-color:#ef8a8a;color:#ffecec;
  box-shadow:0 0 0 1px rgba(239,138,138,.4),0 0 12px rgba(200,70,70,.35)}
.chip.on.f-illu{background:#2f6293;border-color:#8cc4f5;color:#f0f9ff;
  box-shadow:0 0 0 1px rgba(140,196,245,.4),0 0 12px rgba(60,130,200,.35)}
.grp{display:flex;gap:6px;align-items:center;flex-wrap:wrap}
html{scrollbar-color:#2f6fb5 #16202c;scrollbar-width:thin}
::-webkit-scrollbar{width:12px;height:12px}
::-webkit-scrollbar-track{background:#16202c}
::-webkit-scrollbar-thumb{background:#2f6fb5;border-radius:6px;border:2px solid #16202c}
::-webkit-scrollbar-thumb:hover{background:#4a9bea}
::-webkit-scrollbar-corner{background:#16202c}
html,body{height:100%;overflow:hidden}
.app{display:flex;align-items:flex-start;height:100vh;min-height:0}
.maincol{flex:1;min-width:0;height:100vh;overflow-y:auto;overflow-x:hidden;position:relative}
main{padding:10px 8px 40px 18px}
#side{flex:none;width:300px;height:100vh;position:relative;
  background:#1d2530;overflow:hidden}
#sideframe{display:block;width:100%;height:100%;border:0;background:#1d2530}
body.side-off #side{display:none}
.sidebtns{display:flex;gap:6px;align-items:center;margin-top:2px}
#sideopen{padding:3px 14px;font-size:15px;line-height:1.5;border-radius:9px;font-weight:800;
  background:linear-gradient(180deg,#3d86d6,#2f6fb5);border:1px solid #7db4ea;color:#fff;
  box-shadow:0 0 0 1px rgba(125,180,234,.35),0 2px 8px rgba(30,90,160,.3)}
#sideopen:hover{background:linear-gradient(180deg,#4c97e6,#3579c2);border-color:#a8d2f5;color:#fff}
#zoom{padding:2px 4px;font-size:11.5px}
table{width:100%;border-collapse:collapse;font-size:13px}
:root{--stick:0px;--headh:0px}
thead th{position:sticky;top:var(--stick);z-index:4;background:#1d2530;box-shadow:inset 0 -1px 0 #33404f}
th{text-align:left;color:#a9b5c6;font-weight:500;padding:8px 10px;border-bottom:1px solid #33404f;white-space:nowrap;cursor:pointer;user-select:none}
th:hover{color:#ffffff}
th .arrow{color:#c8a13a;font-size:11px}
td{padding:8px 10px;border-bottom:1px solid #303a49;vertical-align:top}
tr:hover td{background:#232c39}
.planet{font-weight:600;color:#e9eef6}
.sub{font-size:11px;color:#8f9aab}
.num{font-variant-numeric:tabular-nums;white-space:nowrap}
/* 排序标签：表格最左侧 1、2、3… 序号（随当前排序实时编号） */
th.rkth,td.rkc{width:1%;white-space:nowrap;text-align:center;padding-left:4px;padding-right:6px}
th.rkth{cursor:default;color:#8fa3ba}
.rk{display:inline-block;min-width:22px;padding:1px 6px;border-radius:9px;background:#2a3546;
  color:#c3d8ee;font-size:11.5px;font-weight:700;font-variant-numeric:tabular-nums;line-height:1.55;text-align:center}
.diff{display:inline-block;padding:1px 7px;border-radius:10px;background:#2c3746;font-size:12px;color:#c3cddb;white-space:nowrap}
.d1,.d2{background:#23402f;color:#a6e6b6}.d3,.d4{background:#29425c;color:#b7d6f5}
.d5,.d6{background:#47401f;color:#f0dda0}
.d7{background:#5a3636;color:#ffc2b2}.d8{background:#63382f;color:#ffc2b2}
.d9{background:#6d3a2c;color:#ffd6c2}.d10{background:#7d3524;color:#ffdfc9}
.fbadge{display:inline-block;padding:1px 7px;border-radius:10px;font-size:12px;white-space:nowrap}
.fbadge.f-term{background:#4a3d1c;color:#ffe6a8}.fbadge.f-auto{background:#4d2323;color:#ffc6c6}
.fbadge.f-illu{background:#243b57;color:#bcdcf7}.fbadge.f-none{background:#2c3746;color:#a3aebe}
.bar{display:inline-block;width:44px;height:6px;background:#303a48;border-radius:3px;vertical-align:middle;margin-right:6px;overflow:hidden}
.bar>i{display:block;height:100%;background:#5c9ded}
.ping{font-variant-numeric:tabular-nums}
.good{color:#67c07a}.mid{color:#e0cd8a}.bad{color:#ff9d8a}
.empty{padding:60px;text-align:center;color:#8f9aab}
.err{margin:10px 18px;padding:10px 14px;border:1px solid #6b2a1c;background:#2a1a17;color:#ffb4a2;border-radius:8px;white-space:pre-wrap;font-size:12px}
.ok{color:#67c07a}
.note{margin:0 18px 8px;color:#8f9aab;font-size:12px}
.statbar{display:inline-flex;align-items:center;gap:10px;flex-wrap:wrap;width:auto;max-width:100%;margin:6px 0 0;padding:8px 14px;border-radius:8px;
  background:#222c3a;border:1px solid #33404f;font-size:13px;color:#c9d6e6}
.statbar:empty{display:none}
.statbar .seg{display:inline-flex;align-items:baseline;gap:5px;white-space:nowrap}
.statbar b{color:#f4dc92;font-weight:800;font-size:17px;font-variant-numeric:tabular-nums;line-height:1;
  text-shadow:0 0 10px rgba(244,220,146,.28)}
.statbar b.n2{font-size:15px;color:#dceafd;text-shadow:none}
.statbar .sep{color:#4a5a70}
.statbar .dim{color:#8496ab;font-size:12px;margin-left:4px}
.statbar .relay{color:#e3cf8c;font-weight:600}
.epanel.lft{left:0;right:auto}
.prrow{display:flex;align-items:center;gap:8px;padding:7px 12px;font-size:12.5px;color:#c2ccd9;cursor:pointer;user-select:none}
.prrow:hover{background:#2c3746;color:#ffffff}
.prrow.on{background:#2f6fb5;color:#ffffff;font-weight:700}
.prrow .pname{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.prrow .pcur{font-size:10.5px;padding:0 6px;border-radius:8px;background:#0f1722;color:#bfe0ff;font-weight:700}
.prrow .pdel{flex:none;padding:0 6px;border-radius:6px;font-size:12px;line-height:1.5;color:#c98a92;
  border:1px solid transparent;cursor:pointer}
.prrow .pdel:hover{background:#a6323b;border-color:#ee7881;color:#fff}
.prsave{display:flex;gap:6px;padding:8px 10px;border-top:1px solid #3a4759}
.prsave input{flex:1;min-width:0;background:#1d2530;border:1px solid #3a4759;border-radius:6px;
  color:#cfe2f5;font-size:12.5px;padding:5px 8px;outline:none}
.prsave input:focus{border-color:#7db4ea}
.prsave button{padding:4px 10px;font-size:12.5px;white-space:nowrap}
#zoom{padding:4px 6px;font-size:12.5px}
th:last-child,td:last-child{width:1%;text-align:right;white-space:nowrap}
.misb{display:inline-block;padding:1px 7px;border-radius:10px;font-size:12px;
  background:#2a3546;color:#b6cbe2;font-variant-numeric:tabular-nums;white-space:nowrap}
.misb.guess{opacity:.78;font-style:italic}
.misb.none{background:#242d39;color:#93a0b1}
.diff.guess{opacity:.72;font-style:italic}
.sosb{display:inline-block;padding:1px 7px;border-radius:10px;font-size:11px;font-weight:800;
  letter-spacing:.5px;color:#1a1010;background:linear-gradient(180deg,#ffb4a2,#ff6b57);
  box-shadow:0 0 12px rgba(255,110,90,.45)}
.ldb{display:inline-block;padding:1px 7px;border-radius:10px;font-size:11.5px;font-weight:700;
  color:#0f2a1c;background:linear-gradient(180deg,#a8f0c8,#4fd08e);
  box-shadow:0 0 10px rgba(79,208,142,.35);white-space:nowrap}
#rminld{display:none;padding:1px 8px;border-radius:9px;font-size:12.5px;font-weight:700;
  color:#0f2a1c;background:linear-gradient(180deg,#a8f0c8,#4fd08e)}
.rng input[type=range]:disabled{opacity:.35}
.rngvals input:disabled{opacity:.45}
.pvb{display:inline-block;padding:1px 7px;border-radius:10px;font-size:12px;white-space:nowrap}
.pv-pub{background:#23402f;color:#a6e6b6}.pv-fri{background:#47401f;color:#f0dda0}
.pv-pri{background:#5a3636;color:#ffc2b2}.pv-unk{background:#2c3746;color:#a3aebe}
.host{max-width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fbtn{padding:2px 9px;font-size:12px;border-radius:9px;background:#222b37;border:1px solid #3d4a5c;
  color:#9fb0c4;white-space:nowrap}
.fbtn:hover{border-color:#7db4ea;color:#dceafd}
.fbtn.on{background:#2f6fb5;border-color:#7db4ea;color:#fff;font-weight:700}
.ftag{display:inline-block;min-width:22px;text-align:center;padding:2px 7px;border-radius:9px;
  background:#2f6fb5;border:1px solid #7db4ea;color:#fff;font-weight:700;font-size:12px}
.tlist{max-height:min(52vh,420px);overflow:auto;margin-top:6px}
.titem{display:flex;align-items:center;gap:10px;padding:8px 10px;border:1px solid #3a4759;
  border-radius:7px;background:#1b2330;margin-bottom:6px;cursor:pointer}
.titem:hover{border-color:#7db4ea;background:#222c3a}
.titem .tnum{flex:none;width:22px;height:22px;line-height:22px;text-align:center;border-radius:50%;
  background:#2f6fb5;color:#fff;font-weight:700;font-size:12px}
.titem.empty .tnum{background:#33404f;color:#8b97a8}
.titem .tname{flex:1;text-align:left;font-size:13.5px;color:#eef3f9;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.titem.empty .tname{color:#7d8899}
.titem .tx{flex:none;padding:2px 8px;font-size:12px;background:transparent;border-color:#4a5a70;color:#9fb0c4}
.titem .tx:hover{border-color:#ff6b57;color:#ff6b57;background:transparent}
#fpanel{width:260px}
#fpanel .fit{display:flex;align-items:center;gap:8px;padding:7px 12px;font-size:12.5px;color:#cfd9e6;cursor:pointer}
#fpanel .fit:hover{background:#2c3746;color:#fff}
#fpanel .fit.on{background:#2f6fb5;color:#fff;font-weight:700}
#fpanel .fit .fn{flex:none;width:18px;text-align:center;color:#8fb3d9;font-weight:700}
#fpanel .fit.on .fn{color:#dceafd}
#fpanel .fit .fc{margin-left:auto;color:#8b97a8;font-variant-numeric:tabular-nums}
#fpanel .efoot a{color:#7fc4ff;text-decoration:none}
#fpanel .efoot a:hover{text-decoration:underline}
.fcol{white-space:nowrap}
#mine.clr{cursor:pointer;border-color:#8a6a1f;color:#f0d07a}
#mine.clr:hover{border-color:#ffe27a;color:#ffe27a}
tr.mine td{background:#3a3118;color:#f8eed2;
  box-shadow:inset 0 1px 0 rgba(244,220,146,.45),inset 0 -1px 0 rgba(244,220,146,.38);
  position:sticky;top:calc(var(--stick) + var(--headh));z-index:3}
tr.mine td:first-child{box-shadow:inset 4px 0 0 #f4dc92,inset 0 1px 0 rgba(244,220,146,.45),inset 0 -1px 0 rgba(244,220,146,.38)}
tr.mine td:last-child{box-shadow:inset -1px 0 0 rgba(244,220,146,.38),inset 0 1px 0 rgba(244,220,146,.45),inset 0 -1px 0 rgba(244,220,146,.38)}
tr.mine .planet{color:#ffe9a8}
tr.mine .sub{color:#cdbd93}
tr.mine:hover td{background:#473b1c}
.youb{display:inline-block;padding:1px 9px;border-radius:10px;font-size:11.5px;font-weight:800;letter-spacing:.4px;
  color:#231a04;background:linear-gradient(180deg,#ffe89a,#e8b53a);box-shadow:0 0 10px rgba(244,220,146,.45);white-space:nowrap}
#lang{min-width:44px}
.pdd{position:relative}
.pddpanel{position:absolute;top:calc(100% + 6px);right:0;z-index:40;display:none;background:#232c39;
  border:1px solid #435166;border-radius:8px;box-shadow:0 14px 36px rgba(0,0,0,.7);flex-direction:column}
.pddpanel.open{display:flex}
.pcols{display:flex}
.pfoot{display:flex;align-items:center;gap:8px;padding:7px 10px;border-top:1px solid #33404f;
  background:#1f2733;border-radius:0 0 8px 8px}
.pfoot #pstat{flex:1;font-size:12px;color:#9fb0c4}
.pfoot button{padding:4px 10px;font-size:12px}
.pitem input{accent-color:#4a9bea;width:14px;height:14px;margin:0 2px 0 0;flex:none}
.pitem .pname{flex:1;overflow:hidden;text-overflow:ellipsis}
.pitem.sel{color:#dbe9fb}
.pitem.sel .pc{color:#bfe0ff}
.pcol{width:200px;max-height:430px;overflow:auto;padding:6px 0;border-right:1px solid #33404f}
.pcol:last-child{border-right:0}
.pcol:empty{display:none}
.pitem{display:flex;justify-content:space-between;gap:10px;padding:6px 12px;font-size:12.5px;
  color:#c2ccd9;cursor:pointer;white-space:nowrap}
.pitem:hover{background:#2c3746;color:#ffffff}
.pitem.on{background:#2f6fb5;color:#ffffff;font-weight:600}
.pitem .pc{color:#8b97a8;font-variant-numeric:tabular-nums}
.pitem .pc.warm{color:#ffcf5a}
.osb{display:inline-block;padding:1px 7px;border-radius:10px;font-size:12px;white-space:nowrap;font-weight:600}
.osb.os-steam{background:#1f3b57;color:#a9d3f2}
.osb.os-psn{background:#22325c;color:#b9c8f8}
.osb.os-xbox{background:#1e3a26;color:#a7e3b6}
.chip.on.os-pc{background:#2f6fb5;border-color:#7db4ea;color:#fff}
.chip.on.os-ps{background:#2f4f9e;border-color:#93aef2;color:#fff}
.chip.on.os-xbox{background:#2f7a45;border-color:#8fd9a4;color:#fff}
.mdd{position:relative}
.mpanel{position:fixed;top:104px;right:18px;z-index:45;display:none;
  width:min(1020px,calc(100vw - 36px));max-height:calc(100vh - 130px);background:#232c39;
  border:1px solid #4a5a70;border-radius:10px;box-shadow:0 18px 48px rgba(0,0,0,.72);
  flex-direction:column;overflow:hidden}
.mpanel.open{display:flex}
.mhead{display:flex;align-items:center;gap:10px;padding:10px 12px;background:#28323f;
  border-bottom:1px solid #3a4759}
.mhead input{flex:1;min-width:160px;background:#1d2530;border:1px solid #435166;border-radius:6px;
  color:#eef3f9;padding:6px 10px;font-size:13px;font-family:inherit}
.mhead input::placeholder{color:#7d8899}
.mstat{font-size:12px;color:#b6c1cf;white-space:nowrap}
.mgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:8px;
  padding:12px;overflow:auto;flex:1;align-content:start}
.mitem{display:flex;align-items:center;gap:8px;padding:7px 10px;border:1px solid #3c4a5e;
  border-radius:8px;background:#27313f;color:#cfd9e6;font-size:12.5px;cursor:pointer;
  user-select:none;min-width:0}
.mitem:hover{border-color:#6d839f;background:#2e3949;color:#ffffff}
.mitem input{accent-color:#4a9bea;width:14px;height:14px;flex:none;margin:0}
.mitem .mname{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mitem .mc{font-size:11px;color:#8b97a8;font-variant-numeric:tabular-nums;flex:none}
.mitem.on{background:#2f6fb5;border-color:#7db4ea;color:#ffffff;font-weight:600}
.mitem.on .mc{color:#dceafd}
#mexclude.on,#mbtn.exclude,#eexclude.on,#ebtn.exclude,#vexclude.on,#vbtn.exclude,#fexclude.on,#followsbtn.exclude{background:#a6323b;border-color:#ee7881;color:#fff}
#epanel.exclude .eitem input,#vpanel.exclude .eitem input{accent-color:#e34d59}
#epanel.exclude .eitem.on,#vpanel.exclude .eitem.on{background:#84313a;border-color:#e77680;color:#fff}
#epanel.exclude .eitem.on .ec,#vpanel.exclude .eitem.on .ec{color:#ffe2e4}
#tipbox{display:none;position:fixed;z-index:200;max-width:320px;background:#1b2430;border:1px solid #3d4b5e;
  border-radius:10px;padding:9px 13px;font-size:12.5px;line-height:1.6;color:#dbe4f0;
  box-shadow:0 10px 28px rgba(0,0,0,.6);white-space:normal;pointer-events:none}
#mpanel.exclude .mitem input{accent-color:#e34d59}
#mpanel.exclude .mitem.on{background:#84313a;border-color:#e77680;color:#fff}
#mpanel.exclude .mitem.on .mc{color:#ffe2e4}
.crosswrap{position:relative;display:inline-block}
.crossmenu{display:none;position:absolute;top:100%;left:0;padding-top:6px;z-index:60;width:300px}
.crosswrap:hover .crossmenu{display:block}
.crossbox{background:#232c39;border:1px solid #4a5a70;border-radius:8px;padding:8px 10px;
  font-size:12px;line-height:1.55;color:#cfd9e6;box-shadow:0 10px 28px rgba(0,0,0,.65);white-space:normal}
.crosstip2{margin-bottom:6px}
.crossopt{padding:5px 8px;border-radius:6px;cursor:pointer;font-size:12.5px;color:#cfd9e6;
  border:1px solid transparent;user-select:none}
.crossopt:hover{background:#2c3746;color:#fff}
.crossopt.on{background:#2f6fb5;border-color:#7db4ea;color:#fff;font-weight:700;
  box-shadow:0 0 12px rgba(64,138,214,.35)}
.crossopt.excl.on{background:#a6323b;border-color:#ee7881;color:#fff;
  box-shadow:0 0 12px rgba(200,70,70,.3)}
.chip.exclude{background:#a6323b;border-color:#ee7881;color:#fff;font-weight:700;
  box-shadow:0 0 0 1px rgba(238,120,129,.35),0 0 12px rgba(200,70,70,.3)}
.chip.exclude::before{content:"\2715";font-size:11px;line-height:1;opacity:.95}
.mempty{grid-column:1/-1;padding:24px;text-align:center;color:#8f9aab}
.mfoot{padding:8px 12px;border-top:1px solid #3a4759;color:#96a1b1;font-size:12px;background:#232c39}
#mbtn.on{border-color:#7db4ea;background:#2f6fb5;color:#ffffff;font-weight:700}
#mbtn .mcount:not(:empty){margin-left:6px;font-size:11px;font-weight:700;background:#0f1722;
  color:#bfe0ff;border-radius:9px;padding:0 6px}
.bybox{margin-left:auto;padding-left:8px;display:flex;flex-direction:column;align-items:flex-end;gap:3px}
.byline{font-size:12px;color:#586373;letter-spacing:.6px;user-select:none;white-space:nowrap}
.byline b{color:#7b8b9e;font-weight:600}
.shr{padding:1px 11px;font-size:11.5px;line-height:1.6;border-radius:9px}
.aqrow{margin-top:8px}
.aqbtn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:8px 16px;font-size:13px;font-weight:700;
  border-radius:9px;background:#2a3442;border:1px solid #4a5a70;color:#cfd9e6;cursor:pointer;font-family:inherit;
  transition:background .12s,border-color .12s,color .12s,box-shadow .12s}
.aqbtn:hover{border-color:#7db4ea;color:#fff}
.aqbtn.on{background:linear-gradient(180deg,#3d86d6,#2f6fb5);border-color:#7db4ea;color:#fff;font-weight:800;
  box-shadow:0 0 0 1px rgba(125,180,234,.5),0 0 16px rgba(64,138,214,.5)}
.aqbtn.on::before{content:"\2713";font-size:12px;line-height:1;font-weight:800}
.aqbtn.on:hover{background:linear-gradient(180deg,#4c97e6,#3579c2);border-color:#a8d2f5}
.sbox{width:min(620px,calc(100vw - 64px))}
.srow{display:flex;align-items:center;gap:10px;margin:12px 0 0}
.srow .slabel{flex:none;width:104px;font-size:13px;color:#aeb9c8}
.surl{flex:1;min-width:0;background:#1d2530;border:1px solid #3a4759;border-radius:7px;
  color:#cfe2f5;font-size:12.5px;padding:7px 9px;font-family:Consolas,monospace;outline:none}
.surl:focus{border-color:#7db4ea}
.scopy{flex:none;min-width:88px;padding:6px 12px;font-size:12.5px;border-radius:7px;
  background:#2a3442;border:1px solid #4a5a70;color:#dceafd}
.scopy:hover{border-color:#7db4ea;background:#2f6fb5;color:#fff}
.scopy.ok{background:#2f6fb5;border-color:#7db4ea;color:#fff}
#prog{margin:0 18px 10px;display:none}
.pbar{height:9px;background:#232a35;border-radius:5px;overflow:hidden;border:1px solid #2e3644}
.pbar>i{display:block;height:100%;width:0;background:linear-gradient(90deg,#c8a13a,#f0d07a);transition:width .25s}
.ptxt{margin-top:5px;font-size:13px;color:#e8c46a;font-weight:600;letter-spacing:.3px}
#dlprog{position:fixed;left:50%;bottom:18px;transform:translateX(-50%);z-index:80;display:none;
  width:min(560px,calc(100vw - 40px));background:#27313e;border:1px solid #4a5a70;
  border-radius:10px;padding:12px 16px;box-shadow:0 12px 32px rgba(0,0,0,.65)}
#dlprog.on{display:block}
#dlprog .dlhead{display:flex;justify-content:space-between;align-items:baseline;
  font-size:13px;color:#d7e4f2;margin-bottom:8px}
#dlprog .dlpct{font-size:13px;font-weight:700;color:#ffe27a;font-variant-numeric:tabular-nums}
#dlprog .dlbar{height:9px;background:#1b2330;border-radius:5px;overflow:hidden;border:1px solid #3a4759}
#dlprog .dlbar>i{display:block;height:100%;width:0;
  background:linear-gradient(90deg,#c8a13a,#ffe27a);transition:width .35s ease}
#dlprog .dlmeta{margin-top:6px;font-size:12px;color:#9fb0c4;font-variant-numeric:tabular-nums}
#dlprog .dllinks{font-size:12px;line-height:1.9;color:#9fb0c4;margin:0 0 9px;
  padding:7px 9px;background:#1f2833;border:1px solid #3a4759;border-radius:7px}
#dlprog .dllinks a{color:#7fc4ff;margin-right:12px;white-space:nowrap}
#dlprog .dllinks a:hover{color:#b9e0ff;text-decoration:underline}
#dlprog .dlfoot{display:flex;justify-content:flex-end;gap:8px;margin-top:9px}
#dlprog .dlfoot button{display:none}
.modal{position:fixed;inset:0;display:none;align-items:center;justify-content:center;
  background:rgba(4,8,14,.74);z-index:90}
.modal.open{display:flex}
.mbox{width:min(720px,calc(100vw - 64px));background:#27313e;border:1px solid #4a5a70;
  border-radius:12px;padding:20px 22px 16px;box-shadow:0 24px 60px rgba(0,0,0,.7)}
.mtext{font-size:15px;line-height:2.0;color:#eef3f9;margin:0 0 14px}
.mtext a{color:#7fc4ff;margin-left:4px}
.mnote{font-size:13px;line-height:1.9;color:#9fb0c4;margin:-4px 0 12px;display:none}
.mfoot{display:flex;justify-content:flex-end;gap:8px}
.ntitle{font-size:16px;font-weight:700;color:#f2f6fb;margin:0 0 8px}
.nlab{display:block;margin:10px 0 0}
.nlab>span{display:block;font-size:12px;color:#9fb0c4;margin-bottom:5px}
.nlab input{width:100%;box-sizing:border-box;background:#1d2530;border:1px solid #4a5a70;border-radius:7px;
  color:#f2f6fb;font-size:14px;padding:8px 10px;outline:none}
.nlab input:focus{border-color:#7db4ea}
.misb.click{cursor:pointer;border-bottom:1px dotted #8b97a8}
.eddd{position:relative}
.epanel{position:absolute;top:calc(100% + 6px);right:0;z-index:42;display:none;
  width:240px;max-height:min(70vh,620px);overflow:auto;background:#232c39;border:1px solid #4a5a70;
  border-radius:8px;box-shadow:0 14px 36px rgba(0,0,0,.7);padding:6px 0}
.epanel.open{display:block}
.eitem{display:flex;align-items:center;gap:8px;padding:7px 12px;font-size:12.5px;
  color:#c2ccd9;cursor:pointer;user-select:none}
.eitem:hover{background:#2c3746;color:#ffffff}
.eitem.on{background:#2f6fb5;color:#ffffff;font-weight:600}
.eitem input{accent-color:#4a9bea;width:14px;height:14px;margin:0;flex:none}
.eitem .ename{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.eitem .ec{font-size:11px;color:#8b97a8;font-variant-numeric:tabular-nums}
.eitem.on .ec{color:#dceafd}
.efoot{padding:7px 12px;border-top:1px solid #3a4759;color:#96a1b1;font-size:11.5px;line-height:1.5}
#ebtn.on,#vbtn.on,#dbtn.on,#pbtn.on{border-color:#7db4ea;background:#2f6fb5;color:#ffffff;font-weight:700}
#ebtn .mcount:not(:empty),#vbtn .mcount:not(:empty),#dbtn .mcount:not(:empty){margin-left:6px;font-size:11px;font-weight:700;background:#0f1722;
  color:#bfe0ff;border-radius:9px;padding:0 6px}
/* ---- 启动游戏 / 内存优化（V37 修订 11；修订 13 恢复依附） ---- */
#launchgame{padding:1px 11px;font-size:11.5px;line-height:1.6;border-radius:9px;font-weight:700}
#launchgame:disabled{opacity:.45;cursor:not-allowed;filter:grayscale(.45)}
#launchgame:disabled:hover{background:#c8a13a;border-color:#c8a13a}
.lgbox{position:relative;width:min(640px,calc(100vw - 64px))}
.lgtip{display:flex;align-items:center;gap:10px;margin:2px 0 10px;padding:10px 12px;
  border-radius:10px;border:1px solid #f0b84a;color:#ffeab3;
  background:linear-gradient(180deg,rgba(240,184,74,.22),rgba(240,184,74,.10));
  box-shadow:0 0 0 1px rgba(240,184,74,.22),0 0 16px rgba(240,184,74,.16);
  font-size:13.5px;font-weight:800;line-height:1.55;letter-spacing:.2px}
.lgtip .lgtipb{flex:none;width:24px;height:24px;border-radius:50%;display:flex;align-items:center;justify-content:center;
  background:#f0b84a;color:#2a1d00;font-size:15px;font-weight:900;line-height:1;
  box-shadow:0 0 10px rgba(240,184,74,.55)}
.lghead{display:flex;align-items:center;gap:10px;margin-bottom:6px}
.lghead .ntitle{flex:1;margin:0}
.lgx{flex:none;width:32px;height:32px;padding:0;border-radius:9px;font-size:16px;line-height:1;
  background:#2a3442;border:1px solid #4a5a70;color:#dbe6f3;cursor:pointer;font-weight:700}
.lgx:hover{border-color:#ee7881;color:#fff;background:#5a3038}
.lgx:disabled{opacity:.5;cursor:default}
.lgmem{margin:10px 0 12px;padding:10px 12px;border:1px solid #3a4a5f;border-radius:10px;background:#1f2836}
.lgmemh{display:flex;justify-content:space-between;align-items:baseline;font-size:13px;font-weight:700;color:#cfe0f2;margin-bottom:4px}
.lgmemh span:last-child{font-size:12px;font-weight:600;color:#9fb3c8}
.lgmem .mnote{margin:0 0 8px;font-size:12px;line-height:1.7}
.lgstage{display:flex;justify-content:space-between;align-items:baseline;font-size:13.5px;color:#eef3f9;font-weight:600;margin:8px 0 6px}
.lgstage #lgpct{font-size:12.5px;font-weight:700;color:#ffe27a;font-variant-numeric:tabular-nums}
.lgbar{height:10px}
.lgbar>i{transition:width .25s ease}
.lgbar.indet>i{width:32%!important;animation:lgindet 1.05s ease-in-out infinite;transition:none}
@keyframes lgindet{0%{margin-left:-34%}100%{margin-left:104%}}
.lgfoot{display:flex;align-items:center;gap:10px;margin-top:14px;flex-wrap:wrap}
.lgfoot .aqbtn{flex:none}
.memdesc{white-space:pre-line;display:block;margin:6px 0 12px;line-height:1.75;font-size:12.5px}
.memrow{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:4px 0 10px}
.memrow .chip{padding:6px 12px;font-size:12.5px}
.memrow button[disabled]{opacity:.5;cursor:not-allowed}
#memopt_stat{min-height:20px;font-size:12.5px;color:#9fb3c8;margin-top:6px;line-height:1.6}
#memopt_stat.ok{color:#9fe6b6}
#memopt_stat.err{color:#ffb4a2}
.mbar{height:8px}
.mbar.indet>i{width:32%!important;animation:lgindet 1.05s ease-in-out infinite;transition:none}
#toast{position:fixed;left:50%;bottom:30px;transform:translateX(-50%) translateY(12px);z-index:400;
  background:#27313e;border:1px solid #4a5a70;color:#eef3f9;font-size:13px;padding:9px 18px;
  border-radius:10px;box-shadow:0 10px 30px rgba(0,0,0,.6);opacity:0;pointer-events:none;
  transition:opacity .18s,transform .18s;max-width:80vw}
#toast.on{opacity:1;transform:translateX(-50%) translateY(0)}
</style></head>
<body>
<div class="app">
<div class="maincol">
<header>
  <div class="row">
    <div class="tilde"><h1 data-i18n="title">HD2 大厅搜索器</h1>
      <span class="ver">__VER__</span><a class="newver" id="newver" rel="noopener"
        style="display:none"></a></div>
    <span class="tag" id="state" data-i18n="state_ready">准备中…</span>
    <span class="tag" id="mine"></span>
    <span style="flex:1"></span>
    <div class="eddd" id="vddd">
      <button id="vbtn"><span data-i18n="var_btn">变种类型</span><b class="mcount" id="vcount"></b> ▾</button>
      <div class="epanel" id="vpanel">
        <div id="vgrid"></div>
        <div class="efoot" style="display:flex;gap:8px;align-items:center">
          <span style="flex:1" data-i18n="var_tip"></span>
          <button id="vexclude" data-i18n="m_exclude" data-tipkey="tip_exclude" aria-pressed="false">反选</button>
        </div>
      </div>
    </div>
    <div class="eddd" id="eddd">
      <button id="ebtn"><span data-i18n="map_btn">地图类型</span><b class="mcount" id="ecount"></b> ▾</button>
      <div class="epanel" id="epanel">
        <div id="egrid"></div>
        <div class="efoot" style="display:flex;gap:8px;align-items:center">
          <span style="flex:1" data-i18n="map_tip"></span>
          <button id="eexclude" data-i18n="m_exclude" data-tipkey="tip_exclude" aria-pressed="false">反选</button>
        </div>
      </div>
    </div>
    <div class="mdd" id="mdd">
      <button id="mbtn"><span data-i18n="mission_btn">任务</span><b class="mcount" id="mcount"></b> ▾</button>
      <div class="mpanel" id="mpanel">
        <div class="mhead">
          <input id="msearch" type="search" autocomplete="off"
                 placeholder="搜索任务名…" data-i18n-ph="m_search">
          <span class="mstat" id="mstat"></span>
          <button id="mselectall" data-i18n="m_select_all">全选</button>
          <button id="mexclude" data-i18n="m_exclude" data-tipkey="tip_exclude" aria-pressed="false">反选</button>
          <button id="mclear" data-i18n="m_clear">清空</button>
        </div>
        <div class="mgrid" id="mgrid"></div>
        <div class="mfoot" data-i18n="m_foot">列表只包含当前查询结果里出现过的任务；选中的任务参与客户端筛选。</div>
      </div>
    </div>
    <div class="pdd" id="pdd">
      <button id="pbtn"><span data-i18n="planet">全部星球</span> ▾</button>
      <div class="pddpanel" id="ppanel">
        <div class="pcols">
          <div class="pcol" id="pc1"></div>
          <div class="pcol" id="pc2"></div>
          <div class="pcol" id="pc3"></div>
        </div>
        <div class="pfoot">
          <span id="pstat"></span>
          <button id="pclear" data-i18n="p_clear">清空</button>
          <button class="primary" id="papply" data-i18n="p_apply">应用</button>
        </div>
      </div>
    </div>
    <div class="eddd" id="dddd">
      <button id="dbtn"><span id="dlabel">全部难度</span> ▾</button>
      <div class="epanel" id="dpanel">
        <div id="dgrid"></div>
        <div class="efoot" style="display:flex;gap:8px;align-items:center">
          <span style="flex:1" data-i18n="d_tip">可多选；不勾 = 全部难度</span>
          <button id="dapply" data-i18n="p_apply">应用</button>
        </div>
      </div>
    </div>
    <div class="eddd" id="fdd">
      <button id="followsbtn" data-i18n="follows_btn" data-tipkey="tip_follows">关注列表 ▾</button>
      <div class="epanel" id="fpanel">
        <div id="ftags"></div>
        <div class="efoot" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <button id="fexclude" data-i18n="m_exclude" data-tipkey="tip_exclude" aria-pressed="false">反选</button>
          <a href="#" id="fopen" data-i18n="follows_open">打开本地关注文档</a>
          <a href="#" id="fclear" style="display:none;margin-left:0" data-i18n="tag_clear">清空筛选</a>
        </div>
      </div>
    </div>
    <div class="eddd" id="prdd">
      <button id="prbtn"><span data-i18n="preset_btn">预设</span> ▾</button>
      <div class="epanel lft" id="prpanel" style="width:280px">
        <div id="prlist"></div>
        <div class="prsave">
          <input id="prname" maxlength="16" autocomplete="off" placeholder="预设名称（最多 16 字）" data-i18n-ph="preset_ph">
          <button class="primary" id="prsavebtn" data-i18n="preset_save_new">保存当前</button>
        </div>
      </div>
    </div>
    <button id="randjoin" data-i18n="rand_btn">随机加入</button>
    <button class="primary" id="refresh" data-i18n="refresh">刷新</button>
    <button id="upgrade" data-i18n="upgrade" disabled>升级</button>
    <button id="lang" title="language">EN</button>
    <button id="quit" data-i18n="quit">退出</button>
  </div>
  <div class="row">
    <span class="tag" data-i18n="front">战线</span>
    <div class="grp" id="fronts"></div>
    <div class="eddd" id="rddd">
      <button id="rbtn"><span data-i18n="region_btn">地区选择</span> ▾</button>
      <div class="epanel lft" id="rpanel">
        <div id="rgrid"></div>
        <div class="efoot" style="display:flex;gap:8px;align-items:center">
          <span style="flex:1" data-i18n="r_tip">可多选；不勾 = 全部地区</span>
          <button id="rclear" data-i18n="p_clear">清空</button>
          <button class="primary" id="rapply" data-i18n="p_apply">应用</button>
        </div>
      </div>
    </div>
    <div class="eddd" id="plddd">
      <button id="plbtn"><span data-i18n="plat_btn">平台选择</span> ▾</button>
      <div class="epanel lft" id="plpanel">
        <div id="plgrid"></div>
        <div class="efoot" style="display:flex;gap:8px;align-items:center">
          <span style="flex:1" data-i18n="pl_tip">可多选；不勾 = 全部平台</span>
          <button id="plclear" data-i18n="p_clear">清空</button>
          <button class="primary" id="plapply" data-i18n="p_apply">应用</button>
        </div>
      </div>
    </div>
    <span class="crosswrap"><label class="chip" id="c-cross" data-i18n="c_cross">开启跨平台功能的房主</label>
      <div class="crossmenu"><div class="crossbox">
        <div class="crosstip2" data-i18n="cross_tip">当房主开启 跨平台 功能之后，只允许同样开启 跨平台 功能的玩家进入，且不分辨客机和主机是否为同平台</div>
        <div class="crossopt" id="cross-only" data-i18n="cross_only">只看开启跨平台房间</div>
        <div class="crossopt excl" id="cross-exclude" data-i18n="cross_exclude">不看开启跨平台房间</div>
      </div></div>
    </span>
    <div class="bybox">
      <span class="byline">By <b>QLongYan</b></span>
      <div class="bybtns">
        <button class="primary" id="launchgame" data-i18n="launch_btn">启动游戏</button>
        <button class="shr primary" id="share" data-i18n="share_btn">分享与反馈</button>
      </div>
      <div class="sidebtns">
        <select id="zoom" title="界面缩放"></select>
        <button id="sideopen" data-i18n="side_open">展开侧栏 ▾</button>
      </div>
    </div>
  </div>
  <div class="row">
    <label class="chip" id="c-nosession" data-i18n="c_nosession">隐藏无会话房</label>
    <label class="chip" id="c-hidefull" data-i18n="c_hidefull">隐藏满员</label>
    <label class="chip on" id="c-hidefail" data-i18n="c_hidefail" data-tipkey="c_hidefail_tip">隐藏进不去的房</label>
    <label class="chip" id="c-sos" data-i18n="c_sos">只看 SOS 房</label>
    <label class="chip on" id="c-public" data-i18n="c_public">只看公开房</label>
  </div>
  <div class="statbar" id="note"></div>
</header>
<div id="prog"><div class="pbar"><i id="pfill"></i></div><div class="ptxt" id="ptxt"></div></div>
<div id="err"></div>
<main><div id="list" class="empty" data-i18n="loading">正在查询…</div></main>
</div>
<aside id="side"><iframe id="sideframe" src="/side?embed=1" scrolling="yes"></iframe></aside>
</div>
<div id="dlprog">
  <div class="dlhead"><span id="dltitle" data-i18n="dl_title">正在下载更新包</span><span class="dlpct" id="dlpct"></span></div>
  <div class="dllinks">
    <span data-i18n="dl_links_tip">下载慢或更新失败，可到这些地方手动下载：</span><br>
    <a href="https://space.bilibili.com/38739761" target="_blank"
       rel="noopener" data-i18n="dl_link_bili">B站个人主页</a>
    <a href="https://github.com/QLongYan/HD2LobbyBrowser.git" target="_blank"
       rel="noopener" data-i18n="dl_link_gh">GitHub 下载</a>
  </div>
  <div class="dlbar"><i id="dlfill"></i></div>
  <div class="dlmeta" id="dlmeta"></div>
  <div class="dlfoot">
    <button id="dlclose" data-i18n="dl_close">关闭</button>
    <button id="dlretry" data-i18n="dl_retry">重试</button>
    <button class="primary" id="dlrestart" data-i18n="upd_restart">重启</button>
  </div>
</div>
<div class="modal" id="nmodal">
  <div class="mbox">
    <div class="ntitle" id="ntitle">给这个任务起个名字</div>
    <p class="mnote" id="ntip" style="display:block"></p>
    <label class="nlab"><span id="nlab_zh">中文名</span>
      <input id="nin_zh" maxlength="40" autocomplete="off"></label>
    <label class="nlab"><span id="nlab_en">英文名（可空）</span>
      <input id="nin_en" maxlength="60" autocomplete="off"></label>
    <div class="mfoot" style="margin-top:16px">
      <button id="ncancel">取消</button>
      <button class="primary" id="nsave">保存</button>
    </div>
  </div>
</div>
<div class="modal" id="fmodal">
  <div class="mbox sbox">
    <div class="ntitle" data-i18n="first_title">建议先启动游戏，再打开搜索器</div>
    <p class="mnote" style="display:block" data-i18n="first_body">搜索器会占用《绝地潜兵2》的 Steam AppID。先开搜索器的话，Steam 会认为游戏已经在运行，从 Steam 点「开始游戏」就没有反应。

推荐顺序：① 先从 Steam 启动游戏 → ② 再打开搜索器。
或者点右上角「依附游戏自动启动」，把搜索器绑到 Steam 启动项上，以后启动游戏时会自动打开它。

提示：「随游戏关闭而自动关闭软件」默认开启——关掉游戏后搜索器会一并自动退出；不想自动退出可在「依附游戏自动启动」窗口里关掉。</p>
    <div class="mfoot">
      <button class="primary" id="flaunch" data-i18n="first_launch">启动游戏</button>
      <button id="fok" data-i18n="first_ok">知道了</button>
    </div>
  </div>
</div>
<div class="modal" id="tmodal">
  <div class="mbox sbox">
    <div class="ntitle" id="ttitle" data-i18n="tag_title">添加到标签</div>
    <p class="mnote" style="display:block" id="tsub"></p>
    <div class="tlist" id="tlist"></div>
    <div class="mfoot" style="margin-top:12px">
      <button id="tunfollow" data-i18n="tag_unfollow">取消关注</button>
      <button class="primary" id="tclose" data-i18n="dl_close">关闭</button>
    </div>
  </div>
</div>
<div class="modal" id="rmodal">
  <div class="mbox sbox">
    <div class="ntitle" data-i18n="rand_title">随机加入</div>
    <p class="mnote" style="display:block" data-i18n="rand_desc">按照当前已筛选的大厅列表加入房间：优先建立时间短、延迟低、人数少的。</p>
    <div class="rng">
      <div class="rngtrack"><i id="rngfill"></i></div>
      <input type="range" id="rmin" min="-1" max="60" step="1" value="1">
      <input type="range" id="rmax" min="0" max="60" step="1" value="15">
    </div>
    <div class="rngvals">
      <label><span data-i18n="rand_min">最短</span>
        <input type="number" id="rminv" min="-1" max="60" step="1" value="1"><span id="rminunit"> <span data-i18n="rand_unit">分钟</span></span>
        <span id="rminld" data-i18n="rand_loadout">正在配装</span></label>
      <label><span data-i18n="rand_max">最长</span>
        <input type="number" id="rmaxv" min="0" max="60" step="1" value="15"> <span data-i18n="rand_unit">分钟</span></label>
      <span class="rngcnt" id="rngcnt"></span>
    </div>
    <p class="mnote" style="display:block" id="rtip" data-i18n="rand_tip">推荐设置建立时间为 1–15 分钟；建立时间越长，越容易进入已经结束战斗的房间。</p>
    <div class="mfoot">
      <button id="rcancel" data-i18n="rand_cancel">取消</button>
      <button class="primary" id="rgo" data-i18n="rand_go">加入</button>
    </div>
  </div>
</div>
<div class="modal" id="lgmodal">
  <div class="mbox lgbox">
    <div class="lghead">
      <div class="ntitle" data-i18n="lg_title">启动游戏</div>
      <button class="lgx" id="lgx" aria-label="close">✕</button>
    </div>
    <div class="lgtip" id="lgtip"><span class="lgtipb">!</span><span data-i18n="lg_notice">启动游戏时，本软件会短暂消失一下，游戏启动后会自动重新打开。</span></div>
    <p class="mnote" data-i18n="lg_note" style="display:block"></p>
    <div class="lgmem" id="lgmem" style="display:none">
      <div class="lgmemh"><span data-i18n="lg_mem_title">内存优化</span><span id="lgmemstate"></span></div>
      <p class="mnote" data-i18n="lg_mem_note" style="display:block"></p>
      <div class="pbar lgbar" id="lgmembar"><i id="lgmemfill"></i></div>
    </div>
    <div class="lgstage"><span id="lgstagetxt"></span><span id="lgpct">0%</span></div>
    <div class="pbar lgbar" id="lgbarmain"><i id="lgfill"></i></div>
    <div class="lgfoot">
      <button id="autoquit" class="aqbtn" aria-pressed="false" data-i18n="autoquit_btn">随游戏关闭而自动关闭软件</button>
      <span style="flex:1"></span>
      <button class="primary" id="lgok" style="display:none" data-i18n="lg_close">关闭</button>
    </div>
  </div>
</div>
<div class="modal" id="memodal">
  <div class="mbox sbox">
    <div class="ntitle" data-i18n="memopt_title">内存优化</div>
    <p class="mnote memdesc" data-i18n="memopt_desc"></p>
    <div class="memrow">
      <button class="primary" id="memopt_now" data-i18n="memopt_now">立即优化</button>
      <button class="chip" id="memopt_auto" data-i18n="memopt_auto" aria-pressed="false"></button>
    </div>
    <div class="pbar mbar" id="memopt_bar" style="display:none"><i id="memopt_fill"></i></div>
    <div id="memopt_stat"></div>
    <div class="mfoot" style="margin-top:12px"><button class="primary" id="memopt_close" data-i18n="memopt_close">关闭</button></div>
  </div>
</div>
<div class="modal" id="amodal">
  <div class="mbox sbox">
    <div class="ntitle" data-i18n="attach_title">依附游戏自动启动</div>
    <p class="mnote" style="display:block" data-i18n="attach_how">在 Steam 里右键《绝地潜兵2》→ 属性 → 通用 → 启动选项，粘贴下面这一行（Steam 正在运行时代码无法自动写入，需先退出 Steam 再勾选，或直接手动粘贴）：</p>
    <div class="srow">
      <input class="surl" id="acmd" readonly>
      <button class="scopy" id="acopy" data-i18n="share_copy">复制链接</button>
    </div>
    <div class="srow">
      <span class="slabel" data-i18n="attach_args">附加启动参数</span>
      <input class="surl" id="aargs" placeholder="+connect_lobby -1" autocomplete="off">
    </div>
    <p class="mnote" style="display:block;font-size:12px" data-i18n="attach_args_tip">可留空。填了会拼在 %command% 后面传给游戏，例如 +connect_lobby -1（跳过开场动画）。</p>
    <p class="mnote" style="display:block" data-i18n="attach_note">之后每次从 Steam 启动游戏，搜索器都会自动打开；不想用了把这行删掉即可。</p>
    <div class="mfoot"><button class="primary" id="aok" data-i18n="dl_close">关闭</button></div>
  </div>
</div>
<div class="modal" id="smodal">
  <div class="mbox sbox">
    <div class="ntitle" data-i18n="share_title">分享链接以及 bug 反馈</div>
    <div class="srow">
      <span class="slabel" data-i18n="share_bili">B站视频</span>
      <input class="surl" id="surl_bili" readonly
             value="https://space.bilibili.com/38739761">
      <button class="scopy" data-copy="surl_bili" data-i18n="share_copy">复制链接</button>
    </div>
    <div class="srow">
      <span class="slabel" data-i18n="share_a">A网下载链接</span>
      <input class="surl" id="surl_a" readonly
             value="https://ayakamods.com/mods/hd2lobbybrowser.6133/">
      <button class="scopy" data-copy="surl_a" data-i18n="share_copy">复制链接</button>
    </div>
    <div class="srow">
      <span class="slabel" data-i18n="share_gh">GitHub 下载链接</span>
      <input class="surl" id="surl_gh" readonly
             value="https://github.com/QLongYan/HD2LobbyBrowser.git">
      <button class="scopy" data-copy="surl_gh" data-i18n="share_copy">复制链接</button>
    </div>
    <p class="mnote" id="snote" style="display:block" data-i18n="share_bug">遇到 bug 或有建议，欢迎到 B站 留言。</p>
    <div class="mfoot">
      <button id="snomore" style="display:none" data-i18n="share_nomore">不再提醒</button>
      <button class="primary" id="sclose" data-i18n="dl_close">关闭</button>
    </div>
  </div>
</div>
<div id="tipbox"></div>
<div id="toast"></div>
<script>
const $=s=>document.querySelector(s);
const REGION_RANK={AS:1,OC:2,ME:3,EU:4,NA:5,SA:6,AF:7};
const DIFFCN=__DIFFCN__, DIFFEN=__DIFFEN__;
const REGIONCN=__REGIONCN__, REGIONEN=__REGIONEN__;
const ENVLABELS=__ENVLABELS__;
const VARLABELS=__VARLABELS__;
const ENVKINDS=[1,2,3,4,5];
let LANG=localStorage.getItem('hd2lb_lang')||__LANG__;
const T=k=>(I18N[LANG]&&I18N[LANG][k])||I18N.zh[k]||k;
let planets=[], rooms=[], warReady=false;
// 自己在哪个房：本地记住（rich presence 有延迟，游戏也不一定写），点加入立刻生效，刷新/重启都不丢
let selfLobby=(function(){ try{ return localStorage.getItem('hd2lb_self')||''; }catch(e){ return ''; } })();
let selfRoom=null;
let loadTime='';
let sortKey='ping', sortDir=1;
const fronts=new Set(), regions=new Set(), plats=new Set(), osSel=new Set(), missionSel=new Set(), envSel=new Set(), varSel=new Set();
let missionExclude=false, tagExclude=false, envExclude=false, varExclude=false, crossMode='';
const FRONTS=[['Terminids','f_term','f-term'],['Automatons','f_auto','f-auto'],['Illuminate','f_illu','f-illu']];
const REGIONS=[['AS','r_as'],['NA','r_na'],['EU','r_eu'],['OC','r_oc'],['SA','r_sa'],['ME','r_me'],['AF','r_af']];
const PLATS=[['private','p_private']];
const OSS=[['steam','p_pc','os-pc'],['psn','p_ps','os-ps'],['xbox','p_xbox','os-xbox']];
function applyI18n(){
  document.querySelectorAll('[data-i18n]').forEach(el=>{ el.textContent=T(el.dataset.i18n); });
  document.querySelectorAll('[data-i18n-ph]').forEach(el=>{ el.placeholder=T(el.dataset.i18nPh); });
  document.title=T('title');
  document.documentElement.lang = LANG==='zh'?'zh-CN':'en';
  $('#lang').textContent=T('lang_btn');
  syncMission(); syncEnv(); syncVar(); updatePbtn(); updateDBtn();
  updateRegionBtn(); updatePlatBtn();
  updateSideBtn();
  if($('#zoom')) $('#zoom').title=T('zoom_tip');
  if($('#refresh')) $('#refresh').title=T('tip_delay');
}
function chips(box, list, set){
  box.innerHTML='';
  list.forEach(([v,key,c])=>{
    const el=document.createElement('label');
    el.id='c-'+v;
    el.className='chip'+(c?' '+c:'')+(set.has(v)?' on':'');
    el.textContent=T(key);
    el.onclick=e=>{
      e.preventDefault();
      if(set.has(v)) set.delete(v); else set.add(v);
      el.classList.toggle('on', set.has(v));
      load();
    };
    box.appendChild(el);
  });
}
function buildChips(){
  chips($('#fronts'), FRONTS, fronts);
}
/* ---------- 地区选择（下拉面板，多选） ---------- */
let draftRegion=new Set();
function updateRegionBtn(){
  const b=$('#rbtn'); if(!b) return;
  if(!regions.size){ b.innerHTML='<span>'+T('region_btn')+'</span> ▾'; b.classList.remove('on'); return; }
  b.classList.add('on');
  b.innerHTML='<span>'+T('region_btn')+'：'+regions.size+'</span> ▾';
}
function buildRegionPanel(){
  const box=$('#rgrid'); if(!box) return; box.innerHTML='';
  REGIONS.forEach(([v,key])=>{
    const el=document.createElement('label');
    el.className='eitem'+(draftRegion.has(v)?' on':'');
    const cb=document.createElement('input'); cb.type='checkbox'; cb.checked=draftRegion.has(v);
    cb.onchange=()=>{ if(cb.checked) draftRegion.add(v); else draftRegion.delete(v); el.classList.toggle('on', cb.checked); };
    const nm=document.createElement('span'); nm.className='ename'; nm.textContent=T(key);
    el.appendChild(cb); el.appendChild(nm);
    box.appendChild(el);
  });
}
function applyRegion(){
  regions.clear(); draftRegion.forEach(v=>regions.add(v));
  updateRegionBtn(); closePanels(''); load();
}
$('#rbtn').onclick=e=>{
  e.stopPropagation();
  const p=$('#rpanel');
  if(p.classList.contains('open')) p.classList.remove('open');
  else { closePanels('rpanel'); draftRegion=new Set(regions); buildRegionPanel(); p.classList.add('open'); }
};
$('#rclear').onclick=e=>{ e.stopPropagation(); draftRegion.clear(); buildRegionPanel(); };
$('#rapply').onclick=e=>{ e.stopPropagation(); applyRegion(); };
/* ---------- 平台选择（私服 / PC / PS / Xbox，多选；跨平台 chip 留在面板外） ---------- */
let draftPlat=new Set();
const PLAT_ALL=[['private','p_private'],['steam','p_pc'],['psn','p_ps'],['xbox','p_xbox']];
function platOn(k){ return k==='private' ? plats.has('private') : osSel.has(k); }
function updatePlatBtn(){
  const b=$('#plbtn'); if(!b) return;
  const n=plats.size+osSel.size;
  if(!n){ b.innerHTML='<span>'+T('plat_btn')+'</span> ▾'; b.classList.remove('on'); return; }
  b.classList.add('on');
  b.innerHTML='<span>'+T('plat_btn')+'：'+n+'</span> ▾';
}
function buildPlatPanel(){
  const box=$('#plgrid'); if(!box) return; box.innerHTML='';
  PLAT_ALL.forEach(([v,key])=>{
    const el=document.createElement('label');
    el.className='eitem'+(draftPlat.has(v)?' on':'');
    const cb=document.createElement('input'); cb.type='checkbox'; cb.checked=draftPlat.has(v);
    cb.onchange=()=>{ if(cb.checked) draftPlat.add(v); else draftPlat.delete(v); el.classList.toggle('on', cb.checked); };
    const nm=document.createElement('span'); nm.className='ename'; nm.textContent=T(key);
    el.appendChild(cb); el.appendChild(nm);
    box.appendChild(el);
  });
}
function applyPlat(){
  plats.clear(); osSel.clear();
  draftPlat.forEach(k=>{ if(k==='private') plats.add('private'); else osSel.add(k); });
  updatePlatBtn(); closePanels(''); load();
}
$('#plbtn').onclick=e=>{
  e.stopPropagation();
  const p=$('#plpanel');
  if(p.classList.contains('open')) p.classList.remove('open');
  else { closePanels('plpanel'); draftPlat=new Set(); PLAT_ALL.forEach(([v])=>{ if(platOn(v)) draftPlat.add(v); }); buildPlatPanel(); p.classList.add('open'); }
};
$('#plclear').onclick=e=>{ e.stopPropagation(); draftPlat.clear(); buildPlatPanel(); };
$('#plapply').onclick=e=>{ e.stopPropagation(); applyPlat(); };
['c-nosession','c-hidefull','c-hidefail','c-public','c-sos'].forEach(id=>{
  if(!document.getElementById(id)) return;
  const el=document.getElementById(id);
  el.onclick=e=>{ e.preventDefault(); el.classList.toggle('on'); load(); };
});
function chipOn(id){ const e=document.getElementById(id); return !!(e && e.classList.contains('on')); }
function setCross(mode){
  crossMode=(mode==='only'||mode==='exclude')?mode:'';
  const chip=$('#c-cross');
  if(chip){ chip.classList.toggle('on', crossMode==='only'); chip.classList.toggle('exclude', crossMode==='exclude'); }
  const o=$('#cross-only'), x=$('#cross-exclude');
  if(o) o.classList.toggle('on', crossMode==='only');
  if(x) x.classList.toggle('on', crossMode==='exclude');
}
$('#c-cross').onclick=e=>{ e.preventDefault(); };
$('#cross-only').onclick=e=>{ e.preventDefault(); e.stopPropagation(); setCross(crossMode==='only'?'':'only'); render(); };
$('#cross-exclude').onclick=e=>{ e.preventDefault(); e.stopPropagation(); setCross(crossMode==='exclude'?'':'exclude'); render(); };
const CHIP_IDS=['c-nosession','c-hidefull','c-hidefail','c-public','c-sos'];
let PRESET=null;
function collectPreset(){
  const chips={};
  CHIP_IDS.forEach(id=>{ chips[id]=chipOn(id); });
  return {
    planets: planetSet.size ? [...planetSet] : '',
    fronts: [...fronts], regions: [...regions], plats: [...plats], os: [...osSel],
    missions: [...missionSel], missionExclude: missionExclude, env: [...envSel], envExclude: envExclude, vars: [...varSel], varExclude: varExclude, tagExclude: tagExclude, diffs: [...diffSet], chips: chips,
    sort: {key: sortKey, dir: sortDir},
    side: !!SIDE_ON,
    cross: crossMode,
    rand: {min: randMin, max: randMax}
  };
}
/* ---------- 多预设（最多 9 个；presets.json 存列表，preset.json 仍是「当前生效」那份） ---------- */
let PRESET_LIST=[], PRESET_ACTIVE='';
function paintPresetList(){
  const box=$('#prlist'); if(!box) return; box.innerHTML='';
  if(!PRESET_LIST.length){
    const e=document.createElement('div'); e.className='mfoot'; e.style.borderTop='0'; e.textContent=T('preset_empty');
    box.appendChild(e); return;
  }
  PRESET_LIST.forEach(name=>{
    const row=document.createElement('div');
    row.className='prrow'+(name===PRESET_ACTIVE?' on':'');
    const nm=document.createElement('span'); nm.className='pname'; nm.textContent=name;
    row.appendChild(nm);
    if(name===PRESET_ACTIVE){ const c=document.createElement('span'); c.className='pcur'; c.textContent=T('preset_cur'); row.appendChild(c); }
    const del=document.createElement('span'); del.className='pdel'; del.textContent='✕';
    del.onclick=async ev=>{
      ev.stopPropagation();
      if(!confirm(T('preset_del_confirm').replace('{n}',name))) return;
      await presetPost({action:'delete', name});
    };
    row.appendChild(del);
    row.onclick=async()=>{
      const d=await presetPost({action:'activate', name});
      if(d && d.ok){
        if(d.data) applyPreset(d.data);
        closePanels(''); load();
      }
    };
    box.appendChild(row);
  });
}
async function loadPresets(){
  try{
    const d=await (await fetch('/api/presets')).json();
    PRESET_LIST=d.items||[]; PRESET_ACTIVE=d.active||'';
  }catch(e){ PRESET_LIST=[]; PRESET_ACTIVE=''; }
  paintPresetList();
}
async function presetPost(body){
  try{
    const r=await fetch('/api/presets',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const d=await r.json();
    if(!d.ok){
      alert(d.error==='full'?T('preset_full'):(d.error==='noname'?T('preset_need_name'):T('preset_fail')));
      return d;
    }
    PRESET_LIST=d.items||PRESET_LIST; PRESET_ACTIVE=d.active||PRESET_ACTIVE;
    paintPresetList();
    return d;
  }catch(e){ alert(T('preset_fail')); return {ok:false}; }
}
$('#prbtn').onclick=e=>{
  e.stopPropagation();
  const p=$('#prpanel');
  if(p.classList.contains('open')) p.classList.remove('open');
  else { closePanels('prpanel'); loadPresets(); if(!$('#prname').value) $('#prname').value=PRESET_ACTIVE||''; p.classList.add('open'); }
};
$('#prsavebtn').onclick=async e=>{
  e.stopPropagation();
  const name=($('#prname').value||'').trim().slice(0,16);
  if(!name){ alert(T('preset_need_name')); return; }
  const d=await presetPost({action:'save', name, data: collectPreset()});
  if(d && d.ok) $('#prname').value='';
};
$('#prname').onkeydown=e=>{ if(e.key==='Enter'){ e.preventDefault(); $('#prsavebtn').click(); } };
function applyPreset(p){
  if(!p || typeof p!=='object') return false;
  try{
    planetSet.clear();
    if(Array.isArray(p.planets)) p.planets.forEach(v=>{ const n=Number(v); if(n) planetSet.add(n); });
    else if(p.planets!=null && p.planets!=='') planetSet.add(Number(p.planets));
    diffSet.clear();
    if(Array.isArray(p.diffs)) p.diffs.forEach(v=>{ if(String(v)!=='') diffSet.add(Number(v)); });
    else if(p.diffs!=null && p.diffs!=='') diffSet.add(Number(p.diffs));
    else if(p.diff!=null && p.diff!=='') diffSet.add(Number(p.diff));
    fronts.clear();  (p.fronts||[]).forEach(v=>fronts.add(v));
    regions.clear(); (p.regions||[]).forEach(v=>regions.add(v));
    plats.clear();   (p.plats||[]).forEach(v=>plats.add(v));
    osSel.clear();   (p.os||[]).forEach(v=>osSel.add(v));
    missionSel.clear(); (p.missions||[]).forEach(v=>missionSel.add(v));
    missionExclude=!!p.missionExclude;
    tagExclude=!!p.tagExclude; envExclude=!!p.envExclude; varExclude=!!p.varExclude;
    envSel.clear();   (p.env||[]).forEach(v=>{ const n=Number(v); if(n) envSel.add(n); });
    varSel.clear();   (p.vars||[]).forEach(v=>varSel.add(String(v)));
    const chips=p.chips||{};
    CHIP_IDS.forEach(id=>{ const el=document.getElementById(id); if(el) el.classList.toggle('on', !!chips[id]); });
    setCross(p.cross || ((chips && chips['c-cross']) ? 'only' : ''));
    if(p.sort && p.sort.key){ sortKey=p.sort.key; sortDir=(p.sort.dir===-1)?-1:1; }
    if(p.rand && typeof p.rand==='object'){ randMin=p.rand.min; randMax=p.rand.max; }
    if(typeof p.side==='boolean'){ SIDE_ON=!!p.side; applySide(); } else { updateSideBtn(); }
    buildChips(); fillPlanets(); updatePbtn(); updateDBtn(); updateRegionBtn(); updatePlatBtn(); syncMission(); syncEnv(); syncVar(); buildFollowMenu(); randSync();
    return true;
  }catch(e){ return false; }
}
let nameHash='';
function openNameModal(h){
  nameHash=(h||'').toLowerCase();
  $('#ntitle').textContent=T('nm_title');
  $('#ntip').textContent=T('nm_tip').replace('{h}',nameHash);
  $('#nlab_zh').textContent=T('nm_zh');
  $('#nlab_en').textContent=T('nm_en');
  $('#nin_zh').value=''; $('#nin_en').value='';
  $('#nsave').textContent=T('nm_save');
  $('#ncancel').textContent=T('nm_cancel');
  $('#nmodal').classList.add('open');
  setTimeout(()=>{ try{ $('#nin_zh').focus(); }catch(e){} },60);
}
$('#ncancel').onclick=()=>$('#nmodal').classList.remove('open');
$('#nmodal').addEventListener('click',e=>{ if(e.target===$('#nmodal')) $('#nmodal').classList.remove('open'); });
$('#nsave').onclick=async()=>{
  const zh=$('#nin_zh').value.trim(), en=$('#nin_en').value.trim();
  if(!zh){ alert(T('nm_bad')); return; }
  try{
    const r=await (await fetch('/api/mission_name',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({hash:nameHash,zh:zh,en:en})})).json();
    if(!r.ok){ alert('保存失败'); return; }
    rooms.forEach(x=>{ if((x.mission_hash||'').toLowerCase()===nameHash){
      x.mission_name=r.zh; x.mission_name_en=r.en||r.zh; } });
    $('#nmodal').classList.remove('open');
    render();
  }catch(e){ alert('保存失败'); }
};
document.addEventListener('click',e=>{
  const el=e.target.closest?e.target.closest('[data-h]'):null;
  if(el){ openNameModal(el.getAttribute('data-h')); }
});
/* ---------- 分享窗口 ---------- */
let shareReason='';                     // '' = 手动点分享；'quit' / 'close' = 关软件时自动弹
const SHARE_OFF='hd2lb_share_off', SHARE_LAST='hd2lb_share_last';
function ymd(d){ return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0'); }
function shareDue(){
  try{ if(localStorage.getItem(SHARE_OFF)==='1') return false; }catch(e){}
  const d=new Date();
  if(d.getDay()!==0) return false;                 // 只在周日
  let last='';
  try{ last=localStorage.getItem(SHARE_LAST)||''; }catch(e){}
  return last !== ymd(d);                          // 这个周日还没弹过
}
function shareMark(){ try{ localStorage.setItem(SHARE_LAST, ymd(new Date())); }catch(e){} }
function openShare(reason){
  shareReason = reason||'';
  $('#snomore').style.display = shareReason ? 'inline-block' : 'none';
  $('#smodal').classList.add('open');
}
function closeShare(){ $('#smodal').classList.remove('open'); }
async function doQuit(){ try{ await fetch('/api/quit'); }catch(e){} try{ window.close(); }catch(e){} }
$('#share').onclick=()=>openShare('');
$('#sclose').onclick=()=>{ const r=shareReason; closeShare(); if(r) doQuit(); };
$('#snomore').onclick=()=>{ try{ localStorage.setItem(SHARE_OFF,'1'); }catch(e){} const r=shareReason; closeShare(); if(r) doQuit(); };
$('#smodal').addEventListener('click',e=>{
  if(e.target===$('#smodal')){ const r=shareReason; closeShare(); if(r) doQuit(); }
});
document.querySelectorAll('#smodal .scopy').forEach(b=>{
  b.onclick=()=>{
    const el=document.getElementById(b.dataset.copy); if(!el) return;
    const done=()=>{ const old=b.textContent; b.classList.add('ok'); b.textContent=T('share_copied');
      setTimeout(()=>{ b.classList.remove('ok'); b.textContent=old; },1200); };
    const fallback=()=>{ try{ el.select(); document.execCommand('copy'); }catch(e){} done(); };
    try{
      if(navigator.clipboard && navigator.clipboard.writeText){
        navigator.clipboard.writeText(el.value).then(done).catch(fallback);
      } else fallback();
    }catch(e){ fallback(); }
  };
});
let DL_LAST = -1, DL_STALL = 0, DL_WARNED = false;
function dlShow(on){
  const e=document.getElementById('dlprog');
  if(e) e.classList.toggle('on', !!on);
}
function dlPaint(p){
  const total=p.total||0, got=p.got||0;
  const pct = total ? Math.min(100, got*100/total) : 0;
  const fill=document.getElementById('dlfill'), pctEl=document.getElementById('dlpct'), meta=document.getElementById('dlmeta');
  if(fill) fill.style.width = pct.toFixed(1)+'%';
  if(pctEl) pctEl.textContent = total ? pct.toFixed(0)+'%' : '';
  if(meta) meta.textContent = T('upgrading_mb')
      .replace('{a}', (got/1048576).toFixed(1))
      .replace('{b}', total ? (total/1048576).toFixed(1) : '?');
}
function dlButtons(which){
  const c=$('#dlclose'), r=$('#dlretry'), s=$('#dlrestart');
  const show=(el,on)=>{ if(el) el.style.display = on ? 'inline-block' : 'none'; };
  show(c, !!which);
  show(r, which==='fail');
  show(s, which==='done');
}
function dlTitle(k){ const t=$('#dltitle'); if(t) t.textContent=T(k); }
function dlMeta(txt){ const m=$('#dlmeta'); if(m) m.textContent=txt||''; }
function dlFail(slow){
  dlTitle('dl_fail_title'); dlMeta(slow ? T('slow_note') : T('dl_fail_note'));
  dlButtons('fail'); dlShow(true);
}
function dlDone(){
  dlTitle('dl_done_title'); dlMeta(T('dl_done_note'));
  const p=$('#dlpct'); if(p) p.textContent='100%';
  const f=$('#dlfill'); if(f) f.style.width='100%';
  dlButtons('done'); dlShow(true);
}
$('#dlclose').onclick=()=>{ dlShow(false); dlButtons(''); };
$('#dlretry').onclick=()=>{ dlShow(false); dlButtons(''); $('#upgrade').click(); };
$('#dlrestart').onclick=async()=>{
  const b=$('#dlrestart'); b.disabled=true; b.textContent=T('restarting');
  try{ await fetch('/api/restart'); }catch(e){}
  // 等新进程接管；起不来时后端会写 restart_error，这里把它显示出来
  for(let i=0;i<30;i++){
    await new Promise(r=>setTimeout(r,1000));
    try{
      const v=await (await fetch('/api/version')).json();
      if(v && v.restart_error){
        dlTitle('dl_fail_title'); dlMeta(v.restart_error);
        b.disabled=false; b.textContent=T('upd_restart'); dlButtons('fail'); return;
      }
    }catch(e){}
  }
};
async function startUpgrade(){
  const btn=$('#upgrade'); const label=btn.textContent;
  btn.disabled=true; btn.textContent=T('upgrading');
  DL_LAST=-1; DL_STALL=Date.now(); DL_WARNED=false;
  dlTitle('dl_title'); dlButtons(''); dlShow(true); dlPaint({got:0, total:0});
  // 每 1 秒刷新进度；连续 5 分钟没有任何进展才提示手动下载
  const poll=setInterval(async ()=>{
    try{
      const p=await (await fetch('/api/upgrade_progress')).json();
      if(!p || !p.active) return;
      dlPaint(p);
      if(p.got !== DL_LAST){ DL_LAST=p.got; DL_STALL=Date.now(); DL_WARNED=false; }
      else if(!DL_WARNED && Date.now()-DL_STALL > 5*60*1000){
        DL_WARNED = true;
        dlFail(true);
      }
    }catch(e){}
  }, 1000);
  try{
    const d=await (await fetch('/api/upgrade')).json();
    clearInterval(poll);
    if(d && d.ok){ btn.disabled=false; btn.textContent=label; dlDone(); return; }
    dlFail(false);
  }catch(e){ clearInterval(poll); dlFail(false); }
  btn.disabled=false; btn.textContent=label;
}
$('#upgrade').onclick=()=>startUpgrade();
let missionSig='';
function missionCounts(){
  const c={};
  rooms.forEach(r=>{ if(r.mission_name) c[r.mission_name]=(c[r.mission_name]||0)+1; });
  missionSel.forEach(n=>{ if(!(n in c)) c[n]=0; });
  return c;
}
function syncMission(){
  const btn=document.getElementById('mbtn');
  if(!btn) return;
  const on=missionSel.size>0;
  btn.classList.toggle('on', on);
  btn.classList.toggle('exclude', missionExclude);
  $('#mpanel').classList.toggle('exclude', missionExclude);
  $('#mexclude').classList.toggle('on', missionExclude);
  $('#mexclude').setAttribute('aria-pressed', String(missionExclude));
  document.getElementById('mcount').textContent = on ? missionSel.size : '';
  document.getElementById('mstat').textContent = on ? T(missionExclude?'m_exclude_sel':'m_sel').replace('{n}', missionSel.size) : T('m_all');
}
function matchesMission(r){
  if(!missionSel.size) return true;
  const selected=!!r.mission_name && missionSel.has(r.mission_name);
  return missionExclude ? !selected : selected;
}
/* ---- 地图类型（场景）：服务端按 mission_hash 给 map_kind / map_alts ---- */
function envBase(k){
  const v=ENVLABELS[k];
  if(!v) return String(k);
  return LANG==='en' ? (v[1]||v[0]) : v[0];
}
function envLabel(r){
  if(!r) return '';
  const ks = r.map_types || (r.map_kind ? [r.map_kind] : (r.map_alts||[]));
  return ks.map(envBase).join('/');
}
function envCounts(){
  const c={};
  rooms.forEach(r=>{ (r.map_types||[]).forEach(k=>{ if(k) c[k]=(c[k]||0)+1; }); });
  return c;
}
function syncEnv(){
  const btn=document.getElementById('ebtn');
  if(!btn) return;
  const on=envSel.size>0;
  btn.classList.toggle('on', on);
  btn.classList.toggle('exclude', envExclude);
  const p=document.getElementById('epanel'); if(p) p.classList.toggle('exclude', envExclude);
  const x=document.getElementById('eexclude');
  if(x){ x.classList.toggle('on', envExclude); x.setAttribute('aria-pressed', String(envExclude)); }
  document.getElementById('ecount').textContent = on ? envSel.size : '';
}
function buildEnvPanel(){
  const box=document.getElementById('egrid');
  if(!box) return;
  const c=envCounts();
  const sig=ENVKINDS.map(k=>k+':'+(c[k]||0)).join('|')+'/'+LANG+'/'+[...envSel].join(',');
  if(box.dataset.sig===sig){ syncEnv(); return; }
  box.dataset.sig=sig;
  box.innerHTML='';
  ENVKINDS.forEach(k=>{
    const el=document.createElement('label');
    el.className='eitem'+(envSel.has(k)?' on':'');
    const cb=document.createElement('input');
    cb.type='checkbox'; cb.checked=envSel.has(k);
    cb.onchange=()=>{
      if(cb.checked) envSel.add(k); else envSel.delete(k);
      el.classList.toggle('on', cb.checked);
      syncEnv(); render();
    };
    const nm=document.createElement('span'); nm.className='ename'; nm.textContent=envBase(k);
    const cnt=document.createElement('span'); cnt.className='ec'; cnt.textContent=c[k]||0;
    el.appendChild(cb); el.appendChild(nm); el.appendChild(cnt);
    box.appendChild(el);
  });
  syncEnv();
}
const PANEL_IDS=['ppanel','vpanel','epanel','mpanel','dpanel','rpanel','plpanel','prpanel'];
function closePanels(except){
  PANEL_IDS.forEach(id=>{ if(id!==except){ const el=document.getElementById(id); if(el) el.classList.remove('open'); } });
}
$('#ebtn').onclick=e=>{
  e.stopPropagation();
  const p=$('#epanel');
  if(p.classList.contains('open')) p.classList.remove('open');
  else { closePanels('epanel'); buildEnvPanel(true); p.classList.add('open'); }
};
/* ---- 变种类型：服务端按星球给 variants 列表（星球级效果） ---- */
function varBase(k){
  const v=VARLABELS[k];
  if(!v) return String(k);
  return LANG==='en' ? (v[1]||v[0]) : v[0];
}
function varLabel(r){
  return (r && r.variants) ? r.variants.map(varBase).join('/') : '';
}
function varCounts(){
  const c={};
  rooms.forEach(r=>{ (r.variants||[]).forEach(k=>{ c[k]=(c[k]||0)+1; }); });
  return c;
}
function syncVar(){
  const btn=document.getElementById('vbtn');
  if(!btn) return;
  const on=varSel.size>0;
  btn.classList.toggle('on', on);
  btn.classList.toggle('exclude', varExclude);
  const p=document.getElementById('vpanel'); if(p) p.classList.toggle('exclude', varExclude);
  const x=document.getElementById('vexclude');
  if(x){ x.classList.toggle('on', varExclude); x.setAttribute('aria-pressed', String(varExclude)); }
  document.getElementById('vcount').textContent = on ? varSel.size : '';
}
let varSig='';
function buildVarPanel(force){
  const box=document.getElementById('vgrid');
  if(!box) return;
  const c=varCounts();
  const keys=Object.keys(VARLABELS);
  const list=keys.map(k=>({k:k, c:c[k]||0, label:varBase(k)}))
    .sort((a,b)=> b.c-a.c || a.label.localeCompare(b.label, LANG==='en'?'en':'zh'));
  const sig=list.map(o=>o.k+':'+o.c).join('|')+'/'+LANG+'/'+[...varSel].join(',')+'/'+(warReady?1:0);
  if(!force && sig===varSig){ syncVar(); return; }
  varSig=sig;
  box.innerHTML='';
  if(!list.length || !warReady){
    const e=document.createElement('div');
    e.className='mempty'; e.textContent=T('var_empty'); box.appendChild(e);
    syncVar(); return;
  }
  list.forEach(o=>{
    const el=document.createElement('label');
    el.className='eitem'+(varSel.has(o.k)?' on':'');
    const cb=document.createElement('input');
    cb.type='checkbox'; cb.checked=varSel.has(o.k);
    cb.onchange=()=>{
      if(cb.checked) varSel.add(o.k); else varSel.delete(o.k);
      el.classList.toggle('on', cb.checked);
      syncVar(); render();
    };
    const nm=document.createElement('span'); nm.className='ename'; nm.textContent=o.label; nm.title=o.label;
    const cnt=document.createElement('span'); cnt.className='ec'; cnt.textContent=o.c;
    el.appendChild(cb); el.appendChild(nm); el.appendChild(cnt);
    box.appendChild(el);
  });
  syncVar();
}
$('#vbtn').onclick=e=>{
  e.stopPropagation();
  const p=$('#vpanel');
  if(p.classList.contains('open')) p.classList.remove('open');
  else { closePanels('vpanel'); buildVarPanel(true); p.classList.add('open'); }
};
function buildMissionPanel(force){
  const c=missionCounts();
  const list=Object.keys(c).map(n=>({n:n, c:c[n], label:missionLabel(n)}))
    .sort((a,b)=> b.c-a.c || a.label.localeCompare(b.label, LANG==='en'?'en':'zh'));
  const sig=list.map(o=>o.n+': '+o.c).join('|');
  if(!force && sig===missionSig){ syncMission(); return; }
  missionSig=sig;
  const box=$('#mgrid');
  const q=($('#msearch').value||'').trim().toLowerCase();
  box.innerHTML='';
  let shown=0;
  list.forEach(o=>{
    if(q && o.label.toLowerCase().indexOf(q)<0 && o.n.toLowerCase().indexOf(q)<0) return;
    shown++;
    const el=document.createElement('label');
    el.className='mitem'+(missionSel.has(o.n)?' on':'');
    const cb=document.createElement('input');
    cb.type='checkbox'; cb.checked=missionSel.has(o.n);
    cb.onchange=()=>{
      if(cb.checked) missionSel.add(o.n); else missionSel.delete(o.n);
      el.classList.toggle('on', cb.checked);
      syncMission(); render();
    };
    const nm=document.createElement('span'); nm.className='mname'; nm.textContent=o.label; nm.title=o.label;
    const cnt=document.createElement('span'); cnt.className='mc'; cnt.textContent=o.c;
    el.appendChild(cb); el.appendChild(nm); el.appendChild(cnt);
    box.appendChild(el);
  });
  if(!shown){
    const e=document.createElement('div');
    e.className='mempty'; e.textContent=T('m_empty'); box.appendChild(e);
  }
  syncMission();
}
function openMissionPanel(){
  buildMissionPanel(true);
  const head=document.querySelector('header');
  const p=$('#mpanel');
  const bottom=head.getBoundingClientRect().bottom;
  p.style.top=Math.round(bottom+8)+'px';
  p.style.maxHeight=Math.max(260, Math.round(window.innerHeight-bottom-26))+'px';
  p.classList.add('open');
}
$('#mbtn').onclick=e=>{
  e.stopPropagation();
  const p=$('#mpanel');
  if(p.classList.contains('open')) p.classList.remove('open'); else { closePanels('mpanel'); openMissionPanel(); }
};
$('#msearch').oninput=()=>buildMissionPanel(true);
$('#mselectall').onclick=e=>{
  e.stopPropagation();
  Object.keys(missionCounts()).forEach(n=>missionSel.add(n));
  buildMissionPanel(true); render();
};
$('#mexclude').onclick=e=>{
  e.stopPropagation();
  missionExclude=!missionExclude;
  syncMission(); render();
};
$('#mclear').onclick=e=>{
  e.stopPropagation();
  missionSel.clear(); buildMissionPanel(true); render();
};
$('#eexclude').onclick=e=>{ e.stopPropagation(); envExclude=!envExclude; syncEnv(); render(); };
$('#vexclude').onclick=e=>{ e.stopPropagation(); varExclude=!varExclude; syncVar(); render(); };
document.addEventListener('click', e=>{
  const mdd=document.getElementById('mdd');
  if(mdd && !mdd.contains(e.target)) $('#mpanel').classList.remove('open');
  const edd=document.getElementById('eddd');
  if(edd && !edd.contains(e.target)) $('#epanel').classList.remove('open');
  const vdd=document.getElementById('vddd');
  if(vdd && !vdd.contains(e.target)) $('#vpanel').classList.remove('open');
  const ddd=document.getElementById('dddd');
  if(ddd && !ddd.contains(e.target)) $('#dpanel').classList.remove('open');
  const rdd=document.getElementById('rddd');
  if(rdd && !rdd.contains(e.target)) $('#rpanel').classList.remove('open');
  const pldd=document.getElementById('plddd');
  if(pldd && !pldd.contains(e.target)) $('#plpanel').classList.remove('open');
  const prdd=document.getElementById('prdd');
  if(prdd && !prdd.contains(e.target)) $('#prpanel').classList.remove('open');
});
document.addEventListener('keydown', e=>{ if(e.key==='Escape') closePanels(''); });
let planetSet=new Set(), draftPlanet=new Set(), curFront='', curSector='';
function pName(p){ return (LANG==='zh' && p.z) ? p.z : p.n; }
function sName(en, zh){ return (LANG==='zh' && zh) ? zh : en; }
function fmt(n){ return (n||0).toLocaleString(); }
function updatePbtn(){
  const b=$('#pbtn');
  if(!planetSet.size){ b.innerHTML='<span>'+T('planet')+'</span> ▾'; b.classList.remove('on'); return; }
  b.classList.add('on');
  if(planetSet.size===1){
    const one=planets.find(x=>x.i===Number([...planetSet][0]));
    b.innerHTML='<span>'+(one?pName(one):[...planetSet][0])+'</span> ▾';
  } else {
    b.innerHTML='<span>'+T('p_count').replace('{n}',planetSet.size)+'</span> ▾';
  }
}
function pStat(){
  $('#pstat').textContent = draftPlanet.size ? T('p_count').replace('{n}',draftPlanet.size) : T('planet');
  const all=document.querySelector('#pc1 .pitem');
  if(all) all.classList.toggle('on', draftPlanet.size===0);
}
function closePPanel(){ $('#ppanel').classList.remove('open'); }
function openPPanel(){
  draftPlanet=new Set(planetSet);
  curFront='*'; curSector='';
  $('#ppanel').classList.add('open');
  fillPlanets();
}
function applyPlanets(){
  planetSet=new Set(draftPlanet);
  updatePbtn(); closePPanel(); load();
}
function toggleSector(ps, on){
  ps.forEach(p=>{ if(on) draftPlanet.add(p.i); else draftPlanet.delete(p.i); });
  buildSectorCol(); buildPlanetCol(); pStat();
}
function togglePlanet(i, on){
  if(on) draftPlanet.add(i); else draftPlanet.delete(i);
  pStat(); buildSectorCol();
}
let planetPollTimer=null;
async function pollPlanets(tries){
  tries = tries || 12;
  for(let i=0;i<tries;i++){
    try{
      const d=await (await fetch('/api/planets')).json();
      const sum=(d.planets||[]).reduce((a,p)=>a+(p.pc||0),0);
      if(sum>0){
        planets=d.planets; fillPlanets(); updateDBtn();
        return;
      }
    }catch(e){}
    await new Promise(r=>setTimeout(r,1500));
  }
}
function fillPlanets(){
  if(!$('#ppanel').classList.contains('open')) draftPlanet=new Set(planetSet);
  const c1=$('#pc1'); c1.innerHTML='';
  const all=document.createElement('div');
  all.className='pitem'+(draftPlanet.size?'':' on');
  all.innerHTML='<span>'+T('planet')+'</span><span class="pc">'+planets.length+'</span>';
  all.onclick=(e)=>{ e.stopPropagation(); draftPlanet.clear(); curFront='*'; curSector=''; fillPlanets(); };
  c1.appendChild(all);

  const lines=[['Terminids',T('f_term')],['Automatons',T('f_auto')],['Illuminate',T('f_illu')],['',T('other')]];
  lines.forEach(([k,label])=>{
    const ps=planets.filter(p=> k ? p.f===k : !p.f);
    if(!ps.length) return;
    const tot=ps.reduce((a,b)=>a+(b.pc||0),0);
    const d=document.createElement('div');
    d.className='pitem'+(curFront===k?' on':'');
    d.innerHTML='<span>'+label+'</span><span class="pc'+(tot>0?' warm':'')+'">'+fmt(tot)+'</span>';
    d.onclick=(e)=>{ e.stopPropagation(); curFront=k; curSector=''; buildSectorCol(); buildPlanetCol(); };
    c1.appendChild(d);
  });
  if(curFront!=='') buildSectorCol(); else { $('#pc2').innerHTML=''; $('#pc3').innerHTML=''; }
  updatePbtn(); pStat();
}
function buildSectorCol(){
  const c2=$('#pc2'); c2.innerHTML='';
  const ps = curFront==='*' ? planets : (curFront ? planets.filter(p=>p.f===curFront) : planets.filter(p=>!p.f));
  const by={};
  ps.forEach(p=>{ const k=p.s||''; (by[k]=by[k]||[]).push(p); });
  const list=Object.keys(by).map(k=>({k, tot: by[k].reduce((a,b)=>a+(b.pc||0),0), n: by[k].length}));
  list.sort((a,b)=> b.tot-a.tot || a.k.localeCompare(b.k));
  list.forEach(o=>{
    const sample=by[o.k][0], group=by[o.k];
    const checked=group.every(p=>draftPlanet.has(p.i));
    const partial=!checked && group.some(p=>draftPlanet.has(p.i));
    const d=document.createElement('div');
    d.className='pitem'+(curSector===o.k?' on':'')+(checked?' sel':'');
    const cb=document.createElement('input');
    cb.type='checkbox'; cb.checked=checked; cb.indeterminate=partial;
    cb.onclick=(e)=>{ e.stopPropagation(); toggleSector(group, cb.checked); };
    d.appendChild(cb);
    const nm=document.createElement('span');
    nm.className='pname'; nm.textContent=sName(o.k, sample.sz);
    const pc=document.createElement('span');
    pc.className='pc'+(o.tot>0?' warm':''); pc.textContent=fmt(o.tot);
    d.appendChild(nm); d.appendChild(pc);
    d.onclick=(e)=>{ e.stopPropagation(); curSector=o.k; buildPlanetCol(); };
    c2.appendChild(d);
  });
}
function buildPlanetCol(){
  const c3=$('#pc3'); c3.innerHTML='';
  if(!curSector) return;
  const ps=planets.filter(p=>(p.s||'')===curSector).sort((a,b)=> (b.pc||0)-(a.pc||0));
  ps.forEach(p=>{
    const on=draftPlanet.has(p.i);
    const d=document.createElement('div');
    d.className='pitem'+(on?' sel':'');
    const cb=document.createElement('input');
    cb.type='checkbox'; cb.checked=on;
    cb.onclick=(e)=>{ e.stopPropagation(); togglePlanet(p.i, cb.checked); };
    d.appendChild(cb);
    const own = p.o==='Humans'?'人类':(p.o==='Terminids'?'虫族':(p.o==='Automaton'||p.o==='Automatons'?'机器人':(p.o==='Illuminate'?'光能族':'')));
    const nm=document.createElement('span');
    nm.className='pname';
    nm.innerHTML=pName(p)+(own?'<span style="color:#5f6a78"> · '+own+'</span>':'');
    const pc=document.createElement('span');
    pc.className='pc'+(p.pc>0?' warm':''); pc.textContent=fmt(p.pc);
    d.appendChild(nm); d.appendChild(pc);
    d.onclick=(e)=>{ e.stopPropagation(); cb.checked=!cb.checked; togglePlanet(p.i, cb.checked); };
    c3.appendChild(d);
  });
}
/* ---- 难度多选 ---- */
let diffSet=new Set(), draftDiff=new Set();
function diffName(v){ return v===0?T('diff0'):((LANG==='zh'?DIFFCN:DIFFEN)[v]||v); }
function updateDBtn(){
  const b=$('#dbtn');
  if(!diffSet.size){ b.innerHTML='<span>'+T('diff')+'</span> ▾'; b.classList.remove('on'); return; }
  b.classList.add('on');
  b.innerHTML='<span>'+T('diff_btn')+'：'+diffSet.size+'</span> ▾';
}
function openDPanel(){
  draftDiff=new Set(diffSet);
  buildDiffPanel();
  $('#dpanel').classList.add('open');
}
function buildDiffPanel(){
  const box=$('#dgrid'); box.innerHTML='';
  const c={}; rooms.forEach(r=>{ c[r.diff]=(c[r.diff]||0)+1; });
  [0,1,2,3,4,5,6,7,8,9,10].forEach(v=>{
    const el=document.createElement('label');
    el.className='eitem'+(draftDiff.has(v)?' on':'');
    const cb=document.createElement('input');
    cb.type='checkbox'; cb.checked=draftDiff.has(v);
    cb.onchange=()=>{
      if(cb.checked) draftDiff.add(v); else draftDiff.delete(v);
      el.classList.toggle('on', cb.checked);
    };
    const nm=document.createElement('span'); nm.className='ename'; nm.textContent=diffName(v);
    const pc=document.createElement('span'); pc.className='ec'; pc.textContent=c[v]||0;
    el.appendChild(cb); el.appendChild(nm); el.appendChild(pc);
    box.appendChild(el);
  });
}
function applyDiff(){ diffSet=new Set(draftDiff); updateDBtn(); closePanels(''); load(); }
/* 粘顶偏移：表头（含统计条）高度 → thead 吸顶位置；thead 高度 → 自己房间行吸顶位置 */
function syncSticky(){
  const h=document.querySelector('header');
  const th=document.querySelector('#list table thead');
  const r=document.documentElement.style;
  r.setProperty('--stick', (h?h.offsetHeight:0)+'px');
  r.setProperty('--headh', (th?th.offsetHeight:0)+'px');
  try{ syncSideHeight(); }catch(e){}
}
window.addEventListener('resize', ()=>{ if(SIDE_ON){ applySideLayout(); try{ syncSideState(); }catch(e){} } else syncSticky(); });
function ago(s){
  if(s==null) return '-';
  if(s<60) return s+T('ago_s');
  if(s<3600) return Math.floor(s/60)+T('ago_m');
  return Math.floor(s/3600)+T('ago_h');
}
function pingCell(v){
  if(v==null) return '<span class="tag">—</span>';
  const c = v<80?'good':(v<160?'mid':'bad');
  return '<span class="ping '+c+'">'+v+' ms</span>';
}
function paintMine(){
  const el=$('#mine'); if(!el) return;
  el.textContent = selfLobby ? (T('mine')+selfLobby.slice(-6)) : T('no_mine');
  el.title = selfLobby ? T('mine_clear') : '';
  el.classList.toggle('clr', !!selfLobby);
}
function setSelf(lobby, room){
  selfLobby = lobby || '';
  selfRoom = room || null;
  try{
    if(selfLobby) localStorage.setItem('hd2lb_self', selfLobby);
    else localStorage.removeItem('hd2lb_self');
  }catch(e){}
  paintMine();
}
async function selfPresence(){
  try{
    const d=await (await fetch('/api/self')).json();
    return (d && d.lobby) ? d.lobby : '';
  }catch(e){ return ''; }
}
async function selfInfo(){
  // rich presence 有值就以它为准；没有就保留本地记住的那个（别清空）
  const lid=await selfPresence();
  if(lid && lid!==selfLobby) setSelf(lid, rooms.find(r=>r.lobby===lid)||null);
  else paintMine();
}
$('#mine').onclick=()=>{ if(selfLobby){ setSelf('', null); render(); } };
let pollTimer=null;
function startProgress(){
  $('#prog').style.display='block';
  $('#pfill').style.width='4%';
  $('#ptxt').textContent=T('prog_start');
  if(pollTimer) clearInterval(pollTimer);
  pollTimer=setInterval(async()=>{
    try{
      const p=await (await fetch('/api/progress')).json();
      const pct = p.total ? Math.min(95, Math.round(p.scanned/p.total*100)) : 8;
      $('#pfill').style.width=Math.max(pct,6)+'%';
      const key = {list:'prog_list',details:'prog_details',names:'prog_names',platform:'prog_platform'}[p.phase] || 'prog_list';
      $('#ptxt').textContent = T(key).replace('{a}',p.scanned).replace('{b}',p.total);
    }catch(e){}
  },250);
}
function stopProgress(){
  if(pollTimer){ clearInterval(pollTimer); pollTimer=null; }
  $('#pfill').style.width='100%';
  setTimeout(()=>{ $('#prog').style.display='none'; $('#pfill').style.width='0'; }, 500);
}
async function load(){
  if(LG.open) return;                         // 启动弹窗期间不发起新扫描
  const q=new URLSearchParams();
  if(planetSet.size) q.set('planets', [...planetSet].join(','));
  if(fronts.size) q.set('fronts', [...fronts].join(','));
  if(regions.size) q.set('regions', [...regions].join(','));
  if(diffSet.size) q.set('diffs', [...diffSet].join(','));
  q.set('nosession', chipOn('c-nosession')?'1':'0');
  q.set('public', chipOn('c-public')?'1':'0');
  if(osSel.size) q.set('plat', [...osSel].join(','));
  q.set('hidefull', chipOn('c-hidefull')?'1':'0');
  q.set('hidefail', chipOn('c-hidefail')?'1':'0');
  $('#state').textContent=T('state_query'); $('#err').innerHTML='';
  loadTime='';
  startProgress();
  await selfInfo();
  try{
    const r=await fetch('/api/lobbies?'+q.toString());
    const d=await r.json();
    stopProgress();
    if(d && d.canceled){ $('#state').textContent=T('state_ready'); return; }
    if(!d.ok){ $('#err').innerHTML='<div class="err">'+d.error+'</div>'; $('#state').textContent=T('state_fail'); return; }
    rooms=d.rooms;
    warReady=!!d.war;
    loadTime=new Date().toLocaleTimeString();
    LAST_SCAN={n:(d.queried||1), got:(d.scanned_ids!=null?d.scanned_ids:d.count)};
    render();
    watchEnrich();
  }catch(e){ stopProgress(); $('#err').innerHTML='<div class="err">'+e+'</div>'; }
}
/* 平台/房主名在后台补：每 0.9s 拉增量，变了才重排 */
let enrichTimer=null;
function applyEnrich(items){
  let n=0;
  rooms.forEach(r=>{
    const v=items[r.lobby];
    if(!v) return;
    if(v[0] && r.platform!==v[0]){ r.platform=v[0]; n++; }
    if(v[1] && r.host_name!==v[1]){ r.host_name=v[1]; n++; }
  });
  return n;
}
function watchEnrich(){
  if(enrichTimer){ clearInterval(enrichTimer); enrichTimer=null; }
  let ticks=0;
  enrichTimer=setInterval(async()=>{
    ticks++;
    try{
      const d=await (await fetch('/api/enrich')).json();
      if(applyEnrich(d.items||{})) render();
      if(!d.running || ticks>80){ clearInterval(enrichTimer); enrichTimer=null; }
    }catch(e){ if(ticks>10){ clearInterval(enrichTimer); enrichTimer=null; } }
  }, 900);
}
function pvTxt(v){ return v===0?T('pv_public'):(v===1?T('pv_friend'):(v===2?T('pv_private'):T('pv_unknown'))); }
function pvCls(v){ return v===0?'pv-pub':(v===1?'pv-fri':(v===2?'pv-pri':'pv-unk')); }
const KEYVAL={
  planet:r=>r.planet, sos:r=>(r.sos?0:1), mission:r=>(missionLabel(r.mission_name)||r.mission_hash||'zzz'), privacy:r=>(r.privacy==null?9:r.privacy), front:r=>r.faction||'zzz', diff:r=>r.diff, members:r=>r.members,
  ping:r=>(r.ping==null?9999:r.ping), region:r=>(REGION_RANK[r.region]||9),
  age:r=>(r.loadout?-2:(r.age==null?-1:r.age)), host:r=>(r.host_name||'zzz'),
  platform:r=>({steam:0,psn:1,xbox:2}[r.platform]||9)
};
function osCell(r){
  const n={steam:'PC',psn:'PS',xbox:'Xbox'}[r.platform];
  if(!n) return '<span class="tag">—</span>';
  const tip=(r.host_name?r.host_name+' · ':'')+T('os_tip');
  return '<span class="osb os-'+r.platform+'" title="'+tip+'">'+n+'</span>';
}
let MIS_EN_MAP = {};
function rebuildMissionMap(){
  MIS_EN_MAP = {};
  rooms.forEach(r=>{ if(r.mission_name && r.mission_name_en) MIS_EN_MAP[r.mission_name]=r.mission_name_en; });
}
function missionLabel(zh){
  if(LANG!=='en' || !zh) return zh;
  return MIS_EN_MAP[zh] || zh;
}
function misCell(r){
  const h = r.mission_hash || '';
  let name = (LANG==='en' && r.mission_name_en) ? r.mission_name_en : r.mission_name;
  if(name){
    name = String(name).replace(/[&<>"]/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
    let tip = h ? T('mis_hash_tip').replace('{h}', h) : '';
    if(r.mission_derived) tip = (tip ? tip + ' · ' : '') + T('mis_derived');
    return '<span class="misb'+(r.mission_derived?' guess':'')+'" title="'+tip+'">'+name+'</span>';
  }
  if(h) return '<span class="misb none click" data-h="'+h+'" title="'+T('mis_unknown_tip').replace('{h}',h)+'">'+T('mis_unknown')+'</span>';
  return '<span class="misb none">—</span>';
}
function render(){
  rebuildMissionMap();
  if($('#mpanel').classList.contains('open')) buildMissionPanel(false);
  buildEnvPanel();
  buildVarPanel();
  const PRIVATE_ON = chipOn('c-private');
  const selfSrc=rooms.find(r=>r.lobby===selfLobby);
  if(selfSrc) selfRoom=selfSrc;
  let rows=rooms.slice();
  if(PRIVATE_ON) rows=rows.filter(r=>r.kind==='steam');      // 私服 = Steam 直连房（跨平台关）
  if(crossMode==='only') rows=rows.filter(r=>r.crossplay==='0');       // 只看跨平台房（键 20 = 0）
  else if(crossMode==='exclude') rows=rows.filter(r=>r.crossplay!=='0'); // 不看跨平台房
  if(chipOn('c-sos')) rows=rows.filter(r=>r.sos);
  if(tagSel.size) rows=rows.filter(r=>{ const f=followId(r); const hit=!!(f && tagSel.has(tagOf(f))); return tagExclude ? !hit : hit; });
  if(missionSel.size) rows=rows.filter(matchesMission);
  if(envSel.size) rows=rows.filter(r=>{ const hit=(r.map_types||[]).some(k=>envSel.has(k)); return envExclude ? !hit : hit; });
  if(varSel.size) rows=rows.filter(r=>{ const hit=(r.variants||[]).some(k=>varSel.has(k)); return varExclude ? !hit : hit; });
  const f=KEYVAL[sortKey]||KEYVAL.ping;
  rows.sort((a,b)=>{
    const x=f(a), y=f(b);
    if(x===y) return b.members-a.members;
    return (x<y?-1:1)*sortDir;
  });
  const arrow=k=>sortKey===k?(' <span class="arrow">'+(sortDir>0?'▲':'▼')+'</span>'):'';
  if(selfLobby){
    const pin=rows.find(r=>r.lobby===selfLobby)||selfRoom;
    if(pin) rows=[pin].concat(rows.filter(r=>r!==pin));
  }
  if(loadTime) $('#state').innerHTML='<span class="ok">'+rows.length+' '+T('state_rooms')+'</span>'
      +' · '+loadTime;
  paintStat(rows.length);
  if(!rows.length){ $('#list').className='empty'; $('#list').textContent=T('empty'); syncSticky(); return; }
  $('#list').className='';
  const diffs = LANG==='zh'?DIFFCN:DIFFEN;
  const regs = LANG==='zh'?REGIONCN:REGIONEN;
  const fname={'Terminids':T('f_term'),'Automatons':T('f_auto'),'Illuminate':T('f_illu')};
  let h='<table><thead><tr>'
    +'<th class="rkth">#</th>'
    +'<th data-k="planet">'+T('th_planet')+arrow('planet')+'</th>'
    +'<th data-k="front">'+T('th_front')+arrow('front')+'</th>'
    +'<th data-k="diff">'+T('th_diff')+arrow('diff')+'</th>'
    +'<th data-k="members">'+T('th_members')+arrow('members')+'</th>'
    +'<th data-k="mission">'+T('th_mission')+arrow('mission')+'</th>'
    +'<th data-k="platform">'+T('th_platform')+arrow('platform')+'</th>'
    +'<th data-k="privacy">'+T('th_priv')+arrow('privacy')+'</th>'
    +'<th data-k="ping">'+T('th_ping')+arrow('ping')+'</th>'
    +'<th data-k="region">'+T('th_region')+arrow('region')+'</th>'
    +'<th data-k="host">'+T('th_host')+arrow('host')+'</th>'
    +'<th>'+T('th_follow')+'</th>'
    +'<th data-k="sos">'+T('th_sos')+arrow('sos')+'</th>'
    +'<th data-k="age">'+T('th_age')+arrow('age')+'</th>'
    +'<th></th></tr></thead><tbody>';
  rows.forEach((r,idx)=>{
    const pct=Math.min(100, r.members/(r.limit||4)*100);
    const mine=(r.lobby===selfLobby);
    const btn = mine ? '<span class="youb">'+T('you_here')+'</span>'
      : '<button class="primary" title="'+esc(T('tip_delay'))+'" onclick="join(\''+r.lobby+'\',\''+r.host+'\',this)">'+T('join')+'</button>';
    const fcls={'Terminids':'f-term','Automatons':'f-auto','Illuminate':'f-illu'}[r.faction]||'f-none';
    const ftxt=fname[r.faction]||'—';
    const host=r.host_name?r.host_name:(r.kind==='steam'?'<span class="tag">—</span>':'<span class="tag">'+T('cross')+'</span>');
    const pname = (LANG==='zh' ? (r.planet_name_zh || r.planet_name) : r.planet_name) || T('no_planet');
    const sname = (LANG==='zh' ? (r.sector_zh || r.sector) : r.sector) || '';
    const ename = envLabel(r);
    const vname = varLabel(r);
    const sub = [sname, ename, vname].filter(Boolean).join(' · ');
    const subtip = T('map_cell_tip') + ' / ' + T('var_cell_tip');
    h+='<tr'+(mine?' class="mine"':'')+'><td class="rkc"><span class="rk">'+(idx+1)+'</span></td>'
      +'<td><div class="planet">'+pname+'</div><div class="sub" title="'+subtip+'">'+sub+'</div></td>'
      +'<td><span class="fbadge '+fcls+'">'+ftxt+'</span></td>'
      +'<td><span class="diff d'+r.diff+(r.diff_guess?' guess':'')+'" title="'+(r.diff_guess?T('diff_guess_tip'):'')+'">'+(r.diff?diffs[r.diff]:T('diff0'))+(r.diff_guess?' *':'')+'</span></td>'
      +'<td class="num"><span class="bar"><i style="width:'+pct+'%"></i></span>'+r.members+' / '+(r.limit||4)+'</td>'
      +'<td>'+misCell(r)+'</td>'
      +'<td>'+osCell(r)+'</td>'
      +'<td><span class="pvb '+pvCls(r.privacy)+'">'+pvTxt(r.privacy)+'</span></td>'
      +'<td>'+pingCell(r.ping)+'</td>'
      +'<td>'+(regs[r.region]||r.region||'—')+'</td>'
      +'<td class="host">'+(r.host_name||'—')+'</td>'
      +'<td class="fcol">'+(function(){
          const fid=followId(r); if(!fid) return '<span class="tag">—</span>';
          const slot=tagOf(fid);
          if(slot>=0) return '<span class="ftag" title="'+esc(FTAGS[slot]||'')+'">'+(slot+1)+'</span>';
          return '<button class="fbtn" data-f="'+fid+'" data-n="'+esc(r.host_name||'')+'">'+T('follow')+'</button>';
        })()+'</td>'
      +'<td>'+(r.sos?'<span class="sosb">SOS</span>':'')+'</td>'
      +'<td class="num">'+(r.loadout?'<span class="ldb" title="'+esc(T('loadout_tip'))+'">'+esc(T('loadout'))+'</span>':ago(r.age))+'</td>'
      +'<td>'+btn+'</td></tr>';
  });
  $('#list').innerHTML=h+'</tbody></table>';
  document.querySelectorAll('th[data-k]').forEach(th=>{
    th.onclick=()=>{
      const k=th.dataset.k;
      if(sortKey===k) sortDir=-sortDir; else { sortKey=k; sortDir=1; }
      render();
    };
  });
  syncSticky();
}
async function join(lobby,host,btn){
  btn.textContent=T('joining'); btn.disabled=true;
  const d=await (await fetch('/api/join?lobby='+lobby+'&host='+host)).json();
  if(!d.ok){ alert(d.error); btn.textContent=T('join'); btn.disabled=false; return; }
  // 点了加入就立刻高亮并记住：rich presence 常常是空的、或者要好几秒才写
  setSelf(lobby, rooms.find(r=>r.lobby===lobby)||null);
  render();
  for(let i=0;i<24;i++){
    await new Promise(r=>setTimeout(r,500));
    const lid=await selfPresence();
    if(lid===lobby){
      btn.textContent=T('joined'); $('#state').innerHTML='<span class="ok">'+T('state_joined')+'</span>';
      load(); return;
    }
  }
  btn.textContent=T('join'); btn.disabled=false;
  await fetch('/api/failed?lobby='+lobby+'&reason=timeout');
  $('#err').innerHTML='<div class="err">'+T('err_join')+'</div>';
  load();
}
$('#quit').onclick=async()=>{
  if(!confirm(T('quit')+'?')) return;
  if(shareDue()){ shareMark(); openShare('quit'); return; }
  doQuit();
};
$('#refresh').onclick=load;
/* ---------- 依附游戏自动启动（高级侧栏按钮触发；弹窗内不再含自动关闭开关） ---------- */
function syncSideAttach(){
  try{
    const f=$('#sideframe');
    if(f && f.contentWindow && f.contentWindow.sideSyncAttach) f.contentWindow.sideSyncAttach();
  }catch(e){}
}
async function initAttach(){
  try{
    const d=await (await fetch('/api/attach')).json();
    if($('#aargs')) $('#aargs').value=d.args||'';
    if($('#acmd')) $('#acmd').value=d.cmd||'';
  }catch(e){}
}
function openAttachHelp(cmd){
  const el=$('#acmd'); if(!el) return;
  if(cmd) el.value=cmd;
  $('#amodal').classList.add('open');
  fetch('/api/attach').then(r=>r.json()).then(d=>{
    if(!cmd && d.cmd) el.value=d.cmd;
    if($('#aargs')) $('#aargs').value=d.args||'';
  }).catch(()=>{});
}
window.openAttachHelp=openAttachHelp;
async function saveAttachArgs(){
  const v=($('#aargs').value||'').trim();
  let on=false;
  try{ const cur=await (await fetch('/api/attach')).json(); on=!!cur.on; }catch(e){}
  try{
    const d=await (await fetch('/api/attach?args='+encodeURIComponent(v)+(on?'&on=1':''))).json();
    if(d.cmd) $('#acmd').value=d.cmd;
    if(on && !d.ok) openAttachHelp(d.cmd||'');
    syncSideAttach();
  }catch(e){}
}
function closeAttachModal(){ $('#amodal').classList.remove('open'); syncSideAttach(); }
$('#aok').onclick=closeAttachModal;
$('#amodal').addEventListener('click',e=>{ if(e.target===$('#amodal')) closeAttachModal(); });
$('#aargs').onchange=saveAttachArgs;
$('#aargs').onblur=saveAttachArgs;
$('#acopy').onclick=()=>{
  const el=$('#acmd'); const b=$('#acopy');
  const done=()=>{ const old=b.textContent; b.classList.add('ok'); b.textContent=T('share_copied');
    setTimeout(()=>{ b.classList.remove('ok'); b.textContent=old; },1200); };
  const fallback=()=>{ try{ el.select(); document.execCommand('copy'); }catch(e){} done(); };
  try{
    if(navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(el.value).then(done).catch(fallback);
    else fallback();
  }catch(e){ fallback(); }
};
initAttach();

/* ---------- 自动关闭开关 / 启动游戏 / 内存优化（V37 修订 11） ---------- */
let LG={open:false,active:false,stage:'',poll:null,canceling:false,refreshing:false};
function paintAutoquit(on){
  const b=$('#autoquit'); if(!b) return;
  b.classList.toggle('on', !!on);
  b.setAttribute('aria-pressed', on?'true':'false');
}
async function initAutoquit(){
  try{ const d=await (await fetch('/api/autoquit')).json(); paintAutoquit(!!d.autoquit); }catch(e){}
}
$('#autoquit').onclick=async()=>{
  const b=$('#autoquit');
  const on=!b.classList.contains('on');
  try{
    const d=await (await fetch('/api/autoquit?on='+(on?1:0))).json();
    paintAutoquit(!!d.autoquit);
  }catch(e){ paintAutoquit(on); }
};
initAutoquit();
function toast(msg, ms){
  const el=$('#toast'); if(!el) return;
  if(!msg){ el.classList.remove('on'); return; }
  el.textContent=msg; el.classList.add('on');
  clearTimeout(toast._t);
  toast._t=setTimeout(()=>{ el.classList.remove('on'); }, ms||2600);
}
function escHtml(t){ return String(t==null?'':t).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function fmtBytes(n){
  n=Number(n)||0;
  if(n>=1024*1024*1024) return (n/1024/1024/1024).toFixed(1)+' GB';
  if(n>=1024*1024) return Math.round(n/1024/1024)+' MB';
  return Math.round(n/1024)+' KB';
}
/* 游戏已在运行时禁用「启动游戏」 */
let GAME_RUN=false;
async function refreshGameRunning(){
  try{ const d=await (await fetch('/api/game_running')).json(); GAME_RUN=!!d.running; }catch(e){}
  const b=$('#launchgame'); if(!b) return;
  b.disabled=GAME_RUN || LG.active;
  b.title=GAME_RUN?T('lg_err_running'):'';
}

/* ---------- 内存优化弹窗（高级侧栏「内存优化」按钮打开） ---------- */
let MEMOPT_POLL=null;
function paintMemopt(d){
  const auto=$('#memopt_auto');
  if(auto){ auto.classList.toggle('on', !!d.auto); auto.setAttribute('aria-pressed', d.auto?'true':'false'); }
  const btn=$('#memopt_now'), bar=$('#memopt_bar'), st=$('#memopt_stat');
  if(btn) btn.disabled=!!d.running;
  if(bar){ bar.style.display=d.running?'block':'none'; bar.classList.toggle('indet', !!d.running); }
  if(st){
    st.className='';
    if(d.running){
      st.textContent=(d.phase==='elevate')?T('memopt_elev'):T('memopt_working');
      return;
    }
    if(d.error==='canceled'){ st.classList.add('err'); st.textContent=T('memopt_canceled'); return; }
    if(d.error){ st.classList.add('err'); st.textContent=T('memopt_failed'); return; }
    if(d.done){
      st.classList.add('ok');
      st.textContent=(d.delta>0)?T('memopt_ok_add').replace('{x}', fmtBytes(d.delta)):T('memopt_ok_same');
    }
  }
}
async function loadMemopt(){
  try{
    const d=await (await fetch('/api/memopt')).json();
    paintMemopt(d);
    if(d.running){ if(!MEMOPT_POLL) MEMOPT_POLL=setInterval(loadMemopt, 350); }
    else if(MEMOPT_POLL){ clearInterval(MEMOPT_POLL); MEMOPT_POLL=null; }
  }catch(e){}
}
async function openMemopt(){
  const m=$('#memodal'); if(!m) return;
  m.classList.add('open');
  await loadMemopt();
}
window.openMemopt=openMemopt;
$('#memopt_close').onclick=()=>{
  $('#memodal').classList.remove('open');
  if(MEMOPT_POLL){ clearInterval(MEMOPT_POLL); MEMOPT_POLL=null; }
};
$('#memodal').addEventListener('click',e=>{ if(e.target===$('#memodal')) $('#memopt_close').onclick(); });
$('#memopt_auto').onclick=async()=>{
  const b=$('#memopt_auto'); const on=!b.classList.contains('on');
  try{ const d=await (await fetch('/api/memopt?auto='+(on?1:0))).json(); paintMemopt(d); }catch(e){}
};
$('#memopt_now').onclick=async()=>{
  try{
    await fetch('/api/memopt',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    await loadMemopt();
    if(!MEMOPT_POLL) MEMOPT_POLL=setInterval(loadMemopt, 350);
  }catch(e){}
};

/* ---------- 启动游戏：内存优化(可选) → 弹窗可取消 → 起中继 → 主程序退出 → 中继等 Steam 放行 → rungameid → 等游戏 → 5 秒 → 重开搜索器 ---------- */
function lgStageText(d){
  const st=d.stage;
  if(st==='prep') return T('lg_st_prep');
  if(st==='memopt'){
    const ph=d.memopt_phase||'';
    if(ph==='elevate') return T('lg_st_memopt_elev');
    if(ph==='work'||ph==='cmd:2'||ph==='cmd:3'||ph==='cmd:4') return T('lg_st_memopt_work');
    return T('lg_st_memopt_prep');
  }
  if(st==='stopping') return T('lg_st_stop');
  if(st==='switching') return T('lg_st_switch');
  if(st==='starting') return T('lg_st_start');
  if(st==='waiting') return T('lg_st_wait');
  if(st==='grace') return T('lg_st_grace').replace('{s}', Math.max(1, Math.ceil(Number(d.wait_left)||0)));
  if(st==='restoring') return T('lg_st_restore');
  if(st==='restored') return T('lg_st_restored');
  if(st==='restarting') return T('lg_st_restarting');
  if(st==='exiting') return T('lg_st_exiting');
  if(st==='canceling') return T('lg_st_cancel');
  if(st==='canceled') return T('lg_canceled');
  if(st==='failed') return '';
  return T('lg_st_prep');
}
function paintLaunch(d){
  const active=!!d.active;
  LG.stage=d.stage||'';
  if(LG.active!==active){
    LG.active=active;
    const b=$('#launchgame'); if(b) b.disabled=active || GAME_RUN;
  }
  const mb=$('#lgmem');
  if(mb) mb.style.display=d.memopt?'block':'none';
  if(d.memopt){
    const ms=$('#lgmemstate'), mf=$('#lgmemfill'), mbar=$('#lgmembar');
    let text='', indet=false, width=0;
    if(d.stage==='memopt'){
      const ph=d.memopt_phase||'';
      if(ph==='elevate'){ text=T('lg_st_memopt_elev'); indet=true; }
      else if(ph==='work'||ph==='cmd:2'||ph==='cmd:3'||ph==='cmd:4'){ text=T('lg_st_memopt_work'); indet=true; }
      else { text=T('lg_st_memopt_prep'); indet=true; }
    }else if(d.memopt_state==='done'){
      text=T('lg_st_memopt_done'); width=100;
      if(d.memopt_delta>0) text+=' · '+T('memopt_ok_add').replace('{x}', fmtBytes(d.memopt_delta));
      else text+=' · '+T('memopt_ok_same');
    }else if(d.memopt_state==='failed'||d.memopt_state==='skipped'){
      text=T('lg_st_memopt_fail'); width=100;
    }else{
      width=100;
    }
    if(ms) ms.textContent=text;
    if(mf) mf.style.width=width+'%';
    if(mbar) mbar.classList.toggle('indet', indet);
  }
  const pct=Math.max(0,Math.min(100,Number(d.pct)||0));
  const fill=$('#lgfill'); if(fill) fill.style.width=pct+'%';
  const bar=$('#lgbarmain'); if(bar) bar.classList.toggle('indet', d.stage==='waiting');
  const pe=$('#lgpct'); if(pe) pe.textContent=Math.round(pct)+'%';
  const txt=$('#lgstagetxt');
  if(txt){
    if(LG.canceling && d.active){
      txt.textContent=T('lg_st_cancel');
    }else if(d.stage==='failed'){
      const key='lg_err_'+(d.error||'restore');
      txt.innerHTML='<span class="lgerr">'+escHtml(T(key))+'</span>';
    }else{
      txt.textContent=lgStageText(d);
    }
  }
  const ok=$('#lgok');
  if(ok) ok.style.display=(!active && (d.stage==='failed'||d.stage==='canceled'))?'inline-block':'none';
  const x=$('#lgx'); if(x) x.disabled=(d.stage==='exiting');
}
function stopLaunchPoll(){ if(LG.poll){ clearInterval(LG.poll); LG.poll=null; } }
function closeLaunchModal(){
  stopLaunchPoll();
  const m=$('#lgmodal'); if(m) m.classList.remove('open');
  LG.open=false; LG.active=false; LG.stage=''; LG.canceling=false; LG.refreshing=false;
  refreshGameRunning();
}
async function pollLaunch(){
  try{
    const d=await (await fetch('/api/launch_status')).json();
    paintLaunch(d);
    if(!d.active && d.stage==='canceled'){
      stopLaunchPoll();
      closeLaunchModal();
      toast(T('lg_canceled'));
      return;
    }
    if(!d.active && (d.stage==='failed'||d.stage==='idle')){
      stopLaunchPoll();
      LG.canceling=false;
      refreshGameRunning();
    }
  }catch(e){}
}
async function startLaunchFlow(){
  if(LG.open) return;
  if(GAME_RUN){ toast(T('lg_err_running')); return; }
  const m=$('#lgmodal'); if(!m) return;
  LG.open=true; LG.active=true; LG.canceling=false; LG.refreshing=false;
  $('#lgmem').style.display='none';
  $('#lgmemstate').textContent=''; $('#lgmemfill').style.width='0%';
  $('#lgstagetxt').textContent=T('lg_st_prep');
  $('#lgpct').textContent='0%'; $('#lgfill').style.width='0%';
  $('#lgok').style.display='none';
  const b=$('#launchgame'); if(b) b.disabled=true;
  m.classList.add('open');
  let res={ok:false,error:'start'};
  try{
    const r=await fetch('/api/launch_game',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    res=await r.json();
  }catch(e){ res={ok:false,error:'start'}; }
  if(!res || !res.ok){
    LG.active=false;
    paintLaunch({active:false,stage:'failed',error:(res&&res.error)||'start',pct:0,memopt:false,memopt_state:''});
    refreshGameRunning();
    return;
  }
  if(LG.canceling){                     /* 在 /api/launch_game 返回前就点了 ✕：补发一次取消，避免竞态 */
    try{ await fetch('/api/launch_cancel',{method:'POST'}); }catch(e){}
  }
  if(res.memopt) $('#lgmem').style.display='block';
  stopLaunchPoll();
  LG.poll=setInterval(pollLaunch, 200);
  pollLaunch();
}
$('#launchgame').onclick=()=>{ if(!$('#launchgame').disabled) startLaunchFlow(); };
$('#lgx').onclick=async()=>{
  if(!LG.open) return;
  if(LG.stage==='exiting') return;       /* 中继已启动，马上要退出，无法再取消 */
  if(LG.refreshing){ closeLaunchModal(); return; }
  if(LG.active){
    if(LG.canceling) return;
    LG.canceling=true;
    const txt=$('#lgstagetxt'); if(txt) txt.textContent=T('lg_st_cancel');
    try{ await fetch('/api/launch_cancel',{method:'POST'}); }catch(e){}
    return;
  }
  closeLaunchModal();
};
$('#lgok').onclick=()=>{ if(!LG.active) closeLaunchModal(); };
$('#lgmodal').addEventListener('click',e=>{ if(e.target===$('#lgmodal') && !LG.active) closeLaunchModal(); });
refreshGameRunning();
setInterval(refreshGameRunning, 2000);

/* ---------- 关注（房主 id + 1-9 标签，本地 follows.json） ---------- */
let FTAGS=new Array(9).fill(''), FIDS={}, tagSel=new Set();
function followId(r){
  // Steam 房主用 SteamID64；跨平台房主用 PlayFab 实体 id（前缀 e:，Steam / PS / Xbox 通用）
  if(!r) return '';
  if(r.host) return String(r.host);
  if(r.host_entity) return 'e:'+String(r.host_entity).toUpperCase();
  return '';
}
function applyFollows(d){
  if(!d) return;
  if(Array.isArray(d.tags)){ FTAGS=d.tags.slice(0,9); while(FTAGS.length<9) FTAGS.push(''); }
  FIDS=(d.ids && typeof d.ids==='object')? d.ids : {};
}
async function initFollows(){
  try{ applyFollows(await (await fetch('/api/follows')).json()); }catch(e){}
  render(); buildFollowMenu();
}
async function postJSON(url,obj){
  try{
    const d=await (await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify(obj)})).json();
    if(d && d.ok){ applyFollows(d); render(); buildFollowMenu(); }
    return d||{};
  }catch(e){ return {}; }
}
function tagOf(id){ const v=FIDS[id]; return (v==null)? -1 : v; }

/* 关注按钮 → 选标签 */
let tagHost='';
function openTagModal(id, name){
  tagHost=id;
  $('#ttitle').textContent=T('tag_title');
  $('#tsub').textContent=(name||id)+' · '+id;
  renderTagList();
  $('#tmodal').classList.add('open');
}
function renderTagList(){
  let h='';
  for(let i=0;i<9;i++){
    const nm=FTAGS[i]||'';
    const cur=(tagOf(tagHost)===i);
    h+='<div class="titem'+(nm?'':' empty')+(cur?' on':'')+'" data-slot="'+(i+1)+'">'
      +'<span class="tnum">'+(i+1)+'</span>'
      +'<span class="tname">'+(nm?esc(nm):T('tag_empty'))+'</span>'
      +(nm?'<button class="tx" data-del="'+(i+1)+'">✕</button>':'')
      +'</div>';
  }
  $('#tlist').innerHTML=h;
  $('#tunfollow').style.display=(tagOf(tagHost)>=0)?'':'none';
}
function esc(t){ return String(t).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
$('#tlist').addEventListener('click',async e=>{
  const del=e.target.closest?e.target.closest('[data-del]'):null;
  if(del){
    e.stopPropagation();
    const slot=+del.getAttribute('data-del');
    if(!confirm(T('tag_del_confirm').replace('{n}', slot+'. '+(FTAGS[slot-1]||'')))) return;
    await postJSON('/api/tags',{slot:slot,name:''});
    renderTagList(); return;
  }
  const it=e.target.closest?e.target.closest('.titem'):null;
  if(!it) return;
  const slot=+it.getAttribute('data-slot');
  if(!FTAGS[slot-1]){
    const nm=(prompt(T('tag_new_prompt'))||'').trim();
    if(!nm) return;
    await postJSON('/api/tags',{slot:slot,name:nm.slice(0,20)});
  }
  await postJSON('/api/follows',{id:tagHost,tag:slot});
  $('#tmodal').classList.remove('open');
});
$('#tunfollow').onclick=async()=>{ await postJSON('/api/follows',{id:tagHost,on:0}); $('#tmodal').classList.remove('open'); };
$('#tclose').onclick=()=>$('#tmodal').classList.remove('open');
$('#tmodal').addEventListener('click',e=>{ if(e.target===$('#tmodal')) $('#tmodal').classList.remove('open'); });

/* 关注列表 → 二级菜单（标签 + 打开文档） */
function buildFollowMenu(){
  let h='';
  for(let i=0;i<9;i++){
    const nm=FTAGS[i]||'';
    if(!nm) continue;
    const n=Object.keys(FIDS).filter(k=>FIDS[k]===i).length;
    h+='<div class="fit'+(tagSel.has(i)?' on':'')+'" data-tag="'+i+'"><span class="fn">'+(i+1)+'</span>'
      +'<span class="fname">'+esc(nm)+'</span><span class="fc">'+n+'</span></div>';
  }
  if(!h) h='<div class="fit" style="cursor:default;color:#8b97a8">'+T('tag_none')+'</div>';
  $('#ftags').innerHTML=h;
  $('#fclear').style.display = tagSel.size ? '' : 'none';
  $('#followsbtn').classList.toggle('on', tagSel.size>0);
  $('#followsbtn').classList.toggle('exclude', tagExclude);
  $('#fpanel').classList.toggle('exclude', tagExclude);
  const fx=$('#fexclude');
  if(fx){ fx.classList.toggle('on', tagExclude); fx.setAttribute('aria-pressed', String(tagExclude)); }
}
$('#ftags').addEventListener('click',e=>{
  const it=e.target.closest?e.target.closest('[data-tag]'):null;
  if(!it) return;
  const t=+it.getAttribute('data-tag');
  if(tagSel.has(t)) tagSel.delete(t); else tagSel.add(t);   // 多选：可同时看几个标签
  buildFollowMenu(); render();
});
$('#followsbtn').onclick=e=>{
  e.stopPropagation();
  const p=$('#fpanel');
  if(p.classList.contains('open')) p.classList.remove('open');
  else { closePanels && closePanels('fpanel'); p.classList.add('open'); }
};
$('#fclear').onclick=e=>{
  e.preventDefault(); e.stopPropagation();
  tagSel.clear(); buildFollowMenu(); render();
};
$('#fexclude').onclick=e=>{
  e.preventDefault(); e.stopPropagation();
  tagExclude=!tagExclude; buildFollowMenu(); render();
};
$('#fopen').onclick=async e=>{
  e.preventDefault();
  try{
    const d=await (await fetch('/api/follows/open')).json();
    if(!d.ok) alert(d.path || '');
  }catch(err){}
};
document.addEventListener('click',e=>{
  const p=$('#fpanel');
  if(!p || !p.classList.contains('open')) return;
  // 点标签会重建菜单，原节点已脱离文档；用 composedPath 判断是否还在菜单里
  const path=e.composedPath?e.composedPath():[];
  const inside=path.some(n=>n && n.id==='fdd');
  if(!inside) p.classList.remove('open');
});
document.addEventListener('click',e=>{
  const b=e.target.closest?e.target.closest('.fbtn'):null;
  if(b){ e.preventDefault(); openTagModal(b.getAttribute('data-f'), b.getAttribute('data-n')||''); }
});
initFollows();

/* ---------- 通用悬停提示（深色圆角卡片：data-tipkey / data-tip / title 都走这里） ---------- */
const TIPBOX=$('#tipbox');
let tipEl=null;
function hideTip(){ if(tipEl){ tipEl=null; TIPBOX.style.display='none'; } }
function tipText(el){
  if(el.hasAttribute('data-tipkey')) return T(el.getAttribute('data-tipkey'));
  if(el.hasAttribute('data-tip')) return el.getAttribute('data-tip');
  const t=el.getAttribute('title');
  if(t){ el.removeAttribute('title'); el.setAttribute('data-tip', t); return t; }
  return '';
}
document.addEventListener('mouseover',e=>{
  const el=e.target && e.target.closest ? e.target.closest('[data-tipkey],[data-tip],[title]') : null;
  if(!el || el===tipEl) return;
  const txt=tipText(el);
  if(!txt) return;
  tipEl=el; TIPBOX.textContent=txt; TIPBOX.style.display='block';
  const r=el.getBoundingClientRect(), tw=TIPBOX.offsetWidth, th=TIPBOX.offsetHeight;
  let x=r.left+r.width/2-tw/2;
  x=Math.max(8, Math.min(x, window.innerWidth-tw-8));
  let y=r.bottom+8;
  if(y+th>window.innerHeight-8) y=Math.max(8, r.top-th-8);
  TIPBOX.style.left=Math.round(x)+'px'; TIPBOX.style.top=Math.round(y)+'px';
});
document.addEventListener('mouseout',e=>{
  if(tipEl && (!e.relatedTarget || !tipEl.contains(e.relatedTarget))) hideTip();
});
document.addEventListener('click',hideTip,true);
document.addEventListener('scroll',hideTip,true);

/* ---------- 首次启动提示 ---------- */
async function initFirstRun(){
  try{
    const d=await (await fetch('/api/firstrun')).json();
    if(d && d.show) $('#fmodal').classList.add('open');
  }catch(e){}
}
async function markFirstRun(){ try{ await fetch('/api/firstrun',{method:'POST'}); }catch(e){} }
$('#fok').onclick=()=>{ $('#fmodal').classList.remove('open'); markFirstRun(); };
$('#flaunch').onclick=()=>{
  $('#fmodal').classList.remove('open'); markFirstRun();
  startLaunchFlow();
};
initFirstRun();

/* ---------- 随机加入 ---------- */
let randMin=1, randMax=15;
function filteredRooms(){
  const PRIVATE_ON = chipOn('c-private');
  let rows=rooms.slice();
  if(PRIVATE_ON) rows=rows.filter(r=>r.kind==='steam');
  if(chipOn('c-sos')) rows=rows.filter(r=>r.sos);
  if(missionSel.size) rows=rows.filter(matchesMission);
  if(envSel.size) rows=rows.filter(r=>(r.map_types||[]).some(k=>envSel.has(k)));
  if(varSel.size) rows=rows.filter(r=>(r.variants||[]).some(k=>varSel.has(k)));
  return rows;
}
function randPool(){
  // randMin = -1：时间轴最前面那一档 = 正在配装（房主已选任务、还没开始，键18=0）
  if(randMin<0) return filteredRooms().filter(r=>r.lobby!==selfLobby && r.loadout);
  const lo=randMin*60, hi=randMax*60;
  return filteredRooms().filter(r=>r.lobby!==selfLobby && r.age!=null && r.age>=lo && r.age<=hi);
}
function randSync(){
  randMin=Math.max(-1,Math.min(60,Math.round(Number(randMin)||0)));
  randMax=Math.max(0,Math.min(60,Math.round(Number(randMax)||0)));
  if(randMin>randMax){ const t=randMin; randMin=randMax; randMax=t; }
  const ld = randMin<0;
  if($('#rmin')) $('#rmin').value=randMin;
  if($('#rmax')){ $('#rmax').value=randMax; $('#rmax').disabled=ld; }
  if($('#rminv')){ $('#rminv').style.display=ld?'none':''; if(!ld && document.activeElement!==$('#rminv')) $('#rminv').value=randMin; }
  if($('#rminunit')) $('#rminunit').style.display=ld?'none':'';
  if($('#rminld')) $('#rminld').style.display=ld?'inline-block':'none';
  if($('#rmaxv')){ $('#rmaxv').disabled=ld; if(document.activeElement!==$('#rmaxv')) $('#rmaxv').value=randMax; }
  if($('#rtip')) $('#rtip').textContent=T(ld?'rand_tip_loadout':'rand_tip');
  const a=ld?0:randMin/60*100, b=ld?100:randMax/60*100;
  if($('#rngfill')){ $('#rngfill').style.left=a+'%'; $('#rngfill').style.width=Math.max(0,b-a)+'%'; }
  const n=randPool().length;
  if($('#rngcnt')) $('#rngcnt').textContent=T('rand_count').replace('{n}', n);
  if($('#rgo')) $('#rgo').disabled = (n===0);
}
function randPick(){
  const pool=randPool();
  if(!pool.length) return null;
  const byPing=(a,b)=>{
    const pa=(a.ping==null?250:a.ping), pb=(b.ping==null?250:b.ping);
    if(pa!==pb) return pa-pb;
    return (a.members||0)-(b.members||0);
  };
  // 正在配装：没有建立时间可比，全部同批 → 直接按 延迟 → 人数 挑
  if(randMin<0) return pool.slice().sort(byPing)[0];
  // 先取建立时间最短的一批（30 秒内算同一批），再按 延迟 → 人数 挑
  const minAge=Math.min.apply(null, pool.map(r=>r.age));
  const near=pool.filter(r=>r.age<=minAge+30);
  near.sort(byPing);
  return near[0];
}
$('#randjoin').onclick=()=>{ randSync(); $('#rmodal').classList.add('open'); };
$('#rcancel').onclick=()=>$('#rmodal').classList.remove('open');
$('#rmodal').addEventListener('click',e=>{ if(e.target===$('#rmodal')) $('#rmodal').classList.remove('open'); });
$('#rmin').oninput=()=>{ randMin=$('#rmin').value; randSync(); };
$('#rmax').oninput=()=>{ randMax=$('#rmax').value; randSync(); };
$('#rminv').oninput=()=>{ randMin=$('#rminv').value; randSync(); };
$('#rmaxv').oninput=()=>{ randMax=$('#rmaxv').value; randSync(); };
$('#rgo').onclick=async()=>{
  const r=randPick();
  if(!r){ alert(T('rand_none')); return; }
  $('#rmodal').classList.remove('open');
  await join(r.lobby, r.host, $('#rgo'));
};
randSync();
$('#pbtn').onclick=e=>{
  e.stopPropagation();
  const p=$('#ppanel');
  if(p.classList.contains('open')) p.classList.remove('open');
  else { closePanels('ppanel'); openPPanel(); }
};
$('#pclear').onclick=e=>{ e.stopPropagation(); draftPlanet.clear(); fillPlanets(); };
$('#papply').onclick=e=>{ e.stopPropagation(); applyPlanets(); };
$('#dbtn').onclick=e=>{
  e.stopPropagation();
  const p=$('#dpanel');
  if(p.classList.contains('open')) p.classList.remove('open');
  else { closePanels('dpanel'); openDPanel(); }
};
$('#dapply').onclick=e=>{ e.stopPropagation(); applyDiff(); };
document.addEventListener('click',e=>{ if(!document.getElementById('pdd').contains(e.target)) closePPanel(); });
/* ---------- 统计条：扫了几个星球 / 抓到多少 / 符合条件（= 当前表格实际行数，随筛选变化） ---------- */
let LAST_SCAN={n:0, got:0};
function paintStat(kept){
  const box=$('#note'); if(!box || !LAST_SCAN.n) return;
  box.innerHTML='<span class="seg">'+T('stat_planets').replace('{n}','<b class="n2">'+LAST_SCAN.n+'</b>')+'</span>'
    +'<span class="sep">·</span>'
    +'<span class="seg">'+T('stat_got').replace('{n}','<b>'+LAST_SCAN.got+'</b>')+'</span>'
    +'<span class="sep">·</span>'
    +'<span class="seg">'+T('stat_kept').replace('{n}','<b>'+kept+'</b>')+'</span>'
    +'<span class="dim">'+T('note')+'</span>';
  try{ syncSticky(); }catch(e){}
}
/* ---------- 侧栏（同一窗口内）：同一个按钮切换 展开/收起 ----------
   普通窗口：把窗口向右加宽给侧栏腾位置，主体布局完全不变；
   最大化或右侧放不下：不加宽，整体（主体+侧栏）按比例缩小，主体布局宽度仍不变 */
const SIDE_W=300;
let SIDE_ON=false;   // 启动时由「预设里的 side」或「首次启动默认展开」决定（见底部启动链）
let SIDE_EXTRA=0, SIDE_MAX=false;
function sidePx(){
  const z=ZOOMV/100, dpr=window.devicePixelRatio||1;
  return Math.round(SIDE_W*z*dpr);
}
function updateSideBtn(){
  const b=$('#sideopen'); if(!b) return;
  b.textContent=T(SIDE_ON?'side_close':'side_open');
}
function syncSideHeight(){
  try{
    const z=parseFloat(document.documentElement.style.zoom)||1;
    const h=Math.max(240, Math.round(window.innerHeight/z))+'px';
    const mc=document.querySelector('.maincol'); if(mc) mc.style.height=h;
    const s=$('#side'); if(s) s.style.height=h;
  }catch(e){}
}
function applySideLayout(){
  const z=ZOOMV/100;
  let fit=1;
  if(SIDE_ON){
    const dpr=window.devicePixelRatio||1;
    const eCss=SIDE_MAX?0:(SIDE_EXTRA/(dpr||1));
    const W=window.innerWidth||1;
    const W0=Math.max(200, W-eCss);
    fit=W/(W0 + SIDE_W*z);
    if(!(fit>0.4)) fit=1;
    if(fit>1) fit=1;
  }
  FIT=fit;
  applyEffectiveZoom();
  try{ syncSticky(); }catch(e){}
  syncSideHeight();
}
async function refreshSideResize(){
  try{
    const r=await fetch('/api/side?on='+(SIDE_ON?1:0)+'&px='+sidePx());
    const d=await r.json();
    SIDE_EXTRA=Number(d.extra_px)||0; SIDE_MAX=!!d.maximized;
  }catch(e){}
  applySideLayout();
}
function pushSideUi(){
  try{
    const sf=$('#sideframe');
    if(sf && sf.contentWindow && sf.contentWindow.sideSetUi) sf.contentWindow.sideSetUi(ZOOMV, LANG);
  }catch(e){}
}
function applySide(){
  updateSideBtn();
  document.body.classList.toggle('side-off', !SIDE_ON);
  refreshSideResize();
  pushSideUi();
}
$('#sideopen').onclick=()=>{ SIDE_ON=!SIDE_ON; applySide(); };
(function(){ const sf=$('#sideframe'); if(sf) sf.addEventListener('load', pushSideUi); })();
$('#lang').onclick=()=>{
  LANG = LANG==='zh'?'en':'zh';
  localStorage.setItem('hd2lb_lang', LANG);
  applyI18n(); buildChips(); fillPlanets(); updateDBtn(); render(); randSync();
  pushUiState();
  paintVersion(VER);
};
applyI18n(); buildChips(); fillPlanets(); updateDBtn(); updateRegionBtn(); updatePlatBtn(); render();
/* ---------- 界面缩放（百分比，存 localStorage） ---------- */
const ZOOMS=[60,70,75,80,85,90,95,100,105,110,115,120,130,140,150,175,200];
let ZOOMV=100, FIT=1;
function pushUiState(){
  try{ fetch('/api/ui_state?zoom='+ZOOMV+'&lang='+LANG).catch(()=>{}); }catch(e){}
  pushSideUi();
}
function applyEffectiveZoom(){
  document.documentElement.style.zoom=((ZOOMV/100)*FIT);
}
function applyZoom(v, save){
  v=Math.round(Number(v)||100); if(v<60) v=60; if(v>200) v=200;
  ZOOMV=v;
  applyEffectiveZoom();
  const sel=$('#zoom');
  if(sel){
    if(!Array.prototype.some.call(sel.options,o=>Number(o.value)===v)){
      const o=document.createElement('option'); o.value=String(v); o.textContent=v+'%'; sel.appendChild(o);
    }
    sel.value=String(v);
  }
  if(save!==false){ try{ localStorage.setItem('hd2lb_zoom', String(v)); }catch(e){} }
  try{ syncSticky(); }catch(e){}
  if(save!==false){
    pushUiState();
    if(SIDE_ON) refreshSideResize(); else applySideLayout();
  }
}
/* 侧栏状态轮询（最大化/还原、窗口被移动/缩放后重新对齐） */
async function syncSideState(){
  if(LG.open) return;
  try{
    const d=await (await fetch('/api/ui_state?sync=1')).json();
    const e=Number(d.extra_px)||0, m=!!d.maximized;
    if(e!==SIDE_EXTRA || m!==SIDE_MAX){ SIDE_EXTRA=e; SIDE_MAX=m; applySideLayout(); }
  }catch(e){}
}
setInterval(()=>{ if(!document.hidden) syncSideState(); }, 700);
(function initZoom(){
  const sel=$('#zoom'); if(!sel) return;
  ZOOMS.forEach(v=>{ const o=document.createElement('option'); o.value=String(v); o.textContent=v+'%'; sel.appendChild(o); });
  sel.title=T('zoom_tip');
  applyZoom(localStorage.getItem('hd2lb_zoom')||100, false);
  sel.onchange=()=>applyZoom(sel.value);
})();
let VER=null;
function vnum(x){ const m=String(x==null?'':x).match(/\d+/); return m?Number(m[0]):0; }
function paintVersion(v){
  const a=document.getElementById('newver'), up=document.getElementById('upgrade');
  if(!a || !up) return;
  a.classList.remove('hot','bad');
  a.removeAttribute('href');
  a.onclick=null;
  if(!v || v.pending){ a.style.display='none'; return; }
  const cv=vnum(v.current), lv=vnum(v.latest);
  if(lv && lv>cv){
    a.className='newver hot';
    a.textContent=T('newver').replace('%s', lv);
    a.href=v.url || 'https://github.com/QLongYan/HD2LobbyBrowser/releases';
    a.target='_blank';
    a.title=T('upgrade_tip').replace('%s', lv);
    up.disabled=false; up.classList.add('hot');
  }else if(v.error){
    a.className='newver bad';
    a.textContent=T('check_failed');
    a.title=v.error;
    up.disabled=false; up.classList.remove('hot');   // 允许手动重试
  }else{
    a.className='newver';
    a.textContent=T('up_to_date');
    up.disabled=true; up.classList.remove('hot');
  }
  a.style.display='inline-block';
}
async function initVersion(retry){
  try{
    const v=await (await fetch('/api/version')).json();
    VER=v;
    paintVersion(v);
    if(v && v.pending && retry>0) setTimeout(()=>initVersion(retry-1), 1500);
  }catch(e){
    if(retry>0){ setTimeout(()=>initVersion(retry-1), 1500); return; }
    paintVersion({current:0,error:'offline'});
  }
}
initVersion(3);
fetch('/api/preset').then(r=>r.json()).catch(()=>({})).then(p=>{
  PRESET=(p && typeof p==='object') ? p : {};
  return Promise.all([
    fetch('/api/planets').then(r=>r.json()),
    fetch('/api/ui_state').then(r=>r.json()).catch(()=>({})),
  ]);
}).then(([d,uist])=>{
  planets=d.planets; fillPlanets(); updateDBtn();
  for(let i=1;i<=10;i++){ if(!DIFFCN[i]) DIFFCN[i]=d.diff[i]; }
  if(uist && uist.zoom){ applyZoom(uist.zoom, false); }   // 记住的界面大小（不随预设）
  const hasPreset=!!(PRESET && Object.keys(PRESET).length);
  if(hasPreset) applyPreset(PRESET);
  // 侧栏：预设里明确写了 side 就按预设；否则只有首次启动默认展开，之后默认收起
  if(!(hasPreset && typeof PRESET.side==='boolean')){
    SIDE_ON=!!(uist && uist.first);
  }
  applySide();
  pollPlanets(12);
  load();
});
</script></body></html>
"""


SIDE_PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title></title>
<style>
*{box-sizing:border-box}
html,body{margin:0;background:#1d2530;color:#e9eef6}
body{font-family:"Microsoft YaHei","Segoe UI",system-ui,sans-serif;font-size:13px}
html{scrollbar-color:#2f6fb5 #16202c;scrollbar-width:thin}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-track{background:#16202c}
::-webkit-scrollbar-thumb{background:#2f6fb5;border-radius:6px;border:2px solid #16202c}
::-webkit-scrollbar-thumb:hover{background:#4a9bea}
::-webkit-scrollbar-corner{background:#16202c}
html.embed,html.embed body{height:100%;overflow-y:auto}
html.embed .side{min-height:100%}
.side{display:flex;flex-direction:column;gap:8px;padding:8px 8px 16px;min-height:100vh}
.scard{background:#222c3a;border:1px solid #33404f;border-radius:10px;padding:10px 11px}
.sch{display:flex;align-items:center;gap:8px;margin-bottom:6px}
.sch>span:first-child{flex:1;font-size:13.5px;font-weight:700;color:#cfe0f2}
.supd{font-size:11px;color:#7f8ea1;white-space:nowrap}
.snote{font-size:11px;color:#8496ab;line-height:1.5;margin-bottom:8px}
.snote.qtip{color:#d3e3f4;font-size:11.5px;font-weight:500}
/* 侧栏大按钮：亮蓝 / 亮黄，和主界面主按钮同款配色，整行宽 */
.sbtn-big{display:flex;align-items:center;justify-content:center;gap:5px;width:100%;min-height:34px;
  padding:7px 14px;font-size:13px;line-height:1.2;font-weight:800;border-radius:9px;cursor:pointer;
  font-family:inherit;color:#fff;background:linear-gradient(180deg,#3d86d6,#2f6fb5);
  border:1px solid #7db4ea;box-shadow:0 0 0 1px rgba(125,180,234,.35),0 3px 10px rgba(30,90,160,.35);
  transition:background .12s,border-color .12s,transform .08s}
.sbtn-big:hover{background:linear-gradient(180deg,#4c97e6,#3579c2);border-color:#a8d2f5}
.sbtn-big:active{transform:translateY(1px)}
.sbtn-big:disabled{opacity:.55;cursor:default;transform:none}
.sbtn-big.on{background:linear-gradient(180deg,#43a56f,#2f8253);border-color:#93e2b4;color:#fff;
  box-shadow:0 0 0 1px rgba(147,226,180,.4),0 3px 10px rgba(30,120,70,.35)}
.sbtn-big.on:hover{background:linear-gradient(180deg,#4db67c,#38935f);border-color:#b8f2d0}
.sbtn-big.on::before{content:"\2713";font-size:12px;line-height:1;font-weight:900}
/* 高级侧栏顶部：快捷功能卡片（两个按钮等宽纵向排列） */
.advbar{display:flex;flex-direction:column;gap:8px}
.advbar .sch{margin-bottom:0}
.advbtns{display:flex;flex-direction:column;gap:8px}
.advbtns .sbtn-big{min-height:38px;font-size:13.5px;letter-spacing:.4px}
.sbtn-yel{color:#1a1a1a;background:linear-gradient(180deg,#e8c55c,#c8a13a);border-color:#f4dc92;
  box-shadow:0 0 0 1px rgba(244,220,146,.45),0 3px 10px rgba(160,120,30,.35)}
.sbtn-yel:hover{background:linear-gradient(180deg,#f2d271,#d6af47);border-color:#fff0b8}
.sbchip{display:inline-block;padding:1px 7px;border-radius:9px;font-size:11px;background:#2a3546;color:#b6cbe2;cursor:default;line-height:1.55}
.sbchip.var{background:#3a2a44;color:#e2c4f5;border:1px solid rgba(210,160,240,.35)}
.sbchip.aug{background:#3a3118;color:#f4dc92;border:1px solid rgba(244,220,146,.35)}
.sbchip.dss{background:#1f3347;color:#a9d4ff;border:1px solid rgba(120,180,240,.35)}
.sbchip.mod{background:#1c3a44;color:#9fe6f5;border:1px solid rgba(120,220,240,.35)}
.sbchip.buff{background:#23402f;color:#a6e6b6}
.sbchip.hazard{background:#4a2a1c;color:#ffc2a2;border:1px solid rgba(255,150,110,.4)}
.sbgrp{display:flex;gap:5px;align-items:flex-start;margin-top:4px}
.sblab{flex:none;min-width:46px;font-size:10.5px;font-weight:700;color:#8496ab;line-height:18px}
.sbc{flex:1;min-width:0;display:flex;flex-wrap:wrap;gap:4px}
.sbi{background:#1a2330;border:1px solid #2c3a4c;border-radius:8px;padding:6px 8px;margin-bottom:6px}
.sbn{font-size:12.5px;font-weight:700;color:#e9eef6;display:flex;gap:6px;align-items:baseline}
.sbn>span:first-child{flex:1;min-width:0;white-space:normal;overflow-wrap:anywhere;line-height:1.35}
.sbn .sbp{margin-left:auto;font-weight:600;color:#8fb3d9;font-size:11.5px;white-space:nowrap;flex:none}
.sbs{font-size:11px;color:#8fa3ba;margin-top:2px;line-height:1.4}
.sbnone{font-size:11px;color:#7f8ea1;margin-top:4px}
.fttl{font-size:12px;font-weight:700;color:#f0d68a;margin:6px 0 4px;letter-spacing:.4px}
/* 查询模块 */
.qsec{margin-top:7px}
.qlab{font-size:11.5px;font-weight:700;color:#9fb3c8;margin-bottom:3px;display:flex;gap:6px;align-items:center}
.qlab .qcnt{font-weight:600;color:#7db4ea;font-size:11px}
.qchips{display:flex;flex-wrap:wrap;gap:4px}
.qchip{padding:3px 9px;font-size:12px;line-height:1.5;border-radius:9px;background:#2a3442;border:1px solid #435166;color:#cfd9e6;cursor:pointer;user-select:none}
.qchip:hover{border-color:#6d839f;color:#fff}
.qchip.on{background:#2f6fb5;border-color:#7db4ea;color:#fff;font-weight:700}
.qpick{width:100%;display:flex;align-items:center;gap:6px;padding:5px 9px;font-size:12px;border-radius:8px;background:#1a2330;border:1px solid #3a4759;color:#cfd9e6;cursor:pointer;font-family:inherit;text-align:left}
.qpick:hover{border-color:#6d839f;color:#fff}
.qpick .qpn{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.qpick .qpar{flex:none;font-size:10.5px;color:#8fa3ba}
.qpanel{display:none;margin-top:4px;background:#1a2330;border:1px solid #33404f;border-radius:8px;padding:6px}
.qpanel.open{display:block}
.qsearch{width:100%;margin-bottom:4px;padding:4px 7px;font-size:12px;border-radius:6px;background:#121a24;border:1px solid #3a4759;color:#dceafd;outline:none;font-family:inherit}
.qsearch:focus{border-color:#7db4ea}
.qlist{max-height:170px;overflow-y:auto;display:flex;flex-direction:column;gap:2px}
.qitem{display:flex;align-items:center;gap:6px;padding:3px 5px;border-radius:6px;font-size:12px;color:#cfd9e6;cursor:pointer;user-select:none}
.qitem:hover{background:#243247}
.qitem.on{background:#24415f;color:#fff;font-weight:700}
.qitem input{margin:0;accent-color:#3d86d6}
.qempty{font-size:11.5px;color:#8496ab;padding:4px}
.qfoot{display:flex;gap:6px;margin-top:9px;align-items:center}
.qfoot .sbtn-big{flex:1}
.qclr{flex:none;padding:6px 10px;font-size:12px;border-radius:8px;background:#2a3442;border:1px solid #435166;color:#cfd9e6;cursor:pointer;font-family:inherit}
.qclr:hover{border-color:#6d839f;color:#fff}
.qres{margin-top:8px}
.qsum{font-size:11.5px;color:#9fb3c8;line-height:1.5;margin-bottom:4px}
.qnote{font-size:11px;color:#7f8ea1;line-height:1.45;margin-top:5px}
.qcard{background:#1a2330;border:1px solid #2c3a4c;border-radius:8px;padding:6px 8px;margin-bottom:6px}
.qname{font-size:12.5px;font-weight:700;color:#e9eef6;display:flex;gap:6px;align-items:baseline;flex-wrap:wrap}
.qname .qsec{color:#8fb3d9;font-size:11.5px;font-weight:600}
.qname .qpl{margin-left:auto;color:#8fb3d9;font-size:11px;font-weight:600;white-space:nowrap}
.qmeta{font-size:11px;color:#8fa3ba;margin-top:3px;line-height:1.5}
.qmeta .sbchip{margin-right:3px}
#tipbox{display:none;position:fixed;z-index:200;max-width:300px;background:#1b2430;border:1px solid #3d4b5e;
  border-radius:10px;padding:9px 13px;font-size:12.5px;line-height:1.6;color:#dbe4f0;
  box-shadow:0 10px 28px rgba(0,0,0,.6);white-space:normal;pointer-events:none}
</style></head>
<body>
<div class="side">
  <div class="scard advbar">
    <div class="sch"><span data-i18n="adv_title">快捷功能</span></div>
    <div class="advbtns">
      <button id="adv-memopt" class="sbtn-big" data-i18n="memopt_btn" data-tipkey="memopt_tip">内存优化</button>
      <button id="adv-attach" class="sbtn-big" data-i18n="attach_game" data-tipkey="attach_tip">依附游戏自动启动</button>
    </div>
  </div>
  <div class="scard">
    <div class="sch"><span data-i18n="query_title">查询星球</span></div>
    <div class="snote qtip" data-i18n="query_tip">帮房主快速找到想玩的关卡：选定条件后查询，找出对应星球与星区，去那颗星球建房间即可。</div>
    <div class="qsec"><div class="qlab"><span data-i18n="query_front">战线</span></div><div class="qchips" id="q-fronts"></div></div>
    <div class="qsec"><div class="qlab"><span data-i18n="query_mission">任务</span><span class="qcnt" id="q-mission-c"></span></div>
      <button class="qpick" id="q-mission-btn"><span class="qpn" id="q-mission-n"></span><span class="qpar">▾</span></button>
      <div class="qpanel" id="q-mission-p"><input class="qsearch" id="q-mission-s" data-i18n-ph="query_search" placeholder="搜索…" autocomplete="off"><div class="qlist" id="q-mission-l"></div></div></div>
    <div class="qsec"><div class="qlab"><span data-i18n="query_variant">变种</span><span class="qcnt" id="q-variant-c"></span></div>
      <button class="qpick" id="q-variant-btn"><span class="qpn" id="q-variant-n"></span><span class="qpar">▾</span></button>
      <div class="qpanel" id="q-variant-p"><input class="qsearch" id="q-variant-s" data-i18n-ph="query_search" placeholder="搜索…" autocomplete="off"><div class="qlist" id="q-variant-l"></div></div></div>
    <div class="qsec"><div class="qlab"><span data-i18n="query_diff">难度</span><span class="qcnt" id="q-diff-c"></span></div>
      <button class="qpick" id="q-diff-btn"><span class="qpn" id="q-diff-n"></span><span class="qpar">▾</span></button>
      <div class="qpanel" id="q-diff-p"><div class="qlist" id="q-diff-l"></div></div></div>
    <div class="qfoot"><button id="q-go" class="sbtn-big sbtn-yel" data-i18n="query_go">查询</button>
      <button id="q-clear" class="qclr" data-i18n="query_clear">清空</button></div>
    <div class="qres" id="q-res"></div>
  </div>
  <div class="scard">
    <div class="sch"><span data-i18n="sec_planet">星球状态</span><span class="supd" id="planet-upd"></span></div>
    <div class="snote" data-i18n="planet_tip">统计三线各自游玩人数前 4 的星球（最多 12 颗）；列出变种、增益、额外战备与行动变量（天气如极暑、地震、武器试验：轨道裁纸秀等）；同一星区、效果相同的星球合并显示。每 10 分钟自动刷新一次。行动限制条件为行动级随机词条，公开接口不提供，需在游戏内查看。</div>
    <button id="btn-planet" class="sbtn-big" data-i18n="refresh">刷新</button>
    <div class="sbs" id="planet-combat" style="margin-top:6px"></div>
    <div id="planet-body" style="margin-top:6px"></div>
  </div>
</div>
<div id="tipbox"></div>
<script>
window.I18N=__I18N__;
const $=s=>document.querySelector(s);
let LANG=__LANG__, ZOOM=__ZOOM__, EMBED=__EMBED__;
if(EMBED) document.documentElement.classList.add('embed');
else document.documentElement.style.zoom = (ZOOM/100);
const T=k=>(I18N[LANG]&&I18N[LANG][k])||I18N.zh[k]||k;
function esc(t){ return String(t).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function fmt(n){ return (n||0).toLocaleString(); }
function applyI18n(){
  document.querySelectorAll('[data-i18n]').forEach(el=>{ el.textContent=T(el.dataset.i18n); });
  document.querySelectorAll('[data-i18n-ph]').forEach(el=>{ el.placeholder=T(el.dataset.i18nPh); });
  document.documentElement.lang = LANG==='zh'?'zh-CN':'en';
}
/* 通用悬停提示（深色圆角卡片；data-tipkey / data-tip / title 都走这个） */
const TIPBOX=$('#tipbox'); let tipEl=null;
function hideTip(){ if(tipEl){ tipEl=null; TIPBOX.style.display='none'; } }
function tipText(el){
  if(el.hasAttribute('data-tipkey')) return T(el.getAttribute('data-tipkey'));
  if(el.hasAttribute('data-tip')) return el.getAttribute('data-tip');
  const t=el.getAttribute('title');
  if(t){ el.removeAttribute('title'); el.setAttribute('data-tip', t); return t; }
  return '';
}
document.addEventListener('mouseover',e=>{
  const el=e.target && e.target.closest ? e.target.closest('[data-tipkey],[data-tip],[title]') : null;
  if(!el || el===tipEl) return;
  const txt=tipText(el); if(!txt) return;
  tipEl=el; TIPBOX.textContent=txt; TIPBOX.style.display='block';
  const r=el.getBoundingClientRect(), tw=TIPBOX.offsetWidth, th=TIPBOX.offsetHeight;
  let x=r.left+r.width/2-tw/2;
  x=Math.max(8, Math.min(x, window.innerWidth-tw-8));
  let y=r.bottom+8;
  if(y+th>window.innerHeight-8) y=Math.max(8, r.top-th-8);
  TIPBOX.style.left=Math.round(x)+'px'; TIPBOX.style.top=Math.round(y)+'px';
});
document.addEventListener('mouseout',e=>{ if(tipEl && (!e.relatedTarget || !tipEl.contains(e.relatedTarget))) hideTip(); });
document.addEventListener('click',hideTip,true);
document.addEventListener('scroll',hideTip,true);
/* ---------- 星球状态（打开时取一次；每 10 分钟自动刷新；手动点「刷新」强制刷新） ---------- */
let PLANET_STATE=null, PS_BUSY=false;
function chip(e, cls){
  const useZh=(LANG==='zh');
  const desc=useZh?(e.desc_zh||e.desc||''):(e.desc||e.desc_zh||'');
  const name=useZh?(e.zh||e.en):(e.en||e.zh);
  return '<span class="sbchip '+cls+'"'+(desc?' data-tip="'+esc(desc)+'"':'')+'>'+esc(name)+'</span>';
}
function chipClass(e){
  if(e.kind==='hazard') return 'hazard';
  if(e.kind==='dss') return 'dss';
  return 'mod';
}
function grp(label, html){
  if(!html) return '';
  return '<div class="sbgrp"><span class="sblab">'+esc(label)+'</span><div class="sbc">'+html+'</div></div>';
}
function hhmm(ts){
  try{
    const d=new Date((Number(ts)||0)*1000);
    if(isNaN(d.getTime())||!ts) return '';
    return String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0');
  }catch(e){ return ''; }
}
function paintPlanetState(d){
  const box=$('#planet-body'); if(!box) return;
  const upd=$('#planet-upd');
  if(upd) upd.textContent=(d && d.updated)?T('planet_updated').replace('{t}', hhmm(d.updated)):'';
  const cbox=$('#planet-combat');
  if(cbox){
    const n=(d && d.combat)?Object.keys(d.combat).length:0;
    cbox.textContent=n?T('planet_combat_n').replace('{n}', n):'';
  }
  if(!d || !d.ok || !d.has_war){ box.innerHTML='<div class="sbnone">'+esc(T('planet_no_data'))+'</div>'; return; }
  const useZh=(LANG==='zh');
  let h='';
  (d.dss||[]).forEach(s=>{
    const nm=useZh?(s.name||s.zh):(s.zh||s.name);
    h+='<div class="sbi"><div class="sbn"><span>'+esc(T('planet_dss'))+' · '+esc(nm)+'</span></div>';
    if((s.effects||[]).length) h+='<div class="sbc" style="margin-top:4px">'+s.effects.map(e=>chip(e, chipClass(e))).join('')+'</div>';
    h+='</div>';
  });
  (d.fronts||[]).forEach(f=>{
    const fkey=f.key==='Terminids'?'f_term':(f.key==='Automatons'?'f_auto':'f_illu');
    h+='<div class="frow"><div class="fttl">'+esc(T(fkey))+'</div>';
    if(!(f.groups||[]).length){ h+='<div class="sbnone">—</div></div>'; return; }
    f.groups.forEach(g=>{
      const names=(g.planets||[]).map(p=>useZh?(p.zh||p.name):p.name).join('、');
      const sec=useZh?(g.sector_zh||g.sector):g.sector;
      h+='<div class="sbi"><div class="sbn"><span>'+esc(names)+'</span><span class="sbp">'+esc(T('planet_people').replace('{n}',fmt(g.players||0)))+'</span></div>';
      h+='<div class="sbs">'+esc(sec)+(g.merged>1?' · '+esc(T('planet_merged').replace('{n}',g.merged)):'')+'</div>';
      h+=grp(T('planet_group_var'), (g.variants||[]).map(e=>chip(e,'var')).join(''));
      h+=grp(T('planet_group_buff'), (g.buffs||[]).map(e=>chip(e,'buff')).join(''));
      h+=grp(T('planet_group_aug'), (g.augs||[]).map(e=>chip(e,'aug')).join(''));
      h+=grp(T('planet_group_mod'), (g.mods||[]).map(e=>chip(e, chipClass(e))).join(''));
      h+='</div>';
    });
    h+='</div>';
  });
  box.innerHTML=h;
}
async function loadPlanetState(force){
  if(force){ if(PS_BUSY) return; PS_BUSY=true; }
  const btn=$('#btn-planet');
  if(force && btn){ btn.disabled=true; btn.textContent=T('refreshing'); }
  try{
    const d=await (await fetch('/api/planet_state'+(force?'?force=1':''))).json();
    PLANET_STATE=d; paintPlanetState(d);
  }catch(e){ if(!PLANET_STATE) paintPlanetState(null); }
  if(force && btn){ btn.disabled=false; btn.textContent=T('refresh'); }
  if(force) PS_BUSY=false;
}
$('#btn-planet').onclick=()=>loadPlanetState(true);
/* ---------- 查询星球 ---------- */
let QOPT=null, LAST_QUERY=null, QPOLL=null;
const QSEL={fronts:new Set(), missions:new Set(), variants:new Set(), diffs:new Set()};
try{
  const q=JSON.parse(localStorage.getItem('hd2lb_query')||'{}');
  ['fronts','missions','variants','diffs'].forEach(k=>{ (q[k]||[]).forEach(x=>QSEL[k].add(x)); });
}catch(e){}
function saveQuerySel(){
  try{ localStorage.setItem('hd2lb_query', JSON.stringify({
    fronts:[...QSEL.fronts], missions:[...QSEL.missions],
    variants:[...QSEL.variants], diffs:[...QSEL.diffs] })); }catch(e){}
}
function optLabel(o, k){ return LANG==='zh'?(o.zh||o.en):(o.en||o.zh); }
function paintFronts(){
  const box=$('#q-fronts'); if(!box) return;
  const list=(QOPT&&QOPT.fronts)||[];
  box.innerHTML='';
  list.forEach(o=>{
    const el=document.createElement('span');
    el.className='qchip'+(QSEL.fronts.has(o.k)?' on':'');
    el.textContent=optLabel(o);
    el.onclick=()=>{ if(QSEL.fronts.has(o.k)) QSEL.fronts.delete(o.k); else QSEL.fronts.add(o.k); saveQuerySel(); paintFronts(); };
    box.appendChild(el);
  });
}
function pickLabel(kind, key){
  if(kind==='mission') return key;
  if(QOPT){
    const list=kind==='variant'?(QOPT.variants||[]):(QOPT.diffs||[]);
    const hit=list.find(o=>String(o.k)===String(key));
    if(hit) return optLabel(hit);
  }
  return key;
}
function paintPickBtn(kind){
  const key={mission:'missions', variant:'variants', diff:'diffs'}[kind];
  const n=$('#q-'+kind+'-n'), c=$('#q-'+kind+'-c');
  const sel=QSEL[key];
  if(n){
    if(!sel.size) n.textContent=T('query_pick');
    else if(sel.size===1){ n.textContent=pickLabel(kind, [...sel][0]); }
    else n.textContent=T('query_selected').replace('{n}', sel.size);
  }
  if(c) c.textContent=sel.size?('· '+sel.size):'';
}
function paintPickList(kind){
  const key={mission:'missions', variant:'variants', diff:'diffs'}[kind];
  const box=$('#q-'+kind+'-l'); if(!box) return;
  const sel=QSEL[key];
  let list=[];
  if(QOPT){
    if(kind==='mission'){
      const q=(($('#q-mission-s')&&$('#q-mission-s').value)||'').trim().toLowerCase();
      list=(QOPT.missions||[]).filter(o=>!q || (o.zh||'').toLowerCase().indexOf(q)>=0 || (o.en||'').toLowerCase().indexOf(q)>=0)
        .map(o=>({k:o.zh, label:optLabel(o)}));
    } else if(kind==='variant'){
      const q=(($('#q-variant-s')&&$('#q-variant-s').value)||'').trim().toLowerCase();
      list=(QOPT.variants||[]).filter(o=>!q || optLabel(o).toLowerCase().indexOf(q)>=0 || String(o.zh||'').toLowerCase().indexOf(q)>=0 || String(o.en||'').toLowerCase().indexOf(q)>=0)
        .map(o=>({k:o.k, label:optLabel(o)}));
    } else {
      list=(QOPT.diffs||[]).map(o=>({k:String(o.k), label:optLabel(o)}));
    }
  }
  box.innerHTML='';
  if(!list.length){ const e=document.createElement('div'); e.className='qempty'; e.textContent=T('query_empty'); box.appendChild(e); return; }
  list.forEach(o=>{
    const el=document.createElement('label');
    el.className='qitem'+(sel.has(o.k)?' on':'');
    const cb=document.createElement('input'); cb.type='checkbox'; cb.checked=sel.has(o.k);
    cb.onchange=()=>{ if(cb.checked) sel.add(o.k); else sel.delete(o.k); el.classList.toggle('on', cb.checked); saveQuerySel(); paintPickBtn(kind); };
    const nm=document.createElement('span'); nm.textContent=o.label;
    el.appendChild(cb); el.appendChild(nm);
    box.appendChild(el);
  });
}
function togglePick(kind){
  const p=$('#q-'+kind+'-p'); if(!p) return;
  const open=p.classList.toggle('open');
  ['mission','variant','diff'].forEach(k=>{ if(k!==kind){ const q=$('#q-'+k+'-p'); if(q) q.classList.remove('open'); } });
  if(open){
    if(!QOPT){ loadQueryOptions().then(()=>paintPickList(kind)); }
    else paintPickList(kind);
    const s=$('#q-'+kind+'-s'); if(s) s.focus();
  }
}
function paintQuerySel(){
  paintFronts();
  ['mission','variant','diff'].forEach(k=>{ paintPickBtn(k); const p=$('#q-'+k+'-p'); if(p&&p.classList.contains('open')) paintPickList(k); });
  const b=$('#q-go'); if(b) b.textContent=T('query_go');
}
$('#q-mission-btn').onclick=()=>togglePick('mission');
$('#q-variant-btn').onclick=()=>togglePick('variant');
$('#q-diff-btn').onclick=()=>togglePick('diff');
$('#q-mission-s').oninput=()=>paintPickList('mission');
$('#q-variant-s').oninput=()=>paintPickList('variant');
async function loadQueryOptions(){
  try{ QOPT=await (await fetch('/api/query_options')).json(); }catch(e){ QOPT=null; }
  paintQuerySel();
}
function qErrText(code){
  if(code==='busy') return T('query_busy');
  if(code==='no_steam') return T('query_no_steam');
  if(code==='empty') return T('query_need');
  if(code==='canceled') return T('query_canceled');
  return T('query_fail');
}
function paintQuery(d){
  LAST_QUERY=d;
  const box=$('#q-res'); if(!box) return;
  if(!d || (!d.running && !d.finished)){ box.innerHTML=''; return; }
  if(d.running){
    let txt=T('query_wait');
    if(d.phase==='list') txt=T('query_running').replace('{a}', d.scanned||0).replace('{b}', d.total||0);
    else if(d.phase==='details') txt=T('query_details');
    box.innerHTML='<div class="qsum">'+esc(txt)+'</div>';
    return;
  }
  if(d.error){ box.innerHTML='<div class="qsum" style="color:#ffb4a2">'+esc(qErrText(d.error))+'</div>'; return; }
  const res=d.results||[];
  const p=d.params||{};
  const scanned=!!((p.missions&&p.missions.length)||(p.diffs&&p.diffs.length));
  let h='';
  if(!res.length){
    h+='<div class="qsum">'+esc(T(scanned?'query_none':'query_none_war'))+'</div>';
  } else {
    h+='<div class="qsum">'+esc(scanned?T('query_done').replace('{n}', d.total||0).replace('{m}', res.length)
                                        :T('query_done_war').replace('{m}', res.length))+'</div>';
    res.forEach(r=>{
      const pn=LANG==='zh'?(r.zh||r.name):r.name;
      const sn=LANG==='zh'?(r.sector_zh||r.sector):r.sector;
      const fk=r.faction==='Terminids'?T('f_term'):(r.faction==='Automatons'?T('f_auto'):(r.faction==='Illuminate'?T('f_illu'):''));
      h+='<div class="qcard"><div class="qname"><span>'+esc(pn)+'</span><span class="qsec">'+esc(sn)+'</span>'+(r.count?'<span class="qpl">'+esc(T('query_rooms').replace('{n}', r.count))+'</span>':'')+'</div>';
      const meta=[];
      if(fk) meta.push(fk);
      if(r.players) meta.push(T('query_players').replace('{n}', fmt(r.players)));
      if((r.variants||[]).length) meta.push((r.variants||[]).map(v=>'<span class="sbchip var">'+esc(v)+'</span>').join(''));
      if((r.missions||[]).length) meta.push((r.missions||[]).map(m=>'<span class="sbchip aug">'+esc(m)+'</span>').join(''));
      if((r.diffs||[]).length) meta.push('<span class="sbchip dss">'+esc(r.diffs.map(x=>'N'+x).join(' / '))+'</span>');
      if(meta.length) h+='<div class="qmeta">'+meta.join(' · ')+'</div>';
      h+='</div>';
    });
  }
  if(scanned) h+='<div class="qnote">'+esc(T('query_scan_note'))+'</div>';
  box.innerHTML=h;
}
async function runQuery(){
  if(!QOPT) await loadQueryOptions();
  const body={fronts:[...QSEL.fronts], missions:[...QSEL.missions], variants:[...QSEL.variants], diffs:[...QSEL.diffs]};
  if(!body.fronts.length && !body.missions.length && !body.variants.length && !body.diffs.length){
    const box=$('#q-res'); if(box) box.innerHTML='<div class="qsum">'+esc(T('query_need'))+'</div>';
    return;
  }
  const btn=$('#q-go'); if(btn) btn.disabled=true;
  const box=$('#q-res'); if(box) box.innerHTML='<div class="qsum">'+esc(T('query_wait'))+'</div>';
  try{
    const d=await (await fetch('/api/planet_query',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
    if(!d || !d.ok){ if(btn) btn.disabled=false; if(box) box.innerHTML='<div class="qsum" style="color:#ffb4a2">'+esc(qErrText(d&&d.error))+'</div>'; return; }
    pollQuery();
  }catch(e){ if(btn) btn.disabled=false; if(box) box.innerHTML='<div class="qsum" style="color:#ffb4a2">'+esc(T('query_fail'))+'</div>'; }
}
function pollQuery(){
  clearTimeout(QPOLL);
  fetch('/api/planet_query').then(r=>r.json()).then(d=>{
    paintQuery(d);
    const btn=$('#q-go');
    if(d.running){ QPOLL=setTimeout(pollQuery, 600); }
    else if(btn) btn.disabled=false;
  }).catch(()=>{ QPOLL=setTimeout(pollQuery, 1200); });
}
$('#q-go').onclick=runQuery;
$('#q-clear').onclick=()=>{
  ['fronts','missions','variants','diffs'].forEach(k=>QSEL[k].clear());
  saveQuerySel(); paintQuerySel();
  const box=$('#q-res'); if(box) box.innerHTML='';
  clearTimeout(QPOLL);
};
/* 跟随主窗口：缩放 / 语言（由主页面直接调用 sideSetUi，不再每 0.7 秒轮询） */
window.sideSetUi=function(zoom, lang){
  if(lang && lang!==LANG){ LANG=lang; applyI18n(); if(PLANET_STATE) paintPlanetState(PLANET_STATE); paintQuerySel(); paintQuery(LAST_QUERY); }
  const z=Number(zoom)||100;
  if(z!==ZOOM){ ZOOM=z; if(!EMBED){ document.documentElement.style.zoom=(z/100); hideTip(); } }
};
$('#adv-memopt').onclick=()=>{
  try{ if(window.parent && window.parent.openMemopt) window.parent.openMemopt(); }catch(e){}
};
function paintAttach(on){
  const b=$('#adv-attach'); if(!b) return;
  b.classList.toggle('on', !!on);
  b.setAttribute('aria-pressed', on?'true':'false');
}
window.sideSyncAttach=async function(){
  try{
    const d=await (await fetch('/api/attach')).json();
    paintAttach(!!d.on);
  }catch(e){}
};
async function initAttach(){
  try{
    const d=await (await fetch('/api/attach')).json();
    paintAttach(!!d.on);
  }catch(e){}
}
$('#adv-attach').onclick=async()=>{
  const b=$('#adv-attach'); if(!b || b.dataset.busy) return;
  const wasOn=b.classList.contains('on');
  const on=!wasOn;
  b.dataset.busy='1';
  try{
    const d=await (await fetch('/api/attach?on='+(on?1:0))).json();
    if(!d.ok){
      paintAttach(wasOn);
      try{ if(window.parent && window.parent.openAttachHelp) window.parent.openAttachHelp(d.cmd||''); }catch(e){}
      return;
    }
    paintAttach(!!d.on);
  }catch(e){
    paintAttach(wasOn);
  }finally{
    delete b.dataset.busy;
  }
};
initAttach();
applyI18n(); loadQueryOptions(); paintQuerySel();
loadPlanetState(false);
fetch('/api/planet_query').then(r=>r.json()).then(paintQuery).catch(()=>{});
fetch('/api/ui_state').then(r=>r.json()).then(d=>window.sideSetUi(d.zoom, d.lang)).catch(()=>{});
setInterval(()=>{ if(!document.hidden) loadPlanetState(false); }, 600000);
</script>
</body></html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        u = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
        except Exception:
            body = b""
        if u.path == "/api/launch_game":
            return self._send(200, json.dumps(start_launch_game(), ensure_ascii=False))
        if u.path == "/api/launch_cancel":
            return self._send(200, json.dumps(cancel_launch(), ensure_ascii=False))
        if u.path == "/api/memopt":
            started = start_memopt_run()
            d = memopt_snapshot()
            d["started"] = bool(started)
            if not started:
                d["error"] = d.get("error") or "busy"
            return self._send(200, json.dumps(d, ensure_ascii=False))
        if u.path == "/api/preset":
            try:
                data = json.loads(body.decode("utf-8") or "{}")
                if not isinstance(data, dict):
                    raise ValueError("bad preset")
                ok = preset_save(data)
            except Exception:
                ok = False
            return self._send(200, json.dumps({"ok": ok}, ensure_ascii=False))
        if u.path == "/api/presets":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
                act = str(req.get("action") or "")
                name = str(req.get("name") or "").strip()[:16]
                d = presets_load()
                items = d.get("items") or []
                if act == "save":
                    data = req.get("data")
                    if not name:
                        return self._send(200, json.dumps(
                            {"ok": False, "error": "noname", "active": d.get("active") or "",
                             "items": presets_info(d)["items"]}, ensure_ascii=False))
                    if not isinstance(data, dict):
                        raise ValueError("bad data")
                    hit = next((it for it in items if it.get("name") == name), None)
                    if hit is None:
                        if len(items) >= PRESET_MAX:
                            return self._send(200, json.dumps(
                                {"ok": False, "error": "full", "active": d.get("active") or "",
                                 "items": presets_info(d)["items"]}, ensure_ascii=False))
                        items.append({"name": name, "data": data})
                    else:
                        hit["data"] = data
                    d["active"] = name
                    d["items"] = items
                    ok = presets_save(d)
                    if ok:
                        preset_save(data)
                    out = presets_info(d)
                    out["ok"] = ok
                    return self._send(200, json.dumps(out, ensure_ascii=False))
                if act == "delete":
                    d["items"] = [it for it in items if it.get("name") != name]
                    out_data = None
                    if d.get("active") == name:
                        if d["items"]:
                            d["active"] = d["items"][0]["name"]
                            out_data = d["items"][0].get("data") or {}
                        else:
                            d["active"] = ""
                            out_data = {}
                        preset_save(out_data)
                    ok = presets_save(d)
                    out = presets_info(d)
                    out["ok"] = ok
                    if out_data is not None:
                        out["data"] = out_data
                    return self._send(200, json.dumps(out, ensure_ascii=False))
                if act == "activate":
                    hit = next((it for it in items if it.get("name") == name), None)
                    if hit is None:
                        out = presets_info(d)
                        out.update({"ok": False, "error": "notfound"})
                        return self._send(200, json.dumps(out, ensure_ascii=False))
                    d["active"] = name
                    ok = presets_save(d)
                    if ok:
                        preset_save(hit.get("data") or {})
                    out = presets_info(d)
                    out["ok"] = ok
                    out["data"] = hit.get("data") or {}
                    return self._send(200, json.dumps(out, ensure_ascii=False))
                return self._send(200, json.dumps({"ok": False, "error": "bad action"}, ensure_ascii=False))
            except Exception as exc:
                return self._send(200, json.dumps(
                    {"ok": False, "error": str(exc)[:80]}, ensure_ascii=False))
        if u.path == "/api/firstrun":
            try:
                with open(os.path.join(HERE, FIRST_RUN_FILE), "w", encoding="utf-8") as fh:
                    fh.write("1")
            except Exception:
                pass
            return self._send(200, json.dumps({"ok": True}, ensure_ascii=False))
        if u.path == "/api/follows":
            # tag=1..9 关注到该标签；on=0 取消关注
            try:
                data = json.loads(body.decode("utf-8") or "{}")
                hid = str(data.get("id") or "").strip()
                if not _follow_ok(hid):
                    raise ValueError("bad id")
                d = follow_load()
                if "on" in data and int(data.get("on") or 0) == 0:
                    d["ids"].pop(hid, None)          # 明确取消关注
                else:
                    tag = int(data.get("tag") or 0)
                    if not (1 <= tag <= 9):
                        raise ValueError("bad tag")
                    d["ids"][hid] = tag - 1
                ok = follow_save(d)
                return self._send(200, json.dumps(
                    {"ok": ok, "tags": d["tags"], "ids": d["ids"]}, ensure_ascii=False))
            except Exception as exc:
                return self._send(200, json.dumps(
                    {"ok": False, "error": str(exc)[:80]}, ensure_ascii=False))
        if u.path == "/api/tags":
            # slot=1..9，name 为空表示删除该标签（连同其中的关注）
            try:
                data = json.loads(body.decode("utf-8") or "{}")
                slot = int(data.get("slot") or 0)
                if not (1 <= slot <= 9):
                    raise ValueError("bad slot")
                name = str(data.get("name") or "").strip()[:20]
                d = follow_load()
                d["tags"][slot - 1] = name
                if not name:
                    d["ids"] = {k: v for k, v in d["ids"].items() if v != slot - 1}
                ok = follow_save(d)
                return self._send(200, json.dumps(
                    {"ok": ok, "tags": d["tags"], "ids": d["ids"]}, ensure_ascii=False))
            except Exception as exc:
                return self._send(200, json.dumps(
                    {"ok": False, "error": str(exc)[:80]}, ensure_ascii=False))
        if u.path == "/api/mission_name":
            # 给未识别的任务哈希起名；写 mission_names_custom.json，升级不覆盖
            try:
                data = json.loads(body.decode("utf-8") or "{}")
                if not isinstance(data, dict):
                    raise ValueError("bad body")
                h = str(data.get("hash") or "").lower()
                zh = data.get("zh") or ""
                en = data.get("en") or ""
                ok = mission_custom_save(h, zh, en)
                return self._send(200, json.dumps(
                    {"ok": ok, "hash": h,
                     "zh": MISSION_HASH.get(h, "") if ok else "",
                     "en": MISSION_HASH_EN.get(h, "") if ok else ""},
                    ensure_ascii=False))
            except Exception as exc:
                return self._send(200, json.dumps(
                    {"ok": False, "error": str(exc)[:80]}, ensure_ascii=False))
        if u.path == "/api/planet_query":
            # 侧栏「查询」：按 战线 / 任务 / 变种 / 难度 扫战况，返回满足条件的星球
            try:
                req = json.loads(body.decode("utf-8") or "{}")
                if not isinstance(req, dict):
                    raise ValueError("bad body")
                if SWITCHING or SCAN_CANCEL.is_set() or QUERY.get("running"):
                    return self._send(200, json.dumps(
                        {"ok": False, "error": "busy"}, ensure_ascii=False))
                params = {
                    "fronts": [str(x) for x in (req.get("fronts") or []) if str(x)][:4],
                    "missions": [str(x) for x in (req.get("missions") or []) if str(x)][:200],
                    "variants": [str(x) for x in (req.get("variants") or []) if str(x)][:64],
                    "diffs": sorted({int(x) for x in (req.get("diffs") or [])
                                     if str(x).isdigit() and 1 <= int(x) <= 10}),
                }
                if not (params["fronts"] or params["missions"] or params["variants"] or params["diffs"]):
                    return self._send(200, json.dumps(
                        {"ok": False, "error": "empty"}, ensure_ascii=False))
                start_planet_query(params)
                return self._send(200, json.dumps({"ok": True}, ensure_ascii=False))
            except Exception as exc:
                return self._send(200, json.dumps(
                    {"ok": False, "error": str(exc)[:80]}, ensure_ascii=False))
        return self._send(404, json.dumps({"ok": False, "error": "not found"}))

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            html = (PAGE
                    .replace("__VER__", "V%d" % VERSION)
                    .replace("__LANG__", json.dumps(DEFAULT_LANG))
                    .replace("__DIFFCN__", json.dumps(DIFF_CN, ensure_ascii=False))
                    .replace("__DIFFEN__", json.dumps(DIFF_EN, ensure_ascii=False))
                    .replace("__REGIONCN__", json.dumps(REGION_CN, ensure_ascii=False))
                    .replace("__REGIONEN__", json.dumps(REGION_EN, ensure_ascii=False))
                    .replace("__ENVLABELS__", json.dumps(
                        {str(k): list(v) for k, v in ENV_LABELS.items()}, ensure_ascii=False))
                    .replace("__VARLABELS__", json.dumps(
                        {str(k): list(v) for k, v in VAR_LABELS.items()}, ensure_ascii=False))
                    .replace("__I18N__", json.dumps(I18N, ensure_ascii=False)))
            html = html.replace("<script>", "<script>window.I18N=" + json.dumps(I18N, ensure_ascii=False) + ";\n", 1)
            return self._send(200, html, "text/html; charset=utf-8")
        if u.path == "/side":
            embed = q.get("embed", ["0"])[0] in ("1", "true", "yes", "on")
            html = (SIDE_PAGE
                    .replace("__LANG__", json.dumps(SIDE_STATE.get("lang") or DEFAULT_LANG))
                    .replace("__ZOOM__", str(int(SIDE_STATE.get("zoom") or 100)))
                    .replace("__EMBED__", "true" if embed else "false")
                    .replace("__I18N__", json.dumps(I18N, ensure_ascii=False)))
            return self._send(200, html, "text/html; charset=utf-8")
        if u.path == "/api/version":
            # 启动时后台已在查，这里最多等 4 秒，尽量让首个页面就拿到结果
            pending = not VER_DONE.wait(4.0)
            return self._send(200, json.dumps(
                {"current": VERSION, "latest": VER_INFO["latest"], "url": VER_INFO["url"],
                 "checked": VER_INFO["checked"], "error": VER_INFO["error"],
                 "source": VER_INFO["source"], "pending": pending,
                 "name": VER_INFO.get("name") or "", "notes": VER_INFO.get("notes") or "",
                 "size": VER_INFO.get("size") or 0, "asset": VER_INFO.get("asset") or "",
                 "published": VER_INFO.get("published") or "",
                 "restart_error": RESTART_STATE["error"]}, ensure_ascii=False))
            return
        if u.path == "/api/side":
            on = q.get("on", [None])[0]
            if on is not None:
                SIDE_STATE["on"] = str(on) in ("1", "true", "yes", "on")
            try:
                want = int(float(q.get("px", [SIDE_STATE.get("want_px") or 0])[0]))
            except Exception:
                want = int(SIDE_STATE.get("want_px") or 0)
            res = side_apply(bool(SIDE_STATE.get("on")), want)
            res["on"] = bool(SIDE_STATE.get("on"))
            return self._send(200, json.dumps(res, ensure_ascii=False))
        if u.path == "/api/ui_state":
            if q.get("sync", ["0"])[0] in ("1", "true", "yes", "on"):
                if SIDE_STATE.get("on") or SIDE_STATE.get("want_px") or SIDE_STATE.get("extra_px"):
                    side_apply(bool(SIDE_STATE.get("on")), int(SIDE_STATE.get("want_px") or 0))
            z = q.get("zoom", [None])[0]
            if z is not None:
                try:
                    nz = max(60, min(200, int(round(float(z)))))
                    if nz != int(SIDE_STATE.get("zoom") or 100):
                        SIDE_STATE["zoom"] = nz
                        ui_zoom_save(nz)
                except Exception:
                    pass
            lg = q.get("lang", [None])[0]
            if lg in ("zh", "en"):
                SIDE_STATE["lang"] = lg
            first_run = not os.path.exists(os.path.join(HERE, FIRST_RUN_FILE))
            return self._send(200, json.dumps(
                {"ok": True, "on": bool(SIDE_STATE.get("on")),
                 "zoom": int(SIDE_STATE.get("zoom") or 100),
                 "lang": SIDE_STATE.get("lang") or "zh",
                 "extra_px": int(SIDE_STATE.get("extra_px") or 0),
                 "maximized": bool(SIDE_STATE.get("maximized")),
                 "first": bool(first_run)}, ensure_ascii=False))
        if u.path == "/api/planet_state":
            try:
                force = q.get("force", ["0"])[0] in ("1", "true", "yes", "on")
                return self._send(200, json.dumps(planet_state_payload(force=force), ensure_ascii=False))
            except Exception as exc:
                return self._send(200, json.dumps({"ok": False, "error": str(exc)[:120]}, ensure_ascii=False))
        if u.path == "/api/query_options":
            try:
                return self._send(200, json.dumps(query_options_payload(), ensure_ascii=False))
            except Exception as exc:
                return self._send(200, json.dumps({"ok": False, "error": str(exc)[:120]}, ensure_ascii=False))
        if u.path == "/api/planet_query":
            return self._send(200, json.dumps(dict(QUERY), ensure_ascii=False))
        if u.path == "/api/planets":
            counts = STATS.get() if STATS else {}
            live = STATS.factions() if STATS else {}
            owners, updated = STATS.owner_map() if STATS else ({}, 0)
            out = [{"i": p["i"], "n": p["n"], "s": p["s"],
                    "z": PLANETS_ZH.get(p["i"], ""),
                    "f": live.get(p["i"]) or FACTIONS.get(p["i"]) or "",
                    "sz": SECTORS_ZH.get(p["s"], ""),
                    "o": owners.get(p["i"], ""),
                    "pc": counts.get(p["i"], 0)} for p in PLANETS]
            return self._send(200, json.dumps(
                {"planets": out, "diff": DIFF_CN, "fshort": FACTION_SHORT,
                 "sectors": SECTORS_ZH, "updated": updated}, ensure_ascii=False))
        if u.path == "/api/lobbies":
            planets = q.get("planets", [""])[0]
            diffs_raw = q.get("diffs", [None])[0]
            if diffs_raw is None:                      # 兼容旧链接：单个 diff
                diffs_raw = q.get("diff", [None])[0]
            diffs = sorted({int(x) for x in str(diffs_raw).split(",")
                            if str(x).strip().isdigit()}) if diffs_raw not in (None, "") else None
            nosession = q.get("nosession", ["1"])[0] != "0"
            public_only = q.get("public", ["1"])[0] != "0"
            hidefull = q.get("hidefull", ["0"])[0] == "1"
            hidefail = q.get("hidefail", ["1"])[0] != "0"
            target = int(q.get("target", ["50"])[0] or 50)
            fronts = [x for x in q.get("fronts", [""])[0].split(",") if x]
            regions = [x for x in q.get("regions", [""])[0].split(",") if x]
            plats = [x for x in q.get("plats", [""])[0].split(",") if x]
            oses = [x for x in q.get("plat", [""])[0].split(",") if x in ("steam", "psn", "xbox")]
            plist = [x for x in planets.split(",") if x.strip().isdigit()] if planets else None
            if SWITCHING or SCAN_CANCEL.is_set():
                return self._send(200, json.dumps(
                    {"ok": False, "canceled": True, "error": "正在启动游戏，已暂停扫描"},
                    ensure_ascii=False))
            res = STEAM.search(planets=plist, fronts=fronts, regions=regions, plats=plats,
                               diffs=diffs,
                               hide_nosession=nosession, hide_full=hidefull,
                               public_only=public_only, platforms=oses or None)
            if res.get("ok") and FAILS and hidefail:
                res["rooms"] = [r for r in res["rooms"] if not FAILS.failed(r["lobby"])]
                res["count"] = len(res["rooms"])
            return self._send(200, json.dumps(res, ensure_ascii=False))
        if u.path == "/api/join":
            lobby = q.get("lobby", [""])[0]
            host = q.get("host", [""])[0]
            if not lobby.isdigit():
                return self._send(200, json.dumps({"ok": False, "error": "invalid lobby"}))
            url = STEAM.join_url(lobby, host)
            try:
                os.startfile(url)
                return self._send(200, json.dumps({"ok": True, "url": url}, ensure_ascii=False))
            except Exception as exc:
                return self._send(200, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        if u.path == "/api/failed":
            lobby = q.get("lobby", [""])[0]
            reason = q.get("reason", [""])[0]
            if lobby.isdigit() and FAILS:
                FAILS.mark(lobby, STEAM.rooms.get(lobby), reason)
            return self._send(200, json.dumps({"ok": True}))
        if u.path == "/api/progress":
            p = dict(PROGRESS)
            p["elapsed"] = round(time.time() - p["started"], 1) if p.get("started") else 0
            return self._send(200, json.dumps(p, ensure_ascii=False))
        if u.path == "/api/enrich":
            items = {}
            for lid, r in (STEAM.rooms if STEAM else {}).items():
                if r.get("platform") or r.get("host_name"):
                    items[lid] = [r.get("platform") or "", r.get("host_name") or ""]
            return self._send(200, json.dumps(
                {"running": ENRICH["running"], "scanned": ENRICH["scanned"],
                 "total": ENRICH["total"], "items": items}, ensure_ascii=False))
        if u.path == "/api/war":
            return self._send(200, json.dumps(
                {"war": WAR.war if WAR else 0,
                 "planets": len(WAR.planets) if WAR else 0,
                 "err": (WAR.err if WAR else "no WAR")}, ensure_ascii=False))
        if u.path == "/api/self":
            if SWITCHING:
                return self._send(200, json.dumps({"v": VERSION}, ensure_ascii=False))
            d = STEAM.self_lobby()
            d["v"] = VERSION
            return self._send(200, json.dumps(d, ensure_ascii=False))
        if u.path == "/api/game_running":
            return self._send(200, json.dumps({"running": game_running()}, ensure_ascii=False))
        if u.path == "/api/follows":
            return self._send(200, json.dumps(follow_load(), ensure_ascii=False))
        if u.path == "/api/follows/open":
            path = os.path.join(HERE, FOLLOW_FILE)
            if not os.path.exists(path):
                follow_save([])
            try:
                os.startfile(path)
                return self._send(200, json.dumps(
                    {"ok": True, "path": path}, ensure_ascii=False))
            except Exception as exc:
                return self._send(200, json.dumps(
                    {"ok": False, "error": str(exc), "path": path}, ensure_ascii=False))
        if u.path == "/api/firstrun":
            return self._send(200, json.dumps(
                {"show": not os.path.exists(os.path.join(HERE, FIRST_RUN_FILE))},
                ensure_ascii=False))
        if u.path == "/api/attach":
            on = q.get("on", [None])[0]
            args = q.get("args", [None])[0]
            if args is not None:
                set_attach_args(args)
            cmd = launch_command()
            if on is None:
                cur = steam_launch_get()
                return self._send(200, json.dumps(
                    {"on": bool(cmd) and cur == cmd, "cmd": cmd, "args": attach_args(),
                     "steam_running": steam_running()}, ensure_ascii=False))
            if str(on) in ("1", "true", "yes", "on"):
                ok, why = steam_launch_set(cmd)
            else:
                ok, why = steam_launch_set("")
            return self._send(200, json.dumps(
                {"ok": ok, "error": why, "cmd": cmd, "args": attach_args(),
                 "on": bool(cmd) and steam_launch_get() == cmd},
                ensure_ascii=False))
        if u.path == "/api/autoquit":
            on = q.get("on", [None])[0]
            if on is not None:
                autoquit_set(str(on) in ("1", "true", "yes", "on"))
            return self._send(200, json.dumps(
                {"ok": True, "autoquit": autoquit_get()}, ensure_ascii=False))
        if u.path == "/api/memopt":
            auto = q.get("auto", [None])[0]
            if auto is not None:
                memopt_auto_set(str(auto) in ("1", "true", "yes", "on"))
            return self._send(200, json.dumps(memopt_snapshot(), ensure_ascii=False))
        if u.path == "/api/launch_status":
            return self._send(200, json.dumps(launch_status(), ensure_ascii=False))
        if u.path == "/api/launch_cancel":
            return self._send(200, json.dumps(cancel_launch(), ensure_ascii=False))
        if u.path == "/api/preset":
            return self._send(200, json.dumps(preset_load(), ensure_ascii=False))
        if u.path == "/api/presets":
            return self._send(200, json.dumps(presets_info(), ensure_ascii=False))
        if u.path == "/api/upgrade":
            ok, detail = upgrade_download()
            if not ok:
                return self._send(200, json.dumps(
                    {"ok": False, "error": UPGRADE_FAIL, "reason": detail}, ensure_ascii=False))
            applied, why = upgrade_apply(detail)
            if not applied:
                return self._send(200, json.dumps(
                    {"ok": False, "error": UPGRADE_FAIL, "reason": why}, ensure_ascii=False))
            return self._send(200, json.dumps({"ok": True, "restart": True}, ensure_ascii=False))
        if u.path == "/api/upgrade_progress":
            return self._send(200, json.dumps(UPGRADE_PROGRESS, ensure_ascii=False))
        if u.path == "/api/restart":
            RESTART_STATE["error"] = ""
            threading.Thread(target=restart_app, daemon=True).start()
            return self._send(200, json.dumps({"ok": True}, ensure_ascii=False))
        if u.path == "/api/quit":
            threading.Thread(target=lambda: (time.sleep(0.4), os._exit(0)), daemon=True).start()
            return self._send(200, json.dumps({"ok": True}))
        return self._send(404, json.dumps({"ok": False, "error": "not found"}))


PRESET_FILE = "preset.json"
UPGRADE_PAGE = "https://ayakamods.com/mods/hd2lobbybrowser.6133/"
UPGRADE_FAIL = ("下载失败 请到B站：https://space.bilibili.com/38739761"
                "  或 A网：https://ayakamods.com/mods/hd2lobbybrowser.6133/下载最新版"
                "  或 https://github.com/QLongYan/HD2LobbyBrowser/releases")
UPGRADE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _follow_ok(x):
    """关注键：纯数字 = SteamID64；e:十六进制 = 跨平台 PlayFab 实体 id。"""
    import re as _re
    return bool(_re.match(r"^(\d{5,}|e:[0-9A-Fa-f]{6,})$", x or ""))


def follow_load():
    """{"tags": [9 个名称], "ids": {"<SteamID 或 e:实体>": 0..8}}。"""
    empty = {"tags": [""] * 9, "ids": {}}
    try:
        with open(os.path.join(HERE, FOLLOW_FILE), "r", encoding="utf-8") as fh:
            d = json.load(fh)
    except Exception:
        return empty
    if not isinstance(d, dict):
        return empty
    raw_ids = d.get("ids")
    if isinstance(raw_ids, list):                 # 旧格式：只存 id 列表
        tags = [""] * 9
        tags[0] = "默认"
        ids = {}
        for x in raw_ids:
            if _follow_ok(str(x)):
                ids[str(x)] = 0
        return {"tags": tags, "ids": ids}
    tags = [("" if t is None else str(t)) for t in (d.get("tags") or [])][:9]
    tags += [""] * (9 - len(tags))
    ids = {}
    for k, v in (raw_ids or {}).items():
        if not _follow_ok(str(k)):
            continue
        try:
            slot = int(v)
        except Exception:
            continue
        if 0 <= slot < 9:
            ids[str(k)] = slot
    return {"tags": tags, "ids": ids}


def follow_save(d):
    try:
        path = os.path.join(HERE, FOLLOW_FILE)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def preset_load():
    try:
        with open(os.path.join(HERE, PRESET_FILE), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def preset_save(data):
    try:
        path = os.path.join(HERE, PRESET_FILE)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 多预设库（最多 9 个）
PRESETS_FILE = "presets.json"
PRESET_MAX = 9


def presets_load():
    """{"active": "名字", "items": [{"name": ..., "data": {...}}, ...]}。
    老用户只有 preset.json 时，自动把它收成一套「默认」。"""
    path = os.path.join(HERE, PRESETS_FILE)
    d = None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
    except Exception:
        d = None
    if not isinstance(d, dict) or not isinstance(d.get("items"), list):
        items = []
        old = preset_load()
        if old:
            items.append({"name": "默认", "data": old})
        d = {"active": "默认" if items else "", "items": items}
        presets_save(d)
    return d


def presets_save(d):
    try:
        path = os.path.join(HERE, PRESETS_FILE)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def presets_info(d=None):
    d = d if d is not None else presets_load()
    return {"ok": True, "active": d.get("active") or "",
            "items": [it.get("name") for it in (d.get("items") or []) if isinstance(it, dict)]}


PLANET_STATE_TTL = 600          # 侧栏星球状态缓存 10 分钟（星球信息变化很慢，减少接口调用）
PLANET_STATE_CACHE = {"at": 0.0, "data": None}
# 这些 DSS 效果是战役层面（解放进度），不算星球「行动变量」，只在 DSS 卡片里列
DSS_CAMPAIGN_FX = {"1214", "1238"}


def _fx_item(eid):
    info = PLANET_EFFECTS.get(str(eid))
    if not info:
        return None
    return {"zh": info.get("zh") or info.get("en") or "", "en": info.get("en") or "",
            "desc": info.get("desc") or "", "desc_zh": info.get("desc_zh") or "",
            "kind": info.get("kind") or ""}


def _hazard_item(name):
    info = PLANET_HAZARDS.get(name)
    if not info:
        return None
    return {"zh": info.get("zh") or name, "en": name,
            "desc": info.get("desc") or "", "desc_zh": info.get("desc_zh") or "",
            "kind": "hazard"}


def _weather_item(key):
    """天气效果（极暑 / 极寒 / 暴雨…）：中文名与说明复用 hazards 表（Intense Heat 已按游戏内叫「极暑」）。"""
    name = WEATHER_HAZARD.get(str(key))
    if not name:
        return None
    return _hazard_item(name)


def planet_state_payload(force=False):
    """侧栏「星球状态」：三线各取人数前 4（共最多 12 颗），列出增益 / 额外战备 / 行动变量 / 变种；
    同一战线、同一星区且效果完全相同的星球合并成一条（加说明）。
    结果缓存 10 分钟（force=True 时强制重算）；侧栏只在打开、每 10 分钟、手动点刷新时取。"""
    global WAR
    now = time.time()
    if force:                                  # 手动刷新：顺手后台更新一次行动变量名称目录
        threading.Thread(target=refresh_effect_catalog, kwargs={"force": True}, daemon=True).start()
    if not force and PLANET_STATE_CACHE["data"] is not None \
            and now - PLANET_STATE_CACHE["at"] < PLANET_STATE_TTL:
        return PLANET_STATE_CACHE["data"]
    counts = STATS.get(force=force) if STATS else {}
    facs = STATS.factions() if STATS else {}
    hz = STATS.hazard_map() if (STATS and hasattr(STATS, "hazard_map")) else {}
    if WAR is None:                            # 直接跑 core.main 时没有入口初始化 WAR
        try:
            WAR = WarEffects()
        except Exception:
            pass
    if WAR and (force or not WAR.all_effects()):   # 刚启动还没拉到 / 手动强制刷新 → 现拉一次
        try:
            WAR.refresh()
        except Exception:
            pass
    fx = WAR.all_effects() if WAR else {}
    stations = WAR.dss_list() if WAR else []
    out_fronts = []
    for key in ("Terminids", "Automatons", "Illuminate"):
        ps = [i for i in counts if facs.get(i) == key]
        ps.sort(key=lambda i: (-(counts.get(i) or 0), i))
        top = ps[:4]
        groups = []
        index = {}
        for i in top:
            effs = sorted(fx.get(i) or [])
            buffs, augs, mods, seen = [], [], [], set()
            for eid in effs:
                item = _fx_item(eid)
                if not item:
                    continue
                sig1 = (item["kind"], item["zh"], item["desc_zh"])
                if sig1 in seen:                # (Enemies)/(非 Enemies) 成对出现，按中文名去重
                    continue
                seen.add(sig1)
                if item["kind"] == "aug":
                    augs.append(item)
                elif item["kind"] == "buff":
                    buffs.append(item)
                elif item["kind"] in ("mod", "dss"):
                    mods.append(item)
            for hn in hz.get(i) or []:               # 星球环境效果（酸雨风暴 / 地震…）
                item = _hazard_item(hn)
                if item:
                    mods.append(item)
            for wk in PLANET_WEATHER.get(str(i)) or []:   # 天气效果（极暑 / 极寒 / 暴雨…；官方行星接口不给，社区表补）
                item = _weather_item(wk)
                if item and not any(x["zh"] == item["zh"] for x in mods):
                    mods.append(item)
            variants = []
            for vk in (WAR.variants(i) if WAR else []):
                lab = VAR_LABELS.get(vk)
                if lab:
                    variants.append({"zh": lab[0], "en": lab[1] if len(lab) > 1 else lab[0],
                                     "kind": "variant"})
            sig = (PLANET_SECTOR.get(i, ""),
                   tuple(a["zh"] for a in buffs), tuple(a["zh"] for a in augs),
                   tuple((a["zh"], a["desc_zh"]) for a in mods),
                   tuple(a["zh"] for a in variants))
            if sig in index:
                g = index[sig]
                g["planets"].append({"i": i, "name": PLANET_NAME.get(i, ""), "zh": PLANETS_ZH.get(i, ""),
                                     "players": counts.get(i) or 0})
                g["players"] += counts.get(i) or 0
            else:
                g = {"sector": PLANET_SECTOR.get(i, ""), "sector_zh": SECTORS_ZH.get(PLANET_SECTOR.get(i, ""), ""),
                     "planets": [{"i": i, "name": PLANET_NAME.get(i, ""), "zh": PLANETS_ZH.get(i, ""),
                                  "players": counts.get(i) or 0}],
                     "players": counts.get(i) or 0, "buffs": buffs, "augs": augs,
                     "mods": mods, "variants": variants, "merged": 0}
                index[sig] = g
                groups.append(g)
        for g in groups:
            g["merged"] = len(g["planets"])
        out_fronts.append({"key": key, "groups": groups})
    dss = []
    for st in stations:
        d = {"planet": st.get("planet"), "zh": PLANET_NAME.get(st.get("planet"), ""),
             "name": PLANETS_ZH.get(st.get("planet"), ""), "effects": []}
        for eid in st.get("effects") or []:
            item = _fx_item(eid)
            if item and item["kind"] in ("dss", "buff", "mod"):
                if not any(x["zh"] == item["zh"] and x["desc_zh"] == item["desc_zh"] for x in d["effects"]):
                    d["effects"].append(item)
        dss.append(d)
    combat = WAR.combat_map() if WAR else {}
    payload = {"ok": True, "fronts": out_fronts, "dss": dss, "updated": time.time(),
               "has_war": bool(fx), "combat": {str(k): v for k, v in combat.items()}}
    PLANET_STATE_CACHE.update({"at": time.time(), "data": payload})
    return payload


# ---------------------------------------------------------------- 侧栏「查询」：按条件反查星球
QUERY = {"running": False, "phase": "idle", "scanned": 0, "total": 0, "started": 0,
         "finished": 0, "error": "", "params": {}, "results": []}


def query_options_payload():
    """查询模块可选项：战线 / 任务 / 变种 / 难度。"""
    missions = {}
    for h, zh in MISSION_HASH.items():
        if zh:
            missions[zh] = MISSION_HASH_EN.get(h) or zh
    return {
        "ok": True,
        "fronts": [{"k": "Terminids", "zh": "虫族", "en": "Terminids"},
                   {"k": "Automatons", "zh": "机器人", "en": "Automatons"},
                   {"k": "Illuminate", "zh": "光能族", "en": "Illuminate"}],
        "missions": [{"zh": zh, "en": en} for zh, en in sorted(missions.items())],
        "variants": [{"k": k, "zh": v[0], "en": v[1] if len(v) > 1 else v[0]}
                     for k, v in VAR_LABELS.items()],
        "diffs": [{"k": i, "zh": DIFF_CN.get(i, str(i)), "en": DIFF_EN.get(i, str(i))}
                  for i in range(1, 11)],
        "steam": bool(STEAM and STEAM.ok),
    }


def start_planet_query(params):
    QUERY.update({"running": True, "phase": "wait", "scanned": 0, "total": 0,
                  "started": time.time(), "finished": 0, "error": "",
                  "params": params, "results": []})

    def run():
        try:
            if STEAM is None:
                QUERY.update({"running": False, "phase": "idle", "error": "no_steam", "results": []})
                return
            STEAM.query_planets(params.get("fronts") or [], params.get("missions") or [],
                                params.get("variants") or [], params.get("diffs") or [], QUERY)
        except Exception:
            QUERY.update({"running": False, "phase": "idle", "error": "fail", "results": []})

    threading.Thread(target=run, daemon=True).start()


# 侧栏（独立窗口）状态：由 app 入口的侧栏同步线程消费
UI_ZOOM_FILE = "ui_zoom.txt"          # 记住界面缩放（不随预设更改，升级不覆盖）


def ui_zoom_load():
    try:
        with open(os.path.join(HERE, UI_ZOOM_FILE), "r", encoding="utf-8") as fh:
            v = int(round(float((fh.read() or "").strip())))
        return max(60, min(200, v))
    except Exception:
        return 100


def ui_zoom_save(v):
    try:
        with open(os.path.join(HERE, UI_ZOOM_FILE), "w", encoding="utf-8") as fh:
            fh.write(str(int(v)))
    except Exception:
        pass


SIDE_STATE = {"on": False, "zoom": ui_zoom_load(), "lang": "zh",
              "want_px": 0, "extra_px": 0, "shift_px": 0, "maximized": False}
APP_TITLE = "HD2 大厅搜索器"


def _main_hwnd():
    """找本软件主窗口（可见 + 标题匹配 + 面积最大）。"""
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(h, lp):
            n = u.GetWindowTextLengthW(h)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(h, buf, n + 1)
                if buf.value == APP_TITLE and u.IsWindowVisible(h):
                    r = wintypes.RECT()
                    u.GetWindowRect(h, ctypes.byref(r))
                    found.append(((r.right - r.left) * (r.bottom - r.top), h))
            return True

        u.EnumWindows(cb, 0)
        found.sort(reverse=True)
        return found[0][1] if found else 0
    except Exception:
        return 0


def side_apply(on, want_px):
    """单窗口侧栏：展开时把主窗口向右加宽 want_px 物理像素（右侧放不下就部分加宽，
    剩余交给页面等比缩放主体）；最大化时不动窗口，由页面按比例缩小；收起时缩回加宽部分。"""
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        hwnd = _main_hwnd()
        cur_extra = int(SIDE_STATE.get("extra_px") or 0)
        if not hwnd:
            return {"ok": False, "extra_px": cur_extra, "maximized": False}
        if u.IsZoomed(hwnd):
            SIDE_STATE["maximized"] = True
            # 最大化时不改窗口；extra_px 保留（还原时窗口会恢复加宽后的宽度，之后 sync 再缩回）
            SIDE_STATE["want_px"] = max(0, int(want_px)) if on else 0
            return {"ok": True, "extra_px": int(SIDE_STATE.get("extra_px") or 0), "maximized": True}
        SIDE_STATE["maximized"] = False
        r = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(r))
        wa = wintypes.RECT()
        try:
            u.SystemParametersInfoW(0x0030, 0, ctypes.byref(wa), 0)
        except Exception:
            wa.left, wa.top, wa.right, wa.bottom = 0, 0, 1920, 1080
        cur_w, cur_h = r.right - r.left, r.bottom - r.top
        cur_shift = int(SIDE_STATE.get("shift_px") or 0)
        if not on:
            new_w = max(640, cur_w - cur_extra)
            new_x = int(r.left + cur_shift)
            if new_x + new_w > wa.right:
                new_x = max(int(wa.left), int(wa.right - new_w))
            if cur_extra or cur_shift:
                u.SetWindowPos(hwnd, 0, new_x, int(r.top), int(new_w), int(cur_h), 0x0004 | 0x0010)
            SIDE_STATE["extra_px"] = 0
            SIDE_STATE["shift_px"] = 0
            SIDE_STATE["want_px"] = 0
            return {"ok": True, "extra_px": 0, "maximized": False}
        want = max(0, int(want_px))
        SIDE_STATE["want_px"] = want
        total_delta = want - cur_extra
        new_x = int(r.left)
        if total_delta > 0:
            room = max(0, int(wa.right - r.right))
            need = total_delta
            if room < need:                       # 右侧不够：先把窗口往左挪一点腾位置
                can_shift = max(0, int(r.left - wa.left))
                sh = min(need - room, can_shift)
                new_x = int(r.left - sh)
                cur_shift += sh
                room += sh
            d = min(need, room)
            if d or new_x != int(r.left):
                u.SetWindowPos(hwnd, 0, new_x, int(r.top), int(cur_w + d), int(cur_h), 0x0004 | 0x0010)
            cur_extra += d
        elif total_delta < 0:
            d = max(total_delta, -(cur_w - 640))
            if d:
                u.SetWindowPos(hwnd, 0, int(r.left), int(r.top), int(cur_w + d), int(cur_h), 0x0004 | 0x0010)
            cur_extra += d
        SIDE_STATE["extra_px"] = int(cur_extra)
        SIDE_STATE["shift_px"] = int(cur_shift)
        return {"ok": True, "extra_px": int(cur_extra), "maximized": False}
    except Exception:
        return {"ok": False, "extra_px": int(SIDE_STATE.get("extra_px") or 0),
                "maximized": bool(SIDE_STATE.get("maximized"))}


def _fetch(url, referer=None, timeout=25):
    headers = {"User-Agent": UPGRADE_UA, "Accept": "*/*",
               "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
    if referer:
        headers["Referer"] = referer
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout)


def direct_update_url():
    """update_url.txt 里配了 "file" 直链就用它（自建源 / 备用 CDN）。"""
    data = custom_update_source() or {}
    url = str(data.get("file") or "").strip()
    return url if url.lower().startswith("http") else ""


PKG_EXT = (".exe", ".json", ".txt", ".md")
# 这些是用户自己的东西，更新包一律不覆盖
PKG_DENY = {"preset.json", "presets.json", "ui_zoom.txt", "update_url.txt", "hotkey.log", "follows.json",
            "startup_error.log", "join_fail.log", "mission_names_custom.json",
            "autoquit.txt", "attach_args.txt", "memopt_auto.txt", "effect_catalog_cache.json"}


def pe_ok(blob):
    """粗校验 PE：MZ 头 + e_lfanew 指向 PE\0\0。截断的 exe 一般过不了。"""
    if len(blob) < 0x40 or blob[:2] != b"MZ":
        return False
    off = int.from_bytes(blob[0x3C:0x40], "little")
    return 0 < off < len(blob) - 4 and blob[off:off + 4] == b"PE\0\0"


def _pkg_name(raw):
    """取包内文件的纯文件名；拒绝隐藏文件、路径穿越和用户配置。"""
    name = str(raw or "").replace("\\", "/").split("/")[-1].strip()
    if not name or name.startswith(".") or name.lower() in PKG_DENY:
        return ""
    return name


def _grab_package(url, referer=None, timeout=70):
    """下载更新包（zip 或单个 exe）。

    返回 (True, {"exe": 临时exe, "extra": [(文件名, 临时路径)], "count": N}) 或 (False, 原因)。
    zip 里的 exe 用来替换主程序，其余 json / txt / md 会一并覆盖到 exe 同目录。
    """
    UPGRADE_PROGRESS.update({"active": True, "got": 0, "total": 0, "url": url})
    deadline = time.time() + timeout          # 整体预算，防止慢速连接一直挂着
    try:
        with _fetch(url, referer=referer, timeout=min(30, timeout)) as resp:
            try:
                expect = int(resp.headers.get("Content-Length") or 0)
            except Exception:
                expect = 0
            UPGRADE_PROGRESS["total"] = expect
            chunks = []
            got = 0
            while True:
                if time.time() > deadline:
                    return False, "下载超时（网速太慢，%d 秒只拿到 %.1f MB）" % (timeout, got / 1048576.0)
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
                got += len(chunk)
                UPGRADE_PROGRESS["got"] = got
            blob = b"".join(chunks)
            if expect and got != expect:
                return False, "下载不完整（%d / %d 字节），请重试" % (got, expect)
    except urllib.error.HTTPError as exc:
        return False, "下载被拒: HTTP %s" % exc.code
    except Exception as exc:
        return False, "下载失败: %s" % exc

    exe_blob = None
    extras = []
    if blob[:2] == b"PK":
        try:
            zf = zipfile.ZipFile(io.BytesIO(blob))
            bad = zf.testzip()
        except Exception as exc:
            return False, "压缩包解析失败: %s" % exc
        if bad:
            return False, "压缩包校验失败（%s 损坏），请重试" % bad
        for item in zf.infolist():
            if item.is_dir():
                continue
            name = _pkg_name(item.filename)
            if not name:
                continue
            lower = name.lower()
            try:
                data = zf.read(item)
            except Exception:
                continue
            if lower.endswith(".exe"):
                if exe_blob is None and data[:2] == b"MZ":
                    exe_blob = data
                continue
            if lower.endswith(PKG_EXT) and data:
                extras.append((name, data))
    elif blob[:2] == b"MZ":
        exe_blob = blob
    else:
        return False, "下载到的不是 exe 也不是 zip"

    if not exe_blob or len(exe_blob) < 5 * 1024 * 1024:
        return False, "包里的 exe 无效（可能小于 5MB）"
    if not pe_ok(exe_blob):
        return False, "包里的 exe 不完整（PE 结构损坏，可能下载被截断）"

    outdir = tempfile.mkdtemp(prefix="hd2lb_pkg_")
    try:
        exe_path = os.path.join(outdir, "HD2LobbyBrowser.exe")
        with open(exe_path, "wb") as fh:
            fh.write(exe_blob)
        written = []
        for name, data in extras:
            path = os.path.join(outdir, name)
            with open(path, "wb") as fh:
                fh.write(data)
            written.append((name, path))
    except Exception as exc:
        return False, "写入临时文件失败: %s" % exc
    return True, {"exe": exe_path, "extra": written, "count": len(written)}


def upgrade_download():
    """升级包来源：自定义直链 > Release 资产 > GitHub 固定地址 > 镜像。"""
    urls = []
    direct = direct_update_url()
    if direct:
        urls.append(direct)
    asset = str(VER_INFO.get("file") or "").strip()
    if asset.lower().startswith("http") and asset not in urls:
        urls.append(asset)
    if GITHUB_DL not in urls:
        urls.append(GITHUB_DL)
    for mirror in GITHUB_MIRRORS:                 # 国内直连不通时走镜像
        mirrored = mirror + GITHUB_DL
        if mirrored not in urls:
            urls.append(mirrored)
    reasons = []
    deadline = time.time() + 600                      # 总预算 10 分钟：慢速线路也能下完
    try:
        for url in urls:
            # GitHub 直连给足时间（实测国内约 100 KB/s，14MB 需要 2 分多）
            budget = 420 if url.startswith("https://github.com/") else 180
            for _attempt in (1, 2):                   # 每个地址再给一次机会（断流很常见）
                if time.time() > deadline:
                    reasons.append("超时")
                    break
                ok, detail = _grab_package(url, timeout=budget)
                if ok:
                    return True, detail
                reasons.append("%s → %s" % (url.split("/")[2], detail))
                if str(detail).startswith("下载被拒") or time.time() > deadline:
                    break
                time.sleep(1.0)
        return False, "；".join(reasons[-3:]) or "没有可用的下载地址"
    finally:
        UPGRADE_PROGRESS.update({"active": False, "got": 0, "total": 0, "url": ""})


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
BS = chr(92)
ATTACH_FILE = "attach_game.txt"          # 旧版守护进程的开关，仅用于清理
ATTACH_ARGS_FILE = "attach_args.txt"     # 附加启动参数
AUTOQUIT_FILE = "autoquit.txt"           # 「随游戏关闭而自动关闭软件」开关（1=开）
FOLLOW_FILE = "follows.json"             # 关注的房主 SteamID
FIRST_RUN_FILE = "firstrun.txt"          # 首次启动提示
LAUNCH_OPT_KEY = "LaunchOptions"
CMD_PREFIX = "cmd" + " /c start " + chr(34) + chr(34) + " "


def _proc_names():
    """当前所有进程名（小写 bytes）。用快照，不起子进程、不闪黑框。"""
    names = set()
    try:
        import ctypes
        from ctypes import wintypes

        class PE32(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                        ("szExeFile", ctypes.c_char * 260)]
        k = ctypes.windll.kernel32
        snap = k.CreateToolhelp32Snapshot(0x00000002, 0)
        if snap and snap != -1:
            e = PE32()
            e.dwSize = ctypes.sizeof(PE32)
            try:
                ok = k.Process32First(snap, ctypes.byref(e))
                while ok:
                    names.add(bytes(e.szExeFile).lower())
                    ok = k.Process32Next(snap, ctypes.byref(e))
            finally:
                k.CloseHandle(snap)
    except Exception:
        pass
    return names


def game_running():
    """游戏进程在不在（helldivers2.exe）。"""
    return b"helldivers2.exe" in _proc_names()


def steam_running():
    return b"steam.exe" in _proc_names()


def autoquit_get():
    """「随游戏关闭而自动关闭软件」开关（默认开启；只有明确存了 0 才算关）。"""
    try:
        with open(os.path.join(HERE, AUTOQUIT_FILE), "r", encoding="utf-8") as fh:
            v = (fh.read() or "").strip()
        return v != "0"
    except Exception:
        return True


def autoquit_set(on):
    try:
        with open(os.path.join(HERE, AUTOQUIT_FILE), "w", encoding="utf-8") as fh:
            fh.write("1" if on else "0")
        return True
    except Exception:
        return False


# =====================================================================
# 启动游戏 / 内存优化（V37 修订 12：退出式启动）
# 根因（Steam console_log / content_log 实证）：
#   同进程把 AppID 从 553850 切到 480 后，Steam 仍把该 PID 记作 553850 的
#   “上一游戏进程”（content_log 仍 App Running）；rungameid 会卡在
#   WaitingPrevProcess 约 5 秒后报 AppError_16（游戏正在运行）。
#   → 只有主程序进程退出，Steam 才会真正放掉 553850；同时不再初始化 480，
#     避免把 Spacewar 写进 Steam 的“最近游玩/库”记录。
# 流程：
#   点击启动 →（可选）内存优化 → 暂停扫描 → 弹窗停留 1.5s（可点 ✕ 取消）
#   → 起轻量中继 launch_helper.py → 主程序退出
#   → 中继等主程序退出 + 等 Steam 的 553850 Running 清零 → steam://rungameid/553850
#   → 等 helldivers2.exe 出现 → 再等 5 秒 → 重开搜索器（启动时自动刷新大厅）
# =====================================================================
MEMOPT_AUTO_FILE = "memopt_auto.txt"   # 「启动游戏前自动优化内存」开关（1=开）
LAUNCH_PRE_EXIT_SEC = 1.5              # 弹窗停留时间：期间点 ✕ 可取消，不退出
LAUNCH_EXIT_DELAY = 0.45               # 中继进程起来后再退出，给 HTTP 响应留时间

# 手动「立即优化」的状态（/api/memopt 轮询）
MEMOPT_STATE = {"running": False, "phase": "idle", "delta": 0, "error": "", "done": False}
MEMOPT_LOCK = threading.Lock()

# 启动流程状态（/api/launch_status 轮询；主程序退出后此状态自然消失）
LAUNCH = {"active": False, "stage": "idle", "pct": 0, "memopt": False, "memopt_state": "",
          "memopt_phase": "", "memopt_delta": 0, "error": "", "started": 0.0, "finished": 0.0}
LAUNCH_LOCK = threading.Lock()
LAUNCH_CANCEL = threading.Event()
LAUNCH_WATCH = {"trigger": "", "spawned": False, "pid": 0}   # 启动时预启动的等待型中继（必须在 SteamAPI 初始化之前出生）


def memopt_auto_get():
    try:
        with open(os.path.join(HERE, MEMOPT_AUTO_FILE), "r", encoding="utf-8") as fh:
            return (fh.read() or "").strip() == "1"
    except Exception:
        return False


def memopt_auto_set(on):
    try:
        with open(os.path.join(HERE, MEMOPT_AUTO_FILE), "w", encoding="utf-8") as fh:
            fh.write("1" if on else "0")
        return True
    except Exception:
        return False


def memopt_snapshot():
    with MEMOPT_LOCK:
        d = dict(MEMOPT_STATE)
    d.update({"ok": True, "auto": memopt_auto_get(), "admin": MEMOPT.is_admin()})
    return d


def start_memopt_run():
    """手动「立即优化」：后台线程执行；已在进行中返回 False。"""
    with MEMOPT_LOCK:
        if MEMOPT_STATE["running"]:
            return False
        MEMOPT_STATE.update(running=True, phase="start", delta=0, error="", done=False)

    def run():
        def cb(ph):
            if ph in ("work", "elevate"):
                with MEMOPT_LOCK:
                    MEMOPT_STATE["phase"] = ph
        res = MEMOPT.run_memory_optimize(progress=cb)
        with MEMOPT_LOCK:
            MEMOPT_STATE["running"] = False
            MEMOPT_STATE["done"] = True
            if res.get("ok"):
                MEMOPT_STATE.update(phase="done", delta=int(res.get("delta") or 0), error="")
            else:
                MEMOPT_STATE.update(phase="failed", delta=0, error=res.get("error") or "failed")

    threading.Thread(target=run, name="MemOpt", daemon=True).start()
    return True


def _launch_update(**kw):
    with LAUNCH_LOCK:
        LAUNCH.update(kw)


def launch_status():
    with LAUNCH_LOCK:
        d = dict(LAUNCH)
    d["elapsed"] = round(time.time() - d["started"], 1) if (d.get("active") and d.get("started")) else 0
    return d


def cancel_launch():
    """弹窗右上角 ✕ / /api/launch_cancel：仅在中继进程启动前有效（之后主程序退出，无法再取消）。"""
    LAUNCH_CANCEL.set()
    return {"ok": True}


def _launch_finish(stage, error="", pct=None):
    kw = {"active": False, "stage": stage, "error": error or "", "finished": time.time()}
    if pct is not None:
        kw["pct"] = pct
    _launch_update(**kw)


def spawn_launch_watcher():
    """在创建 SteamLobbies（SteamAPI_Init）【之前】调用：预启动一个等待型中继进程。
    关键原因（实测）：Steam 会把 SteamAPI 初始化之后出生的子进程算进游戏进程树，
    只要还有子进程活着，553850 的 Running 就一直是 1、rungameid 会报“游戏正在运行”。
    预启动的中继在 SteamAPI 初始化之前就存在，不会被 Steam 跟踪；主程序退出后
    它继续等待触发文件并完成启动。主程序正常退出（没点启动）时它会自行退出。"""
    pid = os.getpid()
    trig = os.path.join(tempfile.gettempdir(), "hd2lb_launch_%d.trg" % pid)
    try:
        if os.path.exists(trig):
            os.remove(trig)
    except Exception:
        pass
    try:
        if getattr(sys, "frozen", False):
            exe = os.path.abspath(sys.executable)
            cmd, cwd = [exe, launch_helper.FLAG_WATCH, str(pid), trig], os.path.dirname(exe)
        else:
            app_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hd2lobby_app.py")
            cmd, cwd = [sys.executable, app_py, launch_helper.FLAG_WATCH, str(pid), trig], os.path.dirname(app_py)
        env = os.environ.copy()
        for k in list(env.keys()):
            if k.startswith("_PYI_"):
                env.pop(k, None)
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        proc = subprocess.Popen(cmd, cwd=cwd, close_fds=True, creationflags=DETACHED | NEW_GROUP,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env=env)
        LAUNCH_WATCH.update(trigger=trig, spawned=True, pid=int(proc.pid or 0))
    except Exception:
        LAUNCH_WATCH.update(trigger=trig, spawned=False, pid=0)
    return dict(LAUNCH_WATCH)


def _watch_pid_alive(pid):
    """预启动的中继进程是否还活着（退出码未结束）。"""
    if not pid:
        return False
    try:
        k = C.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
        k.OpenProcess.restype = W.HANDLE
        k.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
        k.WaitForSingleObject.restype = W.DWORD
        k.CloseHandle.argtypes = [W.HANDLE]
        k.CloseHandle.restype = W.BOOL
        h = k.OpenProcess(0x00100000, False, int(pid))   # SYNCHRONIZE
        if not h:
            return False
        try:
            return k.WaitForSingleObject(h, 0) == 0x102   # WAIT_TIMEOUT = 还活着
        finally:
            k.CloseHandle(h)
    except Exception:
        return False


def _trigger_launch_watcher():
    """写触发文件（预启动的中继看到后开始执行）；写不了或中继已不在就抛异常由调用方报错，绝不贸然退出。"""
    trig = LAUNCH_WATCH.get("trigger") or ""
    if not LAUNCH_WATCH.get("spawned") or not trig:
        raise RuntimeError("launch watcher not ready")
    if not _watch_pid_alive(LAUNCH_WATCH.get("pid") or 0):
        raise RuntimeError("launch watcher not alive")
    with open(trig, "w", encoding="utf-8") as fh:
        fh.write("1")


def start_launch_game():
    """点击「启动游戏」：前置检查 + 起工作线程，立即返回；进度用 /api/launch_status 轮询。"""
    with LAUNCH_LOCK:
        if LAUNCH["active"]:
            return {"ok": False, "error": "busy"}
        if game_running():
            return {"ok": False, "error": "running"}
        if STEAM is None or not STEAM.ok:
            return {"ok": False, "error": "steam"}
        if not LAUNCH_WATCH.get("spawned") or not _watch_pid_alive(LAUNCH_WATCH.get("pid") or 0):
            return {"ok": False, "error": "spawn"}
        auto = memopt_auto_get()
        LAUNCH.update({"active": True, "stage": "prep", "pct": 2,
                       "memopt": bool(auto),
                       "memopt_state": "pending" if auto else "",
                       "memopt_phase": "", "memopt_delta": 0, "error": "",
                       "started": time.time(), "finished": 0.0})
    LAUNCH_CANCEL.clear()
    threading.Thread(target=_launch_worker, args=(bool(auto),), name="LaunchGame", daemon=True).start()
    return {"ok": True, "memopt": bool(auto)}


def _launch_worker(auto_memopt):
    """流程：可选内存优化 → 可取消的 1.5 秒窗口 → 起中继 → 主程序退出（os._exit）。
    注意：不再调用 SteamAPI 切换 AppID、不再在进程内调用 rungameid。"""
    try:
        # 扫描中点击启动：立刻暂停当前扫描（/api/lobbies 也会因 SCAN_CANCEL 返回 canceled）
        SCAN_CANCEL.set()
        ENRICH["gen"] = ENRICH.get("gen", 0) + 1
        # 1) 可选的自动内存优化（失败/取消授权不阻断启动，和 PCL 的容错一致）
        if auto_memopt:
            _launch_update(stage="memopt", pct=4, memopt_state="running", memopt_phase="start")
            def cb(ph):
                _launch_update(memopt_phase=ph)
            res = MEMOPT.run_memory_optimize(progress=cb)
            if res.get("ok"):
                _launch_update(memopt_state="done", memopt_phase="done",
                               memopt_delta=int(res.get("delta") or 0))
            else:
                _launch_update(memopt_state="failed", memopt_phase="failed", memopt_delta=0)
            if LAUNCH_CANCEL.is_set():
                SCAN_CANCEL.clear()
                _launch_finish("canceled", pct=0)
                return
            _launch_update(pct=20)
        # 2) 正常尺寸弹窗停留 1.5 秒：期间点右上角 ✕ 仍可取消，不退出、不拉起
        _launch_update(stage="restarting", pct=30)
        deadline = time.time() + LAUNCH_PRE_EXIT_SEC
        while time.time() < deadline:
            if LAUNCH_CANCEL.is_set():
                SCAN_CANCEL.clear()
                _launch_finish("canceled", pct=0)
                return
            time.sleep(0.05)
        # 3) 起中继进程（不加载 SteamAPI，主程序退出后它继续干活）
        try:
            _trigger_launch_watcher()
        except Exception:
            SCAN_CANCEL.clear()
            _launch_finish("failed", "spawn", pct=30)
            return
        _launch_update(stage="exiting", pct=100)
        time.sleep(LAUNCH_EXIT_DELAY)
        os._exit(0)                       # 主程序退出 → Steam 才会真正放掉 553850
    except Exception:
        try:
            SCAN_CANCEL.clear()
            _launch_finish("failed", "spawn", pct=0)
        except Exception:
            pass


def _game_pid():
    """helldivers2.exe 的进程号；没找到返回 0。"""
    try:
        import ctypes
        from ctypes import wintypes

        class PE32(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                        ("szExeFile", ctypes.c_char * 260)]
        k = ctypes.windll.kernel32
        snap = k.CreateToolhelp32Snapshot(0x00000002, 0)
        if snap and snap != -1:
            e = PE32()
            e.dwSize = ctypes.sizeof(PE32)
            try:
                ok = k.Process32First(snap, ctypes.byref(e))
                while ok:
                    if bytes(e.szExeFile).lower() == b"helldivers2.exe":
                        return int(e.th32ProcessID)
                    ok = k.Process32Next(snap, ctypes.byref(e))
            finally:
                k.CloseHandle(snap)
    except Exception:
        pass
    return 0


def attach_quit_loop():
    """「随游戏关闭而自动关闭软件」开着时：游戏进程退出 → 本软件退出。

    性能：不再每 2 秒扫一遍进程表。先用一次快照拿到 helldivers2.exe 的 PID 并 OpenProcess，
    之后只用 WaitForSingleObject(句柄, 1 秒) 挂着等（内核等待，约 0 占用），进程结束立刻返回；
    还没找到游戏时每 5 秒找一次，找到后再挂等待。开关关了就把句柄放掉、每 2 秒看一眼开关。
    """
    import ctypes
    SYNCHRONIZE = 0x00100000
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    WAIT_OBJECT_0 = 0
    WAIT_TIMEOUT = 0x102
    k = None
    try:
        k = ctypes.windll.kernel32
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k.WaitForSingleObject.restype = ctypes.c_uint32
        k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k.CloseHandle.argtypes = [ctypes.c_void_p]
    except Exception:
        return
    waiting = False                      # 是否已经挂上某个游戏进程的句柄
    since = 0.0
    while True:
        try:
            on = autoquit_get()
            if not on:
                waiting = False
                time.sleep(1.0)
                continue
            if not waiting:
                pid = _game_pid()
                if not pid:
                    time.sleep(5.0)      # 游戏还没开：5 秒找一次，开销可忽略
                    continue
                h = k.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
                if not h:
                    time.sleep(5.0)
                    continue
                since = time.time()
                # 挂等待：每次最多等 1 秒，期间可以感知开关关闭
                while True:
                    r = k.WaitForSingleObject(h, 1000)
                    if r == WAIT_OBJECT_0:
                        k.CloseHandle(h)
                        os._exit(0)          # 游戏进程已退出 → 本软件退出
                    if r != WAIT_TIMEOUT:
                        break
                    if not autoquit_get():
                        break
                    if time.time() - since > 12 * 3600:   # 保险：最长挂 12 小时重找一次
                        break
                k.CloseHandle(h)
        except Exception:
            time.sleep(2.0)


def launch_command():
    """写进 Steam「启动选项」的那一行：先拉起搜索器，再照常启动游戏（附加参数拼在 %command% 后面）。"""
    exe = os.path.abspath(sys.executable) if getattr(sys, "frozen", False) else ""
    if not exe:
        return ""
    extra = attach_args()
    cmd = CMD_PREFIX + chr(34) + exe + chr(34) + " & %command%"
    return cmd + ((" " + extra) if extra else "")


def attach_args():
    """附加启动参数（例如 +connect_lobby -1），原样拼在 %command% 后面。"""
    try:
        with open(os.path.join(HERE, ATTACH_ARGS_FILE), "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def set_attach_args(v):
    try:
        with open(os.path.join(HERE, ATTACH_ARGS_FILE), "w", encoding="utf-8") as fh:
            fh.write((v or "").strip())
        return True
    except Exception:
        return False


def _vdf_escape(v):
    return v.replace(BS, BS + BS).replace('"', BS + '"')


def _vdf_unescape(v):
    out, i = [], 0
    while i < len(v):
        if v[i] == BS and i + 1 < len(v):
            out.append(v[i + 1])
            i += 2
        else:
            out.append(v[i])
            i += 1
    return "".join(out)


def _steam_localconfig():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            steam = winreg.QueryValueEx(k, "SteamPath")[0]
    except Exception:
        return ""
    ud = os.path.join(steam, "userdata")
    best, best_t = "", 0
    try:
        for name in os.listdir(ud):
            p = os.path.join(ud, name, "config", "localconfig.vdf")
            if os.path.isfile(p):
                t = os.path.getmtime(p)
                if t > best_t:
                    best, best_t = p, t
    except Exception:
        pass
    return best


def _app_block(text, appid):
    """在 VDF 里找 "553850" 对应的 { } 区间，返回 (起, {, }) 下标。"""
    i = text.find('"%s"' % appid)
    while i >= 0:
        j = text.find("{", i)
        if j < 0:
            return None
        depth, k = 0, j
        while k < len(text):
            if text[k] == "{":
                depth += 1
            elif text[k] == "}":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        if depth == 0:
            return (i, j, k)
        i = text.find('"%s"' % appid, i + 1)
    return None


def steam_launch_get():
    """读 Steam 启动项里当前的值（读不到就返回空串）。"""
    p = _steam_localconfig()
    if not p:
        return ""
    try:
        text = open(p, "r", encoding="utf-8", errors="replace").read()
    except Exception:
        return ""
    blk = _app_block(text, str(APP_ID))
    if not blk:
        return ""
    body = text[blk[1]:blk[2]]
    m = re.search(r'"LaunchOptions"\s*"((?:[^"\\]|\\.)*)"', body)
    return _vdf_unescape(m.group(1)) if m else ""


def steam_launch_set(cmd):
    """把启动项写进 Steam 的 localconfig.vdf。Steam 在跑时不写（会被覆盖）。"""
    if steam_running():
        return False, "steam_running"
    p = _steam_localconfig()
    if not p:
        return False, "no_config"
    try:
        text = open(p, "r", encoding="utf-8", errors="replace").read()
    except Exception:
        return False, "read_fail"
    blk = _app_block(text, str(APP_ID))
    if not blk:
        return False, "no_app"
    i, j, k = blk
    body = text[j:k]
    esc = cmd.replace("\\", "\\\\").replace('"', '\\"')
    m = re.search(r'("LaunchOptions"\s*)"(?:[^"\\]|\\.)*"', body)
    if m:
        new_body = body[:m.start()] + m.group(1) + '"' + esc + '"' + body[m.end():]
    else:
        ins = '\n\t\t\t\t\t\t\t"LaunchOptions"\t\t"%s"' % esc
        pos = body.rfind("}")
        new_body = body[:pos] + ins + body[pos:]
    new_text = text[:j] + new_body + text[k:]
    try:
        import shutil
        shutil.copy2(p, p + ".hd2bak")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(new_text)
    except Exception as exc:
        return False, "write_fail: %s" % exc
    return True, ""


def cleanup_old():
    """清掉上次升级留下的 .old 文件（新进程启动时调用）。"""
    for fn in ("HD2LobbyBrowser.exe.old",):
        path = os.path.join(HERE, fn)
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass


def upgrade_apply(pkg):
    """先覆盖数据文件，再替换 exe；exe 替换失败会回滚，不改坏现有程序。"""
    exe = os.path.abspath(sys.executable) if getattr(sys, "frozen", False) else ""
    if not exe or not os.path.exists(exe):
        return False, "非 exe 运行，跳过替换"
    new_exe = pkg.get("exe") if isinstance(pkg, dict) else pkg
    if not new_exe or not os.path.exists(new_exe):
        return False, "更新包里的 exe 不见了"

    done = 0
    for name, path in (pkg.get("extra") or []) if isinstance(pkg, dict) else []:
        try:
            shutil.copy2(path, os.path.join(HERE, name))
            done += 1
        except Exception:
            pass                                  # 单个数据文件失败不阻断整体

    old = exe + ".old"
    try:
        if os.path.exists(old):
            os.remove(old)
        os.rename(exe, old)
    except Exception as exc:
        return False, "改名失败: %s" % exc
    try:
        shutil.copy2(new_exe, exe)
    except Exception as exc:
        try:
            os.rename(old, exe)
        except Exception:
            pass
        return False, "写入新版本失败: %s" % exc
    shutil.rmtree(os.path.dirname(new_exe), ignore_errors=True)
    return True, "已更新主程序 + %d 个数据文件" % done


RESTART_STATE = {"error": ""}
UPGRADE_PROGRESS = {"active": False, "got": 0, "total": 0, "url": ""}


def _fresh_instance():
    """8731–8760 里有没有「版本号不等于当前进程」的实例：说明新版已经起来了。"""
    for port in range(8731, 8761):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/api/self" % port, timeout=0.5) as r:
                data = json.loads(r.read().decode("utf-8"))
        except Exception:
            continue
        if isinstance(data, dict) and data.get("v") not in (None, VERSION):
            return port
    return 0


def restart_app():
    """启动新进程并等它接管，失败不回滚。

    旧逻辑只观察 6 秒，新 exe 被杀软拦住（python311.dll 那类）就自动回滚到旧版，
    结果用户永远停在旧版本。现在：最多等 20 秒、失败重试一次、**不回滚**；
    真起不来就把提示写进 RESTART_STATE 让界面显示，旧版留在 .old 里可手动恢复。
    """
    exe = os.path.abspath(sys.executable) if getattr(sys, "frozen", False) else ""
    if not exe or not os.path.exists(exe):
        os._exit(0)
        return
    time.sleep(2.0)                       # 等杀软扫完刚替换的 exe
    reason = ""
    for _attempt in (1, 2):
        try:
            proc = subprocess.Popen([exe], cwd=os.path.dirname(exe), close_fds=True,
                                       creationflags=NO_WINDOW)
        except Exception as exc:
            reason = "启动新版本失败：%s" % exc
            time.sleep(1.5)
            continue
        started = False
        for _ in range(80):               # 最多 20 秒
            time.sleep(0.25)
            if _fresh_instance():
                started = True
                break
            if proc.poll() is not None:
                reason = "新版本启动后立刻退出（多半被杀软拦住了）"
                break
        else:
            if proc.poll() is None:       # 进程活着但没探到端口，也当它起来了
                started = True
        if started:
            os._exit(0)
        time.sleep(1.5)
    RESTART_STATE["error"] = (
        "新版已替换，但没能启动（%s）。请关掉安全软件的提示后，手动双击同目录的 "
        "HD2LobbyBrowser.exe；旧版备份在 HD2LobbyBrowser.exe.old。" % (reason or "未知原因"))


def pick_port(start=8731):
    for p in range(start, start + 20):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    return start


def existing_instance():
    """端口 8731 上已经有本工具在跑就复用，避免多开一堆实例。"""
    import urllib.error
    for port in range(8731, 8736):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/api/self" % port, timeout=0.6) as r:
                data = json.loads(r.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("v") == VERSION:
                return "http://127.0.0.1:%d/" % port
        except Exception:
            continue
    return None


def main():
    global STEAM, LATENCY, STATS, FAILS
    log = []
    def say(msg):
        log.append(msg)
        try:
            print(msg, flush=True)
        except Exception:
            pass
    say("HD2 大厅搜索器 V15")
    alive = existing_instance()
    if alive and not os.environ.get("HD2_FORCE_NEW"):
        say("already running: " + alive)
        if not os.environ.get("HD2_NO_BROWSER"):
            webbrowser.open(alive)
        return
    STEAM = SteamLobbies()
    LATENCY = Latency()
    STATS = PlanetStats()
    FAILS = JoinFailures()
    if STEAM.ok:
        say("Steam OK, SteamID: %s" % STEAM.self_id)
        LATENCY.warm()
        STATS.warm()
    else:
        say("!! " + STEAM.err)
    port = pick_port()
    threading.Thread(target=check_update, daemon=True).start()
    warm_effect_catalog()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = "http://127.0.0.1:%d/" % port
    say("URL: " + url)
    try:
        with open(os.path.join(HERE, "startup.log"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(log))
    except Exception:
        pass
    if not os.environ.get("HD2_NO_BROWSER"):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        STEAM.shutdown()


if __name__ == "__main__":
    main()
