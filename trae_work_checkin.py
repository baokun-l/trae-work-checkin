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
  5. 领取频率控制: 并发锁 + 请求间隔 + 进程内退避重试 + 跨检查点暂停 (应对 9074)
  6. 完整日志记录 + 异常重试机制
  7. 登录态失效自动重新登录兜底 (refresh token 过期时: 交互式终端自动重登 / 定时任务写 login_required.flag 提示)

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
# 领取频率控制 (Frequency Control) —— 应对 9074 限频/繁忙
# ============================================================
# 9074 的两种文案:
#   - "操作太过频繁啦，请稍后尝试"  -> 该账号/客户端在短时间内 claim 次数偏多
#   - "当前参与用户太多，请稍后再试" -> 服务端整体并发过高(全局限流)
# 二者本质都是「当前服务器繁忙/限流」, 窗口过后即恢复正常, 手动在空闲时段
# 点一下往往就能领到。因此策略不是「再减少次数」(早已做到单次尝试), 而是
# 「耐心等待窗口解除」: 命中限频后按退避间隔反复轻量重试, 捕捉安静时刻。
#
# 四道防线:
#   1. 并发保护  -> 文件锁, 同一时刻只允许一个领取进程 (防止定时任务/手动重叠)
#   2. 请求间隔  -> 不同「检查点」之间的最小间隔 (MIN_CLAIM_INTERVAL_MIN)
#   3. 进程内退避重试 -> 单次检查点内, 命中 9074 后按 INRUN_RETRY_BACKOFF 温和
#      重试(不紧循环猛刷), 捕捉限频窗口解除后的安静时刻 (全程约 40 分钟)
#   4. 跨检查点退避暂停 -> 进程内重试用尽仍限频, 则自动暂停并递延至下一检查点
#
# 状态持久化到 claim_guard.json, 跨进程/跨定时任务共享, 保证节奏一致。
CLAIM_GUARD_FILE = SCRIPT_DIR / "claim_guard.json"   # 限频守护状态(跨进程)
CLAIM_LOCK_FILE = SCRIPT_DIR / "claim.lock"          # 并发锁
LOCK_STALE_SECONDS = 10 * 60                          # 锁超过此时长视为失效进程遗留
_CLAIM_LOCK_FD = None                                  # 进程内已持有的锁 fd (幂等用)

# 请求间隔限制: 不同「检查点」之间的最小间隔(分钟)
MIN_CLAIM_INTERVAL_MIN = 30
# 每日最多 claim 尝试次数(含进程内重试与成功), 留足重试余量又不失控
MAX_DAILY_CLAIM_ATTEMPTS = 20
# 单次检查点内、命中 9074 后的「进程内退避重试」间隔(秒): 2/5/10/15/20 分钟,
# 全程约 40 分钟, 温和捕捉限频窗口解除后的安静时刻, 绝不紧循环猛刷。
INRUN_RETRY_BACKOFF = [120, 300, 600, 900, 1200]
MAX_INRUN_RETRIES = len(INRUN_RETRY_BACKOFF)           # 初始1次 + 重试5次 = 单次检查点最多6次
# 进程内重试用尽仍限频时, 跨检查点退避暂停(分钟), 递增
BACKOFF_PAUSE_MIN = [30, 60, 120, 240, 360]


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
        # 用 Trae 客户端真实设备 ID 覆盖凭证中可能自造的错误 device_id (根因修复)
        creds["device_id"] = resolve_device_id(creds)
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


