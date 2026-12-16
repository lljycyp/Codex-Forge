import asyncio
import hashlib
import json
import re
import sqlite3
import time
import tomllib
from collections import Counter, defaultdict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from core.app_server_service import profile_account_app_server
from core.auth_service import auth_kind, chatgpt_account_scope, extract_auth, is_newer_auth, jwt_expiration
from core.constants import DB_PATH, DEFAULT_PROFILE_ROOT
from core.logger import get_logger
from core.profile_service import get_active_auth_path, get_active_config_path, profile_auth_lock, sync_auth_file
from core.usage_service import refresh_profile_usage

CHATGPT_BASE = "https://chatgpt.com/backend-api/codex"
API_BASE = "https://api.openai.com/v1"
PAUSE_WEEKLY_AT = 1
SERIAL_WEEKLY_AT = 2
LAUNCH_QUOTA_MAX_AGE = 300
QUEUE_TIMEOUT = 25

logger = get_logger(__name__)


@dataclass
class Account:
    id: str
    name: str
    cap: int
    enabled: bool
    reason: str = ""
    base: str = CHATGPT_BASE
    headers: dict = field(default_factory=dict, repr=False)
    identity: str = field(default="", repr=False)
    deployment: str = ""
    spillover: str = ""
    quota_reset: float = 0
    token_expired: bool = False
    profile_dir: Path | None = None
    weekly_remaining: float | None = None
    weekly_checked_at: float = 0
    five_hour_remaining: float | None = None
    five_hour_checked_at: float = 0
    weekly_reset_at: float = 0
    five_hour_reset_at: float = 0
    priority: int = 2

    @property
    def quota_key(self) -> str:
        return self.identity or self.id

    def low_quota_window(self, threshold: float) -> str:
        if self.weekly_remaining is not None and self.weekly_remaining <= threshold:
            return "周额度"
        if self.five_hour_remaining is not None and self.five_hour_remaining <= threshold:
            return "5 小时额度"
        return ""

    @property
    def quota_limited(self) -> bool:
        return bool(self.low_quota_window(SERIAL_WEEKLY_AT))

    @property
    def weekly_paused(self) -> bool:
        return bool(self.low_quota_window(PAUSE_WEEKLY_AT))

    @property
    def weekly_limited(self) -> bool:
        return self.quota_limited

    @property
    def quota_checked_at(self) -> float:
        if self.weekly_remaining is None:
            return self.five_hour_checked_at
        if self.five_hour_remaining is None:
            return self.weekly_checked_at
        return min(self.weekly_checked_at, self.five_hour_checked_at)

    def has_recent_quota(self, now):
        return (self.weekly_remaining is not None or self.five_hour_remaining is not None) and all(
            checked > 0 and 0 <= now - checked < LAUNCH_QUOTA_MAX_AGE and (not reset or reset > now)
            for checked, reset in (
                (self.weekly_checked_at, self.weekly_reset_at),
                (self.five_hour_checked_at, self.five_hour_reset_at),
            )
        )

    def has_confirmed_launch_quota(self, now):
        return self.has_recent_quota(now) and not self.weekly_paused

    def launch_quota_block(self, now):
        blocked = [
            reset for remaining, checked, reset in (
                (self.weekly_remaining, self.weekly_checked_at, self.weekly_reset_at),
                (self.five_hour_remaining, self.five_hour_checked_at, self.five_hour_reset_at),
            )
            if remaining is not None and remaining <= PAUSE_WEEKLY_AT
            and (not reset or reset > now)
            and (0 < checked <= now < checked + LAUNCH_QUOTA_MAX_AGE or remaining == 0 and reset > now)
        ]
        if self.quota_reset > now and self.quota_reset > max(blocked, default=0):
            return 0
        if blocked:
            return max(blocked) if all(blocked) else 0
        return None


@dataclass
class Reservation:
    account: Account


AZURE_V1 = re.compile(r"https://[a-zA-Z0-9-]+\.(?:openai\.azure\.com|services\.ai\.azure\.com)/openai/v1/?")
DEPLOYMENT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")


