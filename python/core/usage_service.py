import contextlib
import hashlib
import json
import os
import re
import time
from pathlib import Path

from core import db
from core.app_server_service import AppServerRequestError, profile_account_app_server, read_account_and_rate_limits
from core.auth_service import chatgpt_account_scope, extract_auth
from core.constants import DB_PATH
from core.logger import get_logger
from core.profile_service import (
    get_active_config_path, get_profile_auth_path, profile_auth_lock,
    sync_codex_home_to_profile,
)


logger = get_logger(__name__)


def load_usage_cache():
    """从 SQLite 读取额度缓存。"""
    return db.load_usage_cache()


def save_usage_cache(cache, **kwargs):
    """把额度缓存写入 SQLite。"""
    db.save_usage_cache(cache, **kwargs)


def get_cached_profile_usage(profile_name):
    """读取单个账号的额度快照。"""
    usage = load_usage_cache().get(profile_name)
    return usage if isinstance(usage, dict) else None


def refresh_profile_usage(profile_name, profile_dir, *, profile_id=None):
    """刷新单个账号额度并写入缓存。"""
    started_at = time.time()
    usage = _build_profile_usage(profile_name, profile_dir)
    options = {"expected_profile": (profile_name, profile_id)} if profile_id else {}
    cache = _merge_usage_results({profile_name: usage}, started_at, **options)
    return cache.get(profile_name, usage)


def reset_profile_usage(profile_name, profile_dir, scope, credit_id, attempt_id, retry) -> dict:
    """使用指定重置权益，再读取官方额度以更新缓存。"""
    attempt_ref = hashlib.sha256(attempt_id.encode("utf-8")).hexdigest()[:12]
    with profile_auth_lock(profile_dir):
        started_at = time.time()
        auth_path = _resolve_usage_auth_path(profile_dir)
        if _reset_account_scope(auth_path) != scope:
            logger.info("额度重置已拦截 操作=%s 结果=accountChanged", attempt_ref)
            return {"outcome": "accountChanged"}
        config_path = get_active_config_path()
        outcome = "unavailable"
        restored_at = None
        submitted = False
        try:
            with profile_account_app_server(profile_dir, auth_path, config_path) as (client, account):
                if credit_id is None and not retry:
                    current = _read_reset_usage(client, account, scope)
                    if current["resetCredits"] is None:
                        outcome = "unsupported"
                    elif current["resetCredits"] <= 0:
                        outcome = "noCredit"
                    elif current["resetCreditItems"]:
                        outcome = "chooseCredit"
                if outcome == "unavailable":
                    params = {"idempotencyKey": attempt_id}
                    if credit_id is not None:
                        params["creditId"] = credit_id
                    submitted = True
                    try:
                        result = client.request("account/rateLimitResetCredit/consume", params)
                    except AppServerRequestError as exc:
                        if exc.code != -32601:
                            raise
                        outcome = "unsupported"
                    else:
                        status = result.get("outcome")
                        if status not in ("reset", "alreadyRedeemed", "nothingToReset", "noCredit"):
                            raise RuntimeError("未能确认额度重置结果，请重试同一次操作")
                        outcome = status
                        if outcome == "reset":
                            restored_at = time.monotonic()
                    logger.info("额度重置兑换结果 操作=%s 结果=%s", attempt_ref, outcome)
                    checked_at = time.monotonic()
                    current = _read_reset_usage(client, account, scope)
                    # An idempotent reply can refer to an old reset. Require a fresh usable quota reading.
                    if (outcome == "alreadyRedeemed" and not current["spendControlReached"]
                            and (current["oneWeek"] or {}).get("remainingPercent", 0) > 0):
                        restored_at = checked_at
                    logger.info(
                        "重置后额度读取成功 操作=%s 可用次数=%s 卡片明细数=%s",
                        attempt_ref, current["resetCredits"], len(current["resetCreditItems"]),
                    )
                else:
                    logger.info("额度重置已拦截 操作=%s 结果=%s", attempt_ref, outcome)
        except Exception as exc:
            revoked_usage = _revoked_usage_error(profile_name, profile_dir, exc)
            if outcome == "unavailable":
                logger.warning(
                    "额度重置未确认 操作=%s 已提交=%s 错误类型=%s",
                    attempt_ref, submitted, type(exc).__name__,
                )
                if submitted or retry:
                    raise
                current = revoked_usage or _usage_error(_normalize_usage_error(str(exc)))
            else:
                logger.warning("重置后额度更新失败 操作=%s 错误类型=%s", attempt_ref, type(exc).__name__)
                current = revoked_usage or _usage_error("暂时无法读取最新额度，请重新查询额度")
        try:
            usage = _merge_usage_results({profile_name: current}, started_at)[profile_name]
        except Exception as exc:
            logger.warning("重置后额度缓存写入失败 操作=%s 错误类型=%s", attempt_ref, type(exc).__name__)
            usage = current
        return {"outcome": outcome, "usage": usage, "quotaRestoredAt": restored_at}


