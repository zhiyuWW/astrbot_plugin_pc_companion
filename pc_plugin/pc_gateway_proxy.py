#!/usr/bin/env python3
"""Loopback reverse proxy that keeps the DSH gateway token out of public URLs.

Public clients only ever see a single-use /p/<code> link.  The gateway token is
read from ~/.dsh/phone-gateway.json and used only for a server-side request to
127.0.0.1:<upstream>/?t=<token>.  The resulting dsh_phone cookie is passed to
the browser; the token itself is never logged, written, or embedded in a URL
that reaches the public side.
"""

import argparse
import asyncio
import contextvars
import json
import os
import secrets
import signal
import sys
import time
from urllib.parse import quote, urlsplit

BIND_HOST = "127.0.0.1"   # 上游与本机入口：只走回环
LAN_BIND = "0.0.0.0"      # 局域网入口：手机同 WiFi 直连，TTL 到点关监听
TOKEN_FILE = os.path.expanduser("~/.dsh/phone-gateway.json")
MAX_HEADER_BYTES = 64 * 1024
MAX_CHUNK_LINE = 8 * 1024
MAX_TRAILER_BYTES = 16 * 1024
CONNECT_TIMEOUT = 10.0
TOKEN_TIMEOUT = 5.0
PIPE_CHUNK = 64 * 1024

HOP_BY_HOP = {
    b"connection",
    b"keep-alive",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"proxy-connection",
    b"te",
    b"trailer",
    b"transfer-encoding",
    b"upgrade",
}

REASONS = {
    100: "Continue",
    200: "OK",
    302: "Found",
    400: "Bad Request",
    403: "Forbidden",
    408: "Request Timeout",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
}

EXPIRED_CODE_BODY = "链接已失效，请在电脑上重新取一条"
# ★ 不设「可点开次数」上限，只在 TTL 内有效。实测（2026-11-10 05:57）：一条链接生成后
# 十几秒内就被打了 3 次（QQ/手机对链接做预览、预取、多次导航），任何「N 次配额」都会被
# 预览吃掉，真人点进去反而 403。真正的安全属性是「配对令牌永不出机 + TTL 到点自毁」，
# 口令只是能力凭证（bearer），不需要一次性。
GATEWAY_ERROR_BODY = "网关暂时不可用，请稍后重试"


def log(message):
    """All diagnostics go to stderr, never stdout (stdout carries ready JSON)."""
    print(f"[gwproxy] {message}", file=sys.stderr, flush=True)


_CURRENT = contextvars.ContextVar("gwproxy_request", default=None)


def _log_req(status):
    """One access-log line per request; only the path, never the query string."""
    current = _CURRENT.get()
    if current is not None:
        method, path, upgrade = current
        log("REQ %s %s -> %s upgrade=%s" % (method.decode("latin-1", "replace"),
                                            path, status, "ws" if upgrade else "-"))


class BadRequest(Exception):
    pass


class UpstreamFailure(Exception):
    pass


def _reason(status):
    return REASONS.get(status, "")


def _valid_header_name(name):
    if not name:
        return False
    token_chars = b"!#$%&'*+-.^_`|~"
    for char in name:
        if not (65 <= char <= 90 or 97 <= char <= 122 or 48 <= char <= 57
                or char in token_chars):
            return False
    return True


def _parse_head(raw):
    """Parse a request head into (request-line parts, header list)."""
    if not raw.endswith(b"\r\n\r\n"):
        raise BadRequest("head terminator")
    lines = raw[:-4].split(b"\r\n")
    if not lines:
        raise BadRequest("empty head")
    parts = lines[0].split(b" ", 2)
    if len(parts) != 3:
        raise BadRequest("request line")
    method, target, version = parts
    if not method or not version.startswith(b"HTTP/1."):
        raise BadRequest("version")
    if b" " in target or b"\t" in target or b"\r" in target or b"\n" in target:
        raise BadRequest("target")
    headers = []
    for line in lines[1:]:
        if not line:
            continue
        if line[:1] in (b" ", b"\t"):
            raise BadRequest("obsolete folding")
        name, sep, value = line.partition(b":")
        if not sep or not _valid_header_name(name):
            raise BadRequest("header name")
        if b"\r" in value or b"\n" in value:
            raise BadRequest("header value")
        headers.append((name, value.strip()))
    return method, target, version, headers