def configure_api(account, conf):
    provider = conf.get("model_provider", "openai")
    if provider == "openai":
        url = str(conf.get("openai_base_url") or API_BASE)
    else:
        config = conf.get("model_providers", {}).get(provider, {})
        url = str(config.get("base_url", ""))
    if provider == "openai" and url.rstrip("/") == API_BASE:
        account.base = API_BASE
        return
    if not AZURE_V1.fullmatch(url):
        raise ValueError("该 API 提供方未参与调度")
    options = conf.get("model_providers", {}).get(provider, {})
    headers = {str(k).lower(): v for k, v in options.get("http_headers", {}).items()}
    primary, backup = conf.get("model", ""), headers.get("x-ms-spillover-deployment", "")
    if not isinstance(primary, str) or not DEPLOYMENT.fullmatch(primary):
        raise ValueError("请在账号的 TOML 中填写 Azure 主部署名 model")
    if backup and (not isinstance(backup, str) or not DEPLOYMENT.fullmatch(backup) or backup == primary):
        raise ValueError("Azure 备用部署名称无效或与主部署相同")
    account.base, account.deployment, account.spillover = url.rstrip("/"), primary, backup


def _auth(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError):
        return {}


def chatgpt_identity(values):
    if scope := chatgpt_account_scope(values):
        return scope
    user = hashlib.sha256(values["accessToken"].encode()).hexdigest()
    return hashlib.sha256(json.dumps((values["accountId"], user)).encode()).hexdigest()


def _quota_reading(usage, field):
    if not isinstance(usage, dict) or usage.get("error") or field not in usage:
        return None
    window = usage[field]
    remaining = None
    reset_at = 0
    if isinstance(window, dict):
        remaining = window.get("remainingPercent")
        if not isinstance(remaining, (int, float)) or isinstance(remaining, bool) or not 0 <= remaining <= 100:
            return None
        reset = window.get("resetAt")
        if isinstance(reset, (int, float)) and not isinstance(reset, bool) and 0 < reset < 253402214400:
            reset_at = reset
    elif window is not None:
        return None
    checked_at = usage.get("queryStartedAt", usage.get("fetchedAt"))
    if not isinstance(checked_at, (int, float)) or not 0 < checked_at < float("inf"):
        checked_at = 0
    return checked_at, remaining, reset_at


def refresh_weekly_quota(account):
    folder = account.profile_dir
    if folder is None or not (auth_path := folder / "auth.json").is_file():
        return
    with profile_auth_lock(folder):
        if chatgpt_identity(extract_auth(_auth(auth_path))) != account.identity:
            return
        sync_auth_file(get_active_auth_path(), auth_path)
        refresh_profile_usage(account.name, folder, profile_id=account.id)


def refresh_account_login(account):
    folder = account.profile_dir
    if folder is None:
        return
    auth_path = folder / "auth.json"
    with profile_auth_lock(folder):
        if chatgpt_identity(extract_auth(_auth(auth_path))) != account.identity:
            return
        sync_auth_file(folder / "CodexHome/auth.json", auth_path)
        sync_auth_file(get_active_auth_path(), auth_path)
        values = extract_auth(_auth(auth_path))
        token = values["accessToken"]
        if (
            "Bearer " + token != account.headers.get("Authorization")
            and (jwt_expiration(token) or 0) > time.time() + 10
        ):
            return
        with profile_account_app_server(folder, auth_path, get_active_config_path(), refresh_token=True):
            pass


