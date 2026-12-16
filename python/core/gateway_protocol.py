import asyncio
import base64
import contextlib
import json
import mimetypes
import re
import secrets
import sqlite3
import time
import uuid
from collections import Counter, OrderedDict
from collections.abc import AsyncGenerator, Callable
from pathlib import PurePath

import aiohttp
from aiohttp import WSMsgType, web

from core.gateway_accounts import CHATGPT_BASE, CapacityError
from core.gateway_continuation import (
    AnswerStream,
    Attempt,
    ProtocolError,
    QuotaLimit,
    add_usage,
    quota_limit,
    replay_item,
)
from core.gateway_store import MAX_RESOURCE
from core.logger import get_logger

logger = get_logger(__name__)
OWNER = web.RequestKey[dict]("gateway_owner")
AUTH = web.RequestKey[Callable[[], dict | None]]("gateway_auth")
LISTENING = web.RequestKey[Callable[[], bool]]("gateway_listening")
MAX_BODY = 16 * 1024 * 1024
MAX_SESSION_ACCOUNTS = 4096
QUOTA_WAIT_SECONDS = 90
TERMINAL = {"response.completed", "response.failed", "response.incomplete", "response.cancelled", "error"}


class UpstreamSocket:
    """One upstream connection owned by a downstream WebSocket."""

    def __init__(self):
        self.socket = None
        self.target = None
        self.idle: asyncio.Task | None = None

    async def _stop_idle(self):
        if self.idle is not None:
            task, self.idle = self.idle, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def reuse(self, target):
        idle_ended = self.idle is not None and self.idle.done()
        await self._stop_idle()
        if self.socket is not None and not idle_ended and not self.socket.closed and self.target == target:
            return self.socket
        await self.close()
        return None

    async def close(self):
        await self._stop_idle()
        socket, self.socket = self.socket, None
        self.target = None
        if socket is not None:
            await socket.close()

    def watch_idle(self, socket):
        async def drain():
            # Let aiohttp process control frames and notice peer closure between turns.
            async for _ in socket:
                pass

        self.idle = asyncio.create_task(drain())


UPSTREAM_SOCKET = web.RequestKey("gateway_upstream_socket", UpstreamSocket)


def error_body(message, code):
    return {"error": {"message": str(message), "type": "gateway_error", "code": code}}


def as_items(value):
    if isinstance(value, str):
        return [{"role": "user", "content": value}]
    if not isinstance(value, list):
        raise ProtocolError("input 应为字符串或数组")
    return value


def prepare_input(store, owner, body):
    if not isinstance(body, dict):
        raise ProtocolError("请求必须为 JSON 对象")
    body = dict(body)
    if "model" in body and (not isinstance(body["model"], str) or len(body["model"]) > 200):
        raise ValueError("无效的模型名称")
    if body.get("background"):
        raise ValueError("此网关只支持前台生成")
    if body.get("conversation"):
        raise ValueError("请使用网关返回的 previous_response_id 或传入完整历史")
    items = as_items(body.get("input", []))
    previous = body.pop("previous_response_id", None)
    if previous:
        try:
            history = store.get(owner, "response:" + str(previous))
        except ValueError as exc:
            raise ProtocolError(
                "续接状态不存在，请使用完整历史重新连接", 400, "previous_response_not_found"
            ) from exc
        items = history + items
    body["input"] = items

    # Never resolve opaque upstream resource IDs using another caller's upstream credentials.
    def expand(node):
        if isinstance(node, list):
            return [expand(item) for item in node]
        if not isinstance(node, dict):
            return node
        if node.get("type") == "item_reference" or any(
            k in node
            for k in (
                "vector_store_ids",
                "container_id",
                "uploaded_file_id",
                "file_ids",
                "container",
                "connector_id",
            )
        ):
            raise ValueError("该服务端资源不能在账号间重建，请提供完整内容")
        if "file_id" in node:
            rid = node["file_id"]
            if not isinstance(rid, str) or not rid.startswith("file-forge-"):
                raise ValueError("请先通过此 Key 向 Forge 上传文件")
            data = store.get(owner, rid)
            link = "data:" + data["mime"] + ";base64," + data["base64"]
            replacement = {k: v for k, v in node.items() if k != "file_id"}
            if node.get("type") == "input_image" and data["mime"].startswith("image/"):
                return {**replacement, "image_url": link}
            if node.get("type") == "input_file":
                return {**replacement, "filename": data["filename"], "file_data": link}
            raise ValueError("该输入不支持内联文件")
        return {**node, "content": expand(node["content"])} if isinstance(node.get("content"), list) else node

    # Keep the compact local file handles in checkpoints, expanding bytes only on the wire.
    wire = {**body, "input": expand(items)}
    if body.get("prompt") or any(
        tool.get("type") in ("file_search", "mcp")
        or (tool.get("type") == "code_interpreter" and tool.get("container") != "auto")
        for tool in body.get("tools") or []
        if isinstance(tool, dict)
    ):
        raise ValueError("此服务端资源未在网关登记，不能由共享账号读取")
    if wire.get("prompt_cache_key"):
        wire["prompt_cache_key"] = str(
            uuid.uuid5(uuid.NAMESPACE_URL, owner + "/" + str(wire["prompt_cache_key"]))
        )
    return items, wire


