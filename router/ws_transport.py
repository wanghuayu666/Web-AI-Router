#!/usr/bin/env python3
"""WebSocket 帧传输封装（支持 RFC 6455 多帧分片重组）与本地鉴权 Token 初始化。"""
import asyncio
import base64
import hashlib
import http
import json
import os
import secrets
import struct
from pathlib import Path

WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_WS_MSG_BYTES = 16 * 1024 * 1024


async def accept_ws_handshake(writer, headers):
    """发送 RFC 6455 101 握手升级响应。"""
    acc = base64.b64encode(hashlib.sha1((headers.get("sec-websocket-key", "") + WS_MAGIC).encode()).digest()).decode()
    writer.write(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n".encode())
    await writer.drain()


def load_history(history_file):
    """读取持久化的最近对话记录列表。"""
    if history_file.exists():
        try:
            data = json.loads(history_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data[-120:]
        except Exception:
            pass
    return []


def save_history(history_file, messages):
    """原子保存最近对话记录至本地磁盘。"""
    try:
        history_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = history_file.with_name(".tmp_messages.json")
        tmp.write_text(json.dumps(messages, ensure_ascii=False), encoding="utf-8")
        tmp.replace(history_file)
    except Exception:
        pass


def load_or_create_token(data_dir=None):
    """读取或初始化 <data_dir>/token（权限 0600），默认 ~/.webai-router。"""
    d = Path(data_dir) if data_dir else (Path.home() / ".webai-router")
    d.mkdir(parents=True, exist_ok=True)
    f = d / "token"
    if f.exists() and f.read_text(encoding="utf-8").strip():
        return f.read_text(encoding="utf-8").strip()
    tok = secrets.token_hex(16)
    f.write_text(tok + "\n", encoding="utf-8")
    os.chmod(f, 0o600)
    return tok


def write_http_response(writer, code, ctype, body, extra_hdrs=""):
    """写入标准 HTTP/1.1 响应报文。"""
    try:
        reason = http.HTTPStatus(code).phrase
    except ValueError:
        reason = "OK"
    head = (
        f"HTTP/1.1 {code} {reason}\r\n"
        f"Content-Type: {ctype}\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"{extra_hdrs}Connection: close\r\n\r\n"
    ).encode()
    writer.write(head + body)


class WSClient:
    """带写锁与分片重组的异步 WebSocket 客户端连接封装。"""

    def __init__(self, reader, writer, client_id, browser_label):
        self.reader, self.writer = reader, writer
        self.client_id, self.browser_label = client_id, browser_label
        self.closed = False
        self._send_lock = asyncio.Lock()

    async def send_json(self, payload):
        if self.closed:
            return
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        frame = bytearray([0x81])
        n = len(data)
        if n < 126:
            frame.append(n)
        elif n < 65536:
            frame.append(126)
            frame.extend(struct.pack("!H", n))
        else:
            frame.append(127)
            frame.extend(struct.pack("!Q", n))
        frame.extend(data)
        async with self._send_lock:
            if not self.closed:
                self.writer.write(frame)
                await self.writer.drain()

    async def _send_pong(self, payload=b""):
        async with self._send_lock:
            if not self.closed:
                frame = bytearray([0x8A, len(payload) & 0x7F]) + payload[:125]
                self.writer.write(frame)
                await self.writer.drain()

    async def _read_single_frame(self):
        hdr = await self.reader.readexactly(2)
        fin = (hdr[0] & 0x80) != 0
        op = hdr[0] & 0x0F
        masked = (hdr[1] & 0x80) != 0
        n = hdr[1] & 0x7F
        if n == 126:
            n = struct.unpack("!H", await self.reader.readexactly(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", await self.reader.readexactly(8))[0]
        if n > MAX_WS_MSG_BYTES:
            raise ValueError(f"ws frame too large: {n}")
        mask = await self.reader.readexactly(4) if masked else b""
        buf = bytearray(await self.reader.readexactly(n))
        if masked:
            for i in range(n):
                buf[i] ^= mask[i % 4]
        return fin, op, bytes(buf)

    async def read_message(self):
        """读取完整 WebSocket 消息，自动重组 FIN=0 与 op=0x0 延续分片并响应控制帧。"""
        msg_op, chunks, total = None, [], 0
        while True:
            fin, op, payload = await self._read_single_frame()
            if op == 0x8:
                return 0x8, b""
            if op == 0x9:
                await self._send_pong(payload)
                continue
            if op == 0xA:
                continue
            if op in (0x1, 0x2):
                msg_op = op
                chunks = [payload]
                total = len(payload)
            elif op == 0x0:
                if msg_op is None:
                    continue
                total += len(payload)
                if total > MAX_WS_MSG_BYTES:
                    raise ValueError(f"ws message too large: {total}")
                chunks.append(payload)
            else:
                continue
            if fin and msg_op is not None:
                return msg_op, b"".join(chunks)