def refresh_all_profile_usage(profile_dirs):
    """串行刷新全部账号额度，避免同时启动多个 App Server。"""
    started_at = time.time()
    if not profile_dirs:
        cache = load_usage_cache()
        save_usage_cache(cache)
        return {}

    results = {}
    for profile_name, profile_dir in profile_dirs.items():
        try:
            results[profile_name] = _build_profile_usage(profile_name, profile_dir)
        except Exception as exc:
            results[profile_name] = _usage_error(f"额度读取失败：{exc}")

    cache = _merge_usage_results(results, started_at)
    return {name: cache.get(name) for name in profile_dirs}


def _read_reset_usage(client, account, scope):
    query_started_at = time.time()
    usage = _map_app_server_usage(account, client.request("account/rateLimits/read"), scope)
    return {**usage, "queryStartedAt": query_started_at}


def _merge_usage_results(results, started_at, **save_options):
    """合并刷新结果，避免较早请求覆盖较新的成功快照。"""
    with _file_lock(DB_PATH.with_name(f".{DB_PATH.name}.usage.lock")):
        cache = load_usage_cache()
        for profile_name, usage in results.items():
            current = cache.get(profile_name)
            current_fetched_at = current.get("fetchedAt") if isinstance(current, dict) else None
            if isinstance(current_fetched_at, (int, float)) and current_fetched_at > usage.get("queryStartedAt", started_at):
                continue
            if usage.get("error") and "API Key" not in usage["error"]:
                plan_type = (current.get("planType") if isinstance(current, dict) else None) or usage.get("planType")
                if plan_type:
                    usage = {**usage, "planType": plan_type}
            cache[profile_name] = usage
        save_usage_cache(cache, **save_options)
        return cache


def rename_cached_usage(old_name, new_name):
    """账号改名时同步迁移额度缓存。"""
    cache = load_usage_cache()
    if old_name in cache:
        cache[new_name] = cache.pop(old_name)
        save_usage_cache(cache)


def remove_cached_usage(profile_name):
    """账号删除时清理额度缓存。"""
    cache = load_usage_cache()
    if profile_name in cache:
        cache.pop(profile_name, None)
        save_usage_cache(cache)


def _build_profile_usage(profile_name, profile_dir):
    """通过官方 App Server 读取账号和 Codex 额度。"""
    profile_dir = Path(profile_dir)
    with profile_auth_lock(profile_dir):
        auth_path = _resolve_usage_auth_path(profile_dir)
        if not auth_path.exists():
            return _usage_error("未找到登录信息，请先保存当前账号资料")
        config_path = get_active_config_path()
        try:
            query_started_at = time.time()
            account, rate_limits = read_account_and_rate_limits(profile_dir, auth_path, config_path)
            scope = _reset_account_scope(auth_path) if rate_limits.get("rateLimitResetCredits") else None
            return {**_map_app_server_usage(account, rate_limits, scope), "queryStartedAt": query_started_at}
        except Exception as exc:
            revoked_usage = _revoked_usage_error(profile_name, profile_dir, exc)
            plan_type = None
            try:
                plan_type = extract_auth(json.loads(auth_path.read_text(encoding="utf-8"))).get("planType")
            except (OSError, ValueError):
                pass
            if revoked_usage:
                return {**revoked_usage, "planType": plan_type, "queryStartedAt": query_started_at}
            message = _normalize_usage_error(str(exc))
            return _usage_error(message, None if "API Key" in message else plan_type)


def _resolve_usage_auth_path(profile_dir):
    """合并旧账号目录里更新过的凭证后，读取账号主认证。"""
    profile_dir = Path(profile_dir)
    sync_codex_home_to_profile(profile_dir)
    return get_profile_auth_path(profile_dir)


