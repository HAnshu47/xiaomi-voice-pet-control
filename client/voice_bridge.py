"""小爱语音 -> Home Assistant 桥接（单文件）。

原理：用小米账号登录小米云（全程 443 端口），轮询小爱音箱的对话记录接口，
识别到口令后调用本地 HA 的脚本，再由小爱按训练计划/场景正常播报。

用法（在 D:\\xiaomi 下）：
    venv-voice\\Scripts\\python.exe voice_bridge.py --login     # 首次：按提示用浏览器 passToken 免密登录
    venv-voice\\Scripts\\python.exe voice_bridge.py --login --password   # 备选：账号密码登录（易触发风控）
    venv-voice\\Scripts\\python.exe voice_bridge.py --devices   # 列出小爱音箱，确认名字和型号
    venv-voice\\Scripts\\python.exe voice_bridge.py --probe 60  # 监听 60 秒，验证口令是否出现在记录里
    venv-voice\\Scripts\\python.exe voice_bridge.py --run       # 正式常驻运行

口令配置：voice_bridge.json（与脚本同目录）。修改后保存即自动生效，无需重启。
格式：{"commands": [{"keywords": ["关键词1", "关键词2"], "script": "ha脚本名"}]}
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path

# ---------------------------------------------------------------------------
# 配置区（按需修改）
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent


def _token_home() -> Path:
    """令牌存放目录：优先用户目录，避免更新/重装 app 目录时被覆盖或丢失。

    之前把 .mi.token 放在程序目录，重新解压安装包覆盖 app/ 时令牌就没了，
    表现是面板显示「已登录」但轮询一直 401（口令完全没反应）。
    """
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    d = (Path(base) / "XiaoAiPetControl") if base else (Path.home() / ".xiaoaipetcontrol")
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001
        d = BASE_DIR
    return d


TOKEN_PATH = str(_token_home() / ".mi.token")      # 小米登录令牌（含密码派生物，勿外传）
# 旧版可能残留的令牌位置，仅用于一次性迁移
LEGACY_TOKEN_PATHS = [BASE_DIR / ".mi.token", Path(r"D:\xiaomi\.mi.token")]
STATE_PATH = BASE_DIR / "voice_bridge.state"      # 记录已处理到哪条，重启不会重复触发
LOG_PATH = BASE_DIR / "voice_bridge.log"

MI_USER = ""            # 小米账号（手机号/邮箱）；留空则 --login 时交互输入
MI_PASS = ""            # 小米密码；建议留空，--login 时交互输入更安全

SPEAKER = ""            # 小爱音箱名称或 deviceID；留空 = 自动选第一台

# 口令配置放在 voice_bridge.json 里，改完保存自动生效（无需重启）
COMMANDS_JSON = BASE_DIR / "voice_bridge.json"

DEFAULT_COMMANDS = [
    # 直接调设备服务，不再依赖 scripts.yaml（旧版指向 script.cat_feed 但脚本并不存在，
    # HA 对不存在的实体返回 200 空数组，表现为「喊了没反应」）
    {"keywords": ["打扫猫砂盆", "清理猫砂盆", "铲屎", "自动清洁"],
     "service": "button/press",
     "data": {"entity_id": "button.quan_zi_dong_mao_ce_suo_max_start_resume_cleaning"},
     "cooldown": 15},
    {"keywords": ["喂猫", "加餐", "添加猫粮", "喂猫粮", "加点猫粮", "补充猫粮",
                  "再喂一次", "再来一份", "出粮", "加粮", "喂点粮"],
     "service": "select/select_option",
     "data": {"entity_id": "select.manual_feed", "option": "1/10th Cup (10g)"},
     "cooldown": 30, "kind": "feed"},
    {"keywords": ["倒猫砂", "猫砂倒", "清空猫砂"],
     "service": "button/press",
     "data": {"entity_id": "button.quan_zi_dong_mao_ce_suo_max_dump_litter"}},
    {"keywords": ["洗猫砂盆", "清洗猫砂盆", "洗猫砂", "清洗猫砂"],
     "service": "button/press",
     "data": {"entity_id": "button.quan_zi_dong_mao_ce_suo_max_start_maintenance_mode"}},
]

HA_BASE = "http://127.0.0.1:8123"
# 自签 token 的凭据来源在 HA_CONFIG_DIR 定义之后（见 _ha_auth_file）

# Web 管理面板（口令管理/设备功能/测试/日志）。绑定本机回环，局域网不可见
PANEL_HOST = "127.0.0.1"
PANEL_PORT = int(os.environ.get("VB_PANEL_PORT", "8124"))   # 端口冲突时可用环境变量改

POLL_INTERVAL = 1.5     # 轮询间隔（秒）。低于 1 秒有风控风险
COOLDOWN = 6.0          # 同一脚本两次触发的最小间隔（秒），防连喊重复执行
MAX_BACKOFF = 20        # 出错后的最大退避（秒）；太快重试有风控，太慢会漏口令
# ---------------------------------------------------------------------------

# 直连小米云（本机已实测可达）；若走公司代理，把下面设为 True
USE_ENV_PROXY = False

LATEST_ASK_API = ("https://userprofile.mina.mi.com/device_profile/v2/conversation"
                  "?hardware={hardware}&timestamp={timestamp}&limit=3")
UA_MINA = ("MiHome/6.0.103 (com.xiaomi.mihome; build:6.0.103.1; iOS 14.4.0) "
           "Alamofire/6.0.103 MICO/iOSApp/appStore/6.0.103")

log = logging.getLogger("voice_bridge")

# 进程启动时刻（毫秒）。用于前缀水位线：启动前的历史口令不重放。
PROCESS_START_MS = int(time.time() * 1000)


def migrate_token() -> None:
    """把旧位置残留的 .mi.token 搬到用户目录（仅当新位置缺失/为空时）。

    幂等：每次启动都跑一遍，新位置已有有效令牌就直接跳过。
    """
    new = Path(TOKEN_PATH)
    try:
        if new.is_file() and new.stat().st_size > 20:
            return
    except Exception:  # noqa: BLE001
        pass
    for old in LEGACY_TOKEN_PATHS:
        try:
            if not (old.is_file() and old.stat().st_size > 20):
                continue
            new.write_bytes(old.read_bytes())
            try:
                os.chmod(new, 0o600)
            except Exception:  # noqa: BLE001
                pass
            log.info("已把登录令牌迁移到 %s（原位置 %s）", new, old)
            return
        except Exception:  # noqa: BLE001
            continue


def _save_commands(cmds: list) -> None:
    COMMANDS_JSON.write_text(
        json.dumps({"commands": cmds}, ensure_ascii=False, indent=2),
        encoding="utf-8")


def load_commands() -> list:
    """从 voice_bridge.json 读口令配置；文件不存在则创建默认配置。

    每条口令：keywords 必填；动作二选一：
      - script: HA 脚本 ID（script.xxx）
      - service: 直接调 HA 服务，如 "button/press"，data 里带 entity_id 等参数
    可选：
      - cooldown: 该口令自己的冷却秒数
      - kind: "feed" 表示喂食类，走喂食硬限额（每日上限/最小间隔/急停锁定）
    """
    if not COMMANDS_JSON.is_file():
        _save_commands(DEFAULT_COMMANDS)
        return [dict(c) for c in DEFAULT_COMMANDS]
    try:
        data = json.loads(COMMANDS_JSON.read_text(encoding="utf-8"))
        cmds = []
        for c in data.get("commands", []):
            if not isinstance(c, dict):
                continue
            kws = [str(k).strip() for k in c.get("keywords", []) if str(k).strip()]
            if not kws or not (c.get("script") or c.get("service")):
                continue
            # 整条复制，不再按白名单挑字段：cooldown / kind / allow_negative
            # 已经在这里被静默丢过三次，新增字段不该再踩同一个坑。
            entry: dict = dict(c)
            entry["keywords"] = kws
            if "cooldown" in entry:
                try:
                    entry["cooldown"] = float(entry["cooldown"])
                except (TypeError, ValueError):
                    entry.pop("cooldown", None)
            cmds.append(entry)
        if cmds:
            return cmds
        log.warning("voice_bridge.json 里没有有效指令，沿用内置默认")
    except Exception as e:  # noqa: BLE001
        log.warning("voice_bridge.json 解析失败(%s)，沿用内置默认", e)
    return [dict(c) for c in DEFAULT_COMMANDS]


COMMANDS = load_commands()


def setup_logging(verbose: bool) -> None:
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    fh = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(fh)
    _ring.setFormatter(fmt)
    log.addHandler(_ring)


class _RingHandler(logging.Handler):
    """保留最近 N 条日志给 Web 面板展示。"""

    def __init__(self, cap: int = 300):
        super().__init__()
        self.buf: deque = deque(maxlen=cap)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.buf.append(self.format(record))
        except Exception:  # noqa: BLE001
            pass


_ring = _RingHandler()


# ---------------------------------------------------------------------------
# HA 调用（自签 access token，每 20 分钟自动续）
# ---------------------------------------------------------------------------
_ha_token = {"value": "", "exp": 0.0}
_ha_warn_at = 0.0        # 上次「HA 拉取失败」告警时间，用于降噪


def _ha_ensure_owner() -> None:
    """客户端全新配置时 HA 尚未 onboarding：自动创建 owner 并换出 refresh_token。

    开发机上是手动注册的；分发的客户端必须全自动。_ha_make_token 需要
    .storage/auth 里存在 owner 的 refresh_token，而 onboarding 的 users
    步骤只建用户，令牌要再走 /api/auth/token 才会生成。
    """
    import secrets as _secrets
    from urllib import request as _ureq
    from urllib.parse import urlencode as _urlencode

    def _owners_with_token() -> bool:
        try:
            data = json.loads(Path(HA_AUTH_FILE).read_text(encoding="utf-8"))["data"]
            owners = {u["id"] for u in data["users"] if u.get("is_owner")}
            tokens = data["refresh_tokens"]
            if isinstance(tokens, dict):
                tokens = list(tokens.values())
            return any(t.get("user_id") in owners for t in tokens)
        except Exception:
            return False

    if _owners_with_token():
        return

    creds_file = HA_CONFIG_DIR / ".owner.json"
    creds = {}
    if creds_file.is_file():
        try:
            creds = json.loads(creds_file.read_text(encoding="utf-8"))
        except Exception:
            creds = {}
    if not creds.get("password"):
        creds = {"username": "owner", "password": _secrets.token_urlsafe(12)}
        try:
            creds_file.write_text(
                json.dumps({"username": creds["username"],
                            "password": creds["password"],
                            "说明": "浏览器登录 HA 用的凭据（面板 OAuth 授权也会用到）"},
                           ensure_ascii=False, indent=2),
                encoding="utf-8")
        except Exception:
            pass

    def _exchange(payload: dict) -> bool:
        req = _ureq.Request(
            f"{HA_BASE}/auth/token", method="POST",
            data=_urlencode(payload).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            _ha_open(req, 20).read()
            return True
        except Exception as e:
            log.warning("HA 换取 refresh_token 失败: %s", e)
            return False

    def _login_flow_token(username: str, password: str) -> bool:
        """HA 2023.7+ 已移除 password grant，只能走 login_flow 拿 code 再换令牌。"""
        body = {"handler": ["homeassistant", None], "redirect_uri": f"{HA_BASE}/",
                "client_id": f"{HA_BASE}/"}
        try:
            req = _ureq.Request(
                f"{HA_BASE}/auth/login_flow", method="POST",
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"})
            flow = json.loads(_ha_open(req, 20).read().decode())
            req2 = _ureq.Request(
                f"{HA_BASE}/auth/login_flow/{flow['flow_id']}", method="POST",
                data=json.dumps({"username": username, "password": password,
                                 "client_id": f"{HA_BASE}/"}).encode(),
                headers={"Content-Type": "application/json"})
            res = json.loads(_ha_open(req2, 20).read().decode())
            code = res.get("result")
            if res.get("type") == "create_entry" and code:
                return _exchange({"grant_type": "authorization_code",
                                  "code": code, "client_id": f"{HA_BASE}/"})
            log.warning("HA 登录流程未完成: %s", res.get("type") or res)
            return False
        except Exception as e:
            log.warning("HA login_flow 失败: %s", e)
            return False

    if not ha_alive():
        return

    created = False
    try:
        data = json.loads(Path(HA_AUTH_FILE).read_text(encoding="utf-8"))["data"]
        created = any(u.get("is_owner") for u in data["users"])
    except Exception:
        pass

    if created:
        # owner 已存在（上次 onboarding 只建了用户）：登录流程换 refresh_token
        _login_flow_token(creds["username"], creds["password"])
    else:
        # 全新配置：onboarding 建用户，响应带 auth_code，直接换 token
        try:
            req = _ureq.Request(
                f"{HA_BASE}/api/onboarding/users", method="POST",
                data=json.dumps({"name": "管理员", "username": creds["username"],
                                 "password": creds["password"],
                                 "language": "zh-Hans",
                                 "client_id": f"{HA_BASE}/"}).encode(),
                headers={"Content-Type": "application/json"})
            resp = json.loads(_ha_open(req, 20).read().decode())
            log.info("HA 首次初始化：已自动创建 owner 账号（凭据在 config/.owner.json）")
            code = resp.get("auth_code")
            if code:
                _exchange({"grant_type": "authorization_code", "code": code,
                           "client_id": f"{HA_BASE}/"})
            else:
                _login_flow_token(creds["username"], creds["password"])
        except Exception as e:
            log.warning("HA onboarding 自动完成失败: %s", e)
            return

    for _ in range(15):                             # 等待 .storage/auth 落盘
        if _owners_with_token():
            return
        time.sleep(1)
    log.warning("HA 令牌已请求但 .storage/auth 未出现 owner refresh_token")


def _ha_make_token() -> str:
    import jwt  # pyjwt，装在 venv-voice 里

    _ha_ensure_owner()
    data = json.loads(Path(HA_AUTH_FILE).read_text(encoding="utf-8"))["data"]
    tokens = data["refresh_tokens"]
    if isinstance(tokens, dict):
        tokens = list(tokens.values())
    owner_ids = {u["id"] for u in data["users"] if u.get("is_owner")}
    rt = next(t for t in tokens if t["user_id"] in owner_ids)
    now = int(time.time())
    payload = {"iss": rt["id"], "iat": now, "exp": now + 1800,
               "sub": rt["user_id"], "type": "access_token"}
    return jwt.encode(payload, rt["jwt_key"], algorithm="HS256")


_HA_OPENER = None


def _ha_open(req, timeout: int = 15):
    """所有本机 HA 请求都绕过系统代理，否则会被 http_proxy 环境变量劫持。"""
    global _HA_OPENER
    from urllib import request as urlrequest

    if _HA_OPENER is None:
        _HA_OPENER = urlrequest.build_opener(urlrequest.ProxyHandler({}))
    return _HA_OPENER.open(req, timeout=timeout)

def _ha_token_get() -> str:
    if not _ha_token["value"] or time.time() > _ha_token["exp"]:
        _ha_token["value"] = _ha_make_token()
        _ha_token["exp"] = time.time() + 1200
    return _ha_token["value"]


def call_ha(action: str, data: dict) -> tuple[int, str]:
    """调用 HA 服务（如 script/turn_on、button/press），返回 (http状态码, 响应)。不抛异常。"""
    from urllib import error as urlerror, request as urlrequest

    url = f"{HA_BASE}/api/services/{action}"
    req = urlrequest.Request(
        url, method="POST",
        data=json.dumps(data).encode(),
        headers={"Authorization": f"Bearer {_ha_token_get()}",
                 "Content-Type": "application/json"},
    )
    try:
        with _ha_open(req, 15) as r:
            return r.status, r.read().decode("utf-8", "replace")[:200]
    except urlerror.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:200]
    except Exception as e:  # noqa: BLE001
        return 0, f"{type(e).__name__}: {e}"


def exec_command(cmd: dict) -> tuple[int, str]:
    """执行一条口令映射：优先 script，其次直接调设备服务。"""
    if cmd.get("script"):
        return call_ha("script/turn_on", {"entity_id": f"script.{cmd['script']}"})
    if cmd.get("service"):
        return call_ha(cmd["service"], dict(cmd.get("data") or {}))
    return 0, "口令映射缺少 script/service 字段"


# ---------------------------------------------------------------------------
# 微信通知（PushPlus）：口令执行成功/失败异步推送，失败静默降级不阻塞监听
# 凭据存用户目录，不入库、覆盖 app 目录也不丢
# ---------------------------------------------------------------------------
NOTIFY_PATH = _token_home() / "notify.json"
PUSHPLUS_URL = "http://www.pushplus.plus/send"


def load_notify_cfg() -> dict:
    try:
        d = json.loads(NOTIFY_PATH.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return {"token": str(d.get("token") or "").strip(),
                    "enabled": bool(d.get("enabled", True))}
    except Exception:  # noqa: BLE001
        pass
    return {"token": "", "enabled": True}


def save_notify_cfg(token: str, enabled: bool) -> None:
    try:
        NOTIFY_PATH.write_text(
            json.dumps({"token": token.strip(), "enabled": enabled}, ensure_ascii=False),
            encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log.warning("保存微信通知配置失败: %s", str(e)[:120])


def pushplus_send(title: str, content: str, token: str) -> tuple[bool, str]:
    """同步调用 PushPlus，返回 (是否成功, 说明)。供后台线程与测试接口共用。"""
    from urllib import request as urlrequest
    payload = json.dumps({"token": token, "title": title,
                          "content": content, "template": "txt"}).encode("utf-8")
    req = urlrequest.Request(PUSHPLUS_URL, data=payload, method="POST",
                             headers={"Content-Type": "application/json"})
    try:
        with urlrequest.urlopen(req, timeout=8) as r:
            resp = json.loads(r.read().decode("utf-8", "replace"))
        if resp.get("code") == 200:
            return True, "已发送"
        return False, str(resp.get("msg") or resp)[:160]
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {str(e)[:120]}"


def _notify_worker(title: str, content: str, token: str) -> None:
    ok, msg = pushplus_send(title, content, token)
    if ok:
        log.info("微信通知已发送：%s", title)
    else:
        log.warning("微信通知被拒（不影响口令）：%s", msg)


def send_notify(title: str, content: str) -> None:
    """后台线程异步发送，绝不阻塞监听循环；未配置或关闭时直接返回。"""
    cfg = load_notify_cfg()
    if not cfg["enabled"] or not cfg["token"]:
        return
    threading.Thread(target=_notify_worker, args=(title, content, cfg["token"]),
                     daemon=True).start()


# 集成 -> 品牌显示名。按实体「所属 HA 集成」分品牌，避免厂商名把同一
# 集成的设备拆散（如小米米家集成下厂商有 小米/米家/小白 等多种）。
# 集成列表从 HA config_entries 动态获取，新装的品牌集成（如德业）自动出现。
BRAND_LABELS = {"xiaomi_home": "小米米家", "xiaomi_miot": "小米米家",
                "miio": "小米米家", "xiaomi": "小米米家", "mijia": "小米米家",
                "petkit": "小佩 PetKit", "tuya": "涂鸦",
                "deye_dehumidifier": "德业 Deye"}
_ha_titles = {}                        # 集成域名 -> 集成显示名（config entry title）
_ha_emap = {"value": {}, "exp": 0.0}   # 实体 -> 集成 映射缓存


def _ha_integration_map() -> dict:
    """返回 {entity_id: 集成域名}，同时填充 _ha_titles（域名 -> 显示名）。

    分两步：先从 /api/config/config_entries/entry 拿真实安装的集成，
    再用一次模板调用把每个集成的实体批量反查出来，缓存 10 分钟。
    """
    if _ha_emap["value"] and time.time() < _ha_emap["exp"]:
        return _ha_emap["value"]
    from urllib import request as urlrequest

    heads = {"Authorization": f"Bearer {_ha_token_get()}",
             "Content-Type": "application/json"}
    try:
        req = urlrequest.Request(f"{HA_BASE}/api/config/config_entries/entry",
                                 headers=heads)
        with _ha_open(req, 20) as r:
            entries = json.loads(r.read().decode("utf-8", "replace"))
        doms = sorted({e["domain"] for e in entries if e.get("domain")})
        _ha_titles.clear()
        for e in entries:
            title = (e.get("title") or e["domain"]).strip()
            _ha_titles.setdefault(e["domain"], title)

        parts = ", ".join(f"'{d}'" for d in doms)
        tpl = (
            "{% set ns = namespace(out={}) %}"
            f"{{% for dom in [{parts}] %}}"
            "{% for eid in integration_entities(dom) %}"
            "{% set ns.out = dict(ns.out, **{eid: dom}) %}"
            "{% endfor %}{% endfor %}{{ ns.out | to_json }}"
        )
        req2 = urlrequest.Request(
            f"{HA_BASE}/api/template", method="POST",
            data=json.dumps({"template": tpl}).encode(), headers=heads,
        )
        with _ha_open(req2, 30) as r:
            _ha_emap["value"] = json.loads(r.read().decode("utf-8", "replace"))
        _ha_emap["exp"] = time.time() + 600
    except Exception as e:  # noqa: BLE001
        log.warning("拉取集成映射失败(品牌将按厂商显示，HA 就绪后自动恢复): %s", e)
        _ha_emap["exp"] = time.time() + 15   # 失败很快重试，别让用户刷新 1 分钟才恢复
    return _ha_emap["value"]


def ha_get_states() -> list:
    """拉取 HA 实体列表（面板用），只保留可直接操作的域。"""
    global _ha_warn_at
    from urllib import error as urlerror, request as urlrequest

    req = urlrequest.Request(
        f"{HA_BASE}/api/states",
        headers={"Authorization": f"Bearer {_ha_token_get()}"},
    )
    try:
        with _ha_open(req, 15) as r:
            states = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        # HA 没启动时会被反复调用，60 秒内只提醒一次，避免刷屏
        if time.time() - _ha_warn_at > 60:
            _ha_warn_at = time.time()
            if ha_starting():
                log.info("HA 正在启动中，实体列表就绪后自动加载（连接暂不可用属正常）")
            else:
                log.warning("拉取 HA 实体失败（HA 未运行？去集成中心点「启动 Home Assistant」）: %s", e)
        return []
    keep = {"button", "select", "switch", "vacuum", "script", "fan", "light",
            "humidifier", "climate"}
    out = []
    for s in states:
        domain = s["entity_id"].split(".", 1)[0]
        if domain not in keep:
            continue
        item = {"entity_id": s["entity_id"], "domain": domain,
                "name": s.get("attributes", {}).get("friendly_name", s["entity_id"])}
        if domain == "select":
            item["options"] = s.get("attributes", {}).get("options", [])
        if domain == "switch":
            item["state"] = s.get("state")
        out.append(item)

    # 设备名归属：REST states 不带设备信息，用 /api/template 一次拿全
    # 注意：Jinja 循环内 set 不出作用域，必须用 namespace 带出循环
    tpl = (
        "{% set ns = namespace(out={}) %}"
        "{% for s in states %}{% set did = device_id(s.entity_id) %}"
        "{% if did %}{% set dev = device_attr(did, 'name_by_user') or "
        "device_attr(did, 'name') or did %}"
        "{% set ns.out = dict(ns.out, **{s.entity_id: {'d': dev, 'b': "
        "device_attr(did, 'manufacturer') or ''}}) %}"
        "{% endif %}{% endfor %}{{ ns.out | to_json }}"
    )
    dmap = {}
    try:
        req2 = urlrequest.Request(
            f"{HA_BASE}/api/template", method="POST",
            data=json.dumps({"template": tpl}).encode(),
            headers={"Authorization": f"Bearer {_ha_token_get()}",
                     "Content-Type": "application/json"},
        )
        with _ha_open(req2, 20) as r:
            dmap = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        log.warning("拉取设备分组失败(改用扁平模式): %s", e)

    emap = _ha_integration_map()
    for item in out:
        info = dmap.get(item["entity_id"]) or {}
        if item["domain"] == "script":
            item["brand"] = "脚本"
            item["device"] = item["name"]
        else:
            dom = emap.get(item["entity_id"])
            if dom:
                item["brand"] = BRAND_LABELS.get(dom) or _ha_titles.get(dom) or dom
            else:
                mfr = str(info.get("b", "")).strip()
                item["brand"] = mfr or "其他设备"
            item["device"] = str(info.get("d", "")).strip() or item["name"]

    out.sort(key=lambda x: (x["brand"], x["device"], x["name"]))
    return out


# ---------------------------------------------------------------------------
# 小米登录与对话记录
# ---------------------------------------------------------------------------
async def _login_via_passtoken(account) -> bool:
    """用浏览器 passToken 直接完成 micoapi 登录。

    不走 account.login()（那条路在 passToken 被拒时会退回密码+OTP，
    把真实失败原因掩盖掉）。这里直接调 serviceLogin，把小米的原始
    响应打出来；code==0 就手动换取 serviceToken 并落盘。
    """
    resp = await account._serviceLogin('serviceLogin?sid=micoapi&_json=true')
    log.debug("serviceLogin(passToken) 原始响应: %s", str(resp)[:600])
    if resp.get('code') != 0:
        print(f"\n[passToken 未被小米接受] 原始响应：{str(resp)[:400]}")
        print("常见原因：1) 复制的不是 account.xiaomi.com 域下的 passToken；"
              "2) 浏览器里是旧登录态，需重新登录后再复制；3) 复制时被截断")
        return False
    try:
        for key in ('userId', 'passToken', 'location', 'nonce', 'ssecurity'):
            if key not in resp:
                raise Exception(f"响应缺少字段 {key}：{str(resp)[:300]}")
        account.token['userId'] = resp['userId']
        account.token['passToken'] = resp['passToken']
        service_token = await account._securityTokenService(
            resp['location'], resp['nonce'], resp['ssecurity'])
        account.token['micoapi'] = (resp['ssecurity'], service_token)
        await account.token_store.save_token(account.token)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"\n[passToken 被接受，但换取 serviceToken 失败] {e}")
        return False


class _NoLogin(Exception):
    """无可用令牌且不允许交互登录（--run 交给面板登录接管）。"""


async def build_session(use_password: bool = False, interactive: bool = True) -> tuple:
    """返回 (account, cookie_dict, hardware, device_id, speaker_name)。

    登录优先级：
    1. 已保存的令牌（.mi.token，含 passToken，可免密续登录）
    2. 浏览器 passToken 辅助（不需要密码；interactive=False 时不问，
       抛 _NoLogin，由面板登录接管）
    3. 账号+密码登录（仅 --password 时才问，且易触发小米风控）
    """
    from miservice import MiAccount, MiNAService

    user, pwd = MI_USER, MI_PASS
    if use_password and (not user or not pwd):
        user = user or input("小米账号（手机号/邮箱）: ").strip()
        pwd = pwd or input("小米密码: ").strip()

    async def _new_account() -> "MiAccount":
        return MiAccount(None, user, pwd, token_store=TOKEN_PATH)

    def _logged_in(acct: "MiAccount") -> bool:
        return bool(acct.token and "micoapi" in acct.token)

    account = await _new_account()

    # 1) 尝试已保存的令牌：login() 会带 passToken 调 serviceLogin，
    #    有效则直接换新 serviceToken，全程不需要密码
    stored = await account.token_store.load_token()
    if stored:
        account.token = stored
        if await account.login("micoapi"):
            log.info("使用已保存的令牌登录成功")
        elif not use_password:
            # login() 失败时会清空 token，重建一个干净的账号对象
            account = await _new_account()

    # 2) 没有可用令牌且未指定 --password → 浏览器 passToken 辅助
    if not _logged_in(account) and not use_password:
        if not interactive:
            raise _NoLogin()
        print("\n" + "=" * 60)
        print("需要浏览器辅助登录一次（不需要输入密码）：")
        print("1. 用浏览器打开 https://account.xiaomi.com 并登录同一个账号")
        print("2. 按 F12 -> Application(应用) -> Cookies -> https://account.xiaomi.com")
        print("3. 找到并复制两个值：passToken（长字符串）和 userId（纯数字）")
        print("=" * 60)
        pass_token = input("粘贴 passToken: ").strip()
        user_id = input("粘贴 userId: ").strip()
        if not pass_token or not user_id:
            raise SystemExit("未提供 passToken/userId，登录中止")
        from miservice.miaccount import get_random
        account = await _new_account()
        account.token = {"deviceId": get_random(16).upper(),
                         "userId": user_id, "passToken": pass_token}
        if not await _login_via_passtoken(account):
            raise SystemExit("passToken 登录失败，见上方原始响应；"
                             "也可以稍后用 --password 走密码登录"
                             "（若提示「非法请求」10012，等 1~2 小时风控冷却）")

    # 3) --password 指定时走传统密码登录
    if not _logged_in(account):
        if not await account.login("micoapi"):
            raise SystemExit(f"密码登录失败：{account._login_error}\n"
                             "若提示「非法请求」(10012)，等 1~2 小时风控冷却后重试")

    token = account.token

    mina = MiNAService(account)
    lst = (await mina.device_list()) or []   # 此版本 device_list 直接返回列表
    speakers = [{"name": d.get("name", ""), "id": d.get("deviceID"),
                 "hardware": d.get("hardware"), "did": d.get("miotDID", {})}
                for d in lst]
    if not speakers:
        raise SystemExit("账号下没有找到小爱音箱")

    chosen = None
    if SPEAKER:
        for s in speakers:
            if SPEAKER in (s["name"], s["id"]):
                chosen = s
                break
        if chosen is None:
            raise SystemExit(f"找不到叫「{SPEAKER}」的音箱。现有：{speakers}")
    else:
        chosen = speakers[0]
    log.info("使用音箱：%s (%s, %s)", chosen["name"], chosen["hardware"], chosen["id"][:12])

    # 关键：deviceId cookie 必须是音箱自己的 deviceID（uuid），
    # 用登录生成的随机 id 会查不到任何对话记录
    cookie = {"userId": token["userId"],
              "serviceToken": token["micoapi"][1],
              "deviceId": chosen["id"]}
    _speaker_info.update({"name": chosen["name"], "hardware": chosen["hardware"],
                          "id": chosen["id"]})
    return account, cookie, chosen["hardware"], chosen["id"], chosen["name"]


def _parse_json(raw: bytes) -> dict:
    txt = raw.decode("utf-8", "replace").strip()
    if txt.startswith("&&&START&&&"):
        txt = txt[11:]
    return json.loads(txt or "{}")


async def _relogin_cookie(old_cookie: dict) -> dict:
    """serviceToken 过期时，用本地保存的 passToken 重新换一份，返回新 cookie。

    passToken 通常几个月才过期，所以绝大多数「401 失效」都能这样无感续期；
    连它也失效了才需要人工在面板「账号」页重新登录（此时抛异常）。
    """
    from miservice import MiAccount, MiNAService

    account = MiAccount(None, "", "", token_store=TOKEN_PATH)
    stored = await account.token_store.load_token()
    if not stored:
        raise RuntimeError("本地没有保存的令牌")
    account.token = stored
    if not await account.login("micoapi"):
        raise RuntimeError(f"重登被拒: {getattr(account, '_login_error', '')[:120]}")
    token = account.token
    mina = MiNAService(account)
    lst = (await mina.device_list()) or []
    chosen = next((d for d in lst if d.get("deviceID") == old_cookie.get("deviceId")), None)
    if chosen is None:
        chosen = next((d for d in lst
                       if d.get("deviceID") == _speaker_info.get("id")
                       or d.get("hardware") == _speaker_info.get("hardware")), None)
    if chosen is None:
        raise RuntimeError("重登成功但找不到原来的音箱")
    log.info("自动重登成功（音箱 %s）", chosen.get("name"))
    return {"userId": token["userId"],
            "serviceToken": token["micoapi"][1],
            "deviceId": chosen.get("deviceID")}


_last_relogin = 0.0   # 上次自动重登尝试时间（限流，5 分钟内不重复）


async def fetch_records(cookie: dict, hardware: str) -> list[dict]:
    from miservice.biohttp import ClientSession

    url = LATEST_ASK_API.format(hardware=hardware, timestamp=int(time.time() * 1000))
    async with ClientSession() as s:
        async with s.get(url, cookies=cookie, headers={"User-Agent": UA_MINA}) as r:
            if r.status != 200:
                raise RuntimeError(f"对话接口 HTTP {r.status}")
            data = _parse_json(await r.read())
    if data.get("code") != 0:
        raise RuntimeError(f"对话接口返回异常: {str(data)[:200]}")
    inner = json.loads(data.get("data") or "{}")
    return inner.get("records") or []


# ---------------------------------------------------------------------------
# 状态持久化与分发
# ---------------------------------------------------------------------------
def load_state() -> dict:
    if STATE_PATH.is_file():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {"last_time": 0, "request_ids": [], "cooldowns": {}}


def save_state(st: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(st), encoding="utf-8")
    tmp.replace(STATE_PATH)


# ---------------------------------------------------------------------------
# 喂食硬限额（写盘持久化，重启/重装 CLI 都不会清零）
# 教训：喂食器一旦失控会连续出粮，App 无记录、取消键也停不下来，只能断电。
# 所以软件侧必须保证「绝不可能」短时间连发多条喂食命令。
# ---------------------------------------------------------------------------
GUARD_PATH = BASE_DIR / "voice_bridge.guard.json"

FEED_MAX_PER_DAY = 8          # 语音喂食每天最多 8 次（防失控的兜底，不是日常限制）
FEED_MIN_INTERVAL = 8.0       # 两次语音喂食最小间隔（秒）。只需挡住「同一条记录被重复执行」，
                              # 不能设太大，否则用户正常连喊两次会被静默吞掉。
PANIC_MINUTES = 30            # 急停后锁定的分钟数

# 急停词：命中后把喂食锁死一段时间，任何口令都不再出粮
PANIC_WORDS = ("急停", "紧急停止", "停止喂食", "停止出粮", "别出粮",
               "喂食锁定", "锁死喂食", "不要再喂")


def _guard_load() -> dict:
    """读取配额；跨天自动清零（保留锁定时间）。"""
    try:
        g = json.loads(GUARD_PATH.read_text(encoding="utf-8"))
        if not isinstance(g, dict):
            g = {}
    except Exception:
        g = {}
    today = time.strftime("%Y-%m-%d")
    if g.get("day") != today:
        g = {"day": today, "feed_count": 0, "last_feed_ts": 0.0,
             "locked_until": float(g.get("locked_until") or 0)}
        _guard_save(g)
    g.setdefault("feed_count", 0)
    g.setdefault("last_feed_ts", 0.0)
    g.setdefault("locked_until", 0.0)
    return g


def _guard_save(g: dict) -> None:
    try:
        tmp = GUARD_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(g), encoding="utf-8")
        tmp.replace(GUARD_PATH)
    except Exception as e:                       # 写盘失败也不能拖垮主循环
        log.warning("写入喂食配额失败：%s", e)


def guard_snapshot() -> dict:
    g = _guard_load()
    now = time.time()
    last = float(g.get("last_feed_ts") or 0)
    return {
        "day": g.get("day"),
        "feed_count": int(g.get("feed_count", 0)),
        "max_per_day": FEED_MAX_PER_DAY,
        "min_interval": FEED_MIN_INTERVAL,
        "locked": now < float(g.get("locked_until") or 0),
        "locked_left": max(0, int(float(g.get("locked_until") or 0) - now)),
        "since_last_feed": int(now - last) if last else None,
    }


def guard_panic(minutes: int = PANIC_MINUTES) -> dict:
    g = _guard_load()
    g["locked_until"] = time.time() + minutes * 60
    _guard_save(g)
    log.warning("喂食急停：锁定 %d 分钟", minutes)
    return guard_snapshot()


def _feed_switch_on() -> bool:
    """voice_bridge.json 的 feed_enabled 总开关。

    默认 **关闭**（必须显式写 true 才允许语音喂食）——因为 mini 喂食器出过一次
    「一条命令被反复执行、App 无记录、只能断电」的事故。读不到配置也按关闭处理。
    """
    try:
        d = json.loads(COMMANDS_JSON.read_text(encoding="utf-8"))
        return bool(d.get("feed_enabled", False))
    except Exception:
        return False


def _guard_allow_feed(text: str) -> bool:
    """喂食四道闸：总开关 → 锁定 → 每日上限 → 最小间隔。任一不过就不发命令。"""
    if not _feed_switch_on():
        log.warning("语音喂食总开关已关闭（voice_bridge.json 的 feed_enabled=false），忽略「%s」", text)
        return False
    g = _guard_load()
    now = time.time()
    locked_until = float(g.get("locked_until") or 0)
    if now < locked_until:
        log.warning("喂食处于急停锁定中（还剩 %.0f 分钟），忽略「%s」",
                    (locked_until - now) / 60, text)
        return False
    if int(g.get("feed_count", 0)) >= FEED_MAX_PER_DAY:
        log.warning("今日语音喂食已达上限 %d 次，忽略「%s」", FEED_MAX_PER_DAY, text)
        return False
    last = float(g.get("last_feed_ts") or 0)
    if last and now - last < FEED_MIN_INTERVAL:
        log.warning("距上次喂食仅 %.0f 秒（需满 %.0f 秒），忽略「%s」",
                    now - last, FEED_MIN_INTERVAL, text)
        return False
    return True


def _guard_note_feed() -> None:
    g = _guard_load()
    g["feed_count"] = int(g.get("feed_count", 0)) + 1
    g["last_feed_ts"] = time.time()
    _guard_save(g)
    log.info("今日语音喂食计数：%d/%d", g["feed_count"], FEED_MAX_PER_DAY)


_last_fired: dict[str, float] = {}
_last_text: dict[str, float] = {}       # 归一化文本 -> 上次执行时间（同句抑制）

# 否定/停止意图词：命中就一律不执行正向口令。
# 这是血的教训——用户喊「停止猫粮」时，句子里的「猫粮」会命中喂食口令，
# 结果越喊停越喂，看起来像「卡住了一直重复添加猫粮」。
NEGATIVE_WORDS = ("停止", "停下", "停掉", "别喂", "别加", "别倒", "别洗", "别动",
                  "不要", "不用", "不许", "取消", "暂停", "关闭", "结束",
                  "够了", "禁止", "不要再", "先别")


def _is_negative(text: str) -> bool:
    return any(w in text for w in NEGATIVE_WORDS)


# 显式配置 allow_negative 的口令（如「关闭除湿机」）本身带否定词，
# 不能当普通否定句拦掉；但「不要关闭除湿机」这类强否定仍必须拦。
STRONG_NEGATIVE = ("不要", "别", "不用", "不许", "先别", "不要再")


def _negative_allowed(text: str) -> bool:
    if any(w in text for w in STRONG_NEGATIVE):
        return False
    return any(c.get("allow_negative") and _keyword_hit(text, c["keywords"])
               for c in COMMANDS)


_FILLER_RE = None


def _normalize_text(text: str) -> str:
    """去掉口语填充词/标点，让「帮我洗一下猫砂盆」也能命中「洗猫砂盆」。"""
    global _FILLER_RE
    if _FILLER_RE is None:
        import re
        words = ["小爱同学", "小爱", "帮我", "帮忙", "麻烦", "请", "给我",
                 "一下", "能不能", "可以", "把", "了", "吧", "啊", "呀", "呢",
                 "的", "吗", "哦", "嘛"]
        _FILLER_RE = re.compile("|".join(map(re.escape, words)))
    s = _FILLER_RE.sub("", text)
    return "".join(ch for ch in s if ch not in " \t\r\n，。！？、,.!?~～…")


def _keyword_hit(text: str, keywords) -> bool:
    """原文命中即可；原文不中再看归一化后的文本（顺序无关的松散匹配）。"""
    if any(k in text for k in keywords):
        return True
    norm = _normalize_text(text)
    return any(k in norm for k in keywords)


# ---------------------------------------------------------------------------
# 按「份数」喂食：1 份 = 5g，喂食器支持 5g~50g 共 10 档
# ---------------------------------------------------------------------------
FEED_GRAM_PER_UNIT = 5
FEED_OPTIONS = {
    5: "1/20th Cup (5g)", 10: "1/10th Cup (10g)", 15: "3/20th Cup (15g)",
    20: "1/5th Cup (20g)", 25: "1/4th Cup (25g)", 30: "3/10th Cup (30g)",
    35: "7/20th Cup (35g)", 40: "2/5th Cup (40g)", 45: "9/20th Cup (45g)",
    50: "1/2 Cup (50g)",
}
FEED_MAX_GRAM = 50          # 单次上限（喂食器本身最大档）
_CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn_to_int(s: str) -> int:
    """一~十、十二、二十 这类中文数字转 int；识别不了返回 0。"""
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        a, _, b = s.partition("十")
        return (_CN_NUM.get(a, 1)) * 10 + (_CN_NUM.get(b, 0))
    return _CN_NUM.get(s, 0)


_AMOUNT_VERB_RE = re.compile(r"(添加|加|来|再|出|要|补)")


def is_amount_feed(text: str) -> bool:
    """带数量的话是不是在说喂食。

    有「粮 / 喂」直接算；只有「x 份」时必须带动作动词，
    否则「我吃了 2 份饭」这种也会被当成喂猫。
    """
    if "粮" in text or "喂" in text:
        return True
    return "份" in text and bool(_AMOUNT_VERB_RE.search(text))


def parse_feed_amount(text: str) -> int | None:
    """从话里解析要出多少克：支持「3 份 / 三份 / 3 分 / 20克 / 20g」。

    返回 5~50 之间的克数（按 5g 取整）；不带数量返回 None。
    """
    t = text.replace(" ", "")
    pats = [r"(\d+(?:\.\d+)?|[一两二三四五六七八九十]+)份"]
    if "粮" in t or "喂" in t:
        # 语音识别常把「份」识别成「分」，只在喂食语境下才宽松匹配，避免「加3分钟」误触发
        pats.append(r"(\d+(?:\.\d+)?|[一两二三四五六七八九十]+)分")
    for p in pats:
        m = re.search(p, t)
        if not m:
            continue
        raw = m.group(1)
        grams = (float(raw) if raw[0].isdigit() else _cn_to_int(raw)) * FEED_GRAM_PER_UNIT
        grams = int(grams / FEED_GRAM_PER_UNIT + 0.5) * FEED_GRAM_PER_UNIT
        if grams > 0:
            return max(FEED_GRAM_PER_UNIT, min(FEED_MAX_GRAM, grams))
    m = re.search(r"(\d+)(?:g|G|克)", t)
    if m:
        g = int(m.group(1))
        g = int(round(g / FEED_GRAM_PER_UNIT)) * FEED_GRAM_PER_UNIT
        return max(FEED_GRAM_PER_UNIT, min(FEED_MAX_GRAM, g))
    return None


def _feed_cmd_with_grams(base: dict, grams: int) -> dict:
    """基于默认喂食口令复制一份，把出粮量改成指定克数。"""
    cmd = dict(base)
    data = dict(base.get("data") or {})
    data["option"] = FEED_OPTIONS.get(grams, FEED_OPTIONS[10])
    cmd["data"] = data
    cmd["feed_grams"] = grams
    return cmd


def match_command(text: str) -> dict | None:
    """把识别文本匹配到口令映射。返回命中的命令或 None（含否定意图/冷却/喂食限额）。"""
    # 急停优先级最高：不执行动作，只把喂食锁死
    if any(w in text for w in PANIC_WORDS):
        guard_panic()
        return None
    if _is_negative(text) and not _negative_allowed(text):
        log.info("口令「%s」含停止/否定词，不执行任何动作", text)
        return None
    norm = _normalize_text(text)
    # 「添加3份猫粮」这类带数量的话命中不了关键词，先按克数合成一条喂食口令
    candidates = []
    grams = parse_feed_amount(text)
    feed_base = next((c for c in COMMANDS if c.get("kind") == "feed"), None)
    if grams and feed_base and is_amount_feed(text):
        candidates.append(_feed_cmd_with_grams(feed_base, grams))
    candidates.extend(COMMANDS)

    for cmd in candidates:
        # 合成出来的喂食口令已带克数，跳过关键词校验（原文里确实没有关键词）
        if not cmd.get("feed_grams") and not _keyword_hit(text, cmd["keywords"]):
            continue
        label = (cmd.get("script") or cmd.get("service") or "?") + str(
            cmd.get("data", {}).get("entity_id", ""))
        now = time.time()
        # 同一条口令映射的冷却（voice_bridge.json 可用 cooldown 覆盖）。
        # 喂食类不走这里，统一由 _guard_allow_feed 的「最小间隔 + 每日上限」管，
        # 否则多层冷却叠加会把用户正常的第二次喊话吞掉。
        if cmd.get("kind") != "feed":
            cd = float(cmd.get("cooldown", COOLDOWN))
            if now - _last_fired.get(label, 0) < cd:
                log.info("口令「%s」命中 %s，但 %.0f 秒冷却未到，跳过", text, label, cd)
                return None
        # 同一句话重复抑制：非喂食口令 30 秒内不重复执行。
        # 喂食不走这条——重复对话记录已由 requestId 去重，若再压同句，
        # 用户隔十几秒喊第二遍「添加猫粮」会被静默吞掉（但小爱仍照训练计划回「已出粮」）。
        # 开关类口令是幂等的（开着再开一次无副作用），不能被同句抑制：
        # 德业集成状态变更后静音 10 秒，关后马上开可能没生效，
        # 用户十几秒后重试再被 30 秒抑制吞掉，就变成「关了以后打不开」。
        svc = str(cmd.get("service") or "")
        idempotent_switch = svc.endswith("/turn_on") or svc.endswith("/turn_off")
        if (cmd.get("kind") != "feed" and not idempotent_switch
                and norm and now - _last_text.get(norm, 0) < 30):
            log.info("口令「%s」与 30 秒内的上一次完全相同，跳过", text)
            return None
        # 喂食类口令额外过三道闸（急停锁定 / 每日上限 / 最小间隔）
        if cmd.get("kind") == "feed" and not _guard_allow_feed(text):
            return None
        _last_fired[label] = now
        # 同句抑制只针对「连续重复同一句」。中间执行过别的命令（如 关→开→关），
        # 设备状态已经变了，旧句的抑制必须清掉，否则第二次关闭会被静默吞掉。
        _last_text.clear()
        _last_text[norm] = now
        if cmd.get("kind") == "feed":
            _guard_note_feed()
        return cmd
    return None


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------
async def poll_loop(hardware: str, cookie: dict, probe_seconds: float = 0) -> None:
    global COMMANDS
    st = load_state()
    seen = deque(st.get("request_ids", []), maxlen=50)
    last_time = st.get("last_time", 0)
    # 防重放：进程启动之前产生的口令一律不执行。
    # 令牌失效期间（401）对话记录会越积越多，一恢复登录就会把它们成批"重放"，
    # 实测出现过"刚恢复就自己出粮、自己铲屎"。这里把水位线直接抬到当前时刻，
    # 只处理本进程起来之后真正新喊的口令。
    skip_before = PROCESS_START_MS - 3000
    if last_time < skip_before:
        log.info("跳过启动前的历史口令（水位线推进到当前时刻，避免重放误触）")
        last_time = skip_before
        if not probe_seconds:
            st.update({"last_time": last_time})
            save_state(st)
    seen_set = set(seen)
    backoff = 1.0
    probe_end = time.time() + probe_seconds if probe_seconds else None
    json_mtime = COMMANDS_JSON.stat().st_mtime if COMMANDS_JSON.is_file() else 0.0
    log.info("开始监听%s，每 %.1f 秒查一次（口令 %d 条，改 voice_bridge.json 自动生效）",
             f"（probe 模式 {probe_seconds:.0f} 秒）" if probe_seconds else "",
             POLL_INTERVAL, len(COMMANDS))

    while True:
        try:
            # 口令配置热更新：文件被修改后自动重新加载
            if COMMANDS_JSON.is_file():
                mtime = COMMANDS_JSON.stat().st_mtime
                if mtime != json_mtime:
                    json_mtime = mtime
                    new_cmds = load_commands()
                    if new_cmds != COMMANDS:
                        log.info("口令配置已热更新，现在 %d 条", len(new_cmds))
                    COMMANDS = new_cmds
            records = await fetch_records(cookie, hardware)
            backoff = 1.0
            if _session.get("auth_failed"):
                _session["auth_failed"] = False
                log.info("令牌已恢复有效，口令服务正常")
            for rec in records:
                rid = rec.get("requestId") or f"{rec.get('time')}"
                ts = rec.get("time", 0)
                text = (rec.get("query") or "").strip()
                if not text or rid in seen_set or ts <= last_time:
                    continue
                seen_set.add(rid)
                seen.append(rid)
                last_time = max(last_time, ts)
                # probe 模式只打印不执行
                if probe_end:
                    log.info("[记录] %s", text)
                    continue
                log.info("识别到：%s", text)
                cmd = match_command(text)
                if cmd is None:
                    continue
                label = cmd.get("script") or cmd.get("service")
                if cmd.get("feed_grams"):
                    log.info("本次出粮 %dg（%d 份）",
                             cmd["feed_grams"], cmd["feed_grams"] // FEED_GRAM_PER_UNIT)
                code, body = exec_command(cmd)
                # HA 偶发 500（如铲屎 button.press 曾连续失败）时自动重试一次：
                # 铲屎/开关/倒猫砂都幂等或无害，重试不会造成重复副作用。
                # 喂食(seed feed)绝不自动重试——HA 可能"已执行但回失败"，重试会重复出粮。
                if code != 200 and cmd.get("kind") != "feed":
                    log.warning("HA %s 调用失败(HTTP %s)，1.5 秒后自动重试一次", label, code)
                    await asyncio.sleep(1.5)
                    code, body = exec_command(cmd)
                    log.info("HA %s 重试 -> HTTP %s %s", label, code, body[:80])
                if code == 200:
                    pass
                else:
                    # 最终仍失败：清掉 match_command 刚设下的同句抑制和冷却，
                    # 否则用户重喊同一句会在 30 秒内被静默吞掉（"喊很久没反应"的真因）。
                    _last_text.pop(_normalize_text(text), None)
                    fired_label = (cmd.get("script") or cmd.get("service") or "?") + str(
                        (cmd.get("data") or {}).get("entity_id", ""))
                    _last_fired.pop(fired_label, None)
                    log.warning("HA 调用最终失败，已清除本条抑制标记；请重喊一次（无需等 30 秒）")
                # 微信通知：成功/失败都报，自动重试只在最终结果报一次
                ok = code == 200
                amount = (f"（{cmd['feed_grams']}g / {cmd['feed_grams'] // FEED_GRAM_PER_UNIT} 份）"
                          if cmd.get("feed_grams") else "")
                send_notify(
                    ("✅ 执行成功" if ok else "❌ 执行失败") + f"：{text}",
                    f"口令：{text}{amount}\n动作：{label}\n结果："
                    + ("成功" if ok else f"失败（HTTP {code}）{chr(10) + body[:120] if body else ''}")
                    + f"\n时间：{time.strftime('%Y-%m-%d %H:%M:%S')}")
            if seen_set:
                st.update({"last_time": last_time, "request_ids": list(seen)})
                save_state(st)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            log.warning("轮询异常: %s: %s；%.0f 秒后重试",
                        type(e).__name__, msg[:150], backoff)
            # 小米对话接口在 serviceToken 临期时回的是 code 999（message 为空），
            # 不是标准 401。之前只认 401/auth，导致长时间「音箱听着但没反应」。
            if "401" in msg or "auth" in msg.lower() or "'code': 999" in msg:
                # serviceToken 过期：先用本地 passToken 自动续期（5 分钟限流），
                # 续不上才提示人工登录。cookie 原地更新，_session 同步生效
                global _last_relogin
                now = time.time()
                if now - _last_relogin > 300:
                    _last_relogin = now
                    try:
                        log.warning("令牌失效，尝试用已保存的 passToken 自动续期…")
                        fresh = await _relogin_cookie(cookie)
                        cookie.clear()
                        cookie.update(fresh)
                        _session["auth_failed"] = False
                        log.info("自动续期完成，继续监听（无需人工干预）")
                        backoff = 1.0
                        continue
                    except Exception as e2:  # noqa: BLE001
                        _session["auth_failed"] = True
                        log.error("自动续期失败(%s)，需要重新登录：打开面板 →「账号」页",
                                  str(e2)[:120])
                else:
                    _session["auth_failed"] = True
                    log.error("令牌已失效且自动续期被限流，等待下次尝试")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF)
            continue

        if probe_end and time.time() >= probe_end:
            log.info("probe 结束。如果上面没有出现你喊的话，说明该口令类型不进对话记录")
            return
        await asyncio.sleep(POLL_INTERVAL)


# ---------------------------------------------------------------------------
# Web 管理面板（127.0.0.1:8124）
# ---------------------------------------------------------------------------
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_speaker_info = {"name": "", "hardware": "", "id": ""}
_session = {"account": None, "cookie": {}, "hardware": "", "id": "", "name": "",
            "poll_task": None, "auth_failed": False}
_LOOP: "asyncio.AbstractEventLoop | None" = None   # 主事件循环（面板线程回调用）


def _start_poll_task(probe_seconds: float = 0) -> "asyncio.Task":
    """启动（或复用）轮询任务。未登录时不启动（登录成功后会自动调）。"""
    s = _session
    if not s["cookie"]:
        return None
    if s["poll_task"] and not s["poll_task"].done():
        return s["poll_task"]
    s["poll_task"] = asyncio.create_task(
        poll_loop(s["hardware"], s["cookie"], probe_seconds))
    return s["poll_task"]


async def runtime_login(pass_token: str, user_id: str) -> dict:
    """面板登录：浏览器 passToken -> 建立运行时 session。

    失败抛 ValueError（原因已写进日志）。
    """
    from miservice import MiAccount, MiNAService
    from miservice.miaccount import get_random

    pass_token, user_id = (pass_token or "").strip(), str(user_id or "").strip()
    if not pass_token or not user_id:
        raise ValueError("passToken 和 userId 都要填")
    account = MiAccount(None, "", "", token_store=TOKEN_PATH)
    account.token = {"deviceId": get_random(16).upper(),
                     "userId": user_id, "passToken": pass_token}
    if not await _login_via_passtoken(account):
        raise ValueError("passToken 未被小米接受（原因见日志），"
                         "请确认是 account.xiaomi.com 域下的最新值")
    lst = (await MiNAService(account).device_list()) or []
    if not lst:
        raise ValueError("登录成功，但账号下没有小爱音箱")
    chosen = next((d for d in lst if SPEAKER and SPEAKER in
                   (d.get("name"), d.get("deviceID"))), lst[0])
    cookie = {"userId": account.token["userId"],
              "serviceToken": account.token["micoapi"][1],
              "deviceId": chosen.get("deviceID")}
    s = _session
    s["account"] = account
    s["cookie"] = cookie
    s["hardware"] = chosen.get("hardware", "")
    s["id"] = chosen.get("deviceID", "")
    s["name"] = chosen.get("name", "")
    _speaker_info.update({"name": s["name"], "hardware": s["hardware"], "id": s["id"]})
    log.info("面板登录成功，使用音箱：%s (%s)", s["name"], s["hardware"])
    _start_poll_task()
    return {"name": s["name"], "hardware": s["hardware"]}


# 面板密码登录的状态机：idle -> sending -> otp_required -> ok / error
_login_state = {"state": "idle", "msg": "", "otp_future": None}


async def _panel_otp_callback(otp_method: str) -> str:
    """miservice 登录验证码回调：等面板提交验证码（5 分钟超时）。"""
    fut = asyncio.get_running_loop().create_future()
    _login_state["otp_future"] = fut
    _login_state["state"] = "otp_required"
    where = "邮箱" if otp_method == "Email" else "手机短信"
    _login_state["msg"] = f"验证码已发送到{where}，请在面板输入"
    log.info("登录需要验证码（%s），请在面板输入", otp_method)
    try:
        return str(await asyncio.wait_for(fut, timeout=300)).strip()
    except asyncio.TimeoutError:
        raise Exception("验证码等待超时（5 分钟），请重新登录")
    finally:
        _login_state["otp_future"] = None


async def runtime_login_password(user: str, pwd: str) -> None:
    """面板密码登录（后台任务）。过程与结果写入 _login_state。"""
    from miservice import MiAccount, MiNAService

    _login_state.update({"state": "sending", "msg": "正在登录…", "otp_future": None})
    try:
        account = MiAccount(None, user.strip(), pwd, token_store=TOKEN_PATH,
                            otp_callback=_panel_otp_callback)
        if not await account.login("micoapi"):
            raise ValueError(f"密码登录失败：{account._login_error}"
                             "（若提示「非法请求」10012，是小米风控，等 1~2 小时再试）")
        lst = (await MiNAService(account).device_list()) or []
        if not lst:
            raise ValueError("登录成功，但账号下没有小爱音箱")
        chosen = next((d for d in lst if SPEAKER and SPEAKER in
                       (d.get("name"), d.get("deviceID"))), lst[0])
        s = _session
        s["account"] = account
        s["cookie"] = {"userId": account.token["userId"],
                       "serviceToken": account.token["micoapi"][1],
                       "deviceId": chosen.get("deviceID")}
        s["hardware"] = chosen.get("hardware", "")
        s["id"] = chosen.get("deviceID", "")
        s["name"] = chosen.get("name", "")
        _speaker_info.update({"name": s["name"], "hardware": s["hardware"], "id": s["id"]})
        _login_state["state"] = "ok"
        _login_state["msg"] = s["name"]
        log.info("面板密码登录成功，使用音箱：%s (%s)", s["name"], s["hardware"])
        _start_poll_task()
    except Exception as e:  # noqa: BLE001
        _login_state["state"] = "error"
        _login_state["msg"] = str(e)[:300]
        log.warning("面板密码登录失败: %s", e)


async def _panel_submit_otp(code: str) -> dict:
    """面板提交验证码：喂给等待中的登录任务并等它收尾。"""
    fut = _login_state.get("otp_future")
    if not fut or fut.done():
        raise ValueError("当前没有等待验证码的登录流程")
    if not code.strip():
        raise ValueError("验证码不能为空")
    fut.set_result(code)
    while _login_state["state"] in ("sending", "otp_required"):
        await asyncio.sleep(0.5)
    if _login_state["state"] == "ok":
        return {"name": _session["name"], "hardware": _session["hardware"]}
    raise ValueError(_login_state["msg"] or "登录失败")


# ---------------------------------------------------------------------------
# 集成中心：面板内安装品牌集成（驱动）+ 代理 HA 配置/登录流程
# ---------------------------------------------------------------------------
# v3 客户端布局：HA 配置在 ../config/homeassistant；开发布局在同级 homeassistant/
_CLIENT_CFG = BASE_DIR.parent / "config" / "homeassistant"
HA_CONFIG_DIR = _CLIENT_CFG if _CLIENT_CFG.is_dir() else BASE_DIR / "homeassistant"
HA_AUTH_FILE = HA_CONFIG_DIR / ".storage" / "auth"   # 自签 token 的凭据来源

IC_CATALOG = [
    {"domain": "petkit", "name": "小佩 PetKit",
     "repo": "RobertD502/home-assistant-petkit", "login": "password",
     "desc": "猫砂盆/喂食器/饮水机等小佩设备，账号密码登录"},
    {"domain": "xiaomi_miot", "name": "小米米家 xiaomi_miot",
     "repo": "al-one/hass-xiaomi-miot", "login": "password",
     "desc": "小米账号密码登录，米家设备覆盖广（社区维护版）"},
    {"domain": "xiaomi_home", "name": "小米官方 ha_xiaomi_home",
     "repo": "XiaoMi/ha_xiaomi_home", "login": "oauth",
     "desc": "小米官方维护；登录需跳转小米授权页一次（OAuth）"},
    {"domain": "tuya", "name": "涂鸦 Tuya", "core": True,
     "login": "oauth",
     "desc": "大量贴牌智能设备；HA 内置集成，无需安装，直接配置"},
]

_IC_STATE = {"state": "idle", "msg": "", "domain": "", "repo": "", "ts": time.time()}
_IC_TERMINAL = ("idle", "done", "error")


def _ic_set(state: str, msg: str = "", **kw) -> None:
    """更新安装任务状态并打时间戳（前端据此判断是否卡死）。"""
    _IC_STATE.update(kw)
    _IC_STATE.update(state=state, msg=msg, ts=time.time())


def _ic_busy() -> bool:
    """是否已有任务在跑；卡住超过 10 分钟视为失败，允许重试。"""
    st = _IC_STATE["state"]
    if st in _IC_TERMINAL:
        return False
    if time.time() - _IC_STATE.get("ts", 0) > 600:
        _ic_set("error", "上次任务超时未结束（已自动解除占用），可以重试")
        return False
    return True


def _ha_api(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    """调 HA REST API，返回 (http状态码, 解析后的JSON)。不抛异常。"""
    from urllib import error as urlerror, request as urlrequest

    req = urlrequest.Request(
        f"{HA_BASE}{path}", method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {_ha_token_get()}",
                 "Content-Type": "application/json"},
    )
    try:
        with _ha_open(req, 30) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urlerror.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            return e.code, {"message": raw[:200]}
    except Exception as e:  # noqa: BLE001
        return 0, {"message": f"{type(e).__name__}: {e}"}


# ---- HA 探活 / 启动（面板上可直接拉起 HA，省得去双击 bat） ----

_HA_EXE_CANDIDATES = (
    r"C:\Python312\Scripts\hass.exe",
    r"C:\Python311\Scripts\hass.exe",
    r"C:\Python310\Scripts\hass.exe",
)


def _ha_launch_cmd() -> "list[str] | None":
    """HA 启动命令。

    v3 客户端布局（app/ 旁有 runtime/ 内嵌 Python）优先用内嵌环境跑
    `python -m homeassistant`，与客户端分发一致；否则退回开发机的 hass.exe。
    """
    rt = BASE_DIR.parent / "runtime" / "python.exe"
    if rt.is_file():
        return [str(rt), "-m", "homeassistant"]
    for p in _HA_EXE_CANDIDATES:
        if Path(p).is_file():
            return [p]
    import shutil
    w = shutil.which("hass")
    return [w] if w else None


_HA_STATE = {
    "start_ts": 0.0,      # 最近一次由面板拉起 HA 的时间
    "spawn_ts": 0.0,      # 上一次真正执行 Popen 的时间（防抖，避免拉起两个 HA）
    "managed": False,     # HA 是面板拉起来的（掉线时自动拉回来）
    "was_alive": False,   # 上一轮探活结果，用于识别「刚刚掉线」
    "restarts": [],       # 自动拉起时间戳，用于限流
}
_HA_LOCK = threading.Lock()


def _ha_host_port() -> tuple[str, int]:
    from urllib.parse import urlparse

    u = urlparse(HA_BASE)
    return (u.hostname or "127.0.0.1"), int(u.port or 8123)


def ha_alive() -> bool:
    """HA 是否在运行：只探 TCP 端口，不发 HTTP 请求。

    以前是请求 /api/ 看 401，但无令牌请求会被 HA 记成一次「登录失败」，
    日志里刷满 invalid authentication，次数多了直接把 127.0.0.1 封掉，
    之后所有请求 403 —— 面板就会一直显示「HA 未运行」，只能靠重启 HA 解除。
    """
    import socket

    host, port = _ha_host_port()
    try:
        with socket.create_connection((host, port), timeout=1.5):
            return True
    except OSError:
        return False


def ha_starting() -> bool:
    """HA 是否正处于「已拉起但还没监听端口」的启动窗口内。"""
    if ha_alive():
        return False
    ts = _HA_STATE["start_ts"]
    return bool(ts) and time.time() - ts < 240


def _ha_process_running() -> bool:
    """是否已有 HA 主进程（按命令行匹配 -m homeassistant，不误伤别的 python）。

    端口探针只看结果，进程探针看原因：HA 启动失败/初始化卡住时端口不通，
    但进程还在，此时再拉只会越堆越多。
    """
    try:
        import psutil
        for p in psutil.process_iter(["cmdline"]):
            try:
                cmd = p.info.get("cmdline") or []
                if any("homeassistant" in str(a) for a in cmd) and any(
                        str(a) in ("-m", "homeassistant") for a in cmd):
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except Exception:  # noqa: BLE001  psutil 不可用时退回端口判断
        pass
    return False


def ha_start(force: bool = False) -> dict:
    """后台拉起 HA（hass.exe），成功返回 launched。"""
    import subprocess

    # 进程级检查：HA 启动失败时端口不通，光靠 ha_alive() 会让看门狗反复补拉，
    # 实测两天堆出 697 个 HA 进程互相抢配置锁，反而永远起不来。
    # 只要还有 HA 进程存在（哪怕卡在初始化），就不再拉新的。
    if _ha_process_running():
        return {"ok": True, "msg": "HA 进程已存在（可能正在启动或初始化中）"}
    with _HA_LOCK:
        if ha_alive():
            return {"ok": True, "msg": "HA 已在运行"}
        now = time.time()
        if not force and _HA_STATE["start_ts"] and now - _HA_STATE["start_ts"] < 240:
            return {"ok": True,
                    "msg": f"HA 正在启动中（已 {int(now - _HA_STATE['start_ts'])} 秒），再等 1 分钟看看"}
        # 30 秒防抖：看门狗和面板同时触发时只拉起一个进程
        if now - _HA_STATE["spawn_ts"] < 30:
            return {"ok": True, "msg": "HA 正在启动中…"}
        _HA_STATE["spawn_ts"] = now

    cmd = _ha_launch_cmd()
    if cmd is None:
        return {"ok": False, "error": "找不到可用的 HA 运行环境（内嵌 runtime 或 hass.exe）"}

    # 脱离控制台 + 脱离父进程的 Job：否则关掉面板窗口（或 Windows 收割 Job）时
    # HA 会作为子进程被连带杀掉——实测出现过「重启面板后 HA 无痕消失」
    flags = 0
    if os.name == "nt":
        flags = 0x00000008 | 0x00000200 | 0x01000000
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB

    def _spawn(f: int) -> None:
        subprocess.Popen(
            [*cmd, "--config", str(HA_CONFIG_DIR), "--ignore-os-check"],
            cwd=str(HA_CONFIG_DIR), creationflags=f,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True,
        )

    try:
        try:
            _spawn(flags)
        except OSError:
            # 某些环境不允许 breakaway（Job 未开放权限），去掉该标志重试
            _spawn(flags & ~0x01000000 if os.name == "nt" else flags)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"启动失败: {e}"}
    with _HA_LOCK:
        _HA_STATE["start_ts"] = time.time()
        _HA_STATE["managed"] = True
    log.info("已尝试启动 Home Assistant（约 1~2 分钟就绪）")
    return {"ok": True, "msg": "已启动，约 1~2 分钟就绪"}


async def _ic_restart_ha(timeout_s: int = 240) -> str:
    """重启 HA 并等它回来。

    Windows 原生跑 HA 没有服务管理器：HA 收到重启指令后会以退出码 100 直接结束，
    没有任何东西把它重新拉起来。所以这里一旦看到端口关闭就立刻自己拉起，
    而不是干等它「自己恢复」。

    返回 "skipped"（HA 本来没运行）/ "ok"（重启指令无效，进程没退）/ "restarted"。
    """
    if not ha_alive():
        log.warning("HA 未运行，跳过重启（启动 HA 后集成即生效）")
        return "skipped"

    call_ha("homeassistant/restart", {})
    # 等端口真的关掉（否则会把「正在关机」的旧进程误判为已恢复）
    down = False
    for _ in range(30):
        await asyncio.sleep(2)
        if not ha_alive():
            down = True
            break
    if not down:
        log.warning("HA 没有进入重启状态（可能重启指令未生效），按存活处理")
        return "ok"

    log.info("HA 已退出，正在重新拉起…")
    ha_start(force=True)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        await asyncio.sleep(3)
        if ha_alive():
            log.info("HA 已恢复")
            return "restarted"
    raise ValueError("HA 重启后未能恢复（已尝试自动拉起）。"
                     "请双击 start_ha.bat 或点「启动 Home Assistant」后重试")


def _ha_watchdog() -> None:
    """后台看门狗：HA 掉线就自动拉回来（不管当初是谁启动的），最多 6 次/30 分钟。"""
    while True:
        time.sleep(10)
        try:
            alive = ha_alive()
            was = _HA_STATE["was_alive"]
            _HA_STATE["was_alive"] = alive
            if alive or ha_starting():
                continue

            # 只处理「刚刚掉线」，避免启动窗口内被反复拉起
            with _HA_LOCK:
                now = time.time()
                _HA_STATE["restarts"] = [t for t in _HA_STATE["restarts"] if now - t < 1800]
                if len(_HA_STATE["restarts"]) >= 6:
                    if was:
                        log.warning("HA 掉线次数过多（30 分钟 6 次），暂停自动拉起，"
                                    "可能有启动即崩溃的问题，请看 HA 日志")
                    continue
                _HA_STATE["restarts"].append(now)
            if was:
                log.warning("HA 已掉线，自动重新拉起（第 %d 次）", len(_HA_STATE["restarts"]))
            r = ha_start(force=True)
            if not r.get("ok"):
                log.warning("自动拉起 HA 失败：%s", r.get("error"))
        except Exception as e:  # noqa: BLE001
            log.debug("HA 看门狗异常: %s", e)


def _ic_download(url: str) -> bytes:
    """下载集成压缩包；GitHub 直连失败时自动尝试镜像加速。"""
    last = None
    mirrors = (url, "https://ghfast.top/" + url, "https://ghproxy.net/" + url)
    from urllib import request as urlrequest
    for u in mirrors:
        try:
            req = urlrequest.Request(u, headers={"User-Agent": "Mozilla/5.0"})
            with urlrequest.urlopen(req, timeout=180) as r:
                data = r.read()
            if len(data) > 10_000:      # 镜像失败时可能返回错误页，按大小区分
                return data
            last = RuntimeError(f"响应过小({len(data)}B)")
        except Exception as e:  # noqa: BLE001
            last = e
    raise ValueError(f"下载失败: {last}")


def _ic_unzip(data: bytes) -> tuple[str, dict]:
    """从压缩包里定位 custom_components/<domain>/，返回 (domain, {相对路径: 内容})。"""
    import io
    import zipfile

    zin = zipfile.ZipFile(io.BytesIO(data))
    names = [n.replace("\\", "/") for n in zin.namelist() if not n.endswith("/")]

    # 找最浅的一句 custom_components/<x>/manifest.json
    best = None      # (深度, 目录名, manifest 路径)
    for n in names:
        p = n.split("/")
        if p[-1] != "manifest.json" or "custom_components" not in p:
            continue
        j = len(p) - 1 - p[::-1].index("custom_components")
        if len(p) <= j + 2:
            continue
        if best is None or j < best[0]:
            best = (j, p[j + 1], n)
    if best is None:
        raise ValueError("这不是 Home Assistant 自定义集成："
                         "压缩包里找不到 custom_components/<集成名>/manifest.json")

    _, dirname, mpath = best
    try:
        manifest = json.loads(zin.read(mpath).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        manifest = {}
    domain = str(manifest.get("domain") or dirname).strip()

    files = {}
    for n in names:
        p = n.split("/")
        if "custom_components" not in p:
            continue
        j = len(p) - 1 - p[::-1].index("custom_components")
        if len(p) > j + 2 and p[j + 1] == dirname:
            files["/".join(p[j + 2:])] = zin.read(n)
    if not files:
        raise ValueError("集成目录是空的，解压失败")
    return domain, files


def _gh_json(url: str) -> dict | list:
    """请求 GitHub API（未鉴权，够用）。"""
    from urllib import request as urlrequest

    req = urlrequest.Request(url, headers={
        "User-Agent": "voice-bridge", "Accept": "application/vnd.github+json"})
    # 外网请求保留系统代理（国内直连 GitHub 常不通）
    with urlrequest.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def ic_search(q: str, limit: int = 15) -> list:
    """搜索 GitHub 上的 Home Assistant 自定义集成。"""
    from urllib.parse import quote

    q = (q or "").strip()
    if not q:
        return []
    query = f"{q} home-assistant in:name,description,topics"
    url = ("https://api.github.com/search/repositories?q=" + quote(query) +
           f"&sort=stars&order=desc&per_page={max(limit, 20)}")
    try:
        data = _gh_json(url)
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"GitHub 搜索失败（可能被墙/限流）: {e}")

    out = []
    tokens = [t for t in q.lower().replace("-", " ").split() if len(t) >= 2]
    for it in (data.get("items") or []):
        name = it.get("full_name") or ""
        desc = (it.get("description") or "").strip()
        topics = [t.lower() for t in (it.get("topics") or [])]
        blob = f"{name} {desc} {' '.join(topics)}".lower()
        # 必须同时满足：① 像 HA 集成 ② 命中用户关键词（否则搜 socket 会出来一堆无关项目）
        ha_like = ("home assistant" in blob or "home-assistant" in blob or
                   "homeassistant" in blob or "hass" in blob or
                   "home-assistant" in topics or "homeassistant" in topics)
        hit_kw = not tokens or any(t in blob for t in tokens)
        if not (ha_like and hit_kw):
            continue
        # 相关性排序：仓库名命中 > 描述命中 > star 数
        name_l = name.lower()
        score = (3 if any(t in name_l for t in tokens) else 0) + \
                (1 if any(t in desc.lower() for t in tokens) else 0) + \
                min((it.get("stargazers_count") or 0) / 1000.0, 1.0)
        out.append({"repo": name, "desc": desc[:160], "_score": score,
                    "stars": it.get("stargazers_count", 0),
                    "branch": it.get("default_branch", "main"),
                    "updated": (it.get("pushed_at") or "")[:10],
                    "url": it.get("html_url", "")})
    out.sort(key=lambda x: (-x["_score"], -x["stars"]))
    for r in out:
        r.pop("_score", None)
    return out[:limit]


def _ic_repo_zip(repo: str) -> str:
    """把 owner/name 或 GitHub 链接规范成 zip 下载地址。"""
    repo = (repo or "").strip().rstrip("/")
    for pre in ("https://github.com/", "http://github.com/", "github.com/"):
        if repo.startswith(pre):
            repo = repo[len(pre):]
    if repo.endswith(".zip"):
        return "https://github.com/" + repo
    if repo.endswith(".git"):
        repo = repo[:-4]
    if repo.count("/") != 1:
        raise ValueError("仓库格式应为 owner/name，例如 RobertD501/ha-petkit")
    try:
        info = _gh_json(f"https://api.github.com/repos/{repo}")
        branch = info.get("default_branch") or "main"
    except Exception:  # noqa: BLE001
        branch = "main"
    return f"https://github.com/{repo}/archive/refs/heads/{branch}.zip"


async def ic_install(domain: str = "", repo: str = "") -> None:
    """安装任务：下载 -> 解压到 custom_components -> 重启 HA -> 等恢复。

    domain 走内置推荐清单；repo 走用户自己搜索/粘贴的仓库。
    """
    entry = next((e for e in IC_CATALOG if e["domain"] == domain), None) if domain else None
    if entry and entry.get("core"):
        _ic_set("done", "核心集成无需安装，直接点「配置 / 登录」", domain=domain)
        return
    if entry:
        zip_url = await asyncio.to_thread(_ic_repo_zip, entry["repo"])
    elif repo:
        zip_url = await asyncio.to_thread(_ic_repo_zip, repo)
    else:
        raise ValueError("缺少要安装的集成（domain 或 repo）")

    _ic_set("downloading", f"正在下载 {repo or domain} …", domain=domain, repo=repo)
    data = await asyncio.to_thread(_ic_download, zip_url)

    _ic_set("extracting", "正在解压安装…")
    real_domain, files = _ic_unzip(data)
    if real_domain in ("", ".", "..") or "/" in real_domain:
        raise ValueError(f"集成域名异常: {real_domain!r}")
    dest = HA_CONFIG_DIR / "custom_components" / real_domain
    dest.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        f = dest / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(content)
    log.info("集成已解压: %s -> %s (%d 个文件)", repo or domain, dest, len(files))

    _ic_set("restarting", "安装完成，正在重启并重新拉起 HA（约 1~2 分钟）…", domain=real_domain)
    result = await _ic_restart_ha()

    if result == "skipped":
        _ic_set("done", f"✅ {real_domain} 已安装。HA 当前没运行，"
                        "点上面「启动 Home Assistant」后即可配置",
                domain=real_domain, repo=repo)
    elif result == "restarted":
        _ic_set("done", f"✅ {real_domain} 已安装（HA 已自动重新拉起），"
                        "点「配置 / 登录」接入账号", domain=real_domain, repo=repo)
    else:
        _ic_set("done", f"✅ {real_domain} 安装完成，点「配置 / 登录」接入账号",
                domain=real_domain, repo=repo)


async def ic_uninstall(domain: str) -> None:
    """卸载自定义集成：删配置条目 -> 删目录 -> 重启 HA。"""
    import shutil

    domain = (domain or "").strip()
    if not domain or "/" in domain or domain in (".", ".."):
        raise ValueError("集成域名无效")

    dest = HA_CONFIG_DIR / "custom_components" / domain
    if not dest.is_dir():
        raise ValueError(f"没有找到可卸载的自定义集成 {domain}"
                         "（HA 内置集成不能这样卸载）")

    # 先删掉该域下的配置条目，否则 HA 重启会报「集成未找到」
    removed = 0
    if ha_alive():
        _ic_set("removing", "正在移除配置条目…", domain=domain)
        _s, entries = _ha_api("GET", "/api/config/config_entries/entry")
        if isinstance(entries, list):
            for e in entries:
                if e.get("domain") == domain:
                    _ha_api("DELETE",
                            f"/api/config/config_entries/entry/{e.get('entry_id')}")
                    removed += 1

    _ic_set("removing", f"正在删除集成文件（已移除 {removed} 个配置条目）…", domain=domain)
    await asyncio.to_thread(shutil.rmtree, dest, True)
    log.info("已卸载集成: %s (配置条目 %d 个)", domain, removed)

    result = await _ic_restart_ha()
    if result == "skipped":
        _ic_set("done", f"✅ {domain} 已删除（HA 未运行，下次启动即生效）", domain="")
    elif result == "restarted":
        _ic_set("done", f"✅ {domain} 已卸载（HA 已自动重新拉起）", domain="")
    else:
        _ic_set("done", f"✅ {domain} 已卸载并重启 HA", domain="")


async def ic_flow_start(handler: str) -> dict:
    """发起 HA 配置流程（登录），返回第一步表单定义。"""
    status, data = _ha_api("POST", "/api/config/config_entries/flow",
                           {"handler": handler})
    return {"status": status, **data}


def _ic_manifest(domain: str) -> dict:
    """读 custom_components/<domain>/manifest.json，读不到返回 {}。"""
    mf = HA_CONFIG_DIR / "custom_components" / (domain or "") / "manifest.json"
    try:
        return json.loads(mf.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _ha_python() -> str:
    """HA 用的那个 python.exe（面板自己跑在 venv 里，依赖装的位置不一样）。"""
    rt = BASE_DIR.parent / "runtime" / "python.exe"
    if rt.is_file():
        return str(rt)          # v3 客户端布局：HA 跑在内嵌 runtime 里
    for p in _HA_EXE_CANDIDATES:
        if Path(p).is_file():
            cand = Path(p).parent.parent / "python.exe"
            if cand.is_file():
                return str(cand)
            break
    return sys.executable


def ic_missing_requirements(domain: str) -> list[str]:
    """该集成 manifest 里声明、但 HA 的 Python 环境里没装的依赖。

    只用来在报错时给提示（不拦操作），所以模块名猜错也只会少提示、不会误伤。
    """
    import re
    import subprocess

    reqs = [str(r) for r in (_ic_manifest(domain).get("requirements") or [])]
    mods, mapping = [], {}
    for r in reqs:
        m = re.match(r"\s*([A-Za-z0-9_.\-]+)", r)
        if not m:
            continue
        mod = m.group(1).replace("-", "_").lower()
        # paho-mqtt 这类包的实际 import 名是 paho，多给几个候选，避免误报
        cands = [mod]
        if "_" in mod:
            cands.append(mod.split("_")[0])
        if mod.startswith("python_"):
            cands.append(mod[len("python_"):])
        mods.append("|".join(cands))
        mapping["|".join(cands)] = r
    if not mods:
        return []
    code = ("import importlib.util, json, sys\n"
            "def ok(spec):\n"
            "    return any(importlib.util.find_spec(m) is not None for m in spec.split('|'))\n"
            "print(json.dumps([s for s in sys.argv[1:] if not ok(s)]))\n")
    try:
        nt_flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW：不闪黑窗
        p = subprocess.run([_ha_python(), "-c", code, *mods],
                           capture_output=True, text=True, timeout=25,
                           creationflags=nt_flags)
        missing = json.loads((p.stdout or "[]").strip() or "[]")
        return [mapping.get(m, m) for m in missing]
    except Exception:  # noqa: BLE001
        return []


async def ic_flow_submit(flow_id: str, fields: dict) -> dict:
    """提交配置流程当前步骤，返回下一步/成功/中止。"""
    status, data = _ha_api("POST", f"/api/config/config_entries/flow/{flow_id}",
                           fields)
    return {"status": status, **data}


async def runtime_logout() -> None:
    """面板退出登录：停监听、删令牌、清状态。"""
    s = _session
    if s["poll_task"] and not s["poll_task"].done():
        s["poll_task"].cancel()
        try:
            await s["poll_task"]
        except asyncio.CancelledError:
            pass
    s.update({"account": None, "cookie": {}, "hardware": "", "id": "",
              "name": "", "poll_task": None})
    _speaker_info.update({"name": "", "hardware": "", "id": ""})
    try:
        os.remove(TOKEN_PATH)
        log.info("已退出登录：令牌已删除，监听停止")
    except FileNotFoundError:
        log.info("已退出登录：本来就没有令牌")
    except Exception as e:  # noqa: BLE001
        log.warning("删除令牌失败: %s", e)

PANEL_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>voice_bridge 管理面板</title>
<style>
  :root { --bd:#e2e8f0; --bg:#f7f8fa; --main:#2b6cb0; --ok:#276749; --err:#c53030; }
  * { box-sizing:border-box; }
  body { font-family:"Microsoft YaHei",system-ui,sans-serif; margin:0; background:var(--bg); color:#1a202c; }
  header { background:#fff; border-bottom:1px solid var(--bd); padding:14px 20px; display:flex; align-items:center; gap:14px; }
  header h1 { font-size:18px; margin:0; }
  header .status { font-size:13px; color:#4a5568; }
  nav { display:flex; gap:4px; padding:10px 20px 0; background:#fff; border-bottom:1px solid var(--bd); }
  nav button { border:none; background:none; padding:10px 16px; font-size:14px; cursor:pointer;
               border-bottom:2px solid transparent; color:#4a5568; }
  nav button.on { color:var(--main); border-bottom-color:var(--main); font-weight:600; }
  main { max-width:860px; margin:20px auto; padding:0 16px; }
  .card { background:#fff; border:1px solid var(--bd); border-radius:10px; padding:16px 18px; margin-bottom:16px; }
  .card h3 { margin:0 0 12px; font-size:15px; }
  table { width:100%; border-collapse:collapse; font-size:14px; }
  th,td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--bd); vertical-align:top; }
  th { color:#718096; font-weight:600; font-size:13px; }
  .kw { display:inline-block; background:#ebf4ff; color:var(--main); border-radius:4px;
        padding:2px 8px; margin:2px 4px 2px 0; font-size:13px; }
  button.act { border:1px solid var(--bd); background:#fff; border-radius:6px; padding:5px 12px;
               cursor:pointer; font-size:13px; }
  button.act:hover { border-color:var(--main); color:var(--main); }
  button.pri { background:var(--main); color:#fff; border:none; border-radius:6px; padding:8px 18px;
               cursor:pointer; font-size:14px; }
  button.danger { color:var(--err); }
  input[type=text], input[type=password], input[type=number], select {
               border:1px solid var(--bd); border-radius:6px; padding:8px 10px;
               font-size:14px; width:100%; }
  label { display:block; font-size:13px; color:#4a5568; margin:12px 0 4px; }
  .hint { font-size:12.5px; color:#718096; line-height:1.7; }
  .msg { padding:8px 12px; border-radius:6px; font-size:13.5px; margin:10px 0; display:none; }
  .msg.ok { background:#f0fff4; color:var(--ok); display:block; }
  .msg.err { background:#fff5f5; color:var(--err); display:block; }
  pre.log { background:#1a202c; color:#a0aec0; font-size:12px; padding:14px; border-radius:8px;
            max-height:420px; overflow-y:auto; margin:0; white-space:pre-wrap; word-break:break-all; }
  pre.guide { background:#f6f8fa; border:1px dashed var(--bd); border-radius:8px; padding:12px;
              font-size:13px; white-space:pre-wrap; }
  .row { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  .row > * { flex:1; }
  .row > button { flex:0 0 auto; }
  /* 配置向导弹窗 */
  #ic-modal { position:fixed; inset:0; background:rgba(15,23,42,.45); z-index:999;
              display:flex; align-items:center; justify-content:center; padding:20px; }
  #ic-login-card { width:min(440px,94vw); max-height:82vh; overflow-y:auto;
                   margin:0; box-shadow:0 18px 48px rgba(15,23,42,.28); position:relative; }
  #ic-modal .card h3 { padding-right:28px; }
  .ic-x { position:absolute; top:8px; right:12px; font-size:22px; line-height:1;
          color:#a0aec0; cursor:pointer; user-select:none; }
  .ic-x:hover { color:var(--err); }
</style>
</head>
<body>
<header>
  <h1>🐾 voice_bridge</h1>
  <span class="status" id="status">加载中…</span>
</header>
<nav>
  <button data-tab="list" class="on">口令列表</button>
  <button data-tab="add">添加口令</button>
  <button data-tab="test">测试</button>
  <button data-tab="log">日志</button>
  <button data-tab="acct">账号</button>
  <button data-tab="ic">集成中心</button>
</nav>
<main>

<div id="tab-list" class="tab">
  <div class="card">
    <h3>已配置的口令</h3>
    <div id="cmdlist">加载中…</div>
  </div>
  <div class="card hint">
    <b>说明</b>：口令识别基于「小爱对话记录」，音箱回复内容由训练计划决定，二者互不影响。
    删除口令不会影响音箱说话，只影响设备动作。
  </div>
</div>

<div id="tab-add" class="tab" style="display:none">
  <div class="card">
    <h3>① 选择设备指令（品牌 → 设备 → 指令）</h3>
    <label>品牌 / 集成</label>
    <select id="sel-brand" onchange="onBrand()"><option value="">加载中…</option></select>
    <label>设备</label>
    <select id="sel-device" disabled onchange="onDevice()"><option value="">先选品牌</option></select>
    <label>指令</label>
    <select id="sel-entity" disabled><option value="">先选设备</option></select>
    <div id="mode-wrap" style="display:none">
      <label>动作</label>
      <select id="sel-mode" onchange="onEntityChange()">
        <option value="on">开启</option>
        <option value="off">关闭</option>
      </select>
    </div>
    <div id="opt-wrap" style="display:none">
      <label>选择选项（选项类指令需要）</label>
      <select id="sel-option"></select>
    </div>
    <div style="margin-top:10px; padding-top:8px; border-top:1px dashed var(--bd, #ddd)">
      <label>或直接选择 HA 脚本（可选，与上面二选一）</label>
      <select id="sel-script"><option value="">— 不使用脚本 —</option></select>
    </div>
    <div class="hint" style="margin-top:8px" id="entity-preview"></div>
  </div>
  <div class="card">
    <h3>② 填写小爱口令</h3>
    <label>触发关键词（用逗号分隔，识别文本「包含」关键词即触发）</label>
    <input type="text" id="in-kw" placeholder="例如：倒掉猫砂, 换猫砂">
    <div class="hint">小爱同学不认识这些词也没关系，bridge 只看对话记录里的原文。</div>
  </div>
  <div class="card">
    <h3>③ 保存</h3>
    <div class="row">
      <button class="pri" onclick="saveCmd()">保存口令</button>
      <button class="act" onclick="copyGuide()">复制训练计划指引</button>
    </div>
    <div class="msg" id="msg-add"></div>
    <pre class="guide" id="guide" style="display:none"></pre>
  </div>
</div>

<div id="tab-test" class="tab" style="display:none">
  <div class="card">
    <h3>模拟识别测试</h3>
    <label>输入一句你会对小爱说的话</label>
    <input type="text" id="in-test" placeholder="例如：小爱同学，倒掉猫砂">
    <div class="row" style="margin-top:12px">
      <button class="pri" onclick="testMatch()">检测匹配</button>
      <button class="act" onclick="execMatch()">执行命中的动作</button>
    </div>
    <div class="msg" id="msg-test"></div>
    <pre class="guide" id="test-out" style="display:none"></pre>
  </div>
</div>

<div id="tab-log" class="tab" style="display:none">
  <div class="card">
    <h3>实时日志（每 2 秒刷新）</h3>
    <pre class="log" id="logbox">…</pre>
  </div>
</div>

<div id="tab-acct" class="tab" style="display:none">
  <div class="card">
    <h3>账号状态</h3>
    <div id="acct-status">加载中…</div>
    <div class="row" style="margin-top:10px">
      <button class="act danger" id="btn-logout" style="display:none" onclick="doLogout()">退出登录</button>
    </div>
  </div>
  <div class="card" id="login-card">
    <h3>登录小米账号</h3>
    <label>小米账号（手机号/邮箱）</label>
    <input type="text" id="in-user" placeholder="手机号或邮箱">
    <label>密码</label>
    <input type="password" id="in-pwd" placeholder="小米账号密码">
    <div class="row" style="margin-top:10px">
      <button class="pri" onclick="doPwdLogin()">登录</button>
    </div>
    <div id="otp-row" style="display:none">
      <label>短信验证码（已发送到手机）</label>
      <div class="row">
        <input type="text" id="in-otp" style="max-width:160px" placeholder="6 位数字">
        <button class="pri" onclick="doOtp()">提交验证码</button>
      </div>
    </div>
    <div class="msg" id="msg-acct"></div>
    <details style="margin-top:12px">
      <summary class="hint" style="cursor:pointer">passToken 方式登录（备用，不需要密码）</summary>
      <div class="hint" style="margin-top:6px">
        1. 浏览器打开 <b>account.xiaomi.com</b> 并登录 → 2. F12 → Application → Cookies
        → https://account.xiaomi.com → 3. 复制 <b>passToken</b> 和 <b>userId</b>
      </div>
      <label>passToken</label>
      <textarea id="in-pt" rows="3" style="width:100%; box-sizing:border-box; font-size:12px"
                placeholder="V1:xxxxxxxx…"></textarea>
      <label>userId（纯数字）</label>
      <input type="text" id="in-uid" placeholder="例如 1234567890">
      <div class="row" style="margin-top:8px">
        <button class="act" onclick="doLogin()">用 passToken 登录</button>
      </div>
    </details>
  </div>
  <div class="card">
    <h3>微信通知（PushPlus）</h3>
    <div class="hint" style="margin-bottom:8px">
      每次口令执行成功/失败都会推送到微信。微信搜「PushPlus」公众号关注 → 获取 token → 填到下面。
    </div>
    <label>PushPlus token</label>
    <input type="text" id="in-notify-token" placeholder="粘贴 PushPlus token">
    <div class="row" style="margin-top:10px; align-items:center">
      <label style="display:flex; align-items:center; gap:6px; margin:0">
        <input type="checkbox" id="in-notify-enabled" checked style="width:auto"> 启用通知
      </label>
      <button class="pri" onclick="saveNotify()">保存</button>
      <button class="act" onclick="testNotify()">发送测试</button>
    </div>
    <div class="msg" id="msg-notify"></div>
  </div>
</div>
<div id="tab-ic" class="tab" style="display:none">
  <div class="card" id="ha-down-card" style="display:none; border-color:#f6ad55; background:#fffaf0">
    <h3 id="ha-down-title">⚠️ Home Assistant 没有运行</h3>
    <div class="hint" id="ha-down-hint" style="margin-bottom:8px">
      面板的所有设备动作都要靠 HA 执行，HA 关着就会一直报「连接被拒绝」。
    </div>
    <button class="pri" id="ha-start-btn" onclick="haStart()">启动 Home Assistant</button>
    <div class="msg" id="msg-ha"></div>
  </div>
  <div class="card">
    <h3>我的集成（可卸载）</h3>
    <div id="ic-installed">加载中…</div>
  </div>
  <div class="card">
    <h3>搜索集成并安装</h3>
    <div class="hint" style="margin-bottom:8px">
      搜 GitHub 上的 Home Assistant 集成（关键词：品牌名 / 设备名 / 功能）。安装 = 下载驱动 →
      自动重启 HA，装好后回到这里点「配置 / 登录」。
    </div>
    <div class="row">
      <input type="text" id="ic-q" placeholder="例如 petkit、tuya、govee、智能插座…"
             style="flex:1" onkeydown="if(event.key==='Enter')icSearch()">
      <button class="pri" onclick="icSearch()">搜索</button>
    </div>
    <div id="ic-results"></div>
    <div class="hint" style="margin-top:10px">
      也可以直接粘贴仓库地址/名称安装：
      <input type="text" id="ic-repo" placeholder="owner/repo 或 https://github.com/owner/repo"
             style="width:60%">
      <button class="act" onclick="icInstallRepo()">安装</button>
    </div>
  </div>
  <div class="card">
    <h3>推荐（常用集成，一键安装）</h3>
    <div id="ic-catalog">加载中…</div>
    <div class="msg" id="msg-ic"></div>
    <div id="ic-stuck" style="display:none; margin-top:6px">
      <button class="act" onclick="icReset()">任务好像卡住了，强制解除</button>
    </div>
  </div>
  <div id="ic-modal" style="display:none" onclick="if(event.target===this)icModalClose()">
    <div class="card" id="ic-login-card">
      <span class="ic-x" title="关闭" onclick="icModalClose()">×</span>
      <h3 id="ic-login-title">配置 / 登录</h3>
      <div id="ic-form"></div>
      <div class="row" style="margin-top:10px">
        <button class="pri" id="ic-submit-btn" onclick="icSubmit()">提交</button>
      </div>
      <div class="msg" id="msg-ic-flow"></div>
    </div>
  </div>
</div>

</main>
<script>
let CMDS = [];
let TEST_HIT = null;
const $ = id => document.getElementById(id);

document.querySelectorAll('nav button').forEach(b => b.onclick = () => {
  document.querySelectorAll('nav button').forEach(x => x.classList.remove('on'));
  b.classList.add('on');
  document.querySelectorAll('.tab').forEach(t => t.style.display = 'none');
  $('tab-' + b.dataset.tab).style.display = '';
  if (b.dataset.tab === 'log') refreshLog();
  if (b.dataset.tab === 'list') refreshCmds();
  if (b.dataset.tab === 'acct') refreshAcct();
  if (b.dataset.tab === 'ic') refreshIC();
});

async function jget(url) { const r = await fetch(url); return r.json(); }
async function jpost(url, data) {
  const r = await fetch(url, {method:'POST', headers:{'Content-Type':'application/json'},
                              body: JSON.stringify(data)});
  return r.json();
}

function targetLabel(c) {
  if (c.script) return '脚本 script.' + c.script;
  if (c.service) return '服务 ' + c.service + ' ← ' + ((c.data||{}).entity_id || '');
  return '?';
}

async function refreshCmds() {
  const d = await jget('/api/commands');
  CMDS = d.commands || [];
  const el = $('cmdlist');
  if (!CMDS.length) { el.innerHTML = '<p class="hint">还没有口令，去「添加口令」建一条。</p>'; return; }
  el.innerHTML = '<table><tr><th>关键词</th><th>动作</th><th></th></tr>' +
    CMDS.map((c, i) =>
      `<tr><td>${c.keywords.map(k => `<span class="kw">${k}</span>`).join('')}</td>` +
      `<td style="font-size:13px">${targetLabel(c)}</td>` +
      `<td><button class="act danger" onclick="delCmd(${i})">删除</button></td></tr>`).join('') +
    '</table>';
}

async function delCmd(i) {
  if (!confirm('删除这条口令？')) return;
  CMDS.splice(i, 1);
  const d = await jpost('/api/commands', {commands: CMDS});
  showMsg('msg-add', d.ok ? '已删除' : (d.error || '失败'), d.ok);
  refreshCmds();
}

const DOMAIN_LABEL = {button:'按钮', select:'选项', switch:'开关', vacuum:'清洁',
                      script:'脚本', fan:'风扇', light:'灯'};
const dlabel = d => DOMAIN_LABEL[d] || d;

async function loadEntities(force) {
  const selB = $('sel-brand'), selS = $('sel-script');
  if (force || !PANEL_ENTITIES.length) {
    try {
      const r = await jget('/api/ha/entities');
      PANEL_ENTITIES = r.entities || [];
    } catch (e) { /* 保持原值，下面按空处理 */ }
  }
  if (!PANEL_ENTITIES.length) {
    // 区分两种「空」：接口失败（HA 没运行）vs 成功但没有可控制设备（没装品牌集成）
    let alive = false;
    try { alive = (await jget('/api/status')).ha_alive; } catch (e) {}
    selB.innerHTML = alive
      ? '<option value="">HA 运行中，但还没有可控制的设备 —— 请先去「集成中心」安装品牌集成（如小米米家）并完成配置</option>'
      : '<option value="">HA 实体加载失败（HA 未运行？请去「集成中心」启动）</option>';
    return;
  }
  const nonScript = PANEL_ENTITIES.filter(e => e.brand !== '脚本');
  const brands = [...new Set(nonScript.map(e => e.brand))];
  brands.sort((a, b) => a.localeCompare(b, 'zh'));
  selB.innerHTML = '<option value="">— 请选择 —</option>' +
    brands.map(b => `<option value="${b}">${b}（${nonScript.filter(e => e.brand === b).length} 条指令）</option>`).join('');
  selB.disabled = false;
  const scripts = PANEL_ENTITIES.filter(e => e.brand === '脚本');
  selS.innerHTML = '<option value="">— 不使用脚本 —</option>' +
    scripts.map(e => `<option value="${e.entity_id}">${e.name}</option>`).join('');
}

$('sel-script').onchange = () => {
  const sid = $('sel-script').value;
  if (sid) {
    $('sel-entity').value = '';
    $('opt-wrap').style.display = 'none';
    $('mode-wrap').style.display = 'none';
    $('entity-preview').textContent = '动作：运行脚本 ' + sid;
  } else {
    $('entity-preview').textContent = '';
  }
};

function onBrand() {
  const b = $('sel-brand').value;
  const selD = $('sel-device'), selE = $('sel-entity');
  selE.disabled = true; selE.innerHTML = '<option value="">先选设备</option>';
  $('opt-wrap').style.display = 'none';
  $('mode-wrap').style.display = 'none';
  $('entity-preview').textContent = '';
  if (!b) {
    selD.disabled = true; selD.innerHTML = '<option value="">先选品牌</option>';
    return;
  }
  const devs = [...new Set(PANEL_ENTITIES.filter(e => e.brand === b).map(e => e.device))];
  devs.sort((a, c) => a.localeCompare(c, 'zh'));
  selD.innerHTML = '<option value="">— 请选择 —</option>' +
    devs.map(d => `<option value="${d}">${d}</option>`).join('');
  selD.disabled = false;
}

function onDevice() {
  const b = $('sel-brand').value, dv = $('sel-device').value;
  const selE = $('sel-entity');
  $('opt-wrap').style.display = 'none';
  $('entity-preview').textContent = '';
  if (!dv) {
    selE.disabled = true; selE.innerHTML = '<option value="">先选设备</option>';
    return;
  }
  const ents = PANEL_ENTITIES.filter(e => e.brand === b && e.device === dv);
  ents.sort((a, c) => (a.domain + a.name).localeCompare(c.domain + c.name, 'zh'));
  selE.innerHTML = '<option value="">— 请选择 —</option>' +
    ents.map(e => `<option value="${e.entity_id}">${dlabel(e.domain)}｜${e.name}</option>`).join('');
  selE.disabled = false;
}

/* 可开/关的域：除湿机、风扇、灯、开关等，都提供「开启/关闭」动作选择 */
const TOGGLE_DOMAINS = new Set(['switch', 'humidifier', 'fan', 'light', 'siren', 'water_heater', 'climate']);
const TOGGLE_SERVICE = {switch: 'switch', humidifier: 'humidifier', fan: 'fan',
                        light: 'light', siren: 'siren', water_heater: 'water_heater', climate: 'climate'};

function onEntityChange() {
  const eid = $('sel-entity').value;
  if (eid) {
    $('sel-script').value = '';
    $('entity-preview').textContent = '';
  }
  const e = (PANEL_ENTITIES||[]).find(x => x.entity_id === eid);
  const domain = eid.split('.')[0];
  const toggle = TOGGLE_DOMAINS.has(domain);
  $('mode-wrap').style.display = eid && toggle ? '' : 'none';
  $('opt-wrap').style.display = domain === 'select' ? '' : 'none';
  if (domain === 'select' && e) {
    $('sel-option').innerHTML = (e.options||[]).map(o => `<option value="${o}">${o}</option>`).join('');
  }
  const onoff = toggle ? ($('sel-mode').value === 'on' ? '开启' : '关闭') : null;
  $('entity-preview').textContent = eid ? '动作：' + (onoff || {
    button:'按下按钮', select:'切换到指定选项',
    vacuum:'执行服务', script:'运行脚本'}[domain] || domain) : '';
}
$('sel-entity').onchange = onEntityChange;
let PANEL_ENTITIES = [];

async function saveCmd() {
  const sid = $('sel-script').value;
  const eid = sid ? '' : $('sel-entity').value;
  const kws = $('in-kw').value.split(/[,，]/).map(s => s.trim()).filter(Boolean);
  const show = (ok, t) => showMsg('msg-add', t, ok);
  if (!sid && !eid) return show(false, '请先选择设备指令或 HA 脚本');
  if (!kws.length) return show(false, '请填写至少一个关键词');
  const domain = eid.split('.')[0];
  const cmd = {keywords: kws};
  if (sid) { cmd.script = sid.split('.')[1]; }
  else if (domain === 'button') { cmd.service = 'button/press'; cmd.data = {entity_id: eid}; }
  else if (domain === 'select') { cmd.service = 'select/select_option';
    cmd.data = {entity_id: eid, option: $('sel-option').value}; }
  else if (domain === 'script') { cmd.script = eid.split('.')[1] || eid; }
  else if (TOGGLE_DOMAINS.has(domain)) {
    // 开/关动作：用实体自己域的服务，而不是硬编码 switch/turn_on
    const svc = TOGGLE_SERVICE[domain] + ($('sel-mode').value === 'on' ? '/turn_on' : '/turn_off');
    cmd.service = svc; cmd.data = {entity_id: eid};
  }
  else { cmd.service = domain + '/turn_on'; cmd.data = {entity_id: eid}; }
  const d = await jpost('/api/commands', {commands: CMDS.concat([cmd])});
  if (d.ok) {
    show(true, '已保存并生效');
    $('in-kw').value = '';
    CMDS.push(cmd);
    $('guide').style.display = '';
    $('guide').textContent = guideText(cmd);
  } else show(false, d.error || '保存失败');
}

function guideText(cmd) {
  const kws = cmd.keywords.join('「 或 」');
  return `在小爱 App 创建同名词语（仅影响音箱回复，不做任何动作）：
1. 打开「小爱音箱」App → 训练计划 → 创建训练计划
2. 预设语句填：${kws}
3. 小爱回复填：好的，马上执行（随意）
4. 执行动作：什么都不要添加！动作由 voice_bridge 完成
5. 保存并启用`;
}
function copyGuide() {
  navigator.clipboard.writeText($('guide').textContent || '先保存一条口令');
  showMsg('msg-add', '指引已复制到剪贴板', true);
}

async function testMatch() {
  const text = $('in-test').value.trim();
  if (!text) return;
  const d = await jpost('/api/test', {text});
  TEST_HIT = d.match;
  const out = $('test-out'); out.style.display = '';
  if (d.match) {
    out.textContent = '✅ 命中口令：\n' + JSON.stringify(d.match, null, 2);
    showMsg('msg-test', '命中「' + d.match.keywords[0] + '」', true);
  } else {
    out.textContent = '❌ 没有命中任何口令';
    showMsg('msg-test', '未命中', false);
  }
}
async function execMatch() {
  if (TEST_HIT == null) return showMsg('msg-test', '先检测匹配', false);
  const idx = CMDS.findIndex(c => JSON.stringify(c) === JSON.stringify(TEST_HIT));
  if (idx < 0) return showMsg('msg-test', '口令已变更，请重新检测', false);
  const d = await jpost('/api/exec', {index: idx});
  showMsg('msg-test', `执行结果：HTTP ${d.code} ${d.body || ''}`, d.code === 200);
}

async function refreshLog() {
  const d = await jget('/api/logs');
  const box = $('logbox');
  const stick = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
  box.textContent = (d.lines || []).join('\n') || '（暂无日志）';
  if (stick) box.scrollTop = box.scrollHeight;
}

async function refreshAcct() {
  const s = await jget('/api/status');
  const el = $('acct-status');
  if (s.logged_in && s.auth_failed) {
    el.innerHTML = '<span style="color:#c0392b">● 令牌已失效</span>——口令不会执行，请在下方重新登录' +
                   '｜音箱：' + s.speaker + '（' + s.hardware + '）';
    $('btn-logout').style.display = '';
    $('login-card').style.display = '';
  } else if (s.logged_in) {
    el.innerHTML = '<span style="color:#2a9d5c">● 已登录</span>｜音箱：' + s.speaker +
                   '（' + s.hardware + '）｜口令 ' + s.commands + ' 条｜每 ' + s.poll + 's 轮询';
    $('btn-logout').style.display = '';
    $('login-card').style.display = 'none';
  } else {
    el.innerHTML = '<span style="color:#c0392b">● 未登录</span>——监听未运行，请在下方登录';
    $('btn-logout').style.display = 'none';
    $('login-card').style.display = '';
  }
  $('status').textContent = !s.logged_in
    ? '未登录——登录后开始监听'
    : (s.auth_failed
        ? '令牌已失效——口令不会执行，请到「账号」页重新登录'
        : `音箱：${s.speaker}（${s.hardware}）｜口令 ${s.commands} 条｜每 ${s.poll}s 轮询`);
  if (!NOTIFY_LOADED) {
    NOTIFY_LOADED = true;
    loadNotify();
  }
}

let NOTIFY_LOADED = false;
async function loadNotify() {
  try {
    const d = await jget('/api/notify');
    $('in-notify-token').value = d.token || '';
    $('in-notify-enabled').checked = d.enabled !== false;
  } catch (e) {}
}
async function saveNotify() {
  const d = await jpost('/api/notify', {
    token: $('in-notify-token').value.trim(),
    enabled: $('in-notify-enabled').checked
  });
  showMsg('msg-notify', d.ok ? '已保存' : (d.error || '保存失败'), !!d.ok);
}
async function testNotify() {
  const d = await jpost('/api/notify/test', {});
  showMsg('msg-notify', d.ok ? '测试通知已发送，请查收微信' : (d.error || '发送失败'), !!d.ok);
}

let LOGIN_POLL = null;

function startLoginPoll() {
  if (LOGIN_POLL) clearInterval(LOGIN_POLL);
  LOGIN_POLL = setInterval(async () => {
    const d = await jget('/api/login/state');
    if (d.state === 'otp_required') {
      $('otp-row').style.display = '';
      showMsg('msg-acct', d.msg || '验证码已发送，请输入', true);
    } else if (d.state === 'sending') {
      showMsg('msg-acct', d.msg || '正在登录…', true);
    } else if (d.state === 'ok') {
      clearInterval(LOGIN_POLL); LOGIN_POLL = null;
      showMsg('msg-acct', '登录成功：' + d.msg, true);
      refreshAcct();
    } else if (d.state === 'error') {
      clearInterval(LOGIN_POLL); LOGIN_POLL = null;
      $('otp-row').style.display = 'none';
      showMsg('msg-acct', d.msg || '登录失败', false);
    }
  }, 2000);
}

async function doPwdLogin() {
  const user = $('in-user').value.trim(), pwd = $('in-pwd').value;
  if (!user || !pwd) return showMsg('msg-acct', '请填写账号和密码', false);
  const d = await jpost('/api/login', {user, pwd});
  if (d.ok) startLoginPoll();
  else showMsg('msg-acct', d.error || '登录请求失败', false);
}

async function doOtp() {
  const code = $('in-otp').value.trim();
  if (!code) return showMsg('msg-acct', '请输入验证码', false);
  const d = await jpost('/api/login/otp', {code});
  if (d.ok) {
    showMsg('msg-acct', '验证通过，登录成功：' + (d.name || ''), true);
    $('otp-row').style.display = 'none';
    $('in-user').value = ''; $('in-pwd').value = ''; $('in-otp').value = '';
    if (LOGIN_POLL) { clearInterval(LOGIN_POLL); LOGIN_POLL = null; }
    refreshAcct();
  } else {
    showMsg('msg-acct', d.error || '验证失败', false);
  }
}

async function doLogin() {
  const d = await jpost('/api/login', {passToken: $('in-pt').value, userId: $('in-uid').value});
  if (d.ok) {
    showMsg('msg-acct', '登录成功，音箱：' + d.name, true);
    $('in-pt').value = ''; $('in-uid').value = '';
    refreshAcct();
  } else {
    showMsg('msg-acct', d.error || '登录失败，详见日志页', false);
  }
}

async function doLogout() {
  if (!confirm('退出登录后监听停止、已保存的令牌删除，确定？')) return;
  const d = await jpost('/api/logout', {});
  showMsg('msg-acct', d.ok ? '已退出登录' : (d.error || '失败'), d.ok);
  refreshAcct();
}

/* ---------- 集成中心 ---------- */
let IC_FLOW = null;
let IC_DOMAIN = '';          // 当前配置向导的集成域名（流程失效自动重开时用）
let IC_POLL_T = null;
let HA_BOOT_T = null;

/* HA 启动窗口内自动重试，就绪后自己收起提示，用户不用手动刷新或反复点启动 */
function haBootWatch() {
  if (HA_BOOT_T) return;
  HA_BOOT_T = setInterval(async () => {
    let d;
    try { d = await jget('/api/ic/list'); } catch (e) { return; }
    if (d.ha_alive) {
      clearInterval(HA_BOOT_T); HA_BOOT_T = null;
      showMsg('msg-ha', 'HA 已就绪', true, true);
      refreshIC();
      loadEntitiesWhenReady();
    } else if (!d.ha_starting) {
      clearInterval(HA_BOOT_T); HA_BOOT_T = null;
      refreshIC();
    }
  }, 5000);
}

/* 端口通了不等于实体已加载完，实体列表空就再等一会儿（最多 2 分钟） */
async function loadEntitiesWhenReady(tries) {
  tries = tries || 0;
  await loadEntities(true);
  if (PANEL_ENTITIES.length || tries >= 24) return;
  setTimeout(() => loadEntitiesWhenReady(tries + 1), 5000);
}

async function refreshIC() {
  const d = await jget('/api/ic/list');
  const booting = !d.ha_alive && d.ha_starting;
  if (booting) haBootWatch();
  $('ha-down-card').style.display = d.ha_alive ? 'none' : '';
  if (!d.ha_alive) {
    $('ha-down-title').textContent = booting ? '⏳ Home Assistant 正在启动…' : '⚠️ Home Assistant 没有运行';
    $('ha-down-hint').textContent = booting
      ? '首次启动要加载 100+ 实体，通常 1~2 分钟，期间刷新页面也只会显示这个状态，不用重复点启动。'
      : '面板的所有设备动作都要靠 HA 执行，HA 关着就会一直报「连接被拒绝」。';
    $('ha-start-btn').style.display = booting ? 'none' : '';
    if (booting) showMsg('msg-ha', 'HA 启动中，就绪后会自动刷新…', true, true);
  }
  $('ic-installed').innerHTML = d.installed.length
    ? '<table><tr><th>集成</th><th>版本</th><th>操作</th></tr>' +
      d.installed.map(i => `<tr><td>${i.name}（${i.domain}）</td><td>${i.version || '-'}</td>` +
        `<td><button class="act" onclick="icFlow('${i.domain}')">配置</button> ` +
        `<button class="act" style="color:#c53030" onclick="icUninstall('${i.domain}','${i.name}')">卸载</button></td></tr>`).join('') +
      '</table>'
    : '<p class="hint">还没有自定义集成</p>';
  $('ic-catalog').innerHTML = d.catalog.map(e => {
    const badge = e.login === 'password'
      ? '<span class="kw">账密登录</span>' : '<span class="kw">OAuth 授权</span>';
    const btn = e.installed
      ? `<button class="act" onclick="icFlow('${e.domain}')">配置 / 登录</button>`
      : `<button class="pri" onclick="icInstall('${e.domain}')">安装</button>`;
    return `<div style="border:1px solid #e5e5e5;border-radius:8px;padding:10px;margin:8px 0">` +
      `<b>${e.name}</b> ${badge}<br>` +
      `<span class="hint">${e.desc || ''}</span>` +
      `<div class="row" style="margin-top:6px">${btn}` +
      (e.repo ? ` <a class="hint" href="https://github.com/${e.repo}" target="_blank">源码</a>` : '') +
      `</div></div>`;
  }).join('');
  if (['downloading', 'extracting', 'restarting', 'removing'].includes(d.state)) {
    showMsg('msg-ic', d.msg, true, true);
    icPollState();
  }
}

async function haStart() {
  $('ha-start-btn').disabled = true;
  showMsg('msg-ha', '正在启动 HA（约 1~2 分钟）…', true);
  const d = await jpost('/api/ha/start', {});
  if (d.ok) {
    showMsg('msg-ha', d.msg || '已启动', true);
    haBootWatch();
    let n = 0;
    const t = setInterval(async () => {
      const r = await jget('/api/ic/list');
      if (r.ha_alive || ++n > 40) {
        clearInterval(t);
        $('ha-start-btn').disabled = false;
        if (r.ha_alive) { showMsg('msg-ha', 'HA 已就绪', true); refreshIC(); }
      }
    }, 5000);
  } else { $('ha-start-btn').disabled = false; showMsg('msg-ha', d.error || '启动失败', false); }
}

async function icSearch() {
  const q = $('ic-q').value.trim();
  if (!q) return;
  $('ic-results').innerHTML = '<p class="hint">搜索中…</p>';
  const d = await jget('/api/ic/search?q=' + encodeURIComponent(q));
  if (!d.ok) { $('ic-results').innerHTML = `<p style="color:#c53030">${d.error || '搜索失败'}</p>`; return; }
  if (!d.results.length) {
    $('ic-results').innerHTML = '<p class="hint">没有搜到合适的集成，换个关键词试试（英文品牌名更容易命中）</p>';
    return;
  }
  $('ic-results').innerHTML = d.results.map(r =>
    `<div style="border:1px solid #e5e5e5;border-radius:8px;padding:10px;margin:8px 0;cursor:default">` +
    `<b>${r.repo}</b> <span class="hint">★ ${r.stars} · 更新 ${r.updated}</span><br>` +
    `<span class="hint">${r.desc || '（无描述）'}</span>` +
    `<div class="row" style="margin-top:6px">` +
    `<button class="pri" onclick="icInstall('', '${r.repo}')">安装</button> ` +
    `<a class="hint" href="${r.url}" target="_blank">GitHub</a></div></div>`).join('');
}

function icInstallRepo() {
  const v = $('ic-repo').value.trim();
  if (!v) return;
  icInstall('', v);
}

async function icUninstall(domain, name) {
  if (!confirm(`卸载「${name || domain}」？\n\n会删除 custom_components/${domain} 目录、`
             + `移除该集成下的全部配置条目，并重启 HA。设备在 HA 里的实体也会消失。`)) return;
  const d = await jpost('/api/ic/uninstall', {domain});
  if (d.ok) {
    showMsg('msg-ic', `正在卸载 ${domain}（删配置 → 删文件 → 重启 HA）…`, true);
    icPollState();
  } else showMsg('msg-ic', d.error || '卸载失败', false);
}

async function icInstall(domain, repo) {
  const d = await jpost('/api/ic/install', {domain: domain || '', repo: repo || ''});
  if (d.ok) {
    showMsg('msg-ic', '安装任务已开始：下载 → 解压 → 自动重启 HA（约 1 分钟）', true);
    icPollState();
  } else showMsg('msg-ic', d.error || '失败', false);
}

function icPollState() {
  if (IC_POLL_T) return;              // 只保留一个轮询，重复调用直接忽略
  IC_POLL_T = setInterval(async () => {
    let d;
    try { d = await jget('/api/ic/state'); } catch (e) { return; }
    const busy = !['done', 'error', 'idle'].includes(d.state);
    showMsg('msg-ic', d.msg || d.state, d.state !== 'error', busy);
    $('ic-stuck').style.display = (busy && d.age > 240) ? '' : 'none';
    if (!busy) {
      clearInterval(IC_POLL_T); IC_POLL_T = null;
      $('ic-stuck').style.display = 'none';
      const el = $('msg-ic');         // 结束后 6 秒淡出
      clearTimeout(el._hide);
      el._hide = setTimeout(() => {
        el.className = 'msg'; el.dataset.text = ''; el.dataset.ok = '';
      }, 6000);
      refreshIC();
    }
  }, 2000);
}

async function icReset() {
  const d = await jpost('/api/ic/reset', {});
  showMsg('msg-ic', d.ok ? '已解除占用，可以重新操作' : (d.error || '无法重置'), d.ok);
  $('ic-stuck').style.display = 'none';
  refreshIC();
}

let IC_BUSY = false;      // 防抖：一次只允许一个配置请求在飞

/* 配置向导弹窗：打开 / 关闭（点 ×、点遮罩、按 Esc） */
function icModalOpen() {
  $('ic-modal').style.display = 'flex';
}
function icModalClose() {
  $('ic-modal').style.display = 'none';
  const m = $('msg-ic-flow');
  m.className = 'msg';
  m.dataset.text = '';
  const btn = $('ic-submit-btn');
  if (btn) btn.disabled = false;
}
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && $('ic-modal').style.display !== 'none') icModalClose();
});

async function icFlow(domain) {
  if (IC_BUSY) return;                 // 连点无效，避免重复创建 HA flow
  IC_BUSY = true;
  IC_DOMAIN = domain;
  icModalOpen();
  $('ic-login-title').textContent = '配置 / 登录：' + domain;
  $('ic-form').innerHTML = '<p class="hint">正在打开配置向导…</p>';
  showMsg('msg-ic-flow', '正在打开配置向导…', true, true);
  try {
    const d = await jpost('/api/ic/flow', {handler: domain});
    IC_FLOW = d;
    if (d.type === 'form') {
      icRenderForm(d);
    } else if (d.type === 'external') {
      $('ic-form').innerHTML =
        `<p>该品牌需要 OAuth 授权，请在 HA 网页完成一次：</p>` +
        `<p><a href="http://127.0.0.1:8123/config/integrations" target="_blank">点此打开 HA 集成页</a></p>` +
        `<p class="hint">${(d.description_placeholders || {}).url || ''}</p>`;
      showMsg('msg-ic-flow', '需要在 HA 网页里完成授权', true, true);
    } else if (d.type === 'abort') {
      $('ic-form').innerHTML = '';
      showMsg('msg-ic-flow', '配置中止：' + (d.reason || '未知原因') +
              '（常见原因：这个账号已经添加过了）', false);
    } else {
      // 依赖没装好 / 集成加载失败时，HA 返回 4xx-5xx，这里必须把原因显出来
      $('ic-form').innerHTML =
        '<p class="hint">这个集成没能打开配置向导。通常是它的 Python 依赖装不上，' +
        '或集成代码跟当前 HA / Python 版本不兼容。可以看「日志」页里 HA 的报错。</p>';
      const msg = d.error || (d.message || JSON.stringify(d)).slice(0, 200);
      showMsg('msg-ic-flow', msg, false);
    }
  } catch (e) {
    $('ic-form').innerHTML = '';
    showMsg('msg-ic-flow', '请求失败：' + e, false);
  } finally {
    IC_BUSY = false;
  }
}

/* HA 的 data_schema 有两种形态：
   老格式 [[key, {type,...}], ...]；REST 新版返回 [{type,name,required,...}, ...] */
function icSchemaList(raw) {
  return (raw || []).map(it => {
    if (Array.isArray(it)) return {key: it[0], sch: it[1] || {}};
    if (it && typeof it === 'object') return {key: it.name || '', sch: it};
    return null;
  }).filter(x => x && x.key);
}

function icRenderForm(step) {
  icModalOpen();
  $('ic-login-title').textContent = '配置 / 登录：' + (step.title || (IC_FLOW && IC_FLOW.handler) || '');
  const ph = step.description_placeholders || {};
  const ZH = {username: '账号 / 邮箱', password: '密码', email: '邮箱', phone: '手机号',
              host: '主机地址', region: '区域', country: '国家/地区', name: '名称',
              token: '访问令牌', api_key: 'API Key', port: '端口'};
  const items = icSchemaList(step.data_schema);
  $('ic-form').innerHTML = items.map(({key, sch}) => {
    const label = ph[key] || (sch.name && ph[sch.name]) || ZH[key] || sch.name || key;
    const suggested = (sch.description && sch.description.suggested_value != null)
      ? sch.description.suggested_value : null;
    const val = sch.default != null ? sch.default : (suggested != null ? suggested : '');
    const type = String(sch.type || 'string').split(',')[0];
    if (type === 'boolean') {
      return `<label>${label}</label><select id="f_${key}">` +
        `<option value="true" ${val === true ? 'selected' : ''}>开</option>` +
        `<option value="false" ${val === false ? 'selected' : ''}>关</option></select>`;
    }
    if (type === 'select' || type === 'multi_select') {
      const opts = (sch.options || []).map(o => {
        if (Array.isArray(o)) return [o[0], o[1]];
        return [o.value != null ? o.value : o, o.label != null ? o.label : (o.value != null ? o.value : o)];
      });
      return `<label>${label}</label><select id="f_${key}">` +
        opts.map(([ov, ol]) => `<option value="${ov}" ${String(ov) === String(val) ? 'selected' : ''}>${ol}</option>`).join('') +
        `</select>`;
    }
    if (type === 'integer' || type === 'float' || type === 'number') {
      return `<label>${label}</label><input type="number" id="f_${key}" value="${val}">`;
    }
    const isSecret = /pass|pwd|token|secret|key/i.test(key);
    return `<label>${label}</label><input type="${isSecret ? 'password' : 'text'}" id="f_${key}" value="${val}">`;
  }).join('') || '<p class="hint">本步骤无需填写，直接提交</p>';
  // 渲染 HA 的描述占位内容：图片验证码（base64）与风控验证链接
  const tip = String(ph.tip || '');
  const capMatch = tip.match(/!\[[^\]]*\]\((data:image\/[^)]+)\)/);
  let extra = '';
  if (capMatch) extra += `<div style="margin:8px 0"><img src="${capMatch[1]}" alt="验证码" style="max-width:100%;border:1px solid #ccc;border-radius:6px">` +
    `<p class="hint" style="margin:4px 0 0">请输入上图中的字符到 captcha 字段</p></div>`;
  else if (tip) extra += `<p class="hint" style="margin:8px 0">${tip.replace(/!\[[^\]]*\]\([^)]*\)/g, '').trim()}</p>`;
  if (ph.url) extra += `<p style="margin:8px 0">🔧 需要小米二次验证：<a href="${ph.url}" target="_blank">点此打开验证网页</a>` +
    `，在网页上点「<b>发送验证码</b>」，然后把手机/邮箱收到的<b>短信验证码</b>填入下方 verify_ticket 字段。` +
    `<span style="color:#c0392b">注意：不要在网页里输入验证码，否则验证码会被消耗掉导致提交被拒。</span></p>`;
  if (extra) $('ic-form').innerHTML = extra + $('ic-form').innerHTML;
  $('msg-ic-flow').className = 'msg';
  $('msg-ic-flow').dataset.text = '';
}

async function icSubmit() {
  if (IC_BUSY) return;
  // 流程丢失（HA 重启过 / 页面刷新过）：自动重新拉起向导，而不是报错让用户干瞪眼
  if (!IC_FLOW || !IC_FLOW.flow_id) {
    const h = (IC_FLOW && IC_FLOW.handler) || IC_DOMAIN || '';
    if (!h) return showMsg('msg-ic-flow', '没有进行中的配置，请从集成中心重新点「配置 / 登录」', false);
    showMsg('msg-ic-flow', '配置会话已失效，正在重新打开向导…', true, true);
    try {
      const r = await jpost('/api/ic/flow', {handler: h});
      IC_FLOW = r;
      if (r.type === 'form') {
        icRenderForm(r);
        showMsg('msg-ic-flow', '原会话已失效（HA 重启过），已重新打开向导，请重新填写并提交', true);
      } else {
        showMsg('msg-ic-flow', '向导已重开：' + (r.reason || r.error || '请在集成中心查看'), false);
      }
    } catch (e) {
      showMsg('msg-ic-flow', '重新打开向导失败：' + e, false);
    }
    return;
  }
  const fields = {};
  $('ic-form').querySelectorAll('[id^="f_"]').forEach(el => {
    const k = el.id.slice(2);
    let v = el.value;
    if (el.tagName === 'SELECT' && (v === 'true' || v === 'false')) v = v === 'true';
    else if (el.type === 'number') v = Number(v);
    fields[k] = v;
  });
  IC_BUSY = true;
  const btn = $('ic-submit-btn');
  if (btn) btn.disabled = true;
  showMsg('msg-ic-flow', '提交中…', true, true);
  try {
    const d = await jpost('/api/ic/flow_submit', {flow_id: IC_FLOW.flow_id, fields});
    IC_FLOW = d;
    // 注意：校验失败（如密码错）HA 返回的也是 type:form，但带 errors —— 必须先查 errors，
    // 否则会把「账号或密码不对」误报成「本步已通过」
    const ERR_ZH = {invalid_auth: '账号或密码不对', cannot_connect: '连不上服务器',
                    invalid_host: '服务器地址不对', timeout_connect: '连接超时',
                    unknown: '未知错误，稍后再试', already_configured: '这个账号已经配置过了',
                    invalid_input: '填写内容不合法',
                    need_verify: '需要小米二次验证：点上方链接请求验证码，把收到的短信/邮箱验证码填入 verify_ticket 后提交',
                    cannot_login: '登录失败：账号或密码不对；若上方出现验证码图片请先填写 captcha',
                    cannot_reach: '连不上品牌服务器，检查网络后重试'};
    const icTip = String((d.description_placeholders || {}).tip || '');
    if (icTip.includes('verification ticket rejected')) {
      ERR_ZH.cannot_login = '小米拒绝了该验证码：验证码是一次性的，请点上方链接重新点「发送验证码」，用最新收到的短信/邮箱验证码填入 verify_ticket 重试（不要在网页里输入验证码）';
    } else if (icTip.includes('captcha rejected')) {
      ERR_ZH.cannot_login = '图片验证码不对：请用新弹出的验证码图片重新填写 captcha 后重试';
    }
    const errText = (errs => {
      if (!errs || !Object.keys(errs).length) return '';
      return Object.entries(errs)
        .map(([k, v]) => `${k === 'base' ? '' : k + ' '}${ERR_ZH[v] || v}`).join('；');
    })(d.errors);
    if (d.type === 'form' && errText) {
      icRenderForm(d);
      showMsg('msg-ic-flow', '提交被拒绝，配置还没完成：' + errText, false);
    } else if (d.type === 'form') {
      icRenderForm(d);
      showMsg('msg-ic-flow', '本步已通过，继续填写下面的表单并再点「提交」', true);
    } else if (d.type === 'create_entry') {
      showMsg('msg-ic-flow', '✅ 配置成功！设备已接入，去「添加口令」页选它', true, true);
      loadEntitiesWhenReady();
      setTimeout(icModalClose, 1600);   // 停留 1.6 秒让用户看到成功提示再收起
    } else if (d.type === 'external') {
      $('ic-form').innerHTML =
        '<p>需要 OAuth 授权，请打开 <a href="http://127.0.0.1:8123/config/integrations" target="_blank">HA 集成页</a> 完成授权</p>';
    } else if (d.type === 'abort') {
      showMsg('msg-ic-flow', '配置中止：' + (d.reason || '未知原因') + '（可能是账号已配置过）', false);
    } else if (errText) {
      showMsg('msg-ic-flow', '填写有误：' + errText, false);
    } else {
      showMsg('msg-ic-flow', '错误：' + String(d.error || JSON.stringify(d)).slice(0, 200), false);
    }
  } catch (e) {
    showMsg('msg-ic-flow', '提交失败：' + e, false);
  } finally {
    IC_BUSY = false;
    if (btn) btn.disabled = false;
  }
}

function showMsg(id, text, ok, sticky) {
  const el = $(id);
  if (!el) return;
  // 内容没变就不重绘，否则 2 秒一次轮询会让提示条反复闪烁
  if (el.dataset.text === text && el.dataset.ok === String(!!ok)) return;
  el.dataset.text = text;
  el.dataset.ok = String(!!ok);
  el.className = 'msg ' + (ok ? 'ok' : 'err');
  el.textContent = text;
  clearTimeout(el._hide);
  if (!sticky) {
    el._hide = setTimeout(() => {
      el.className = 'msg';
      el.dataset.text = '';
      el.dataset.ok = '';
    }, 4500);
  }
}

(async function init() {
  const s = await jget('/api/status');
  $('status').textContent = `音箱：${s.speaker}（${s.hardware}）｜口令 ${s.commands} 条｜每 ${s.poll}s 轮询` +
    (s.ha_alive ? '｜HA ✅' : (s.ha_starting ? '｜HA ⏳ 启动中' : '｜HA ❌ 未运行（去「集成中心」一键启动）'));
  PANEL_ENTITIES = (await jget('/api/ha/entities')).entities || [];
  loadEntities();
  if (!PANEL_ENTITIES.length && s.ha_starting) haBootWatch();
  else if (!PANEL_ENTITIES.length && s.ha_alive) loadEntitiesWhenReady();
  refreshCmds();
  refreshAcct();
  setInterval(refreshLog, 2000);
})();
</script>
</body>
</html>
"""


class _PanelHandler(BaseHTTPRequestHandler):
    """管理面板的 HTTP 处理器。仅响应本机回环地址。"""

    def _send(self, code: int, body, ctype: str = "application/json; charset=utf-8") -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/":
            self._send(200, PANEL_HTML.encode(), "text/html; charset=utf-8")
        elif self.path == "/api/commands":
            self._send(200, {"commands": COMMANDS})
        elif self.path == "/api/logs":
            self._send(200, {"lines": list(_ring.buf)})
        elif self.path == "/api/ha/entities":
            self._send(200, {"entities": ha_get_states()})
        elif self.path == "/api/ic/list":
            installed = []
            cc = HA_CONFIG_DIR / "custom_components"
            if cc.is_dir():
                for d in sorted(cc.iterdir()):
                    mf = d / "manifest.json"
                    if d.is_dir() and mf.is_file():
                        try:
                            m = json.loads(mf.read_text(encoding="utf-8"))
                        except Exception:  # noqa: BLE001
                            m = {}
                        installed.append({"domain": d.name,
                                          "name": m.get("name", d.name),
                                          "version": m.get("version", ""),
                                          "repo": (m.get("documentation") or
                                                   m.get("issue_tracker") or "")})
            domains = {i["domain"] for i in installed}
            catalog = [dict(e, installed=e["domain"] in domains or bool(e.get("core")))
                       for e in IC_CATALOG]
            self._send(200, {"installed": installed, "catalog": catalog,
                             "ha_alive": ha_alive(), "ha_starting": ha_starting(),
                             "state": _IC_STATE["state"], "msg": _IC_STATE["msg"]})
        elif self.path.startswith("/api/ic/search"):
            from urllib.parse import parse_qs, urlparse
            q = (parse_qs(urlparse(self.path).query).get("q") or [""])[0]
            try:
                results = ic_search(q)
            except Exception as e:  # noqa: BLE001
                return self._send(200, {"ok": False, "error": str(e)[:200],
                                        "results": []})
            self._send(200, {"ok": True, "results": results})
        elif self.path == "/api/ic/state":
            self._send(200, {**_IC_STATE,
                             "age": int(time.time() - _IC_STATE.get("ts", 0))})
        elif self.path == "/api/login/state":
            self._send(200, {"state": _login_state["state"],
                             "msg": _login_state["msg"]})
        elif self.path == "/api/status":
            self._send(200, {"speaker": _speaker_info["name"] or "未知",
                             "hardware": _speaker_info["hardware"] or "?",
                             "logged_in": bool(_session["cookie"]),
                             "auth_failed": bool(_session.get("auth_failed")),
                             "ha_alive": ha_alive(), "ha_starting": ha_starting(),
                             "commands": len(COMMANDS), "poll": POLL_INTERVAL,
                             "feed_guard": guard_snapshot()})
        elif self.path == "/api/guard":
            self._send(200, guard_snapshot())
        elif self.path == "/api/notify":
            self._send(200, load_notify_cfg())
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        global COMMANDS
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except Exception:  # noqa: BLE001
            return self._send(400, {"ok": False, "error": "bad json"})

        if self.path == "/api/commands":
            incoming = body.get("commands")
            if not isinstance(incoming, list):
                return self._send(400, {"ok": False, "error": "commands 必须是列表"})
            # 复用 load_commands 的校验逻辑：先落盘再重读
            _save_commands(incoming)
            COMMANDS = load_commands()
            log.info("面板更新口令配置，现在 %d 条", len(COMMANDS))
            self._send(200, {"ok": True, "commands": len(COMMANDS)})
        elif self.path == "/api/test":
            text = str(body.get("text", ""))
            cmd = None
            if any(w in text for w in PANIC_WORDS):
                return self._send(200, {"match": None, "reason": "急停词：会锁定喂食 30 分钟"})
            if _is_negative(text) and not _negative_allowed(text):
                return self._send(200, {"match": None,
                                        "reason": "含停止/否定词，按设计不执行任何动作"})
            grams = parse_feed_amount(text)
            feed_base = next((c for c in COMMANDS if c.get("kind") == "feed"), None)
            if grams and feed_base and is_amount_feed(text):
                cmd = _feed_cmd_with_grams(feed_base, grams)
            else:
                for c in COMMANDS:
                    if _keyword_hit(text, c["keywords"]):
                        cmd = c
                        break
            out = {"match": cmd}
            if cmd and cmd.get("kind") == "feed" and not _guard_allow_feed(text):
                out["blocked"] = "被喂食硬限额拦下（锁定/每日上限/最小间隔），不会真的出粮"
            self._send(200, out)
        elif self.path == "/api/guard":
            self._send(200, guard_snapshot())
        elif self.path == "/api/guard/panic":
            self._send(200, guard_panic(int(body.get("minutes", PANIC_MINUTES) or PANIC_MINUTES)))
        elif self.path == "/api/exec":
            try:
                cmd = COMMANDS[int(body.get("index", -1))]
            except (IndexError, ValueError, TypeError):
                return self._send(400, {"ok": False, "error": "index 无效"})
            code, resp = exec_command(cmd)
            log.info("面板手动执行 %s -> HTTP %s", cmd.get("script") or cmd.get("service"), code)
            self._send(200, {"code": code, "body": resp[:120]})
        elif self.path == "/api/ic/install":
            if _ic_busy():
                return self._send(400, {"ok": False, "error": "已有任务在进行"})
            domain = str(body.get("domain", "") or "")
            repo = str(body.get("repo", "") or "")
            if not domain and not repo:
                return self._send(400, {"ok": False, "error": "缺少 domain 或 repo"})
            _ic_set("downloading", "准备下载…", domain=domain, repo=repo)
            fut = asyncio.run_coroutine_threadsafe(
                ic_install(domain, repo), _LOOP)
            # 只报启动成功与否，过程走 /api/ic/state 轮询
            def _on_done(f):
                try:
                    f.result()
                except Exception as e:  # noqa: BLE001
                    _ic_set("error", str(e)[:300])
                    log.warning("集成安装失败: %s", e)
            fut.add_done_callback(_on_done)
            self._send(200, {"ok": True, "state": "started"})
        elif self.path == "/api/ic/uninstall":
            if _ic_busy():
                return self._send(400, {"ok": False, "error": "已有任务在进行"})
            domain = str(body.get("domain", "") or "").strip()
            if not domain:
                return self._send(400, {"ok": False, "error": "缺少 domain"})
            _ic_set("removing", "准备卸载…", domain=domain)
            fut = asyncio.run_coroutine_threadsafe(ic_uninstall(domain), _LOOP)

            def _on_done2(f):
                try:
                    f.result()
                except Exception as e:  # noqa: BLE001
                    _ic_set("error", str(e)[:300])
                    log.warning("卸载失败: %s", e)
            fut.add_done_callback(_on_done2)
            self._send(200, {"ok": True, "state": "started"})
        elif self.path == "/api/ic/reset":
            age = time.time() - _IC_STATE.get("ts", 0)
            if _IC_STATE["state"] in _IC_TERMINAL or age > 240:
                _ic_set("error", "已手动解除占用（原任务可能仍在后台跑完）",
                        domain="", repo="")
                self._send(200, {"ok": True})
            else:
                self._send(200, {"ok": False,
                                 "error": f"任务才开始 {int(age)} 秒，再等一会儿"})
        elif self.path == "/api/ha/start":
            self._send(200, ha_start())
        elif self.path == "/api/notify":
            token = str(body.get("token", "") or "").strip()
            enabled = bool(body.get("enabled", True))
            save_notify_cfg(token, enabled)
            self._send(200, {"ok": True, **load_notify_cfg()})
        elif self.path == "/api/notify/test":
            cfg = load_notify_cfg()
            if not cfg["token"]:
                return self._send(200, {"ok": False, "error": "请先填写 PushPlus token"})
            ok, msg = pushplus_send(
                "✅ 测试通知：小爱宠物控制",
                "微信通知已配置成功\n以后每次口令执行成功/失败都会推送到这里。",
                cfg["token"])
            self._send(200, {"ok": ok, "error": "" if ok else msg})
        elif self.path == "/api/ic/flow":
            handler = str(body.get("handler", "") or "").strip()
            status, data = _ha_api("POST", "/api/config/config_entries/flow",
                                   {"handler": handler})
            if status in (200, 201):
                return self._send(200, {"status": status, **data})
            # 4xx/5xx：把 HA 的原文 + 缺依赖的猜测一起给前端，别再静默失败
            reason = str(data.get("message") or data.get("error") or data)[:180]
            missing = ic_missing_requirements(handler)
            tip = f"；疑似缺依赖：{', '.join(missing)}" if missing else ""
            self._send(200, {"status": status, "type": "error",
                             "error": f"HA 打不开「{handler}」的配置向导（HTTP {status}）：{reason}{tip}"})
        elif self.path == "/api/ic/flow_submit":
            status, data = _ha_api(
                "POST", f"/api/config/config_entries/flow/{body.get('flow_id', '')}",
                dict(body.get("fields") or {}))
            self._send(200, {"status": status, **data})
        elif self.path in ("/api/login", "/api/login/otp", "/api/logout") and _LOOP is not None:
            # 登录/登出需要在主事件循环里跑（miservice 是异步的）
            if self.path == "/api/logout":
                coro = runtime_logout()
            elif self.path == "/api/login/otp":
                coro = _panel_submit_otp(str(body.get("code", "")))
            elif body.get("passToken"):
                coro = runtime_login(body.get("passToken", ""), body.get("userId", ""))
            elif body.get("user") and body.get("pwd"):
                if _login_state["state"] not in ("idle", "ok", "error"):
                    return self._send(200, {"ok": True, "state": _login_state["state"]})
                coro = runtime_login_password(body["user"], body["pwd"])
                asyncio.run_coroutine_threadsafe(coro, _LOOP)
                return self._send(200, {"ok": True, "state": "started"})
            else:
                return self._send(400, {"ok": False,
                                        "error": "缺少 passToken 或 user/pwd"})
            fut = asyncio.run_coroutine_threadsafe(coro, _LOOP)
            try:
                result = fut.result(timeout=90)
            except Exception as e:  # noqa: BLE001
                self._send(200, {"ok": False, "error": str(e)[:300]})
            else:
                self._send(200, {"ok": True, **(result or {})})
        else:
            self._send(404, {"error": "not found"})

    def log_message(self, fmt, *args) -> None:  # 静默访问日志，只留业务日志
        pass