def read_accounts(policies):
    if not DB_PATH.is_file():
        return []
    with closing(sqlite3.connect(DB_PATH.as_uri() + "?mode=ro", uri=True)) as db:
        setting = db.execute("SELECT value_json FROM settings WHERE key='profile_root'").fetchone()
        root = Path(json.loads(setting[0])) if setting else DEFAULT_PROFILE_ROOT
        rows = db.execute(
            """
            SELECT p.id,p.display_name,p.dir_name,u.payload_json,
                (SELECT h.payload_json FROM profile_usage_history h WHERE h.profile_id=p.id
                    AND CASE WHEN json_valid(h.payload_json)
                        THEN json_type(h.payload_json, '$.oneWeek.remainingPercent') END IN ('integer', 'real')
                    ORDER BY h.fetched_at DESC, h.id DESC LIMIT 1),
                (SELECT h.payload_json FROM profile_usage_history h WHERE h.profile_id=p.id
                    AND CASE WHEN json_valid(h.payload_json) THEN
                        json_type(h.payload_json, '$.fiveHours') = 'null'
                        OR json_type(h.payload_json, '$.fiveHours.remainingPercent') IN ('integer', 'real')
                    END
                    ORDER BY h.fetched_at DESC, h.id DESC LIMIT 1)
            FROM profiles p LEFT JOIN profile_usage u ON u.profile_id=p.id ORDER BY p.sort_order,p.display_name
            """
        ).fetchall()
    active = _auth(get_active_auth_path())
    accounts, identities = [], set()
    readings = {}
    for pid, name, directory, usage, last_weekly_usage, last_five_hour_usage in rows:
        enabled, cap, priority = policies.get(pid, (True, 2, 2))
        account = Account(pid, name, cap, enabled, priority=priority)
        accounts.append(account)
        folder = root / directory
        try:
            auth = _auth(folder / "auth.json")
            for candidate in (_auth(folder / "CodexHome/auth.json"), active):
                if is_newer_auth(candidate, auth):
                    auth = candidate
            if auth_kind(auth) == "api":
                config_path = folder / "CodexHome/config.toml"
                conf = tomllib.loads(config_path.read_text("utf-8-sig")) if config_path.exists() else {}
                configure_api(account, conf)
                token = auth["OPENAI_API_KEY"]
                identity = hashlib.sha256(token.encode()).hexdigest()
                account.identity = identity
            else:
                values = extract_auth(auth)
                token = values["accessToken"]
                identity = (values["accountId"], values["claims"].get("sub") or values["email"])
                account.identity = chatgpt_identity(values)
                account.profile_dir = folder
                cached = json.loads(usage or "{}")
                for field, fallback in (("oneWeek", last_weekly_usage), ("fiveHours", last_five_hour_usage)):
                    reading = _quota_reading(cached, field)
                    if reading is None or (field == "oneWeek" and reading[1] is None):
                        reading = _quota_reading(json.loads(fallback or "{}"), field) or reading
                    if reading is None:
                        continue
                    checked_at, remaining, _ = reading
                    key = (account.identity, field)
                    previous_time, previous_remaining, _ = readings.get(key, (-1, None, 0))
                    if checked_at > previous_time or (
                        checked_at == previous_time and remaining is not None
                        and (previous_remaining is None or remaining < previous_remaining)
                    ):
                        readings[key] = reading
                if (jwt_expiration(token) or 0) <= time.time() + 10:
                    account.token_expired = True
                    raise ValueError("令牌已过期，请在账号管理刷新额度或重新授权")
                account.headers["ChatGPT-Account-Id"] = values["accountId"]
                windows = (cached.get("oneWeek") or {}, cached.get("fiveHours") or {})
                reset = max(
                    (window.get("resetAt") or 0 for window in windows if window.get("remainingPercent") == 0),
                    default=0,
                )
                if cached.get("spendControlReached"):
                    reset = max(reset, (cached.get("fetchedAt") or 0) + 300)
                if reset > time.time():
                    account.quota_reset = reset
                    raise ValueError("当前额度已用完")
            if enabled and identity in identities:
                raise ValueError("重复的登录身份")
            if enabled:
                identities.add(identity)
            account.headers["Authorization"] = "Bearer " + token
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
            account.reason = str(exc)
    for account in accounts:
        account.weekly_checked_at, account.weekly_remaining, account.weekly_reset_at = readings.get(
            (account.identity, "oneWeek"), (0, None, 0)
        )
        account.five_hour_checked_at, account.five_hour_remaining, account.five_hour_reset_at = readings.get(
            (account.identity, "fiveHours"), (0, None, 0)
        )
    return accounts


class CapacityError(Exception):
    pass