async def sse_events(response):
    lines, size = [], 0
    pending = bytearray()
    async for block in response.content.iter_chunked(64 * 1024):
        pending.extend(block)
        while (pos := pending.find(b"\n")) >= 0:
            line = bytes(pending[:pos]).rstrip(b"\r")
            del pending[: pos + 1]
            if line.startswith(b"data:"):
                data = line[5:].lstrip(b" ")
                size += len(data)
                if size > MAX_RESOURCE:
                    raise ProtocolError("上游事件过大", 502)
                lines.append(data)
            elif not line and lines:
                data = b"\n".join(lines)
                lines, size = [], 0
                if data != b"[DONE]":
                    yield json.loads(data)
        if len(pending) > MAX_RESOURCE:
            raise ProtocolError("上游事件过大", 502)
    if lines or pending.strip():
        raise ProtocolError("上游事件流意外结束", 502)


class Protocol:
    def __init__(self, store, scheduler, client, identify, local, refresh_login):
        self.store, self.scheduler, self.client = store, scheduler, client
        self.identify, self.local = identify, local
        self.refresh_login = refresh_login
        self.history_write_failed = False
        self.session_accounts: OrderedDict[tuple[str, str, str | None], tuple[str, str]] = OrderedDict()
        self.pending_sessions = {}
        self.sockets = {}
        self.pending_handshakes = {}
        self.last_ws_rejection = None
        self.last_upstream_forbidden = None
        self.generating = set()
        self.uploads = 0
        self.quota_waiting = {}

    def websocket_counts(self):
        counts = Counter(self.pending_handshakes.values())
        counts.update(owner for owner, _ in self.sockets.values())
        return counts

    def app(self, local, accepting):
        @web.middleware
        async def guard(request, handler):
            try:
                if not self.scheduler.accepting or not accepting():
                    raise ProtocolError("服务正在停止", 503)
                scheme, _, key = request.headers.get("Authorization", "").partition(" ")
                if scheme.lower() != "bearer":
                    raise ProtocolError("需要 Bearer 凭证", 401)
                if not key or len(key) > 32000:
                    raise ProtocolError("缺少有效凭证", 401)

                def auth():
                    if not accepting():
                        return None
                    return self.identify(key) or (self.local(key) if local else None)

                if not (owner := auth()):
                    raise ProtocolError("凭证无效或已被停用", 401)
                request[OWNER], request[AUTH], request[LISTENING] = owner, auth, accepting
                return await handler(request)
            except ProtocolError as exc:
                return web.json_response(error_body(exc, exc.code), status=exc.status)
            except CapacityError as exc:
                return web.json_response(error_body(exc, "capacity"), status=429)
            except (TypeError, ValueError, KeyError) as exc:
                return web.json_response(error_body(exc, "invalid_request_error"), status=400)
            except (aiohttp.ClientError, TimeoutError, OSError):
                return web.json_response(error_body("上游连接失败", "upstream_error"), status=502)

        app = web.Application(middlewares=[guard], client_max_size=MAX_BODY)
        app.router.add_get("/v1/responses", self.websocket, allow_head=False)
        app.router.add_post("/v1/responses", self.responses)
        app.router.add_post("/v1/responses/compact", self.compact)
        app.router.add_get("/v1/models", self.models, allow_head=False)
        app.router.add_post("/v1/files", self.upload)
        return app

    async def upload(self, request):
        if self.uploads >= 4:
            raise CapacityError("正在上传的文件过多")
        self.uploads += 1
        try:
            form = await request.post()
            file = form.get("file")
            if not isinstance(file, web.FileField):
                raise ProtocolError("请选择文件")
            content = file.file.read(MAX_BODY + 1)
            if len(content) > MAX_BODY:
                raise ValueError("文件超过 16 MiB")
            name = PurePath(file.filename).name
            mime = str(file.content_type or mimetypes.guess_type(name)[0] or "application/octet-stream")
            rid = "file-forge-" + secrets.token_hex(16)
            if not request[AUTH]():
                raise ProtocolError("凭证已失效", 401)
            self.store.put(
                request[OWNER]["id"],
                rid,
                {"filename": name, "mime": mime, "base64": base64.b64encode(content).decode()},
            )
            return web.json_response(
                {
                    "object": "file",
                    "id": rid,
                    "bytes": len(content),
                    "filename": name,
                    "purpose": str(form.get("purpose") or "user_data"),
                    "created_at": int(time.time()),
                }
            )
        finally:
            self.uploads -= 1

    def headers(self, account, request):
        hdr = {"User-Agent": "Codex-Forge/1 Responses", "originator": "codex_cli_rs", **account.headers}
        for key in ("version", "OpenAI-Beta"):
            if request.headers.get(key):
                hdr[key] = request.headers[key]
        for key in ("session-id", "session_id", "thread_id"):
            if request.headers.get(key):
                hdr[key] = str(
                    uuid.uuid5(uuid.NAMESPACE_URL, request[OWNER]["id"] + "/" + request.headers[key])
                )
        return hdr

    def session_binding(self, session):
        if not session:
            return None
        if pending := self.pending_sessions.get(session):
            account = next(reversed(pending.values())).account
            return account.id, account.quota_key
        if session not in self.session_accounts:
            binding = self.store.session_account(session)
            if not binding:
                return None
            self.cache_binding(session, binding)
        return self.session_accounts[session]

    def cache_binding(self, session, binding):
        self.session_accounts[session] = binding
        self.session_accounts.move_to_end(session)
        if len(self.session_accounts) > MAX_SESSION_ACCOUNTS:
            self.session_accounts.popitem(last=False)

    def session_affinity(self, request, wire):
        owner_id = request[OWNER]["id"]
        model = wire.get("model")
        thread = (
            request.headers.get("thread-id") or request.headers.get("thread_id")
            or request.headers.get("session-id") or request.headers.get("session_id")
        )
        session = (owner_id, thread, model) if thread else None
        parent = request.headers.get("x-codex-parent-thread-id")
        if not parent and isinstance(metadata := wire.get("client_metadata"), dict):
            parent = metadata.get("x-codex-parent-thread-id")
        parent_session = (owner_id, parent, model) if isinstance(parent, str) and parent else None

        def preferred():
            if binding := self.session_binding(session):
                return binding
            # A new child must not wait for capacity held by its own parent.
            if parent_binding := self.session_binding(parent_session):
                return self.scheduler.available_parent(parent_binding, model)
            return None

        return session, preferred

    def record_limit(self, account, code, delay, started_at):
        if account.base == CHATGPT_BASE and code == "usage_limit_reached":
            self.scheduler.quota_rejected(account, delay, started_at)
        else:
            self.scheduler.rejected(account.id, 429, delay)

    def record_upstream_forbidden(self, account, operation, headers, code="upstream_error", body=b""):
        if headers.get("cf-mitigated") == "challenge" or b'class="blocked-icon"' in body or b"Unable to load site" in body:
            reason = "site_block"
        elif code != "upstream_error":
            reason = "provider_error"
        elif operation.startswith("WS "):
            reason = "websocket_handshake"
        else:
            reason = "forbidden"
        self.last_upstream_forbidden = {
            "at": int(time.time()),
            "account": account.name,
            "operation": operation,
            "reason": reason,
            "code": code,
        }
        logger.warning(
            "网关上游拒绝 HTTP=403 账号=%r 账号ID=%r 请求=%s 类型=%s 上游错误码=%s",
            account.name, account.id, operation, reason, code,
        )

    async def check(self, response, account, started_at, operation):
        if response.status < 300:
            return
        wait = response.headers.get("Retry-After", "")
        # Provider diagnostics can contain account identifiers; expose the protocol code, never credentials.
        code = "upstream_error"
        if response.status == 403:
            try:
                body = await response.content.readexactly(8192)
            except asyncio.IncompleteReadError as exc:
                body = exc.partial
        else:
            body = await response.content.read(8192)
        try:
            info = json.loads(body)
            error = info.get("error") or {}
            limit = quota_limit(error, response.headers, response.status)
            if limit:
                self.record_limit(account, limit.code, limit.delay if limit.delay is not None else 60, started_at)
                raise limit
            value = error.get("code") or error.get("type")
            if (
                isinstance(value, str) and len(value) <= 64
                and value.isascii() and value.replace("_", "").isalnum()
            ):
                code = value
        except QuotaLimit:
            raise
        except (ValueError, AttributeError):
            pass
        if response.status == 403:
            self.record_upstream_forbidden(account, operation, response.headers, code, body)
        elif response.status == 502:
            logger.warning(
                "网关 502 来源=上游HTTP响应 账号=%r 账号ID=%r 请求=%s 上游错误码=%s",
                account.name, account.id, operation, code,
            )
        self.scheduler.rejected(account.id, response.status, int(wait) if wait.isdigit() else 60)
        raise ProtocolError(
            f"上游返回 HTTP {response.status}（{code}）",
            response.status if response.status >= 400 else 502,
            code,
        )

    async def models(self, request):
        owner = request[OWNER]
        local = owner["id"] == "local"
        first_limit = None
        attempted = None
        while True:
            account = None
            try:
                async with self.scheduler.reserve(
                    owner, request[AUTH], prefer_launch_quota=local, excluded_account=attempted,
                ) as reservation:
                    account = reservation.account
                    started_at = time.monotonic()
                    async with self.client.get(
                        account.base + "/models",
                        headers=self.headers(account, request),
                        params={"client_version": request.query.get("client_version", "0.169.0")}
                        if account.base == CHATGPT_BASE
                        else {},
                        allow_redirects=False,
                    ) as resp:
                        await self.check(resp, account, started_at, "GET /v1/models")
                        return web.Response(body=await resp.read(), content_type="application/json")
            except ProtocolError as exc:
                if not local or account is None or attempted is not None or exc.status != 429 or exc.code not in (
                    "usage_limit_reached", "insufficient_quota",
                ):
                    raise
                first_limit = exc
                attempted = account
            except CapacityError:
                if first_limit is not None:
                    raise first_limit from None
                raise

    async def compact(self, request):
        body = await request.json()
        owner = request[OWNER]
        _, wire = prepare_input(self.store, owner["id"], body)
        _, preferred = self.session_affinity(request, wire)
        async with self.scheduler.reserve(owner, request[AUTH], wire.get("model"), preferred=preferred) as reservation:
            account = reservation.account
            started_at = time.monotonic()
            if account.base == CHATGPT_BASE:
                # Codex subscriptions expose remote compaction as a Responses generation.
                headers = self.headers(account, request)
                betas = [v.strip() for v in headers.get("OpenAI-Beta", "").split(",") if v.strip()]
                if "remote_compaction_v2" not in betas:
                    betas.append("remote_compaction_v2")
                headers["OpenAI-Beta"] = ",".join(betas)
                payload = {**wire, "input": [*wire["input"], {"type": "compaction_trigger"}]}
                output = []
                async for event in self.upstream(account, headers, payload, False, started_at):
                    if event.get("type") == "response.output_item.done":
                        output.append(event["item"])
                    if event.get("type") == "response.completed":
                        response = event["response"]
                        output = response.get("output") or output
                        if not any(
                            i.get("type") == "compaction" and i.get("encrypted_content") for i in output
                        ):
                            break
                        return web.json_response(
                            {
                                "id": response["id"],
                                "object": "response.compaction",
                                "created_at": response.get("created_at", int(time.time())),
                                "output": output,
                                "usage": response.get("usage"),
                            }
                        )
                raise ProtocolError("上游未返回可续用的加密压缩块", 502)
            async with self.client.post(
                account.base + "/responses/compact",
                json=wire,
                headers=self.headers(account, request),
                allow_redirects=False,
            ) as resp:
                await self.check(resp, account, started_at, "POST /v1/responses/compact")
                value = await resp.json(content_type=None)
                if not isinstance(value.get("output"), list):
                    raise ProtocolError("上游未返回压缩结果", 502)
                return web.json_response(value)

    async def answer_events(self, reservation, request, wire, websocket, metrics) -> AsyncGenerator[dict, None]:
        state = AnswerStream(wire)
        account = reservation.account
        payload = wire
        attempted = set()
        cross_account = False
        backup = ""
        backoff = 60
        wait_deadline = None
        token_budget = wire.get("max_output_tokens")
        prior_usage = {}
        while True:
            attempted.add(account.quota_key)
            adapter = Attempt(state)
            failure = {}
            started_at = time.monotonic()
            try:
                stream = self.upstream(
                    account, self.headers(account, request), payload, websocket, started_at,
                    request.get(UPSTREAM_SOCKET),
                )
                async with contextlib.aclosing(stream):
                    async for event in stream:
                        kind = event.get("type")
                        if kind in TERMINAL:
                            usage = (event.get("response") or {}).get("usage")
                            if isinstance(usage, dict):
                                details = usage.get("input_tokens_details")
                                for field, value in (
                                    ("inputTokens", usage.get("input_tokens")),
                                    ("cachedTokens", details.get("cached_tokens") if isinstance(details, dict) else None),
                                    ("outputTokens", usage.get("output_tokens")),
                                ):
                                    if type(value) is int and value >= 0:
                                        metrics[field] = metrics.get(field, 0) + value
                        if kind == "response.completed" and prior_usage and event["response"].get("usage"):
                            response = event["response"]
                            event = {
                                **event,
                                "response": {**response, "usage": add_usage(prior_usage, response["usage"])},
                            }
                        if kind in ("response.failed", "response.incomplete", "error"):
                            resp = event.get("response") or {}
                            error = (
                                resp.get("error")
                                or event.get("error")
                                or resp.get("incomplete_details")
                                or event
                            )
                            limit = quota_limit(error, event.get("headers"), event.get("status"))
                            if limit:
                                failure = event
                                raise limit
                        for mapped in adapter.translate(event):
                            for output in state.publish(mapped):
                                yield output
                        if kind in TERMINAL:
                            return
                raise ProtocolError("上游在生成结束前断开", 502)
            except QuotaLimit as limit:
                delay = max(1, limit.delay if limit.delay is not None else backoff)
                backoff = min(900, backoff * 2)
                self.record_limit(account, limit.code, delay, started_at)
                usage = (failure.get("response") or {}).get("usage") or {}
                prior_usage = add_usage(prior_usage, usage)
                if isinstance(token_budget, int) and (state.open or state.done or failure):
                    spent = usage.get("output_tokens")
                    # Resetting an explicit per-response limit could exceed the caller's budget.
                    token_budget = token_budget - spent if type(spent) is int and spent >= 0 else 0
                if not state.can_resume(failure) or (isinstance(token_budget, int) and token_budget <= 0):
                    if failure:
                        for mapped in adapter.translate(failure):
                            for output in state.publish(mapped):
                                yield output
                        return
                    for output in state.flush():
                        yield output
                    raise
                use_backup = (
                    account.spillover
                    if (not backup and limit.deployment_limited and wire.get("model") == account.deployment)
                    else ""
                )
                can_switch = (
                    account.base == CHATGPT_BASE and limit.code == "usage_limit_reached"
                    and not limit.deployment_limited and limit.scope in ("", "account", "user", "seat")
                )
            except (ProtocolError, aiohttp.ClientError, TimeoutError, OSError):
                for output in state.flush():
                    yield output
                raise
            # Keep response IDs and sequence numbers continuous across the wait and resumed stream.
            state.resuming = True
            heartbeat = time.monotonic()
            if wait_deadline is None:
                wait_deadline = heartbeat + QUOTA_WAIT_SECONDS
            # A verified loopback request survives local token refresh. New turns still authenticate normally.
            authorized = request[LISTENING] if request[OWNER]["id"] == "local" else request[AUTH]
            self.quota_waiting[state] = account.id
            try:
                while True:
                    if not self.scheduler.accepting or not authorized():
                        raise ProtocolError(
                            "网关已停止或访问 Key 已失效，续写已停止", 403, "continuation_stopped"
                        )
                    current = next((a for a in self.scheduler.accounts() if a.id == account.id), None)
                    if (
                        not current
                        or not current.enabled
                        or (current.identity, current.base, current.deployment)
                        != (account.identity, account.base, account.deployment)
                    ):
                        raise ProtocolError(
                            "原账号已停用或身份已变更，续写已停止", 409, "continuation_stopped"
                        )
                    if current.reason and not (current.quota_reset or current.token_expired):
                        raise ProtocolError(
                            "原账号当前不可用：" + current.reason, 409, "continuation_stopped"
                        )
                    until = time.monotonic() + current.quota_reset - time.time()
                    if not use_backup:
                        until = max(until, self.scheduler.cooldown_until(current))
                    now = time.monotonic()
                    if can_switch and now < wait_deadline and self.scheduler.switch_account(
                        reservation, wire.get("model"), attempted,
                    ):
                        account = reservation.account
                        cross_account = True
                        break
                    if now >= wait_deadline or until >= wait_deadline:
                        for output in state.flush():
                            yield output
                        raise ProtocolError(
                            "原账号额度未能及时恢复，自动续写已结束，可以重试本轮请求。",
                            429, "quota_wait_timeout",
                        )
                    if now >= until and not current.reason:
                        account = current
                        break
                    if now >= heartbeat:
                        if not state.response.get("id"):
                            created = {
                                "id": "resp_forge_" + secrets.token_hex(16),
                                "object": "response",
                                "created_at": int(time.time()),
                                "model": state.model,
                                "status": "in_progress",
                                "output": [],
                            }
                            yield state.deliver({"type": "response.created", "response": created})
                        yield state.deliver({"type": "response.in_progress", "response": state.response})
                        heartbeat = now + 10
                    await asyncio.sleep(min(1, wait_deadline - now, until - now if until > now else 1))
            finally:
                self.quota_waiting.pop(state, None)
            state.closers.clear()
            payload = state.continuing_input(wire, cross_account=cross_account)
            if token_budget is not None:
                payload = {**payload, "max_output_tokens": token_budget}
            if use_backup:
                backup = use_backup
            if backup:
                if backup != account.spillover or account.deployment != wire.get("model"):
                    raise ProtocolError("备用部署已移除，续写已停止", 409, "continuation_stopped")
                payload = {**payload, "model": backup}
            metrics["continuations"] += 1

    def _save_checkpoint(self, owner, response_id, history):
        try:
            self.store.put(owner, "response:" + response_id, history)
        except (ValueError, sqlite3.Error, OSError) as exc:
            logger.warning("续接快照写入失败 错误=%s", exc)
            return False
        return True

    async def generate(self, request, body, send, websocket=False):
        owner = request[OWNER]
        items, wire = prepare_input(self.store, owner["id"], body)
        if websocket and wire.get("generate") is False:
            # A Codex prewarm reserves no model capacity. Its response ID can seed an incremental turn.
            rid = "resp_forge_" + secrets.token_hex(16)
            self._save_checkpoint(owner["id"], rid, items)
            response = {"id": rid, "object": "response", "status": "completed", "output": []}
            await send({"type": "response.created", "response": {**response, "status": "in_progress"}})
            await send({"type": "response.completed", "response": response})
            return
        model = wire.get("model")
        session, preferred = self.session_affinity(request, wire)
        async with self.scheduler.reserve(owner, request[AUTH], model, preferred=preferred) as reservation:
            if session is not None:
                self.pending_sessions.setdefault(session, {})[id(reservation)] = reservation
            started = time.monotonic()
            status = "interrupted"
            error_code = None
            checkpoint_saved = True
            outputs = {}
            protocol = "WS" if websocket else "HTTP"
            metrics = {"continuations": 0}
            events = self.answer_events(reservation, request, wire, websocket, metrics)
            sending = False
            interruption = None
            try:
                async for event in events:
                    account = reservation.account
                    kind = event.get("type")
                    if kind == "response.output_item.done":
                        outputs[event.get("output_index", len(outputs))] = event["item"]
                    if kind == "response.completed":
                        resp = event["response"]
                        if session is not None:
                            binding = (account.id, account.quota_key)
                            if self.session_accounts.get(session) != binding:
                                try:
                                    self.store.bind_session(session, binding)
                                except sqlite3.Error as exc:
                                    logger.warning("会话账号绑定保存失败 错误类型=%s", type(exc).__name__)
                                self.cache_binding(session, binding)
                        actual = resp.get("output") or [v for _, v in sorted(outputs.items())]
                        if actual and not resp.get("output"):
                            resp["output"] = actual
                        replay = [replay_item(item) for item in actual]
                        if resp.get("id"):
                            checkpoint_saved = self._save_checkpoint(owner["id"], resp["id"], items + replay)
                    sending = True
                    await send(event)
                    sending = False
                    if kind in TERMINAL:
                        status = kind if checkpoint_saved else kind + " (续接需完整历史)"
                        if kind in ("response.failed", "error"):
                            error = (event.get("response") or {}).get("error") or event.get("error") or event
                            error_code = error.get("code")
                            if error.get("code") in ("model_not_found", "unsupported_model"):
                                self.scheduler.mark_unsupported(account.id, wire.get("model"))
                            if error.get("code") in ("rate_limit_exceeded", "usage_limit_reached"):
                                self.record_limit(account, error["code"], 60, started)
                        return
                raise ProtocolError("上游在生成结束前断开", 502)
            except ProtocolError as exc:
                if exc.code in ("model_not_found", "unsupported_model"):
                    self.scheduler.mark_unsupported(reservation.account.id, wire.get("model"))
                status = f"{exc.status} {exc.code}"
                error_code = exc.code
                raise
            except asyncio.CancelledError as exc:
                reason = exc.args[0] if exc.args else None
                interruption = (
                    reason if reason in ("客户端主动取消", "客户端连接关闭") else "请求任务取消",
                    type(exc).__name__,
                )
                raise
            except (aiohttp.ClientError, TimeoutError, OSError) as exc:
                interruption = (
                    "客户端连接关闭" if sending else "上游传输异常",
                    type(exc).__name__,
                )
                raise
            finally:
                if session is not None:
                    del self.pending_sessions[session][id(reservation)]
                    if not self.pending_sessions[session]:
                        del self.pending_sessions[session]
                account = reservation.account
                if interruption is not None and status == "interrupted":
                    logger.warning(
                        "网关 interrupted 来源=%s 账号=%r 账号ID=%r 模型=%r 协议=%s 异常类型=%s",
                        interruption[0], account.name, account.id, str(model or "")[:100], protocol, interruption[1],
                    )
                await events.aclose()
                if not isinstance(error_code, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", error_code):
                    error_code = None
                try:
                    self.store.record_request({
                        "id": uuid.uuid4().hex,
                        "at": time.time_ns() // 1_000_000,
                        "ownerId": owner["id"],
                        "owner": owner["name"],
                        "accountId": account.id,
                        "account": account.name,
                        "model": str(body.get("model", ""))[:100],
                        "protocol": protocol,
                        "result": status,
                        "errorCode": error_code,
                        "ms": round((time.monotonic() - started) * 1000),
                        **metrics,
                    })
                except sqlite3.Error as exc:
                    self.history_write_failed = True
                    logger.warning("网关请求历史写入失败 错误类型=%s", type(exc).__name__)

    async def upstream(self, account, headers, wire, websocket, started_at, connection=None) -> AsyncGenerator[dict, None]:
        url = account.base + "/responses"
        if websocket:
            target = (account.id, account.identity, url, account.deployment, wire.get("model"))
            # Only fall back before a response.create frame has been sent.
            try:
                upstream = await connection.reuse((*target, headers)) if connection is not None else None
                if upstream is None:
                    try:
                        upstream = await self.client.ws_connect(url, headers=headers, max_msg_size=MAX_RESOURCE)
                    except aiohttp.WSServerHandshakeError as exc:
                        if exc.status != 401 or account.base != CHATGPT_BASE or account.profile_dir is None:
                            raise
                        renewed = await self.refresh_login(account)
                        if renewed is None:
                            raise
                        headers = {**headers, **renewed.headers}
                        upstream = await self.client.ws_connect(url, headers=headers, max_msg_size=MAX_RESOURCE)
                        logger.info("网关上游 WS 握手使用刷新后的令牌重试成功 账号=%r", account.name)
                    if connection is not None:
                        connection.socket, connection.target = upstream, (*target, headers)
            except aiohttp.WSServerHandshakeError as exc:
                if exc.status not in (400, 404, 405, 426, 501):
                    if exc.status == 403:
                        self.record_upstream_forbidden(account, "WS /v1/responses", exc.headers or {})
                    elif exc.status == 502:
                        logger.warning(
                            "网关 502 来源=上游WebSocket握手HTTP响应 账号=%r 账号ID=%r 请求=WS /v1/responses",
                            account.name, account.id,
                        )
                    if exc.status == 429:
                        # The handshake exposes headers only. Require Codex's usage-limit marker.
                        reached = (exc.headers or {}).get("x-codex-rate-limit-reached-type")
                        code = (
                            "usage_limit_reached"
                            if account.base == CHATGPT_BASE and reached == "rate_limit_reached"
                            else "429"
                        )
                        limit = quota_limit({"code": code}, exc.headers, 429)
                        if limit:
                            raise limit from exc
                    self.scheduler.rejected(account.id, exc.status, 60)
                    raise ProtocolError(f"上游 WebSocket 握手失败（{exc.status}）", exc.status) from exc
            else:
                completed = False
                try:
                    payload = {**wire, "type": "response.create", "store": False}
                    payload.pop("stream", None)
                    await upstream.send_json(payload)
                    while True:
                        msg = await upstream.receive(timeout=150)
                        if msg.type not in (WSMsgType.TEXT, WSMsgType.BINARY):
                            logger.warning(
                                "网关 502 来源=上游WebSocket断开 账号=%r 账号ID=%r "
                                "请求=WS /v1/responses 帧类型=%s 关闭码=%s",
                                account.name, account.id, msg.type.name, upstream.close_code,
                            )
                            raise ProtocolError("上游 WebSocket 意外断开", 502)
                        event = json.loads(msg.data)
                        kind = event.get("type")
                        completed = kind == "response.completed"
                        yield event
                        if kind in TERMINAL:
                            break
                finally:
                    if connection is None:
                        await upstream.close()
                    elif completed:
                        connection.watch_idle(upstream)
                    else:
                        await connection.close()
                return
        wire = {**wire, "stream": True, "store": False}
        for key in ("generate", "client_metadata", "event_id"):
            wire.pop(key, None)
        async with self.client.post(
            url, headers={**headers, "Accept": "text/event-stream"}, json=wire, allow_redirects=False
        ) as resp:
            await self.check(resp, account, started_at, "POST /v1/responses")
            async for event in sse_events(resp):
                yield event

    async def responses(self, request):
        body = await request.json()
        if not isinstance(body, dict):
            raise ProtocolError("请求必须为 JSON 对象")
        stream = (
            web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store"})
            if body.get("stream")
            else None
        )
        result = None

        async def send(event):
            nonlocal result
            if stream is not None:
                if not stream.prepared:
                    await stream.prepare(request)
                await stream.write(b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n")
            elif event["type"] in TERMINAL:
                result = event.get("response") or event

        try:
            await self.generate(request, body, send)
        except (ValueError, aiohttp.ClientError, TimeoutError, OSError) as exc:
            if stream is None or not stream.prepared:
                raise
            await send(
                {
                    "type": "error",
                    "code": "stream_interrupted",
                    "message": str(exc) if isinstance(exc, ValueError) else "上游连接中断",
                }
            )
        if stream is not None:
            await stream.write_eof()
            return stream
        return web.json_response(result)

    async def websocket(self, request):
        owner = request[OWNER]
        owner_id = owner["id"]
        counts = self.websocket_counts()
        key_count = counts[owner_id]
        key_limit = owner["websocketLimit"]
        if key_limit is not None and key_count >= key_limit:
            total_count = counts.total()
            self.last_ws_rejection = {
                "at": int(time.time()),
                "ownerId": owner_id,
                "ownerName": owner["name"],
                "keyConnections": key_count,
                "keyLimit": key_limit,
                "totalConnections": total_count,
            }
            logger.warning(
                "WebSocket 握手拒绝 HTTP 429 key_id=%s key_connections=%d/%d "
                "total_connections=%d",
                owner_id,
                key_count,
                key_limit,
                total_count,
            )
            raise CapacityError("WebSocket 连接已满")
        ws = web.WebSocketResponse(max_msg_size=MAX_BODY, heartbeat=35)
        self.pending_handshakes[ws] = owner_id
        try:
            await ws.prepare(request)
        finally:
            self.pending_handshakes.pop(ws)
        self.sockets[ws] = (owner_id, request.app)
        connection = request[UPSTREAM_SOCKET] = UpstreamSocket()
        task = None
        finishing = False

        async def send(event):
            nonlocal finishing
            if event.get("type") in TERMINAL:
                finishing = True
            await ws.send_json(event)

        async def run(body):
            self.generating.add(ws)
            try:
                await self.generate(request, body, send, True)
            except (ValueError, CapacityError, aiohttp.ClientError, TimeoutError, OSError) as exc:
                if not ws.closed:
                    if isinstance(exc, ProtocolError) and exc.code == "previous_response_not_found":
                        await send({
                            "type": "error",
                            "status": exc.status,
                            "error": {
                                "type": "invalid_request_error",
                                "code": exc.code,
                                "message": str(exc),
                                "param": "previous_response_id",
                            },
                        })
                        return
                    code = exc.code if isinstance(exc, ProtocolError) else "gateway_error"
                    await send(
                        {
                            "type": "error",
                            "code": code,
                            "message": str(exc)
                            if isinstance(exc, (ValueError, CapacityError))
                            else "上游连接中断",
                        }
                    )
            finally:
                self.generating.discard(ws)
                if not request[AUTH]() and not ws.closed:
                    await ws.close(code=1001, message=b"service or credential disabled")

        try:
            if not request[LISTENING]():
                await ws.close(code=1001, message=b"listener stopped")
                return ws
            async for msg in ws:
                if not (current_owner := request[AUTH]()) or not self.scheduler.accepting:
                    await ws.close(code=1008, message=b"credential or service disabled")
                    break
                if msg.type not in (WSMsgType.TEXT, WSMsgType.BINARY):
                    break
                try:
                    body = json.loads(msg.data)
                    kind = body.pop("type")
                    if kind == "response.create" and finishing and task and not task.done():
                        # The client can submit its next turn while the previous upstream stream is closing.
                        await task
                        if ws.closed or not (current_owner := request[AUTH]()) or not self.scheduler.accepting:
                            await ws.close(code=1008, message=b"credential or service disabled")
                            break
                    if kind == "response.cancel":
                        if task and not task.done() and not finishing:
                            task.cancel("客户端主动取消")
                            with contextlib.suppress(asyncio.CancelledError):
                                await task
                            await ws.send_json({"type": "response.cancelled"})
                    elif kind != "response.create" or (task and not task.done()):
                        raise ValueError("当前连接只接受一个正在生成的 response.create")
                    else:
                        finishing = False
                        request[OWNER] = current_owner
                        task = asyncio.create_task(run(body))
                except (ValueError, KeyError, AttributeError, TypeError) as exc:
                    await ws.send_json(
                        {"type": "error", "code": "invalid_request_error", "message": str(exc)}
                    )
        finally:
            self.sockets.pop(ws, None)
            try:
                if task:
                    task.cancel("客户端连接关闭")
                    with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                        await task
            finally:
                await connection.close()
        return ws