class _PanelServer(ThreadingHTTPServer):
    # 禁用 SO_REUSEADDR：Windows 下它允许两个实例绑定同一个 8124 端口且不报错，
    # 请求随机分给新旧实例，表现为「改了没生效 / 时对时错」。关掉后重复启动会直接报错退出。
    allow_reuse_address = False


def start_panel() -> bool:
    """在后台线程启动管理面板 HTTP 服务。端口被占（已有实例）返回 False。"""
    try:
        srv = _PanelServer((PANEL_HOST, PANEL_PORT), _PanelHandler)
    except OSError as e:
        log.error("面板启动失败（端口 %d 已被占用: %s）——已经有一个面板在运行了。\n"
                  "请关闭所有旧面板窗口，只保留一个实例，再重新双击 start_voice.bat",
                  PANEL_PORT, e)
        return False
    threading.Thread(target=srv.serve_forever, daemon=True,
                     name="panel").start()
    threading.Thread(target=_ha_watchdog, daemon=True,
                     name="ha-watchdog").start()
    log.info("管理面板已启动: http://%s:%d", PANEL_HOST, PANEL_PORT)
    return True


async def main_async() -> None:
    global _LOOP
    ap = argparse.ArgumentParser(description="小爱语音 -> HA 桥接")
    ap.add_argument("--login", action="store_true", help="登录并保存令牌（默认免密：令牌/浏览器 passToken）")
    ap.add_argument("--password", action="store_true",
                    help="改用账号+密码登录（会触发短信验证，且易被小米风控拦截）")
    ap.add_argument("--devices", action="store_true", help="列出小爱音箱")
    ap.add_argument("--probe", type=float, default=0, metavar="秒",
                    help="只打印识别文本，不执行（验证用）")
    ap.add_argument("--run", action="store_true", help="常驻运行")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    setup_logging(args.verbose)
    migrate_token()

    if not (args.login or args.devices or args.probe or args.run):
        ap.print_help()
        return

    try:
        account, cookie, hardware, device_id, name = await build_session(
            args.password, interactive=not args.run)
        _session.update({"account": account, "cookie": cookie, "hardware": hardware,
                         "id": device_id, "name": name})
    except _NoLogin:
        log.warning("没有已保存的登录令牌——监听暂不启动，"
                    "请打开管理面板「账号」页登录")
    _LOOP = asyncio.get_running_loop()
    if not start_panel():
        raise SystemExit("面板端口被占用，请关闭旧的面板窗口后重试")

    if args.devices:
        if not _session["account"]:
            raise SystemExit("未登录，无法列出设备；先执行 --login")
        from miservice import MiNAService
        for d in (await MiNAService(_session["account"]).device_list()) or []:
            log.info("音箱: name=%s hardware=%s deviceID=%s", d.get("name"),
                     d.get("hardware"), d.get("deviceID"))
        return

    if args.probe:
        if not _session["cookie"]:
            raise SystemExit("未登录，probe 不可用；先执行 --login 或面板登录")
        await poll_loop(_session["hardware"], _session["cookie"],
                        probe_seconds=args.probe)
        return

    _start_poll_task()      # 未登录时 _start_poll_task 内部 no-op 由登录触发
    await asyncio.Event().wait()   # 常驻；面板可随时退出/重登录并重启监听


def main() -> None:
    if not USE_ENV_PROXY:
        # 直连：清掉代理环境变量（本机已实测小米云直连可达）
        for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
                  "all_proxy", "ALL_PROXY"):
            os.environ.pop(k, None)
    try:
        asyncio.run(main_async())
    except KeyboardInterrupt:
        log.info("已退出")


if __name__ == "__main__":
    main()