class Scheduler:
    """All reservations and queue operations run on the gateway's event loop."""

    def __init__(self, accounts, store, refresh_usage):
        self.accounts = accounts
        self.store = store
        self.refresh_usage = refresh_usage
        self.active = Counter()
        self.identity_active = Counter()
        self.owner_active = Counter()
        self.last = Counter()
        self.cooldown = {}
        self.quota_cooldowns: dict[tuple[str, str], dict[float, float]] = {}
        self.quota_restored_at: dict[tuple[str, str], float] = {}
        self.unsupported = {}
        self.waiters = defaultdict(deque)
        self.order = deque()
        self.changed = asyncio.Event()
        self.accepting = False
        started_at = time.time()
        self.weekly_recheck_after = {
            key: started_at if since is None else since
            for key, since in store.option("weeklyRecheckAfter", {}).items()
        }

    def eligible(self, account):
        return not self._ineligible_reason(account)

    def _ineligible_reason(self, account):
        if not account.enabled:
            return "未参与调度"
        if account.reason:
            if account.token_expired:
                return "令牌已过期"
            if account.quota_reset:
                return "当前额度已用完"
            if account.reason == "重复的登录身份":
                return account.reason
            return "账号配置或认证异常"
        if window := account.low_quota_window(PAUSE_WEEKLY_AT):
            return f"{window}剩余 ≤ 1%"
        if self.cooldown_until(account) > time.monotonic():
            return "冷却中"
        return ""

    def cooldown_until(self, account):
        quota = self.quota_cooldowns.get((account.id, account.identity), {})
        return max(self.cooldown.get(account.id, (0, 0))[0], max(quota.values(), default=0))

    def launch_quota_block(self, account, now):
        if account.reason and not account.quota_reset:
            return None
        if (blocked := account.launch_quota_block(now)) is not None:
            return blocked
        quota = self.quota_cooldowns.get((account.id, account.identity), {})
        return 0 if max(quota.values(), default=0) > time.monotonic() else None

    def quota_rejected(self, account, delay, started_at):
        key = (account.id, account.identity)
        # A request sent before a successful reset can report its old limit afterward.
        if started_at <= self.quota_restored_at.get(key, 0):
            return
        now = time.monotonic()
        limits = {start: until for start, until in self.quota_cooldowns.get(key, {}).items() if until > now}
        limits[started_at] = max(limits.get(started_at, 0), now + max(1, delay))
        self.quota_cooldowns[key] = limits
        self.changed.set()

    def quota_restored(self, aid, identity, restored_at):
        key = (aid, identity)
        if restored_at <= self.quota_restored_at.get(key, 0):
            return
        self.quota_restored_at[key] = restored_at
        if key in self.quota_cooldowns:
            self.quota_cooldowns[key] = {
                start: until for start, until in self.quota_cooldowns[key].items() if start > restored_at
            }
        self.changed.set()
        if identity in self.weekly_recheck_after:
            restored = any(
                (account.id, account.identity) == key and account.quota_checked_at > 0 and not account.quota_limited
                for account in self.accounts()
            )
            if restored and identity in self.weekly_recheck_after:
                del self.weekly_recheck_after[identity]
                self._save_weekly_checks()

    def update_weekly_checks(self, accounts):
        changed = False
        for account in accounts:
            key = account.quota_key
            since = self.weekly_recheck_after.get(key, 0)
            if account.quota_limited and self.identity_active[key] and since is not None:
                self.weekly_recheck_after[key] = None
                changed = True
            elif since and account.quota_checked_at > since:
                del self.weekly_recheck_after[key]
                changed = True
        if changed:
            self._save_weekly_checks()

    def _save_weekly_checks(self):
        try:
            self.store.set_option("weeklyRecheckAfter", self.weekly_recheck_after)
        except sqlite3.Error as exc:
            logger.warning("额度复查状态保存失败 错误类型=%s", type(exc).__name__)

    def weekly_reason(self, account):
        if not account.enabled:
            return ""
        if window := account.low_quota_window(PAUSE_WEEKLY_AT):
            return f"{window}剩余 ≤ 1%，已暂停派发"
        if self.weekly_recheck_after.get(account.quota_key) is not None:
            return "等待复查额度"
        if window := account.low_quota_window(SERIAL_WEEKLY_AT):
            return f"{window}保护中，限单并发"
        if account.quota_key in self.weekly_recheck_after:
            return "额度保护中，限单并发"
        return ""

    def _has_capacity(self, account):
        if account.quota_key in self.weekly_recheck_after:
            return False
        if account.quota_limited:
            return self.identity_active[account.quota_key] == 0
        return self.active[account.id] < account.cap

    def mark_unsupported(self, aid, model):
        if model:
            self.unsupported[(aid, model)] = time.monotonic() + 600

    def _supports(self, account, model):
        return (not model or not account.deployment or account.deployment == model) and (
            self.unsupported.get((account.id, model), 0) <= time.monotonic()
        )

    def _claim_account(self, account):
        self.active[account.id] += 1
        self.identity_active[account.quota_key] += 1
        self.last[account.id] = time.monotonic_ns()
        if account.quota_limited:
            self.weekly_recheck_after[account.quota_key] = None
            self._save_weekly_checks()

    def _release_account(self, account):
        self.active[account.id] -= 1
        key = account.quota_key
        self.identity_active[key] -= 1
        if not self.identity_active[key] and self.weekly_recheck_after.get(key, 0) is None:
            # Only a quota read started after the last request finished may release this account.
            self.weekly_recheck_after[key] = time.time()
            self._save_weekly_checks()
            if self.accepting:
                self.refresh_usage(account)

    def available_parent(self, binding, model):
        for a in self.accounts():
            if (a.id, a.quota_key) == binding and self.eligible(a) and self._supports(a, model) and self._has_capacity(a):
                return binding
        return None

    def rank(self, available):
        priority = max(a.priority for a in available)
        group = [a for a in available if a.priority == priority]

        def average(values):
            known = [v for v in values if v is not None]
            return sum(known) / len(known) if known else 0

        weekly = average(a.weekly_remaining for a in group)
        hourly = average(a.five_hour_remaining for a in group)

        def rank(a):
            week = a.weekly_remaining if a.weekly_remaining is not None else weekly
            hours = a.five_hour_remaining if a.five_hour_remaining is not None else hourly
            score = 0.5 * week + 0.3 * hours + 20 * (1 - self.active[a.id] / a.cap)
            return -round(score, 8), self.last[a.id]

        return sorted(group, key=rank)

    def switch_account(self, reservation, model, attempted):
        current = reservation.account
        workspace = current.headers.get("ChatGPT-Account-Id")
        available = [
            account for account in self.accounts()
            if account.base == current.base and account.id != current.id and account.quota_key not in attempted
            and (not workspace or account.headers.get("ChatGPT-Account-Id") != workspace)
            and self.eligible(account) and self._supports(account, model) and self._has_capacity(account)
        ]
        if not available:
            return False
        selected = self.rank(available)[0]
        self._claim_account(selected)
        self._release_account(current)
        reservation.account = selected
        self.changed.set()
        logger.info("网关额度续写切换账号 原账号=%r 新账号=%r", current.name, selected.name)
        return True

    @property
    def waiting(self):
        return sum(map(len, self.waiters.values()))

    def rejected(self, aid, status, delay):
        if status in (401, 403, 429) or status >= 500:
            until = time.monotonic() + max(1, delay)
            if until >= self.cooldown.get(aid, (0, 0))[0]:
                self.cooldown[aid] = (until, status)
            self.changed.set()

    def _log_dispatch(self, owner_id, model, candidates, excluded, selected=None, preferred=None, failure=""):
        logger.info(
            "网关调度 来源ID=%r 模型=%r 候选(占用/上限)=%r 排除=%r 会话首选=%r 选中=%r 失败原因=%r",
            owner_id, str(model or "")[:100],
            [(a.name, f"{self.active[a.id]}/{a.cap}") for a in candidates], excluded, preferred,
            selected.name if selected else None, failure,
        )

    # Skip busy bindings without blocking unrelated threads from the same owner.
    def _next_ready(self, online, ticket, current):
        for oid in self.order:
            for head, authorize, requested, skipped, preference in self.waiters[oid]:
                owner_now = current if head is ticket else authorize()
                if not owner_now:
                    continue
                cap = owner_now["cap"]
                if cap is not None and self.owner_active[oid] >= Decimal(cap):
                    break
                binding = preference() if preference else None
                if binding:
                    until, status = self.cooldown.get(binding[0], (0, 0))
                    if status not in (401, 403) and until > time.monotonic():
                        continue
                    bound = next((a for a in online if (a.id, a.quota_key) == binding), None)
                    if bound and self._supports(bound, requested):
                        if self._has_capacity(bound):
                            return head, bound
                        continue
                if any(
                    self._has_capacity(a) and self._supports(a, requested)
                    and (skipped is None or (a.id != skipped.id and a.quota_key != skipped.quota_key))
                    for a in online
                ):
                    return head, None
        return None, None

    @asynccontextmanager
    async def reserve(
        self, owner, authenticate, model=None, *, preferred=None, prefer_launch_quota=None,
        excluded_account: Account | None = None,
    ) -> AsyncIterator[Reservation]:
        ticket = object()
        owner_id = owner["id"]
        if self.waiting >= 64 or len(self.waiters.get(owner_id, ())) >= 12:
            raise CapacityError("队列已满")
        queue = self.waiters[owner_id]
        if not queue:
            self.order.append(owner_id)
        entry = (ticket, authenticate, model, excluded_account, preferred)
        queue.append(entry)
        reservation = None
        deadline = time.monotonic() + QUEUE_TIMEOUT
        try:
            while True:
                if not self.accepting or not (current := authenticate()):
                    raise CapacityError("服务已关闭或凭证已失效")
                accounts = self.accounts()
                excluded = []
                online = []
                for account in accounts:
                    if reason := self._ineligible_reason(account):
                        excluded.append((account.name, reason))
                    else:
                        online.append(account)

                supports_request = False
                available = []
                for account in online:
                    if excluded_account and (
                        account.id == excluded_account.id or account.quota_key == excluded_account.quota_key
                    ):
                        excluded.append((account.name, "本次模型列表已尝试"))
                        continue
                    if not self._supports(account, model):
                        reason = "模型不匹配" if account.deployment and account.deployment != model else "上游暂不支持该模型"
                        excluded.append((account.name, reason))
                        continue
                    supports_request = True
                    if self._has_capacity(account):
                        available.append(account)
                        continue
                    if account.quota_key in self.weekly_recheck_after:
                        reason = self.weekly_reason(account) or "等待复查额度"
                    else:
                        reason = "额度保护单并发已满" if account.quota_limited else "账号并发已满"
                    excluded.append((account.name, reason))
                if not supports_request:
                    failure = "没有符合条件的可用账号"
                    for account in accounts:
                        if account.enabled and self._supports(account, model):
                            if window := account.low_quota_window(PAUSE_WEEKLY_AT):
                                failure = f"{window}不足，等待账号额度恢复"
                                break
                    self._log_dispatch(owner_id, model, [], excluded, failure=failure)
                    raise CapacityError(failure)

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._log_dispatch(owner_id, model, available, excluded, failure="等待可用账号超时")
                    raise CapacityError("等待可用账号超时")
                next_ticket, bound = self._next_ready(online, ticket, current)
                if available and next_ticket is ticket:
                    if bound:
                        ranked = [bound]
                    elif prefer_launch_quota is None:
                        ranked = self.rank(available)
                    else:
                        now = time.time()
                        ranked = sorted(available, key=lambda a: (
                            prefer_launch_quota and not a.has_confirmed_launch_quota(now),
                            self.active[a.id] / a.cap, self.last[a.id],
                        ))
                    selected = ranked[0]
                    preferred_name = bound.name if bound else None
                    self._log_dispatch(owner_id, model, ranked, excluded, selected, preferred_name)
                    queue.remove(entry)
                    self.order.remove(owner_id)
                    if queue:
                        self.order.append(owner_id)
                    else:
                        del self.waiters[owner_id]
                    self.owner_active[owner_id] += 1
                    reservation = Reservation(selected)
                    self._claim_account(selected)
                    self.changed.set()
                    break
                self.changed.clear()
                try:
                    await asyncio.wait_for(self.changed.wait(), min(1, remaining))
                except TimeoutError:
                    pass
            yield reservation
        finally:
            if reservation:
                self.owner_active[owner_id] -= 1
                self._release_account(reservation.account)
            elif entry in queue:
                queue.remove(entry)
                if not queue:
                    del self.waiters[owner_id]
                    self.order.remove(owner_id)
            self.changed.set()