def _parse_response_head(raw):
    if not raw.endswith(b"\r\n\r\n"):
        raise UpstreamFailure("response head terminator")
    lines = raw[:-4].split(b"\r\n")
    if not lines:
        raise UpstreamFailure("empty response")
    parts = lines[0].split(b" ", 2)
    if len(parts) < 2 or not parts[0].startswith(b"HTTP/1."):
        raise UpstreamFailure("response status line")
    try:
        status = int(parts[1])
    except ValueError as exc:
        raise UpstreamFailure("response status") from exc
    if status < 100 or status > 599:
        raise UpstreamFailure("response status range")
    reason = parts[2] if len(parts) > 2 else b""
    headers = []
    for line in lines[1:]:
        if not line:
            continue
        name, sep, value = line.partition(b":")
        if not sep or not _valid_header_name(name):
            raise UpstreamFailure("response header name")
        headers.append((name, value.strip()))
    return status, reason, headers


def _headers_named(headers, wanted):
    wanted = wanted.lower()
    return [value for name, value in headers if name.lower() == wanted]


def _connection_tokens(headers):
    tokens = set()
    for value in _headers_named(headers, b"connection"):
        for token in value.split(b","):
            token = token.strip().lower()
            if token:
                tokens.add(token)
    return tokens


def _parse_content_length(headers):
    values = _headers_named(headers, b"content-length")
    if not values:
        return None
    numbers = set()
    for value in values:
        value = value.strip()
        if not value or not value.isdigit():
            raise BadRequest("content-length")
        numbers.add(int(value))
    if len(numbers) != 1:
        raise BadRequest("conflicting content-length")
    return numbers.pop()


def _parse_transfer_encoding(headers):
    values = _headers_named(headers, b"transfer-encoding")
    if not values:
        return None
    tokens = []
    for value in values:
        tokens.extend(token.strip().lower() for token in value.split(b",") if token.strip())
    if tokens != [b"chunked"]:
        raise BadRequest("unsupported transfer-encoding")
    return b"chunked"


def _body_framing(headers):
    """Return None, ('length', n), or ('chunked',)."""
    has_te = bool(_headers_named(headers, b"transfer-encoding"))
    has_cl = bool(_headers_named(headers, b"content-length"))
    if has_te and has_cl:
        raise BadRequest("both transfer-encoding and content-length")
    if has_te:
        _parse_transfer_encoding(headers)
        return ("chunked",)
    length = _parse_content_length(headers)
    if length is not None:
        return ("length", length)
    return None


def _origin_target(target):
    """Turn an origin-form or absolute-form request target into origin-form."""
    try:
        text = target.decode("latin-1")
    except UnicodeDecodeError as exc:
        raise BadRequest("target encoding") from exc
    if text.startswith("http://") or text.startswith("https://"):
        parsed = urlsplit(text)
        text = parsed.path or "/"
        if parsed.query:
            text += "?" + parsed.query
    if not text.startswith("/"):
        raise BadRequest("target form")
    if any(char in text for char in " \t\r\n"):
        raise BadRequest("target whitespace")
    return text


def _parse_chunk_size(line):
    token = line.split(b";", 1)[0].strip()
    if not token or any(char not in b"0123456789abcdefABCDEF" for char in token):
        raise BadRequest("chunk size")
    return int(token, 16)


async def _read_head(reader, timeout=None):
    if timeout is not None:
        return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
    return await reader.readuntil(b"\r\n\r\n")


async def _copy_exact(reader, writer, length, label="body"):
    remaining = length
    while remaining:
        chunk = await reader.read(min(PIPE_CHUNK, remaining))
        if not chunk:
            raise UpstreamFailure(label + " ended early")
        writer.write(chunk)
        await writer.drain()
        remaining -= len(chunk)