def _map_app_server_usage(account, payload, reset_account_scope=None):
    """把 account/rateLimits/read 转换成前端稳定结构。"""
    rate_limits = payload.get("rateLimits") if isinstance(payload, dict) else None
    rate_limits = rate_limits if isinstance(rate_limits, dict) else {}
    windows = [
        window
        for key in ("primary", "secondary")
        for window in (rate_limits.get(key),)
        if isinstance(window, dict)
    ]
    reset_credits = payload.get("rateLimitResetCredits") or {}
    reset_credit_items = reset_credits.get("credits") or []
    available_items = [
        item for item in reset_credit_items
        if isinstance(item, dict) and item.get("status") == "available"
    ]
    cards = [
        {"id": item["id"], "expiresAt": _optional_int(item.get("expiresAt"))}
        for item in available_items
        if isinstance(item.get("id"), str) and item["id"].strip()
    ]
    cards.sort(key=lambda card: card["expiresAt"] if card["expiresAt"] is not None else float("inf"))
    credits = rate_limits.get("credits") or {}
    return {
        "fetchedAt": time.time(),
        "planType": _clean_string(rate_limits.get("planType") or account.get("planType")),
        "fiveHours": _to_usage_window(_find_window(windows, 5 * 60 * 60)),
        "oneWeek": _to_usage_window(_find_window(windows, 7 * 24 * 60 * 60)),
        "resetCredits": _optional_int(reset_credits.get("availableCount")),
        "resetCreditExpiresAt": sorted(
            expires_at for item in available_items if (expires_at := _optional_int(item.get("expiresAt"))) is not None
        ),
        "resetCreditItems": cards,
        "resetAccountScope": reset_account_scope,
        "workspaceName": _clean_string(account.get("workspaceName")),
        "hasCredits": bool(credits.get("hasCredits")),
        "creditsUnlimited": bool(credits.get("unlimited")),
        "spendControlReached": bool(rate_limits.get("rateLimitReachedType")),
        "rateLimitReachedType": _clean_string(rate_limits.get("rateLimitReachedType")),
        "error": None,
    }


def _find_window(windows, target_seconds):
    """按真实时长查找额度窗口。"""
    target_minutes = target_seconds / 60
    return next(
        (
            window
            for window in windows
            if window.get("windowDurationMins") == target_minutes
            and isinstance(window.get("usedPercent"), (int, float))
        ),
        None,
    )


def _to_usage_window(window):
    """把 App Server 窗口字段转换为前端字段。"""
    if not window:
        return None
    used_percent = _clamp_percent(float(window.get("usedPercent", 0)))
    return {
        "usedPercent": used_percent,
        "remainingPercent": _clamp_percent(100 - used_percent),
        "windowSeconds": int(window.get("windowDurationMins", 0) * 60),
        "resetAt": int(window["resetsAt"]) if isinstance(window.get("resetsAt"), (int, float)) else None,
    }


def _usage_error(message, plan_type=None):
    """生成失败快照，让前端展示明确原因。"""
    return {
        "fetchedAt": time.time(),
        "planType": plan_type,
        "fiveHours": None,
        "oneWeek": None,
        "resetCredits": None,
        "resetCreditExpiresAt": [],
        "hasCredits": False,
        "creditsUnlimited": False,
        "spendControlReached": False,
        "rateLimitReachedType": None,
        "error": message,
    }


def _revoked_usage_error(profile_name, profile_dir, exc):
    # Only retain the recognized upstream error text, never the surrounding payload.
    detail = re.search(
        r"(?:Your access token could not be refreshed because your )?refresh token was revoked"
        r"(?:\. Please log out and sign in again\.)?|\brefresh_token_(?:invalidated|revoked)\b",
        str(exc),
        re.IGNORECASE,
    )
    if detail is None:
        return None
    code = exc.code if isinstance(exc, AppServerRequestError) and isinstance(exc.code, int) else None
    logger.warning(
        "账号刷新令牌被撤销 名称=%r 存储键=%r RPC错误码=%s 错误=%s",
        profile_name, Path(profile_dir).name, code, detail.group(),
    )
    return {**_usage_error(f"额度读取失败：{detail.group()}"), "reauthRequired": True}


def _optional_int(value):
    return int(value) if isinstance(value, (int, float)) else None


def _reset_account_scope(auth_path):
    """绑定到登录用户和工作区，认证续期时保持稳定。"""
    try:
        auth = extract_auth(json.loads(auth_path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None
    return chatgpt_account_scope(auth)


def _normalize_usage_error(message):
    """把 App Server 常见错误转成用户可理解的提示。"""
    lowered = message.lower()
    if "api key" in lowered or "apikey" in lowered:
        return "API Key 账号不提供 Codex 套餐额度"
    if "unauthorized" in lowered or "not logged" in lowered or "expired" in lowered:
        return "登录令牌已过期，请重新授权后再刷新额度"
    if message.startswith("未找到 Codex 内置 Codex App Server"):
        return message
    return f"额度读取失败：{message}"


def _clean_string(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def _clamp_percent(value):
    return max(0, min(100, value))


@contextlib.contextmanager
def _file_lock(lock_path, timeout_seconds=30):
    """用独占锁文件串行化跨进程缓存读写。"""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + timeout_seconds
    file_handle = None
    while True:
        try:
            file_handle = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(file_handle, str(os.getpid()).encode("utf-8"))
            break
        except FileExistsError:
            if time.time() >= deadline:
                raise TimeoutError(f"等待文件锁超时：{lock_path}")
            time.sleep(0.08)
    try:
        yield
    finally:
        if file_handle is not None:
            os.close(file_handle)
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass
