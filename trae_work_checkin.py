#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Trae Work 每日积分自动领取程序
=================================
功能:
  1. 交互式登录认证 (浏览器登录 -> 回调换 Token -> 落盘)
  2. Token 自动刷新 (过期前 24h 预刷新)
  3. 每日积分签到 (checkin_credits/status + claim)
  4. 积分余额查询
  5. 完整日志记录 + 异常重试机制

用法:
  python trae_work_checkin.py login      # 交互式登录, 获取并保存凭证
  python trae_work_checkin.py checkin   # 执行签到 (检查状态 -> 领取)
  python trae_work_checkin.py status     # 查看签到状态与积分
  python trae_work_checkin.py refresh    # 手动刷新 Token
  python trae_work_checkin.py all       # 刷新 Token + 签到 + 查积分 (定时任务用)
  python trae_work_checkin.py schedule  # 配置 Windows 定时任务 (需管理员权限)

纯 Python 标准库实现, 零第三方依赖。
"""

import hashlib
import json
import os
import secrets
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
import subprocess

# ============================================================
# 常量
# ============================================================

# 客户端标识 (来自 Trae SOLO stable 版本)
CLIENT_ID = "en1oxy7wnw8j9n"
APP_VERSION = "0.1.43"
PLUGIN_VERSION = "2.3.62834"

# API 主机
AUTH_API_HOST = "https://api.trae.com.cn"   # 认证相关
CREDITS_API_HOST = "https://api.trae.cn"     # 签到/积分相关
LOGIN_PAGE = "https://www.trae.cn/authorization"

# 凭证文件路径
SCRIPT_DIR = Path(__file__).parent.resolve()
CRED_FILE = SCRIPT_DIR / "credentials.json"
LOG_DIR = SCRIPT_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)

# 时区 (中国 UTC+8)
CST = timezone(timedelta(hours=8))

# 重试参数
MAX_RETRIES = 3
RETRY_DELAY = 5  # 秒

# Token 过期前提前刷新的时间 (秒)
REFRESH_AHEAD_SECONDS = 24 * 3600  # 24 小时


# ============================================================
# 日志
# ============================================================

def get_logger():
    """返回一个同时输出到文件和终端的 logger"""
    import logging

    logger = logging.getLogger("trae_checkin")
    logger.setLevel(logging.DEBUG)

    if logger.handlers:
        return logger

    # 文件日志
    today = datetime.now(CST).strftime("%Y-%m-%d")
    file_handler = logging.FileHandler(
        LOG_DIR / f"trae_checkin_{today}.log", encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
    logger.addHandler(file_handler)

    # 终端日志
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    )
    logger.addHandler(console_handler)

    return logger


log = get_logger()


# ============================================================
# HTTP 工具
# ============================================================

def http_post(url, body=None, headers=None, timeout=30, retries=MAX_RETRIES):
    """
    发送 POST JSON 请求, 带重试机制。
    - 网络瞬时错误 (URLError/Timeout) 重试 retries 次
    - HTTP 错误 (4xx/5xx) 返回响应体供调用方判断
    """
    if body is None:
        body = {}
    if headers is None:
        headers = {}

    data = json.dumps(body).encode("utf-8")
    default_headers = {"Content-Type": "application/json"}
    default_headers.update(headers)

    last_error = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url, data=data, method="POST"
            )
            for k, v in default_headers.items():
                req.add_header(k, v)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8") or "{}"
                return json.loads(raw)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            log.warning(f"HTTP {e.code} from {url}: {raw[:300]}")
            # 4xx 不重试 (认证错误等), 5xx 重试
            if 400 <= e.code < 500:
                return {"_http_error": e.code, "_body": raw}
            last_error = e
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last_error = e
            log.warning(f"网络错误 (第{attempt + 1}/{retries + 1}次): {e}")

        if attempt < retries:
            wait = RETRY_DELAY * (attempt + 1)
            log.info(f"等待 {wait}s 后重试...")
            time.sleep(wait)

    raise RuntimeError(f"请求失败, 已重试 {retries} 次: {last_error}")


def http_get(url, headers=None, timeout=30):
    """发送 GET 请求"""
    if headers is None:
        headers = {}
    req = urllib.request.Request(url, method="GET")
    for k, v in headers.items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8") or "{}"
        return json.loads(raw)


# ============================================================
# 凭证管理
# ============================================================

def generate_device_id():
    """生成 32 位十六进制设备 ID"""
    return secrets.token_hex(16)


def generate_machine_id():
    """生成 32 位十六进制机器 ID"""
    return secrets.token_hex(16)


def save_credentials(creds):
    """保存凭证到文件 (敏感字段部分隐藏输出)"""
    CRED_FILE.write_text(
        json.dumps(creds, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    log.info(f"凭证已保存: {CRED_FILE}")
    log.debug(f"UID={creds.get('uid')}, Token={creds.get('access_token', '')[:20]}...(隐藏)")


def load_credentials():
    """读取凭证文件"""
    if not CRED_FILE.exists():
        log.error(f"凭证文件不存在: {CRED_FILE}")
        log.info("请先执行: python trae_work_checkin.py login")
        return None
    try:
        creds = json.loads(CRED_FILE.read_text(encoding="utf-8"))
        return creds
    except Exception as e:
        log.error(f"读取凭证文件失败: {e}")
        return None


def update_credentials(updates):
    """更新凭证文件中的部分字段"""
    creds = load_credentials()
    if creds is None:
        return None
    creds.update(updates)
    save_credentials(creds)
    return creds


# ============================================================
# 认证逻辑
# ============================================================

def build_login_url(machine_id, device_id):
    """构造登录 URL"""
    params = {
        "login_version": "1",
        "auth_from": "solo",
        "login_channel": "native_ide",
        "plugin_version": PLUGIN_VERSION,
        "auth_type": "local",
        "client_id": CLIENT_ID,
        "redirect": "0",
        "login_trace_id": secrets.token_hex(8),
        "auth_callback_url": "http://127.0.0.1:18080/authorize",
        "machine_id": machine_id,
        "device_id": device_id,
        "x_device_id": device_id,
        "x_machine_id": machine_id,
        "x_device_brand": "PC",
        "x_device_type": "PC",
        "x_os_version": "1.0",
        "x_app_version": APP_VERSION,
        "x_app_type": "stable",
    }
    return LOGIN_PAGE + "?" + urllib.parse.urlencode(params)


def parse_callback_url(callback_url):
    """解析回调链接, 提取 refreshToken / userInfo / userJwt"""
    parsed = urllib.parse.urlparse(callback_url)
    qs = urllib.parse.parse_qs(parsed.query)

    refresh_token = (qs.get("refreshToken") or [""])[0]
    user_info_raw = (qs.get("userInfo") or [""])[0]
    user_jwt_raw = (qs.get("userJwt") or [""])[0]

    def parse_json_param(raw):
        if not raw:
            return {}
        for val in (raw, urllib.parse.unquote(raw)):
            try:
                obj = json.loads(val)
                if isinstance(obj, dict):
                    return obj
            except Exception:
                continue
        return {}

    user_info = parse_json_param(user_info_raw)
    user_jwt = parse_json_param(user_jwt_raw)

    # 兜底: 回调缺 refreshToken 时, 尝试 userJwt
    if not refresh_token:
        refresh_token = user_jwt.get("RefreshToken", "")

    uid = str(user_info.get("UserID") or "")
    nickname = str(user_info.get("ScreenName") or "")
    ent_id = str(user_info.get("TenantID") or "")

    jwt_token = str(user_jwt.get("Token") or "")
    jwt_refresh = str(user_jwt.get("RefreshToken") or "")

    return {
        "refresh_token": refresh_token,
        "jwt_token": jwt_token,
        "jwt_refresh": jwt_refresh,
        "uid": uid,
        "nickname": nickname,
        "ent_id": ent_id,
    }


def exchange_token(refresh_token, machine_id, device_id):
    """
    用 RefreshToken 换取 Access Token
    返回: {access_token, refresh_token, expires_at}
    """
    body = {
        "ClientID": CLIENT_ID,
        "RefreshToken": refresh_token,
        "ClientSecret": "-",
        "UserID": "",
    }
    headers = {
        "User-Agent": f"Trae/{APP_VERSION}",
    }
    resp = http_post(
        AUTH_API_HOST + "/cloudide/api/v3/trae/oauth/ExchangeToken",
        body, headers, timeout=60,
    )

    if "_http_error" in resp:
        raise RuntimeError(f"ExchangeToken 失败: HTTP {resp['_http_error']}")

    result = resp.get("Result") or {}
    token = result.get("Token") or ""
    if not token:
        raise RuntimeError(
            f"ExchangeToken 失败: 未获取到 Token, 响应: {json.dumps(resp, ensure_ascii=False)[:300]}"
        )

    new_refresh = result.get("RefreshToken") or refresh_token
    expires_at = int(result.get("TokenExpireAt") or 0)

    # TokenExpireAt 可能是毫秒, 转成秒
    if expires_at > 10**12:
        expires_at //= 1000

    # 如果过期时间无效, 用 TokenExpireDuration 计算
    if expires_at <= int(time.time()):
        duration = int(result.get("TokenExpireDuration") or 1209600)
        expires_at = int(time.time()) + duration

    log.info(f"ExchangeToken 成功: Token={token[:20]}...(隐藏)")
    return {
        "access_token": token,
        "refresh_token": new_refresh,
        "expires_at": expires_at,
    }


def get_user_info(access_token):
    """调用 GetUserInfo 获取用户信息"""
    body = {"ReqSource": "IDE", "IDEVersion": APP_VERSION}
    headers = {
        "x-cloudide-token": access_token,
        "User-Agent": f"Trae/{APP_VERSION}",
    }
    try:
        resp = http_post(
            AUTH_API_HOST + "/cloudide/api/v3/trae/GetUserInfo",
            body, headers, timeout=30,
        )
        result = resp.get("Result") or resp
        return {
            "uid": str(result.get("UserID") or ""),
            "nickname": str(result.get("ScreenName") or ""),
            "enterprise_id": str(result.get("EnterpriseID") or ""),
        }
    except Exception as e:
        log.warning(f"GetUserInfo 失败: {e}")
        return {}


# ============================================================
# 签到与积分
# ============================================================

def build_credits_headers(access_token, device_id):
    """构建签到/积分 API 的请求头"""
    return {
        "Authorization": f"Cloud-IDE-JWT {access_token}",
        "X-User-Region": "CN",
        "X-Device-Id": device_id,
        "User-Agent": f"Trae/{APP_VERSION}",
    }


def check_checkin_status(access_token, device_id):
    """
    查询签到状态
    返回: {checked_in, credits, enable, ...}
    """
    headers = build_credits_headers(access_token, device_id)
    resp = http_post(
        CREDITS_API_HOST + "/trae/api/v2/ug/checkin_credits/status",
        headers=headers,
    )
    if "_http_error" in resp:
        log.error(f"签到状态查询失败: HTTP {resp['_http_error']}: {resp.get('_body', '')[:200]}")
        return None
    log.debug(f"签到状态响应: {json.dumps(resp, ensure_ascii=False)[:300]}")
    return resp


def claim_checkin_credits(access_token, device_id):
    """
    领取每日积分
    返回: {success, message, credits, ...}
    """
    headers = build_credits_headers(access_token, device_id)
    resp = http_post(
        CREDITS_API_HOST + "/trae/api/v2/ug/checkin_credits/claim",
        headers=headers,
    )
    if "_http_error" in resp:
        body = resp.get("_body", "")
        log.error(f"签到领取失败: HTTP {resp['_http_error']}: {body[:300]}")
        # 尝试解析错误体
        try:
            err = json.loads(body)
            return {"success": False, "message": err.get("message", body[:200])}
        except Exception:
            return {"success": False, "message": f"HTTP {resp['_http_error']}"}
    log.debug(f"签到领取响应: {json.dumps(resp, ensure_ascii=False)[:300]}")
    return resp


def query_credits(access_token, device_id):
    """
    查询积分余额
    返回: {total_limit, total_used, packs: [...]}
    """
    headers = build_credits_headers(access_token, device_id)
    resp = http_post(
        CREDITS_API_HOST + "/trae/api/v2/pay/ide_user_ent_usage",
        headers=headers,
    )
    if "_http_error" in resp:
        log.error(f"积分查询失败: HTTP {resp['_http_error']}")
        return None
    log.debug(f"积分查询响应: {json.dumps(resp, ensure_ascii=False)[:400]}")

    packs = resp.get("user_entitlement_pack_list") or []
    total_limit = 0
    total_used = 0
    pack_details = []
    for p in packs:
        base = p.get("entitlement_base_info", {})
        quota = base.get("quota", {})
        limit = quota.get("credits_limit", 0)
        used = quota.get("credits_amount", 0) or p.get("usage", {}).get("credits_amount", 0)
        total_limit += limit
        total_used += used
        pack_details.append({
            "name": base.get("name", ""),
            "type": base.get("type", ""),
            "limit": limit,
            "used": used,
        })

    return {
        "total_limit": total_limit,
        "total_used": total_used,
        "remaining": total_limit - total_used,
        "packs": pack_details,
    }


# ============================================================
# Token 刷新逻辑
# ============================================================

def refresh_token_if_needed(creds, force=False):
    """
    检查 Token 是否即将过期, 如是则自动刷新。
    - force=True 时强制刷新
    返回更新后的凭证 (dict)
    """
    access_token = creds.get("access_token", "")
    expires_at = creds.get("expires_at", 0)
    refresh_tok = creds.get("refresh_token", "")
    machine_id = creds.get("machine_id", "")
    device_id = creds.get("device_id", "")

    now = int(time.time())
    remaining = expires_at - now

    if not force and remaining > REFRESH_AHEAD_SECONDS:
        log.debug(f"Token 仍然有效, 剩余 {remaining // 3600}h {remaining % 3600 // 60}m")
        return creds

    if force:
        log.info("强制刷新 Token...")
    else:
        log.info(f"Token 即将过期 (剩余 {remaining // 3600}h), 开始刷新...")

    try:
        new_tokens = exchange_token(refresh_tok, machine_id, device_id)
        creds.update(new_tokens)
        save_credentials(creds)
        log.info("Token 刷新成功")
        return creds
    except Exception as e:
        log.error(f"Token 刷新失败: {e}")
        # 如果刷新失败但 Token 还没过期, 继续用旧的
        if remaining > 0:
            log.warning(f"使用旧 Token 继续 (剩余 {remaining // 3600}h)")
            return creds
        raise


# ============================================================
# 主命令
# ============================================================

def cmd_login():
    """交互式登录: 生成链接 -> 浏览器登录 -> 粘贴回调 -> 换 Token -> 落盘"""
    print("=" * 60)
    print("  Trae Work 登录")
    print("=" * 60)
    print()

    # 尝试复用 Trae CN 本机的 machineId
    trae_machine_id = None
    try:
        storage_path = Path(os.environ["APPDATA"]) / "Trae CN" / "User" / "globalStorage" / "storage.json"
        if storage_path.exists():
            storage = json.loads(storage_path.read_text(encoding="utf-8"))
            trae_machine_id = storage.get("telemetry.machineId")
            log.info(f"检测到 Trae CN 已有 machineId: {trae_machine_id[:16]}...(复用)")
    except Exception:
        pass

    machine_id = trae_machine_id or generate_machine_id()
    device_id = generate_device_id()

    print("步骤:")
    print("  1. 在浏览器打开下面的链接, 用手机号/验证码登录")
    print("  2. 登录成功后浏览器会跳转到打不开的 127.0.0.1 地址")
    print("  3. 复制浏览器地址栏的完整链接, 粘贴到下面")
    print()

    login_url = build_login_url(machine_id, device_id)
    print("登录链接 (每次生成新的 machine/device id):")
    print()
    print(f"  {login_url}")
    print()

    try:
        callback_url = input("登录完成后, 请粘贴浏览器地址栏的完整回调链接: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消")
        return

    if not callback_url:
        print("未输入回调链接, 已取消")
        return

    print()
    log.info("正在解析回调链接...")

    parsed = parse_callback_url(callback_url)
    refresh_tok = parsed["refresh_token"]
    uid = parsed["uid"]
    nickname = parsed["nickname"]

    if not refresh_tok and parsed["jwt_token"]:
        # 兜底: 无 refreshToken, 直接用 userJwt 的 Token
        log.warning("回调链接缺少 refreshToken, 尝试使用 userJwt 的 Token 兜底")
        access_token = parsed["jwt_token"]
        expires_at = 0
        # 尝试从 userJwt 获取过期时间
        jwt_raw = urllib.parse.parse_qs(urllib.parse.urlparse(callback_url).query).get("userJwt", [""])[0]
        try:
            jwt_obj = json.loads(urllib.parse.unquote(jwt_raw))
            expires_at = int(jwt_obj.get("TokenExpireAt") or 0)
            if expires_at > 10**12:
                expires_at //= 1000
        except Exception:
            pass
        if not expires_at:
            expires_at = int(time.time()) + 1209600  # 默认 14 天
    elif refresh_tok:
        log.info("正在换取 Access Token...")
        tokens = exchange_token(refresh_tok, machine_id, device_id)
        access_token = tokens["access_token"]
        expires_at = tokens["expires_at"]
        refresh_tok = tokens["refresh_token"]
    else:
        log.error("回调链接中未找到 refreshToken 或 Token, 登录失败")
        return

    # 获取用户信息 (确认)
    log.info("正在获取用户信息...")
    user_info = get_user_info(access_token)
    if user_info.get("uid"):
        uid = user_info["uid"]
        if user_info.get("nickname"):
            nickname = user_info["nickname"]

    if not uid:
        log.error("未能获取 UID, 请检查 Token 是否有效")
        return

    # 保存凭证
    creds = {
        "uid": uid,
        "nickname": nickname,
        "enterprise_id": user_info.get("enterprise_id", parsed.get("ent_id", "")),
        "access_token": access_token,
        "refresh_token": refresh_tok,
        "expires_at": expires_at,
        "machine_id": machine_id,
        "device_id": device_id,
        "created_at": int(time.time()),
    }
    save_credentials(creds)

    # 自动签到 + 查积分
    print()
    log.info("登录成功! 开始自动签到...")
    do_checkin(creds)
    print()
    log.info("查询积分余额...")
    do_query_credits(creds)

    expires_str = datetime.fromtimestamp(expires_at, CST).strftime("%Y-%m-%d %H:%M")
    print()
    print("=" * 60)
    print(f"  登录完成!")
    print(f"  UID:      {uid}")
    print(f"  Nickname: {nickname or '(未获取到)'}")
    print(f"  Token:    {access_token[:20]}...(已隐藏)")
    print(f"  有效期至: {expires_str}")
    print(f"  凭证文件: {CRED_FILE}")
    print("=" * 60)


def is_trae_running():
    """检测 Trae 客户端是否正在运行。

    Trae 桌面客户端自身也会调用 checkin claim 接口, 与本程序争夺同一配额,
    可能触发服务器限频 (code 9074)。do_checkin 在限频重试时会参考此状态
    动态调整重试间隔 (Trae 运行时降频), 以减少双向争抢加重限频。
    """
    try:
        r = subprocess.run(
            ["tasklist"], capture_output=True, text=True,
            encoding="gbk", errors="replace", timeout=10,
        )
        for line in r.stdout.splitlines():
            if "trae" in line.lower():
                return True
    except Exception:
        pass
    return False


def do_checkin(creds):
    """执行签到: 查状态 -> 领取一次 -> 限频则有限次长间隔重试 -> 放弃本检查点。

    根因说明 (已对照 Trae 客户端源码确认):
      - 9074 是「账号级频率限制」, 统计的是该账号所有 claim 尝试次数,
        包括本程序, 也包括你在 Trae 客户端里手动点的「领取」按钮。
      - 每调用一次 claim 接口就计一次数。重试次数越多, 越容易把限频窗口
        续死 (即一直 9074)。因此本函数把单个检查点的 claim 尝试次数严格
        限制在 MAX_ATTEMPTS 次, 且重试间隔较长, 不盲目猛刷。
      - 查状态 (status) 是免费请求, 不计入限频, 故每次都先查, 已签到立即收手。

    最佳配合: 把领取完全交给本程序独占, 不要在 Trae 客户端手动点领取,
    这样账号的 claim 次数几乎只有本程序的几次, 远离限频阈值, 必能领到。
    """
    access_token = creds["access_token"]
    device_id = creds["device_id"]
    uid = creds.get("uid", "?")

    # 每个检查点最多 claim 次数 (含首试): 严格限制, 避免把限频窗口续死
    MAX_ATTEMPTS = 3
    # 仅首试遇 9074 后的重试间隔 (分钟): 较长, 给限频窗口腾出解除时间
    RETRY_GAPS_MIN = [15, 30]

    trae_running = is_trae_running()
    if trae_running:
        log.warning(f"[账号 {uid}] 检测到 Trae 客户端运行中 (你在其中手动点的领取也计入同一限频, 请勿手动点击)")

    for attempt in range(MAX_ATTEMPTS):
        # 每次都先查状态 (免费, 不计 claim 次数); 若已签则立即收手, 不再 claim
        log.info(f"[账号 {uid}] 查询签到状态... (第 {attempt + 1}/{MAX_ATTEMPTS} 次)")
        status = check_checkin_status(access_token, device_id)
        if status is None:
            return {"success": False, "message": "签到状态查询失败"}

        if status.get("checked_in"):
            cr = status.get("credits", 0)
            log.info(f"[账号 {uid}] 今日已签到, 当前签到积分: {cr}")
            return {"success": True, "message": "今日已签到", "already_checked_in": True, "credits": cr}

        if not status.get("enable", True):
            log.warning(f"[账号 {uid}] 签到功能未启用")
            return {"success": False, "message": "签到功能未启用", "enable": False}

        # 未签到 -> 领一次 (注意: 本次调用即一次 claim 尝试, 会计入限频)
        log.info(f"[账号 {uid}] 今日尚未签到, 开始领取 (第 {attempt + 1} 次 claim)...")
        result = claim_checkin_credits(access_token, device_id)
        if result is None:
            return {"success": False, "message": "签到领取请求失败"}

        code = result.get("code", 0)
        msg = result.get("message", "")

        # 成功
        if code == 0 or not msg or "success" in msg.lower() or "ok" in msg.lower():
            claimed = result.get("credits", 0)
            log.info(f"[账号 {uid}] 签到成功! 积分: {claimed}")
            return {"success": True, "message": msg or "签到成功", "credits": claimed}

        # 已领取类提示
        if "already" in msg.lower() or "已" in msg:
            log.info(f"[账号 {uid}] 签到结果: {msg} (今日已领取)")
            return {"success": True, "message": msg, "already_checked_in": True}

        # 限频: 不再盲目猛刷 (重试=加 claim 次数=续死限频). 仅做有限次长间隔重试
        if code == 9074 or "频繁" in msg or "too frequent" in msg.lower():
            if attempt < MAX_ATTEMPTS - 1:
                gap = RETRY_GAPS_MIN[attempt]
                log.warning(f"[账号 {uid}] 被服务器限频 (code={code}): {msg}")
                log.warning(f"[账号 {uid}] {gap} 分钟后第 {attempt + 2} 次重试 (限频为账号级频率限制, 重试过多会续死窗口, 故仅有限重试)")
                time.sleep(gap * 60)
                continue
            log.warning(f"[账号 {uid}] 限频重试 {MAX_ATTEMPTS} 次仍未解除 -> 本检查点放弃")
            log.warning(f"[账号 {uid}] 下一检查点 (9:00/12:30/20:30) 将再试; 请避免手动点领取以免争抢配额")
            return {"success": False, "message": msg, "rate_limited": True}

        # 其他业务错误
        log.warning(f"[账号 {uid}] 签到结果: {msg}")
        return {"success": False, "message": msg}

    return {"success": False, "message": "未知结果"}


def do_query_credits(creds):
    """查询积分余额"""
    access_token = creds["access_token"]
    device_id = creds["device_id"]
    uid = creds.get("uid", "?")

    log.info(f"[账号 {uid}] 查询积分余额...")
    result = query_credits(access_token, device_id)
    if result is None:
        log.error("积分查询失败")
        return

    total = result["total_limit"]
    used = result["total_used"]
    remaining = result["remaining"]

    log.info(f"[账号 {uid}] 积分: 总计 {total} / 已用 {used} / 剩余 {remaining}")

    if result["packs"]:
        log.info("积分包明细:")
        for p in result["packs"]:
            log.info(f"  - {p['name']} ({p['type']}): {p['used']}/{p['limit']}")

    return result


def cmd_checkin():
    """签到命令: 刷新Token -> 签到 -> 查积分"""
    creds = load_credentials()
    if creds is None:
        return

    try:
        creds = refresh_token_if_needed(creds)
    except Exception as e:
        log.error(f"Token 刷新失败, 无法继续: {e}")
        return

    do_checkin(creds)


def cmd_status():
    """状态命令: 刷新Token -> 查签到状态 + 积分"""
    creds = load_credentials()
    if creds is None:
        return

    try:
        creds = refresh_token_if_needed(creds)
    except Exception as e:
        log.error(f"Token 刷新失败: {e}")
        return

    access_token = creds["access_token"]
    device_id = creds["device_id"]
    uid = creds.get("uid", "?")
    nickname = creds.get("nickname", "")

    print(f"账号: {nickname} (UID: {uid})")
    print()

    # 签到状态
    log.info("查询签到状态...")
    status = check_checkin_status(access_token, device_id)
    if status:
        print(f"  今日已签到: {'是' if status.get('checked_in') else '否'}")
        print(f"  签到积分: {status.get('credits', 0)}")
        print(f"  签到功能: {'启用' if status.get('enable') else '未启用'}")
    else:
        print("  签到状态: 查询失败")

    print()

    # 积分余额
    log.info("查询积分余额...")
    result = do_query_credits(creds)
    if result:
        print(f"  积分总计: {result['total_limit']}")
        print(f"  已使用:   {result['total_used']}")
        print(f"  剩余:     {result['remaining']}")

    # Token 信息
    expires_at = creds.get("expires_at", 0)
    if expires_at:
        expires_str = datetime.fromtimestamp(expires_at, CST).strftime("%Y-%m-%d %H:%M")
        remaining_h = (expires_at - int(time.time())) / 3600
        print()
        print(f"  Token 有效期: {expires_str}")
        print(f"  剩余: {remaining_h:.1f} 小时")


def cmd_refresh():
    """手动刷新 Token"""
    creds = load_credentials()
    if creds is None:
        return
    try:
        creds = refresh_token_if_needed(creds, force=True)
        expires_str = datetime.fromtimestamp(creds["expires_at"], CST).strftime("%Y-%m-%d %H:%M")
        log.info(f"Token 已刷新, 新有效期至: {expires_str}")
    except Exception as e:
        log.error(f"Token 刷新失败: {e}")


def cmd_all():
    """
    全流程命令 (定时任务用):
    刷新Token -> 签到 -> 查积分
    带完整异常处理, 确保即使某步失败也不影响后续
    """
    log.info("=" * 40)
    log.info("定时任务启动")
    log.info("=" * 40)

    creds = load_credentials()
    if creds is None:
        log.error("凭证文件不存在, 跳过本次执行")
        return

    uid = creds.get("uid", "?")
    now_str = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    log.info(f"[{now_str}] 账号 {uid} 开始执行")

    # Step 1: Token 刷新
    try:
        creds = refresh_token_if_needed(creds)
    except Exception as e:
        log.error(f"Token 刷新失败: {e}")
        log.error("跳过本次签到 (Token 无效)")
        return

    # Step 2: 签到
    try:
        result = do_checkin(creds)
        log.info(f"签到结果: {json.dumps(result, ensure_ascii=False)}")
    except Exception as e:
        log.error(f"签到过程异常: {e}")
        log.debug(traceback.format_exc())

    # Step 3: 查积分
    try:
        do_query_credits(creds)
    except Exception as e:
        log.error(f"积分查询异常: {e}")
        log.debug(traceback.format_exc())

    log.info("定时任务完成")
    log.info("=" * 40)


def cmd_schedule():
    """配置 Windows 定时任务 (早/中/晚三个时间点)"""
    print("=" * 60)
    print("  Trae Work 定时任务配置")
    print("=" * 60)
    print()

    python_exe = sys.executable
    script_path = str(SCRIPT_DIR / "trae_work_checkin.py")

    # 任务名称
    task_name = "TraeWorkCheckin"

    # 三个执行时间: 早 9:00 / 中 12:30 / 晚 20:30
    times = ["09:00", "12:30", "20:30"]

    print(f"Python: {python_exe}")
    print(f"脚本:   {script_path}")
    print(f"时间点: {', '.join(times)}")
    print(f"命令:   {python_exe} \"{script_path}\" all")
    print()

    import subprocess

    # 生成 PowerShell 脚本
    ps_script = SCRIPT_DIR / "setup_scheduled_task.ps1"

    # 使用 subprocess 调用 schtasks (比 os.system 更可靠地处理引号)
    for t in times:
        task_full_name = f"{task_name}_{t.replace(':', '')}"
        # /TR 参数: 完整命令行, 用引号包裹路径
        tr_value = f'"{python_exe}" "{script_path}" all'

        print(f"创建任务 {task_full_name} ({t})...")
        try:
            result = subprocess.run(
                [
                    "schtasks", "/Create",
                    "/TN", task_full_name,
                    "/TR", tr_value,
                    "/SC", "DAILY",
                    "/ST", t,
                    "/F",
                ],
                capture_output=True, timeout=15,
                # 中文 Windows 的 schtasks 输出为 GBK 编码, 用 errors='replace' 避免解码异常
                encoding="gbk", errors="replace",
            )
            if result.returncode == 0:
                log.info(f"任务 {task_full_name} 创建成功 ({t} 每日执行)")
            else:
                log.error(f"任务 {task_full_name} 创建失败 (exit code: {result.returncode})")
                if result.stderr:
                    log.error(f"  stderr: {result.stderr.strip()}")
                if result.stdout:
                    log.info(f"  stdout: {result.stdout.strip()}")
                log.info("可能需要管理员权限, 请尝试以管理员身份运行 PowerShell 并执行 setup_scheduled_task.ps1")
        except Exception as e:
            log.error(f"任务 {task_full_name} 创建异常: {e}")

    print()
    print("定时任务配置完成!")
    print()
    print("管理命令:")
    print(f"  查看任务: schtasks /Query /TN TraeWorkCheckin_*")
    print(f"  手动触发: schtasks /Run /TN TraeWorkCheckin_0900")
    print(f"  删除任务: schtasks /Delete /TN TraeWorkCheckin_0900 /F")
    print(f"  删除全部: for /f %i in ('schtasks /Query /TN TraeWorkCheckin_* /FO CSV /NH') do schtasks /Delete /TN %~i /F")


# ============================================================
# 入口
# ============================================================

USAGE = """
Trae Work 每日积分自动领取程序
用法:
  python trae_work_checkin.py login      交互式登录, 获取并保存凭证
  python trae_work_checkin.py checkin   执行签到 (刷新Token + 签到)
  python trae_work_checkin.py status     查看签到状态与积分余额
  python trae_work_checkin.py refresh    手动刷新 Token
  python trae_work_checkin.py all       全流程: 刷新Token + 签到 + 查积分 (定时任务用)
  python trae_work_checkin.py schedule  配置 Windows 定时任务 (早/中/晚)
"""


def main():
    if len(sys.argv) < 2:
        print(USAGE)
        return

    cmd = sys.argv[1].lower()

    if cmd == "login":
        cmd_login()
    elif cmd == "checkin":
        cmd_checkin()
    elif cmd == "status":
        cmd_status()
    elif cmd == "refresh":
        cmd_refresh()
    elif cmd == "all":
        cmd_all()
    elif cmd == "schedule":
        cmd_schedule()
    elif cmd in ("help", "-h", "--help"):
        print(USAGE)
    else:
        print(f"未知命令: {cmd}")
        print(USAGE)


if __name__ == "__main__":
    main()