async def _copy_until_eof(reader, writer):
    while True:
        chunk = await reader.read(PIPE_CHUNK)
        if not chunk:
            return
        writer.write(chunk)
        await writer.drain()


async def _relay_chunked_raw(reader, writer):
    """Relay a chunked request body without buffering the complete body."""
    trailer_bytes = 0
    while True:
        line = await reader.readuntil(b"\r\n")
        if len(line) > MAX_CHUNK_LINE:
            raise BadRequest("chunk line too long")
        size = _parse_chunk_size(line)
        writer.write(line)
        if size == 0:
            while True:
                trailer = await reader.readuntil(b"\r\n")
                trailer_bytes += len(trailer)
                if trailer_bytes > MAX_TRAILER_BYTES:
                    raise BadRequest("trailers too large")
                writer.write(trailer)
                if trailer == b"\r\n":
                    await writer.drain()
                    return
        await _copy_exact(reader, writer, size, "request chunk")
        ending = await reader.readexactly(2)
        if ending != b"\r\n":
            raise BadRequest("chunk terminator")
        writer.write(b"\r\n")
        await writer.drain()


async def _relay_chunked_plain(reader, writer):
    """Decode a chunked response body and stream the payload to the client."""
    trailer_bytes = 0
    while True:
        line = await reader.readuntil(b"\r\n")
        if len(line) > MAX_CHUNK_LINE:
            raise UpstreamFailure("chunk line too long")
        size = _parse_chunk_size(line)
        if size == 0:
            while True:
                trailer = await reader.readuntil(b"\r\n")
                trailer_bytes += len(trailer)
                if trailer_bytes > MAX_TRAILER_BYTES:
                    raise UpstreamFailure("trailers too large")
                if trailer == b"\r\n":
                    return
        await _copy_exact(reader, writer, size, "response chunk")
        ending = await reader.readexactly(2)
        if ending != b"\r\n":
            raise UpstreamFailure("chunk terminator")


async def _pipe(reader, writer):
    try:
        while True:
            data = await reader.read(PIPE_CHUNK)
            if not data:
                return
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        return
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _send_simple(writer, status, body, extra_headers=(), content_type="text/plain; charset=utf-8"):
    if isinstance(body, str):
        body = body.encode("utf-8")
    headers = []
    if content_type:
        headers.append((b"Content-Type", content_type.encode("latin-1")))
    headers.append((b"Content-Length", str(len(body)).encode("ascii")))
    headers.append((b"Cache-Control", b"no-store"))
    headers.extend(extra_headers)
    headers.append((b"Connection", b"close"))
    await _write_head(writer, status, _reason(status).encode("latin-1"), headers)
    if body:
        writer.write(body)
    await writer.drain()


async def _write_head(writer, status, reason, headers):
    _log_req(status)
    reason = reason.replace(b"\r", b"").replace(b"\n", b"")
    line = b"HTTP/1.1 " + str(status).encode("ascii") + b" " + reason + b"\r\n"
    writer.write(line)
    for name, value in headers:
        writer.write(name + b": " + value + b"\r\n")
    writer.write(b"\r\n")
    await writer.drain()


