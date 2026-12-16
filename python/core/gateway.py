"""Forge-owned gateway. All administration travels over the desktop parent's private stdin pipe."""

import asyncio
import contextlib
import hmac
import ipaddress
import json
import secrets
import socket
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import aiohttp
from aiohttp import web
from core.auth_service import auth_tokens, jwt_expiration

from core import gateway_protocol
from core.constants import CONFIG_DIR
from core.gateway_accounts import Scheduler, read_accounts, refresh_account_login, refresh_weekly_quota
from core.gateway_client_bundle import export_client_bundle
from core.gateway_launch import WORKSPACE_STARTUP_SECONDS, prepare_launch, workspace_startup_failure
from core.gateway_store import DEFAULT_WS_CONNECTION_LIMIT, GatewayStore, digest
from core.gateway_tls import ensure_public_ca, server_tls
from core.logger import get_logger, maintain_logs
from core.profile_service import get_active_auth_path


LOCAL_OWNER = {"id": "local", "name": "本机", "cap": None, "websocketLimit": None}
LAUNCH_QUOTA_REFRESH_SECONDS = 3
LAUNCH_QUOTA_REFRESH_LIMIT = 2
logger = get_logger(__name__)


def addresses():
    nets = [ipaddress.ip_network(s) for s in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
    try:
        interfaces = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except socket.gaierror:
        return []
    return sorted(
        {entry[4][0] for entry in interfaces if any(ipaddress.ip_address(entry[4][0]) in net for net in nets)}
    )


class Gateway:
    def __init__(self, store, account_source=read_accounts):
        self.store, self.account_source = store, account_source
        self.snapshot = []
        self.refreshed = -100.0
        self.weekly_refreshes = set()
        self.login_refreshes = {}
        self.scheduler = Scheduler(self.accounts, store, self.start_weekly_refresh)
        self.client = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=180),
            trust_env=True,
            cookie_jar=aiohttp.DummyCookieJar(),
        )
        self.proto = gateway_protocol.Protocol(
            store, self.scheduler, self.client, store.identify, self.identify_local, self.refresh_login,
        )
        self.listeners = {}
        self.drain = set()
        self.error = ""
        self.port = int(store.option("port", 19380))
        self.lan_port = int(store.option("lanPort", 19381))
        self.address = store.option("address", "")
        self.local_key_hash = digest(self.local_key()) if store.option("localKey") else ""
        self.local_chatgpt = store.option("localChatgpt") is True
        self.desktop_startup: tuple[int, float] | None = None
        self.workspace_failure = None
        self.history_lock = asyncio.Lock()
        self.history_cache = None
        self.housekeeping = asyncio.create_task(self.purge_expired())

    async def purge_expired(self):
        while True:
            await asyncio.sleep(60)
            try:
                self.store.purge()
                self.store.purge_request_history()
            except sqlite3.Error as exc:
                logger.warning("清理网关过期数据失败 错误类型=%s", type(exc).__name__)
            await asyncio.to_thread(maintain_logs)

    def local_key(self):
        return self.store.secret("localKey", lambda: ("fg_" + secrets.token_urlsafe(32)).encode()).decode()

    def identify_local(self, bearer):
        if self.local_key_hash and hmac.compare_digest(digest(bearer), self.local_key_hash):
            return LOCAL_OWNER.copy()
        if self.local_chatgpt:
            try:
                auth = json.loads(get_active_auth_path().read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                return None
            token = (auth_tokens(auth) or {}).get("access_token")
            if isinstance(token, str) and (jwt_expiration(token) or 0) > time.time() and hmac.compare_digest(
                digest(bearer), digest(token)
            ):
                return LOCAL_OWNER.copy()
        return None

    def accounts(self):
        if time.monotonic() - self.refreshed > 2:
            self.snapshot = self.account_source(self.store.policies())
            self.refreshed = time.monotonic()
            self.scheduler.update_weekly_checks(self.snapshot)
        return self.snapshot

    def start_weekly_refresh(self, account):
        task = asyncio.create_task(self.refresh_account_usage(account))
        self.weekly_refreshes.add(task)
        task.add_done_callback(self.weekly_refreshes.discard)
        return task

    async def refresh_account_usage(self, account):
        try:
            await asyncio.to_thread(refresh_weekly_quota, account)
        except Exception as exc:
            logger.warning("账号额度复查失败 错误类型=%s", type(exc).__name__)
        finally:
            self.refreshed = -100.0
            self.scheduler.changed.set()

    async def refresh_login(self, rejected):
        task = self.login_refreshes.get(rejected.id)
        if task is None:
            task = asyncio.create_task(self._refresh_login(rejected))
            self.login_refreshes[rejected.id] = task
        await asyncio.shield(task)
        return next((
            account for account in self.accounts()
            if account.id == rejected.id and account.identity == rejected.identity
            and account.base == rejected.base and account.enabled and not account.reason
            and account.headers.get("Authorization")
            and account.headers["Authorization"] != rejected.headers.get("Authorization")
        ), None)

    async def _refresh_login(self, account):
        try:
            await asyncio.to_thread(refresh_account_login, account)
        except Exception as exc:
            logger.warning("网关账号令牌刷新失败 账号=%r 错误类型=%s", account.name, type(exc).__name__)
        finally:
            self.refreshed = -100.0
            self.scheduler.changed.set()
            self.login_refreshes.pop(account.id)

    async def listen(self, local, address, port):
        if local in self.listeners:
            return

        def accepting():
            return self.listeners.get(local, (None, None))[1] is runner

        runner = web.AppRunner(
            self.proto.app(local, accepting), access_log=None, handler_cancellation=True, shutdown_timeout=120
        )
        await runner.setup()
        try:
            site = web.TCPSite(runner, address, port, ssl_context=server_tls(self.store, address))
            await site.start()
        except BaseException:
            await runner.cleanup()
            raise
        self.listeners[local] = (site, runner)
        self.scheduler.accepting = True
        self.error = ""

    async def unlisten(self, local):
        if local not in self.listeners:
            return
        site, runner = self.listeners.pop(local)
        await site.stop()

        # Existing streams have bounded time to finish. Stop idle WS sockets admitting new turns.
        async def drain():
            idle = [
                ws
                for ws, (_, application) in self.proto.sockets.items()
                if application is runner.app and ws not in self.proto.generating
            ]
            await asyncio.gather(
                *(ws.close(code=1001, message=b"listener stopped") for ws in idle), return_exceptions=True
            )
            await runner.cleanup()

        task = asyncio.create_task(drain())
        self.drain.add(task)
        task.add_done_callback(self.drain.discard)

    async def start(self):
        await self.listen(True, "127.0.0.1", self.port)
        self.store.set_option("enabled", True)

    async def restore(self):
        if self.store.option("enabled", False):
            try:
                await self.start()
                if self.store.option("shared", False):
                    await self.share(self.address, self.lan_port)
            except (OSError, ValueError) as exc:
                self.error = str(exc)

    async def share(self, address, port):
        if address not in addresses() or not 1 <= port <= 65535:
            raise ValueError("请选择本机的局域网 IPv4 地址和有效端口")
        if False in self.listeners and (address, port) != (self.address, self.lan_port):
            raise ValueError("更换地址前请先关闭局域网共享")
        await self.start()
        await self.listen(False, address, port)
        self.address, self.lan_port = address, port
        for k, v in (("address", address), ("lanPort", port), ("shared", True)):
            self.store.set_option(k, v)

    def status(self):
        active = self.scheduler.active
        websocket_counts = self.proto.websocket_counts()
        keys = self.store.list_keys()
        if self.local_key_hash:
            keys.insert(0, {**LOCAL_OWNER, "enabled": True, "expires": 0, "calls": self.store.option("localCalls", 0)})
        return {
            "enabled": True in self.listeners,
            "shared": False in self.listeners,
            "base": f"https://127.0.0.1:{self.port}/v1",
            "address": self.address,
            "port": self.lan_port,
            "lanBase": f"https://{self.address}:{self.lan_port}/v1" if self.address else "",
            "ca": str(self.store.directory / "forge-gateway-ca.pem"),
            "addresses": addresses(),
            "websocket": {
                "connections": websocket_counts.total(),
                "perKeyLimit": DEFAULT_WS_CONNECTION_LIMIT,
                "lastRejection": self.proto.last_ws_rejection,
            },
            "keys": [
                {
                    **k,
                    "websocketConnections": websocket_counts[k["id"]],
                    "active": self.scheduler.owner_active[k["id"]],
                    "waiting": len(self.scheduler.waiters.get(k["id"], ())),
                }
                for k in keys
            ],
            "waiting": self.scheduler.waiting,
            "error": self.error,
            "workspaceFailure": self.workspace_failure,
            "lastUpstreamForbidden": self.proto.last_upstream_forbidden,
            "active": sum(active.values()),
            "accounts": [
                {
                    "id": a.id,
                    "name": a.name,
                    "cap": a.cap,
                    "priority": a.priority,
                    "weeklyRemaining": a.weekly_remaining,
                    "fiveHourRemaining": a.five_hour_remaining,
                    "enabled": a.enabled,
                    "active": active[a.id],
                    "reason": (a.reason if a.token_expired else "")
                    or ("等待额度恢复后续写" if a.id in self.proto.quota_waiting.values() else "")
                    or self.scheduler.weekly_reason(a) or a.reason
                    or ("冷却中" if self.scheduler.cooldown_until(a) > time.monotonic() else ""),
                }
                for a in sorted(self.accounts(), key=lambda a: -a.priority)
            ],
        }

    async def select_launch_account(self):
        def confirmed(accounts, now):
            return [a for a in accounts if a.profile_dir is not None
                    and self.scheduler.eligible(a) and a.has_confirmed_launch_quota(now)]

        self.refreshed = -100.0
        accounts = [a for a in self.accounts() if a.enabled]
        now = time.time()
        if available := confirmed(accounts, now):
            return self.scheduler.rank(available)[0]

        candidates = [
            a for a in accounts if a.profile_dir is not None and not a.reason
            and not a.has_recent_quota(now) and a.launch_quota_block(now) is None
            and self.scheduler.cooldown_until(a) <= time.monotonic()
        ]
        if candidates:
            await asyncio.wait(
                [self.start_weekly_refresh(a) for a in candidates[:LAUNCH_QUOTA_REFRESH_LIMIT]],
                timeout=LAUNCH_QUOTA_REFRESH_SECONDS,
            )
            accounts = [a for a in self.accounts() if a.enabled]
            now = time.time()
            if available := confirmed(accounts, now):
                return self.scheduler.rank(available)[0]

        unknown = any(
            a.profile_dir is not None and not a.reason and not a.has_recent_quota(now)
            and a.launch_quota_block(now) is None for a in accounts
        )
        if any(a.profile_dir is None and self.scheduler.eligible(a) for a in accounts):
            return None

        blocks = [self.scheduler.launch_quota_block(a, now) for a in accounts]
        if blocks and all(reset is not None for reset in blocks):
            detail = ""
            if all(blocks):
                first_reset = min(reset for reset in blocks if reset)
                detail = "\n预计最早恢复\n" + datetime.fromtimestamp(first_reset).strftime("%Y-%m-%d %H:%M")
            raise ValueError("参与调度的账号额度均不足，暂时无法启动" + detail)
        if unknown:
            raise ValueError("暂时无法确认账号额度，请刷新额度后重试")
        raise ValueError("没有可用账号，请前往「负载均衡」检查并启用参与调度的账号")

    async def command(self, cmd, p) -> dict[str, object]:
        if cmd == "request_history":
            async with self.history_lock:
                key = (self.store.history_revision, p.copy())
                if self.history_cache is None or self.history_cache[0] != key:
                    self.history_cache = (key, await asyncio.to_thread(self.store.request_history, p))
                return {**self.history_cache[1], "writeFailed": self.proto.history_write_failed}
        if cmd == "status":
            if self.desktop_startup is not None:
                pid, started_at = self.desktop_startup
                self.workspace_failure = await asyncio.to_thread(
                    workspace_startup_failure, CONFIG_DIR.parent, pid, started_at,
                )
                if time.time() >= started_at + WORKSPACE_STARTUP_SECONDS:
                    self.desktop_startup = None
            return self.status()
        if cmd == "quota_reset":
            self.refreshed = -100.0
            self.scheduler.quota_restored(p["profileId"], p["scope"], p["restoredAt"])
            return {}
        if cmd == "service":
            if p["enabled"]:
                await self.start()
            else:
                self.scheduler.accepting = False
                self.scheduler.changed.set()
                await self.unlisten(False)
                await self.unlisten(True)
                self.store.set_option("shared", False)
                self.store.set_option("enabled", False)
                self.error = ""
        elif cmd == "share":
            if p["enabled"]:
                await self.share(str(p["address"]), int(p["port"]))
            else:
                await self.unlisten(False)
                self.store.set_option("shared", False)
        elif cmd == "export_client_bundle":
            if False not in self.listeners:
                raise ValueError("请先开启局域网共享")
            export_client_bundle(
                p["destination"], f"https://{self.address}:{self.lan_port}/v1",
                self.store.directory / "forge-gateway-ca.pem", p["script"],
            )
            return {"saved": True}
        elif cmd == "key":
            result = self.store.change_key(p["action"], p)
            self.scheduler.changed.set()
            return result
        elif cmd == "policy":
            pid, cap = str(p["id"]), int(p["cap"])
            account = next((a for a in self.accounts() if a.id == pid), None)
            if not 1 <= cap <= 32 or account is None:
                raise ValueError("无效的账号或并发上限")
            priority = p.get("priority", account.priority)
            if type(priority) is not int or not 0 <= priority <= 4:
                raise ValueError("无效的调度优先级")
            self.store.db.execute(
                "INSERT OR REPLACE INTO policies(profile,enabled,cap,priority) VALUES(?,?,?,?)",
                (pid, bool(p["enabled"]), cap, priority),
            )
            self.refreshed = -100
            self.scheduler.changed.set()
        elif cmd in ("prepare_launch", "launch"):
            launch = cmd == "launch"
            account = await self.select_launch_account() if launch else None
            base, ca = f"https://127.0.0.1:{self.port}/v1", ensure_public_ca(self.store)
            key = self.local_key()
            self.local_key_hash = digest(key)
            plan = await asyncio.to_thread(
                prepare_launch,
                base,
                ca,
                key,
                account=account,
                prepare_only=not launch,
            )
            was_running = True in self.listeners
            await self.start()
            previous_login = self.local_chatgpt
            try:
                self.store.set_option("localChatgpt", plan.native_auth)
                self.local_chatgpt = plan.native_auth
                if launch:
                    started_at = time.time()
                    result = await asyncio.to_thread(plan.start)
                    self.workspace_failure = None
                    pid = result.get("pid")
                    self.desktop_startup = (pid, started_at) if plan.native_auth and isinstance(pid, int) else None
                    return result
                return {"base": base, "ca": str(ca)}
            except Exception:
                self.local_chatgpt = previous_login
                self.store.set_option("localChatgpt", previous_login)
                if not was_running:
                    await self.command("service", {"enabled": False})
                raise
        else:
            raise ValueError("未知网关操作")
        return self.status()

    async def close(self):
        self.housekeeping.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.housekeeping
        self.scheduler.accepting = False
        self.scheduler.changed.set()
        await self.unlisten(False)
        await self.unlisten(True)
        if self.drain:
            await asyncio.gather(*self.drain, return_exceptions=True)
        if self.weekly_refreshes:
            await asyncio.gather(*self.weekly_refreshes)
        if self.login_refreshes:
            await asyncio.gather(*self.login_refreshes.values())
        await self.client.close()
        self.store.db.close()


async def serve():
    g = Gateway(GatewayStore(CONFIG_DIR / "gateway"))
    history_tasks = set()

    def reply(msg, result):
        print(json.dumps({"id": msg.get("id"), **result}, ensure_ascii=False), flush=True)

    async def dispatch(msg):
        try:
            value = await g.command(msg["command"], msg.get("payload", {}))
            result = {"ok": True, "data": value, "error": ""}
        except Exception as exc:  # noqa: BLE001 - isolate each desktop IPC command
            result = {"ok": False, "data": {}, "error": str(exc)}
        reply(msg, result)

    try:
        await g.restore()
        while line := await asyncio.to_thread(sys.stdin.buffer.readline):
            try:
                msg = json.loads(line)
                if not isinstance(msg, dict):
                    raise ValueError("网关命令格式无效")
            except ValueError as exc:
                reply({}, {"ok": False, "data": {}, "error": str(exc)})
                continue
            if msg.get("command") == "request_history":
                task = asyncio.create_task(dispatch(msg))
                history_tasks.add(task)
                task.add_done_callback(history_tasks.discard)
            else:
                await dispatch(msg)
    finally:
        if history_tasks:
            await asyncio.gather(*history_tasks)
        await g.close()