class AuthExpiredError(Exception):
    """登录态彻底失效 (refresh token 无效/过期), 需重新登录。"""
    pass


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
        code = resp["_http_error"]
        body = resp.get("_body", "")
        # 鉴权类失败 (401/403 或响应明确 invalid/expired/unauthorized/forbidden)
        # -> 登录态失效, 抛 AuthExpiredError 触发重新登录兜底
        auth_like = code in (401, 403) or any(
            k in body.lower() for k in ("invalid", "expired", "unauthorized", "forbidden")
        )
        if auth_like:
            raise AuthExpiredError(f"ExchangeToken 鉴权失败 HTTP {code}: 登录态可能已失效, 需重新登录")
        raise RuntimeError(f"ExchangeToken 失败: HTTP {code}")

    result = resp.get("Result") or {}
    token = result.get("Token") or ""
    if not token:
        raise AuthExpiredError(
            f"ExchangeToken 未返回 Token, 登录态可能已失效, 响应: {json.dumps(resp, ensure_ascii=False)[:200]}"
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

def resolve_device_id(creds):
    """返回 Trae 客户端的真实设备 ID (x-device-id)。

    关键风控事实 (逆向多个开源实现 + 实测确认):
      服务端对 claim 接口要求 x-device-id 为 **16 位十进制 Aha 设备号**,
      该值存于官方客户端 storage.json 的键 `iCubeAuthInfo://icube-dc:{16位数字}`
      (storage.json 位置: %APPDATA%\\<客户端>\\User\\globalStorage\\storage.json)。
      使用 UUID / GUID / hex 设备号会被风控判定为非客户端设备, 返回误导性 9074
      ("当前参与用户太多")。`has_device_id_updated_to_aha=true` 也印证客户端已把
      UUID 升级为 Aha 数字号。

    解析优先级:
      1) storage.json 的 iCubeAuthInfo://icube-dc:{16位数字}  (最准确, 客户端同款)
      2) machineid 文件 (UUID, 旧版/遥测用, 可能仍触发 9074)
      3) 凭证文件里的 device_id
    """
    # 1) 优先从客户端 storage.json 提取 Aha 16 位数字设备号
    storage_candidates = [
        os.path.expandvars(r"%APPDATA%\TRAE SOLO CN\User\globalStorage\storage.json"),
        os.path.expandvars(r"%APPDATA%\Trae CN\User\globalStorage\storage.json"),
        os.path.expandvars(r"%APPDATA%\Trae\User\globalStorage\storage.json"),
    ]
    prefix = "iCubeAuthInfo://icube-dc:"
    for sp in storage_candidates:
        try:
            if os.path.isfile(sp):
                with open(sp, encoding="utf-8", errors="ignore") as f:
                    data = json.load(f)
                for k in data.keys():
                    if k.startswith(prefix):
                        cand = k[len(prefix):]
                        if cand.isdigit() and len(cand) >= 8:
                            return cand
        except Exception:
            pass
    # 2) 回退: machineid (UUID) 或 凭证 device_id
    for p in [
        r"%APPDATA%\TRAE SOLO CN\machineid",
        r"%APPDATA%\Trae CN\machineid",
        r"%APPDATA%\Trae\machineid",
    ]:
        try:
            pp = os.path.expandvars(p)
            if os.path.isfile(pp):
                with open(pp, encoding="utf-8") as f:
                    v = f.read().strip()
                    if v:
                        return v
        except Exception:
            pass
    return creds.get("device_id", "")


def build_credits_headers(access_token, device_id):
    """构建签到/积分 API 的请求头 (对齐 Trae 客户端 claim 真实特征)。

    经多个开源实现 (C# TRAE-Automatic-sign-in / Go traework2api) 对照 + 实测确认:
      claim 的真实头集为:
        - Authorization: Cloud-IDE-JWT {token}   (mixAuthorization)
        - x-device-id: <16 位 Aha 数字设备号>    (见 resolve_device_id)
        - X-User-Region: CN                        (region 头, 两开源项目均带)
        - Content-Type: application/json           (由 http_post 默认注入)
      device_id 必须是 16 位 Aha 数字号, 用 UUID/hex 会触发 9074。无需任何原生签名
      (TTNet/HMAC), 纯 HTTP 即可, 与服务端对写接口的"设备号风控"校验一致。
    """
    return {
        "Authorization": f"Cloud-IDE-JWT {access_token}",
        "x-device-id": device_id,
        "X-User-Region": "CN",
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
    返回: {success, code, message, credits, ...}

    纯标准库 urllib 实现。根因已确认: 9074 由 x-device-id 非 16 位 Aha 数字号触发,
    与 TLS 指纹/原生签名无关, 故无需 curl_cffi。详见 resolve_device_id / build_credits_headers。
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
    except AuthExpiredError as e:
        # refresh token 已失效 -> 登录态彻底失效, 走重新登录兜底
        log.error(f"登录态失效, 尝试重新登录: {e}")
        return attempt_relogin(creds)
    except Exception as e:
        log.error(f"Token 刷新失败(瞬时错误): {e}")
        # 如果刷新失败但 Token 还没过期, 继续用旧的
        if remaining > 0:
            log.warning(f"使用旧 Token 继续 (剩余 {remaining // 3600}h)")
            return creds
        # Token 已过期且刷新失败(非鉴权类错误) -> 也尝试重新登录兜底
        log.error("Token 已过期且刷新失败, 尝试重新登录兜底")
        return attempt_relogin(creds)


def attempt_relogin(creds):
    """登录态彻底失效 (refresh token 无效/过期) 时的兜底。

    - 交互式终端 (用户手动运行): 直接调 cmd_login() 重新登录, 登录成功后
      立即恢复签到。
    - 非交互 (Windows 定时任务 schtasks 后台运行): 无法人机交互, 写
      login_required.flag 并打印清晰指引, 然后抛 AuthExpiredError 让调用方
      优雅退出 (不崩溃、不空转重试)。
    """
    if not sys.stdin.isatty():
        flag = SCRIPT_DIR / "login_required.flag"
        try:
            flag.write_text(
                "登录态已失效, 需重新登录。时间: "
                + datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
                + "\n",
                encoding="utf-8",
            )
        except Exception:
            pass
        log.error("=" * 56)
        log.error("【需要重新登录】refresh token 已失效, 无法静默续期。")
        log.error("请在终端手动执行:  python trae_work_checkin.py login")
        log.error("登录完成后, 自动签到会自行恢复正常 (无需其他操作)。")
        log.error("=" * 56)
        raise AuthExpiredError("login required (non-interactive)")
    log.warning("检测到登录态失效, 自动进入重新登录流程...")
    cmd_login()  # 交互式重新登录: 生成链接 -> 浏览器登录 -> 粘贴回调 -> 换 Token -> 落盘 + 自动签到
    fresh = load_credentials()
    if fresh:
        return fresh
    raise AuthExpiredError("relogin failed/cancelled")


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


def _fmt_ts(ts):
    """将 UTC 时间戳格式化为 CST 字符串, 用于日志展示暂停/恢复时间"""
    if not ts:
        return "?"
    return datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d %H:%M:%S")


def load_guard():
    """读取限频守护状态(跨进程共享)。日期变更则重置当日计数。

    状态字段:
      date                      当日日期(用于跨天重置)
      last_attempt              上次 claim 尝试的 UTC 时间戳
      daily_attempts            当日 claim 尝试次数
      consecutive_rate_limits   连续命中限频次数(用于退避递增)
      paused_until              自动暂停截止 UTC 时间戳(此前不尝试)
      last_success              上次成功领取的 UTC 时间戳
    """
    today = datetime.now(CST).strftime("%Y-%m-%d")
    guard = {
        "date": today,
        "last_attempt": None,
        "daily_attempts": 0,
        "consecutive_rate_limits": 0,
        "paused_until": None,
        "last_success": None,
    }
    try:
        with open(CLAIM_GUARD_FILE, encoding="utf-8") as f:
            data = json.load(f)
        for k in guard:
            if k in data:
                guard[k] = data[k]
    except Exception:
        pass
    # 跨天: 重置当日计数(限频暂停也一并清零, 新的一天重新计时)
    if guard["date"] != today:
        guard["date"] = today
        guard["daily_attempts"] = 0
        guard["consecutive_rate_limits"] = 0
        guard["paused_until"] = None
    return guard


def save_guard(guard):
    """原子写入限频守护状态, 避免并发写损坏"""
    try:
        tmp = CLAIM_GUARD_FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(guard, f, ensure_ascii=False, indent=2)
        tmp.replace(CLAIM_GUARD_FILE)
    except Exception:
        pass


def _pid_alive(pid):
    """Windows 下判断进程是否仍存活 (用于回收异常退出的遗留锁)"""
    try:
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if h:
            ctypes.windll.kernel32.CloseHandle(h)
            return True
    except Exception:
        pass
    return False


def acquire_claim_lock():
    """获取领取并发锁(原子创建), 同一时刻只允许一个领取进程。

    采用 os.open(O_CREAT|O_EXCL) 的原子语义: 文件已存在则说明另一进程
    正在领取, 本次立即跳过, 从根本上杜绝定时任务与手动运行叠加猛刷。
    锁回收条件: 锁内 PID 对应进程已死, 或 mtime 超过 LOCK_STALE_SECONDS
    (进程异常退出遗留的死锁可立即回收, 无需等待超时)。
    进程内幂等: 已持有则直接返回 False(视为被占用), 不做重复获取。
    返回 True 表示成功获取(已注册退出清理), False 表示被其他实例占用。
    """
    global _CLAIM_LOCK_FD
    # 进程内已持有 -> 视为占用, 不再重复获取
    if _CLAIM_LOCK_FD is not None:
        return False
    try:
        fd = os.open(str(CLAIM_LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        # 已有锁: 判断是否陈旧 -> 回收
        stale = False
        try:
            txt = CLAIM_LOCK_FILE.read_text().strip()
            if txt.isdigit() and not _pid_alive(int(txt)):
                stale = True  # 持锁进程已死, 立即回收
        except Exception:
            pass
        if not stale:
            try:
                age = time.time() - os.path.getmtime(str(CLAIM_LOCK_FILE))
            except OSError:
                return False
            if age > LOCK_STALE_SECONDS:
                stale = True
            else:
                return False
        if stale:
            try:
                os.remove(str(CLAIM_LOCK_FILE))
            except OSError:
                return False
            try:
                fd = os.open(str(CLAIM_LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                return False
        else:
            return False
    # 记录 PID 便于排查, 并刷盘
    try:
        os.write(fd, str(os.getpid()).encode())
        os.fsync(fd)
    except OSError:
        pass

    _CLAIM_LOCK_FD = fd

    def _release():
        global _CLAIM_LOCK_FD
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.remove(str(CLAIM_LOCK_FILE))
        except OSError:
            pass
        _CLAIM_LOCK_FD = None

    import atexit
    atexit.register(_release)
    return True


def do_checkin(creds, force=False):
    """执行签到 (带频率控制): 查状态 -> 领取(进程内退避重试) -> 限频则跨检查点暂停。

    设计目标: 自动领取在服务器繁忙(9074)时耐心等待窗口解除, 而不是直接放弃,
    同时绝不因密集请求把自己/手动领取限频卡死。

    关键策略:
      - 单次检查点内, 命中 9074 后按 INRUN_RETRY_BACKOFF 温和重试(共约 40 分钟),
        捕捉「当前参与用户太多」窗口解除后的安静时刻。重试前会先免费查状态,
        一旦发现已签到(手动或他处)立即收手, 不浪费 claim 次数。
      - 三道闸门(仅在检查点初次进入时各检查一次, 进程内重试不再重复拦截):
          1) 并发保护 acquire_claim_lock(): 同时只允许一个领取进程。
          2) 请求间隔 MIN_CLAIM_INTERVAL_MIN: 不同检查点之间至少间隔 N 分钟。
          3) 每日上限 MAX_DAILY_CLAIM_ATTEMPTS: 留足重试余量又不失控。
      - 进程内重试用尽仍限频 -> 设置 paused_until 跨检查点退避, 由下一检查点再试。
      - 查状态(status)免费, 每次都先查; 已签到立即收手且不计入限频/每日计数,
        不影响 Trae 客户端手动领取的正常流程。
      - force=True 仅绕过「间隔/暂停/每日上限」闸门, 仍保持并发锁与退避重试节奏,
        供用户显式手动触发。
    """
    access_token = creds["access_token"]
    # 始终重新解析客户端真实 Aha 设备号, 避免凭证里残留的旧/自造 device_id 误用 (9074 根因)
    device_id = resolve_device_id(creds)
    uid = creds.get("uid", "?")

    # 并发保护: 同一时刻只允许一个领取进程
    if not acquire_claim_lock():
        if force:
            log.warning(f"[账号 {uid}] 另一领取进程运行中, --force 仍做单次检查点内重试")
        else:
            log.warning(f"[账号 {uid}] 检测到另一领取进程正在运行, 本次跳过 (并发保护)")
            return {"success": False, "message": "并发跳过", "skipped": True, "reason": "concurrent"}

    # 信息提示: Trae 客户端运行中时, 其手动领取与本程序共享同一限频配额
    if is_trae_running():
        log.info(f"[账号 {uid}] 检测到 Trae 客户端运行中: 其手动「领取」与本程序共享限频配额, 建议避免手动点击以免争抢")

    guard = load_guard()
    now = time.time()

    # ---- 频率控制闸门 (仅初次检查一次; 进程内重试不再重复拦截) ----
    if not force:
        # 1) 退避暂停期: 限频后自动暂停, 暂停期内不发起 claim
        pu = guard.get("paused_until")
        if pu is not None and now < pu:
            remain = int((pu - now) / 60)
            log.warning(f"[账号 {uid}] 限频自动暂停中, 将于 {_fmt_ts(pu)} 恢复 (剩余约 {remain} 分钟); 本次检查点跳过")
            return {"success": False, "message": "限频暂停中", "skipped": True, "paused": True,
                    "resume_at": pu, "resume_at_str": _fmt_ts(pu)}

        # 2) 最小请求间隔: 不同检查点之间至少间隔 MIN_CLAIM_INTERVAL_MIN 分钟
        la = guard.get("last_attempt")
        if la is not None and (now - la) < MIN_CLAIM_INTERVAL_MIN * 60:
            remain = int((MIN_CLAIM_INTERVAL_MIN * 60 - (now - la)) / 60) + 1
            log.info(f"[账号 {uid}] 距上次领取尝试不足 {MIN_CLAIM_INTERVAL_MIN} 分钟 (约剩 {remain} 分), 跳过本次检查点")
            return {"success": False, "message": "间隔不足", "skipped": True, "reason": "interval"}

        # 3) 每日尝试次数上限: 留足重试余量又不失控
        if guard.get("daily_attempts", 0) >= MAX_DAILY_CLAIM_ATTEMPTS:
            log.warning(f"[账号 {uid}] 今日 claim 尝试已达上限 ({MAX_DAILY_CLAIM_ATTEMPTS}), 停止自动领取, 次日自动重置")
            return {"success": False, "message": "每日上限", "skipped": True, "reason": "daily_cap"}

    # ---- 先查状态 (免费请求): 已签到立即收手, 不计 claim 次数 ----
    log.info(f"[账号 {uid}] 查询签到状态...")
    status = check_checkin_status(access_token, device_id)
    if status is None:
        return {"success": False, "message": "签到状态查询失败"}

    if status.get("checked_in"):
        cr = status.get("credits", 0)
        log.info(f"[账号 {uid}] 今日已签到, 当前签到积分: {cr}")
        # 同步清零限频计数(已成功), 不影响手动领取
        guard["consecutive_rate_limits"] = 0
        guard["paused_until"] = None
        save_guard(guard)
        return {"success": True, "message": "今日已签到", "already_checked_in": True, "credits": cr}

    if not status.get("enable", True):
        log.warning(f"[账号 {uid}] 签到功能未启用")
        return {"success": False, "message": "签到功能未启用", "enable": False}

    # ---- 领取: 进程内退避重试, 不紧循环猛刷 ----
    total_tries = 1 + MAX_INRUN_RETRIES
    for attempt in range(total_tries):
        if attempt > 0:
            # 重试前再免费查状态: 若已签到(手动或他处)立即收手, 不浪费次数
            st = check_checkin_status(access_token, device_id)
            if st and st.get("checked_in"):
                cr = st.get("credits", 0)
                log.info(f"[账号 {uid}] 重试前查询发现今日已签到, 收手 (当前签到积分: {cr})")
                guard["consecutive_rate_limits"] = 0
                guard["paused_until"] = None
                save_guard(guard)
                return {"success": True, "message": "今日已签到", "already_checked_in": True, "credits": cr}
            # 进程内退避(节奏由 backoff 控制, 不受 30min 间隔闸门约束)
            wait = INRUN_RETRY_BACKOFF[min(attempt - 1, len(INRUN_RETRY_BACKOFF) - 1)]
            log.warning(f"[账号 {uid}] 限频重试: 等待 {wait // 60} 分钟后进行第 {attempt + 1} 次尝试 (共 {total_tries} 次)...")
            time.sleep(wait)
            # 退避后复核每日上限(防止跨检查点累计超量)
            if not force and guard.get("daily_attempts", 0) >= MAX_DAILY_CLAIM_ATTEMPTS:
                log.warning(f"[账号 {uid}] 今日 claim 尝试已达上限 ({MAX_DAILY_CLAIM_ATTEMPTS}), 停止重试")
                break

        guard["last_attempt"] = time.time()
        guard["daily_attempts"] = guard.get("daily_attempts", 0) + 1

        log.info(f"[账号 {uid}] 今日尚未签到, 发起领取 (进程内第 {attempt + 1}/{total_tries} 次, 当日累计第 {guard['daily_attempts']} 次)...")
        result = claim_checkin_credits(access_token, device_id)
        if result is None:
            # 网络层失败: 不计入限频, 回退本次计数, 留给下一检查点
            guard["daily_attempts"] = max(0, guard["daily_attempts"] - 1)
            save_guard(guard)
            return {"success": False, "message": "签到领取请求失败"}

        code = result.get("code", 0)
        msg = result.get("message", "")

        # 成功
        if code == 0 or not msg or "success" in msg.lower() or "ok" in msg.lower():
            claimed = result.get("credits", 0)
            log.info(f"[账号 {uid}] 签到成功! 积分: {claimed}")
            guard["consecutive_rate_limits"] = 0
            guard["paused_until"] = None
            guard["last_success"] = time.time()
            save_guard(guard)
            return {"success": True, "message": msg or "签到成功", "credits": claimed}

        # 已领取类提示
        if "already" in msg.lower() or "已" in msg:
            log.info(f"[账号 {uid}] 签到结果: {msg} (今日已领取)")
            guard["consecutive_rate_limits"] = 0
            guard["paused_until"] = None
            save_guard(guard)
            return {"success": True, "message": msg, "already_checked_in": True}

        # 限频: 非最后一轮则进入退避重试; 用尽则跨检查点暂停
        if code == 9074 or "频繁" in msg or "too frequent" in msg.lower():
            log.warning(f"[账号 {uid}] 触发服务器限频 (code={code}): {msg}")
            if attempt < total_tries - 1:
                continue
            # 进程内重试用尽: 设置跨检查点退避暂停, 交后续检查点再试
            n = guard.get("consecutive_rate_limits", 0) + 1
            guard["consecutive_rate_limits"] = n
            idx = min(n - 1, len(BACKOFF_PAUSE_MIN) - 1)
            pause_min = BACKOFF_PAUSE_MIN[idx]
            guard["paused_until"] = time.time() + pause_min * 60
            save_guard(guard)
            log.warning(f"[账号 {uid}] 进程内重试用尽, 自动暂停 {pause_min} 分钟, 将于 {_fmt_ts(guard['paused_until'])} 恢复")
            log.warning(f"[账号 {uid}] 恢复后由下一检查点(9:00/12:30/20:30/22:00)尝试; 9074 为服务器繁忙/限流, 空闲时段即可领")
            return {"success": False, "message": msg, "rate_limited": True,
                    "paused_min": pause_min, "resume_at": guard["paused_until"],
                    "resume_at_str": _fmt_ts(guard["paused_until"])}

        # 其他业务错误
        log.warning(f"[账号 {uid}] 签到结果: {msg}")
        save_guard(guard)
        return {"success": False, "message": msg}

    # 因每日上限 break 等情况落到这里
    return {"success": False, "message": "重试/额度用尽, 等待下一检查点", "rate_limited": True}



def do_query_credits(creds):
    """查询积分余额"""
    access_token = creds["access_token"]
    # 始终重新解析客户端真实 Aha 设备号 (9074 根因), 不信任凭证里的值
    device_id = resolve_device_id(creds)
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
    """签到命令: 刷新Token -> 签到 -> 查积分 (支持 --force 绕过频率闸门)"""
    force = "--force" in sys.argv[1:]
    creds = load_credentials()
    if creds is None:
        return

    try:
        creds = refresh_token_if_needed(creds)
    except Exception as e:
        log.error(f"Token 刷新失败, 无法继续: {e}")
        return

    do_checkin(creds, force=force)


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

    # Step 2: 签到 (自动模式, 受频率控制约束)
    try:
        result = do_checkin(creds, force=False)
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

    # 四个执行时间: 早 9:00 / 中 12:30 / 晚 20:30 / 深夜 22:00(深闲时段兜底)
    times = ["09:00", "12:30", "20:30", "22:00"]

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
  python trae_work_checkin.py checkin   执行签到 (刷新Token + 签到, 受频率控制约束)
  python trae_work_checkin.py checkin --force   绕过频率闸门强制单次领取(显式手动用)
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