class GatewayProxy:
    def __init__(self, listen_port, upstream_port, code, code_ttl):
        self.listen_port = listen_port
        self.upstream_port = upstream_port
        self.code = code
        # code_ttl<=0 = 口令不限期（局域网常驻入口用；公网链路仍传正数）
        self.code_deadline = None if code_ttl <= 0 else time.monotonic() + code_ttl
        self.code_uses = 0
        self._writers = set()
        self._server = None

    async def handle_client(self, reader, writer):
        self._writers.add(writer)
        try:
            try:
                raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30.0)
            except asyncio.TimeoutError:
                await _send_simple(writer, 408, "request timeout")
                return
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                return

            try:
                method, target, _version, headers = _parse_head(raw)
                path = urlsplit(target.decode("latin-1")).path
                origin = _origin_target(target)
            except (BadRequest, UnicodeDecodeError):
                await _send_simple(writer, 400, "bad request")
                return
            _CURRENT.set((method, path, b"websocket" in [
                token.strip().lower() for value in _headers_named(headers, b"upgrade")
                for token in value.split(b",")]))

            if path == "/healthz" and method in (b"GET", b"HEAD"):
                await _send_simple(writer, 200, "ok")
                return

            if path.startswith("/p/") and method == b"GET":
                await self._handle_code(writer, path)
                return

            await self._forward(reader, writer, method, origin, headers)
        except asyncio.CancelledError:
            raise
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        except UpstreamFailure as exc:
            log(f"upstream failure: {exc}")
            try:
                await _send_simple(writer, 502, GATEWAY_ERROR_BODY)
            except Exception:
                pass
        except BadRequest as exc:
            log(f"bad request: {exc}")
            try:
                await _send_simple(writer, 400, "bad request")
            except Exception:
                pass
        except Exception as exc:
            log(f"request error: {type(exc).__name__}")
        finally:
            self._writers.discard(writer)
            try:
                writer.close()
            except Exception:
                pass

    def _load_token(self):
        try:
            with open(TOKEN_FILE, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception as exc:
            log(f"cannot read token file ({type(exc).__name__})")
            raise UpstreamFailure("token file") from None
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            log("token file has no usable token")
            raise UpstreamFailure("token value")
        return token

    async def _fetch_login_cookie(self):
        token = self._load_token()
        target = "/?t=" + quote(token, safe="")

        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(BIND_HOST, self.upstream_port, limit=MAX_HEADER_BYTES),
                CONNECT_TIMEOUT,
            )
        except (OSError, asyncio.TimeoutError) as exc:
            raise UpstreamFailure("connect for token exchange") from exc

        try:
            request = (
                f"GET {target} HTTP/1.1\r\n"
                f"Host: {BIND_HOST}:{self.upstream_port}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("latin-1")
            up_writer.write(request)
            await up_writer.drain()
            raw = await _read_head(up_reader, TOKEN_TIMEOUT)
            _status, _reason_text, headers = _parse_response_head(raw)
            cookies = []
            for name, value in headers:
                if name.lower() == b"set-cookie" and value.lower().startswith(b"dsh_phone="):
                    if b"\r" not in value and b"\n" not in value:
                        cookies.append(value)
            if not cookies:
                raise UpstreamFailure("token exchange returned no dsh_phone cookie")
            return cookies
        finally:
            try:
                up_writer.close()
                await up_writer.wait_closed()
            except Exception:
                pass

    async def _handle_code(self, writer, path):
        if path != "/p/" + self.code:
            log("one-time login code rejected")
            await _send_simple(writer, 403, EXPIRED_CODE_BODY)
            return
        if self.code_deadline is not None and time.monotonic() > self.code_deadline:
            log("login code rejected: expired (uses=%d)" % self.code_uses)
            await _send_simple(writer, 403, EXPIRED_CODE_BODY)
            return

        self.code_uses += 1
        log("login code redeemed (uses=%d)" % self.code_uses)

        try:
            cookies = await self._fetch_login_cookie()
        except UpstreamFailure as exc:
            log(f"token exchange failed: {exc}")
            await _send_simple(writer, 502, GATEWAY_ERROR_BODY)
            return
        except Exception as exc:
            log(f"token exchange failed: {type(exc).__name__}")
            await _send_simple(writer, 502, GATEWAY_ERROR_BODY)
            return

        extra = [(b"Set-Cookie", cookie) for cookie in cookies]
        extra.append((b"Location", b"/"))
        await _send_simple(writer, 302, b"", extra_headers=extra, content_type=None)

    def _forward_headers(self, headers, websocket=False):
        connection_tokens = _connection_tokens(headers)
        blocked = HOP_BY_HOP | connection_tokens | {b"host", b"expect", b"content-length",
                                                b"transfer-encoding", b"origin"}
        forwarded = []
        for name, value in headers:
            if name.lower() in blocked:
                continue
            forwarded.append((name, value))
        return forwarded

    def _build_upstream_head(self, method, target, headers, framing, websocket=False):
        forwarded = self._forward_headers(headers, websocket=websocket)
        lines = [method + b" " + target.encode("latin-1") + b" HTTP/1.1"]
        lines.append(f"Host: {BIND_HOST}:{self.upstream_port}".encode("latin-1"))
        if any(name.lower() == b"origin" for name, _value in headers):
            lines.append(f"Origin: http://{BIND_HOST}:{self.upstream_port}".encode("latin-1"))
        for name, value in forwarded:
            lines.append(name + b": " + value)
        if websocket:
            lines.append(b"Connection: Upgrade")
            lines.append(b"Upgrade: websocket")
        else:
            if framing is not None and framing[0] == "chunked":
                lines.append(b"Transfer-Encoding: chunked")
            elif framing is not None and framing[0] == "length":
                lines.append(b"Content-Length: " + str(framing[1]).encode("ascii"))
            lines.append(b"Connection: close")
        return b"\r\n".join(lines) + b"\r\n\r\n"

    async def _forward(self, client_reader, client_writer, method, target, headers):
        try:
            framing = _body_framing(headers)
        except BadRequest as exc:
            log(f"bad request framing: {exc}")
            await _send_simple(client_writer, 400, "bad request")
            return

        is_websocket = b"websocket" in [
            token.strip().lower()
            for value in _headers_named(headers, b"upgrade")
            for token in value.split(b",")
        ]
        if is_websocket and framing is not None:
            await _send_simple(client_writer, 400, "websocket body not supported")
            return

        expect = any(value.strip().lower() == b"100-continue"
                     for value in _headers_named(headers, b"expect"))

        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(BIND_HOST, self.upstream_port, limit=MAX_HEADER_BYTES),
                CONNECT_TIMEOUT,
            )
        except (OSError, asyncio.TimeoutError):
            log("cannot connect to upstream")
            await _send_simple(client_writer, 502, GATEWAY_ERROR_BODY)
            return

        response_started = False
        try:
            head = self._build_upstream_head(method, target, headers, framing, websocket=is_websocket)
            up_writer.write(head)
            await up_writer.drain()

            if expect and not is_websocket:
                client_writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                await client_writer.drain()

            if framing is not None and not is_websocket:
                if framing[0] == "chunked":
                    await _relay_chunked_raw(client_reader, up_writer)
                else:
                    await _copy_exact(client_reader, up_writer, framing[1], "request body")

            if is_websocket:
                await self._websocket_handshake(up_reader, up_writer, client_reader, client_writer)
                response_started = True
                return

            raw_response = await _read_head(up_reader)
            status, reason, response_headers = _parse_response_head(raw_response)
            while 100 <= status < 200 and status != 101:
                if status == 100:
                    # The client already got our 100 when it used Expect.
                    pass
                else:
                    client_writer.write(raw_response)
                    await client_writer.drain()
                raw_response = await _read_head(up_reader)
                status, reason, response_headers = _parse_response_head(raw_response)

            body_mode, response_length, clean_headers = self._prepare_response_headers(
                method, status, response_headers
            )
            await _write_head(client_writer, status, reason, clean_headers)
            response_started = True

            if body_mode == "chunked":
                await _relay_chunked_plain(up_reader, client_writer)
            elif body_mode == "length":
                await _copy_exact(up_reader, client_writer, response_length, "response body")
            elif body_mode == "close":
                await _copy_until_eof(up_reader, client_writer)
            # body_mode is None for HEAD / 204 / 304.
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        except UpstreamFailure as exc:
            log(f"upstream failure: {exc}")
            if not response_started:
                try:
                    await _send_simple(client_writer, 502, GATEWAY_ERROR_BODY)
                except Exception:
                    pass
        except BadRequest as exc:
            log(f"bad request: {exc}")
            if not response_started:
                try:
                    await _send_simple(client_writer, 400, "bad request")
                except Exception:
                    pass
        except Exception as exc:
            log(f"proxy error: {type(exc).__name__}")
            if not response_started:
                try:
                    await _send_simple(client_writer, 502, GATEWAY_ERROR_BODY)
                except Exception:
                    pass
        finally:
            try:
                up_writer.close()
                await up_writer.wait_closed()
            except Exception:
                pass

    def _prepare_response_headers(self, method, status, headers):
        connection_tokens = _connection_tokens(headers)
        content_length = None
        if not (method == b"HEAD" or status in (204, 304) or 100 <= status < 200):
            try:
                content_length = _parse_content_length(headers)
            except BadRequest:
                content_length = None
            te_values = _headers_named(headers, b"transfer-encoding")
            chunked = False
            if te_values:
                tokens = []
                for value in te_values:
                    tokens.extend(token.strip().lower() for token in value.split(b",") if token.strip())
                if tokens == [b"chunked"]:
                    chunked = True
                else:
                    raise UpstreamFailure("unsupported response transfer-encoding")
            if chunked:
                content_length = None
                body_mode = "chunked"
            elif content_length is not None:
                body_mode = "length"
            else:
                body_mode = "close"
        else:
            body_mode = None

        clean = []
        for name, value in headers:
            lowered = name.lower()
            if lowered in HOP_BY_HOP or lowered in connection_tokens:
                continue
            if lowered in (b"content-length", b"transfer-encoding"):
                continue
            clean.append((name, value))

        if body_mode == "length" and content_length is not None:
            clean.append((b"Content-Length", str(content_length).encode("ascii")))
        clean.append((b"Connection", b"close"))
        return body_mode, content_length, clean

    async def _websocket_handshake(self, up_reader, up_writer, client_reader, client_writer):
        try:
            raw = await _read_head(up_reader)
            status, _reason_text, _headers = _parse_response_head(raw)
            _log_req(status)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, UpstreamFailure):
            await _send_simple(client_writer, 502, GATEWAY_ERROR_BODY)
            return

        if status != 101:
            client_writer.write(raw)
            await client_writer.drain()
            return

        client_writer.write(raw)
        await client_writer.drain()
        await self._bridge(client_reader, up_writer, up_reader, client_writer)

    async def _bridge(self, a_reader, a_writer, b_reader, b_writer):
        task_a = asyncio.create_task(_pipe(a_reader, a_writer))
        task_b = asyncio.create_task(_pipe(b_reader, b_writer))
        try:
            done, pending = await asyncio.wait(
                {task_a, task_b}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                try:
                    task.result()
                except (ConnectionError, asyncio.CancelledError):
                    pass
        finally:
            for task in (task_a, task_b):
                if not task.done():
                    task.cancel()
            try:
                a_writer.close()
            except Exception:
                pass
            try:
                b_writer.close()
            except Exception:
                pass

    async def shutdown(self):
        if self._server is not None:
            self._server.close()
        for writer in list(self._writers):
            try:
                writer.close()
            except Exception:
                pass
        if self._server is not None:
            try:
                await asyncio.wait_for(self._server.wait_closed(), 2.0)
            except (asyncio.TimeoutError, Exception):
                pass


def _make_code(fixed):
    if fixed is None:
        return secrets.token_hex(16)
    if not fixed or not fixed.isascii() or any(char in fixed for char in "/?#") or any(char.isspace() for char in fixed):
        raise SystemExit("--code must be a non-empty URL path segment (ASCII, no slash/query/fragment/space)")
    return fixed


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Loopback reverse proxy for the DSH phone gateway")
    parser.add_argument("--listen-port", type=int, default=8770)
    parser.add_argument("--upstream-port", type=int, default=8765)
    parser.add_argument("--code-ttl", type=int, default=300)
    parser.add_argument("--lan-listen-port", type=int, default=0)
    parser.add_argument("--lan-ttl", type=int, default=7200)
    parser.add_argument("--code", default=None)
    # 局域网常驻入口（与公网隧道解耦）：--lan-only 只开局域网监听；
    # --lan-code 复用已有口令（重载/重发都不换链接），不传则按原机制随机生成。
    parser.add_argument("--lan-only", action="store_true")
    parser.add_argument("--lan-code", default=None)
    args = parser.parse_args(argv)
    for name, port in (("--listen-port", args.listen_port), ("--upstream-port", args.upstream_port)):
        if not 0 <= port <= 65535:
            parser.error(f"{name} must be between 0 and 65535")
    if not args.lan_only and args.listen_port < 1:
        parser.error("--listen-port must be between 1 and 65535")
    if args.code_ttl < 0:
        parser.error("--code-ttl must be >= 0")
    if not 0 <= args.lan_listen_port <= 65535:
        parser.error("--lan-listen-port must be between 0 and 65535")
    if args.lan_ttl < 0:
        parser.error("--lan-ttl must be >= 0")
    args.code = _make_code(args.code)
    return args


async def _close_after(server, seconds, label):
    """TTL 到点直接关监听（局域网入口用：过期后端口不开，而不是留个 403）。"""
    if seconds <= 0:
        log(f"{label} ttl unlimited, listener kept open")
        return
    try:
        await asyncio.sleep(max(0, seconds))
    except asyncio.CancelledError:
        return
    log(f"{label} ttl reached, closing listener")
    try:
        server.close()
        await asyncio.wait_for(server.wait_closed(), 2.0)
    except Exception:
        pass


async def _run(args):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass

    # --lan-only：只起「局域网入口」的常驻进程（与公网隧道解耦），不绑回环监听。
    proxy = None
    server = None
    if not args.lan_only:
        proxy = GatewayProxy(args.listen_port, args.upstream_port, args.code, args.code_ttl)
        server = await asyncio.start_server(
            proxy.handle_client, BIND_HOST, args.listen_port, limit=MAX_HEADER_BYTES)
        proxy._server = server

    lan_proxy = None
    lan_server = None
    lan_task = None
    lan_code = _make_code(args.lan_code) if args.lan_code else args.code
    if args.lan_listen_port:
        # 旧的合并模式（无 --lan-code）局域网口令仍跟公网 code_ttl；
        # 新的常驻入口用自己的 lan_ttl（0 = 不限期）。
        lan_code_ttl = args.lan_ttl if (args.lan_only or args.lan_code) else args.code_ttl
        lan_proxy = GatewayProxy(args.lan_listen_port, args.upstream_port, lan_code, lan_code_ttl)
        lan_server = await asyncio.start_server(
            lan_proxy.handle_client, LAN_BIND, args.lan_listen_port, limit=MAX_HEADER_BYTES)
        if args.lan_ttl > 0:
            lan_task = asyncio.ensure_future(_close_after(lan_server, args.lan_ttl, "lan entry"))
        else:
            log("lan entry ttl unlimited, listener kept open")
    print(json.dumps({
        "ready": True,
        "listen_port": None if args.lan_only else args.listen_port,
        "lan_listen_port": args.lan_listen_port or None,
        "code": lan_code if args.lan_only else args.code,
    }, ensure_ascii=True), flush=True)
    if server is not None:
        log(f"listening on {BIND_HOST}:{args.listen_port} -> {BIND_HOST}:{args.upstream_port} (ttl={args.code_ttl}s)")
    if lan_server is not None:
        log(f"lan entry on {LAN_BIND}:{args.lan_listen_port} (ttl={args.lan_ttl}s)")

    try:
        await stop.wait()
    finally:
        log("shutting down")
        if lan_task is not None:
            lan_task.cancel()
        if lan_server is not None:
            try:
                lan_server.close()
                await asyncio.wait_for(lan_server.wait_closed(), 2.0)
            except (asyncio.TimeoutError, Exception):
                pass
        if lan_proxy is not None:
            await lan_proxy.shutdown()
        if proxy is not None:
            await proxy.shutdown()


def main(argv=None):
    args = parse_args(argv)
    try:
        asyncio.run(_run(args))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
