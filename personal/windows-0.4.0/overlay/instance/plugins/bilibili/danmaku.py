"""Read public live-room chat; forward only messages whose sender UID is the room owner's."""

import asyncio
from collections import deque
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
import json
import logging
import re
import struct
import zlib

from .live_protocol import Sample, Subscription
from len_bot.plugin import Mention, Text

BATCH_SECONDS = 120
MAX_BATCH_LINES = 40
MAX_FRAME = 4 * 1024 * 1024
SHANGHAI = timezone(timedelta(hours=8))
HEADER = struct.Struct('>IHHII')
HOST = re.compile(r'[a-z0-9-]+[.]chat[.]bilibili[.]com', re.ASCII)


@dataclass(frozen=True)
class Danmaku:
    text: str
    id: str | None
    at: float | None


def owner_message(event: object, uid: int) -> Danmaku | None:
    if not isinstance(event, dict) or not isinstance(cmd := event.get('cmd'), str) or cmd.split(':', 1)[0] != 'DANMU_MSG':
        return None
    info = event.get('info')
    if not isinstance(info, list) or len(info) < 3:
        return None
    meta, text, sender = info[:3]
    if (not isinstance(sender, list) or not sender or type(sender[0]) is not int or sender[0] != uid
            or not isinstance(text, str) or not text.strip() or len(text) > 500):
        return None
    ident = at = None
    if isinstance(meta, list):
        if len(meta) > 4 and type(stamp := meta[4]) is int and 1_000_000_000_000 <= stamp <= 4_000_000_000_000:
            at = stamp / 1000
        if len(meta) > 15 and isinstance(box := meta[15], dict) and isinstance(extra := box.get('extra'), str) and len(extra) <= 32_768:
            try:
                extra = json.loads(extra)
            except (ValueError, RecursionError):
                extra = None
            if isinstance(extra, dict) and isinstance(value := extra.get('id_str'), str) and 0 < len(value) <= 128:
                ident = value
    return Danmaku(text, ident, at)


def scope_for(sample: Sample, at: float) -> str:
    if sample.room.live_status == 1:
        return 'live:' + str(int(sample.started_at.timestamp()))
    return 'day:' + datetime.fromtimestamp(at, SHANGHAI).date().isoformat()


@dataclass
class Window:
    due: float
    lines: list[str]
    omitted: int = 0


class Batcher:
    """Persistent bounded first-use/ID records, with non-sliding in-memory batches."""

    def __init__(self, saved: object):
        saved = saved if isinstance(saved, dict) else {}

        def values(key, length, limit):
            value = saved.get(key)
            if isinstance(value, list):
                return [item for item in value[-limit:] if isinstance(item, str) and 0 < len(item) <= length]
            return []

        self.scopes = deque(values('scopes', 32, 128), maxlen=128)
        self.ids = deque(values('ids', 128, 512), maxlen=512)
        self.windows: dict[str, Window] = {}
        self.dirty = False

    def offer(self, scope: str, message: Danmaku, now: float) -> bool:
        if message.id and message.id in self.ids:
            return False
        if message.id:
            self.ids.append(message.id)
            self.dirty = True
        first = scope not in self.scopes
        window = self.windows.setdefault(scope, Window(now + BATCH_SECONDS, []))
        if first:
            self.scopes.append(scope)
            self.dirty = True
        elif len(window.lines) < MAX_BATCH_LINES:
            window.lines.append(message.text)
        else:
            window.omitted += 1
        return first

    def ready(self, now: float) -> list[tuple[str, list[str], int]]:
        results = []
        for scope, window in tuple(self.windows.items()):
            if window.due <= now:
                del self.windows[scope]
                if window.lines:
                    results.append((scope, window.lines, window.omitted))
                    # Keep the cadence while queued traffic is active; never send an empty batch.
                    self.windows[scope] = Window(now + BATCH_SECONDS, [])
        return results

    def persisted(self) -> dict:
        return {'scopes': list(self.scopes), 'ids': list(self.ids)}


def packet(op: int, data: bytes, version: int = 1) -> bytes:
    return HEADER.pack(HEADER.size + len(data), HEADER.size, version, op, 1) + data


def packets(raw: bytes):
    budget = MAX_FRAME

    def parse(data: bytes, depth: int):
        nonlocal budget
        if len(data) > MAX_FRAME or depth > 2:
            raise ValueError('弹幕数据超过限制')
        pos = 0
        while pos < len(data):
            if len(data) - pos < HEADER.size:
                raise ValueError('弹幕封包长度不足')
            size, header, version, op, _ = HEADER.unpack_from(data, pos)
            if not HEADER.size <= header <= size <= len(data) - pos:
                raise ValueError('弹幕封包长度无效')
            body = data[pos + header:pos + size]
            pos += size
            if version == 2:
                try:
                    decoder = zlib.decompressobj()
                    clear = decoder.decompress(body, budget + 1)
                except zlib.error as error:
                    raise ValueError('弹幕封包无法解压') from error
                if len(clear) > budget or not decoder.eof or decoder.unused_data:
                    raise ValueError('弹幕封包压缩数据无效')
                budget -= len(clear)
                yield from parse(clear, depth + 1)
            elif version in (0, 1):
                yield op, body

    yield from parse(raw, 0)


async def room_events(item: Subscription, real_id: int, config, on_ready):
    """Use the already installed SDK for official discovery and the host's WebSocket client for chat."""
    from bilibili_api import Credential, live
    from bilibili_api.utils.network import get_buvid
    from websockets.asyncio.client import connect
    from websockets.exceptions import WebSocketException

    cred = Credential(sessdata=config['sessdata'], dedeuserid=str(config['account_uid']),
                      buvid3=config['buvid3'] or None)
    room = live.LiveRoom(real_id, credential=cred)
    async with asyncio.timeout(15):
        if await room.get_room_id() != real_id:
            raise ValueError('弹幕服务房号与订阅不符')
        discovery = await room.get_danmu_info()
        buvid = cred.buvid3 or (await get_buvid())[0]
    token = discovery.get('token')
    if not isinstance(token, str) or not token or not buvid:
        raise ValueError('B站没有返回弹幕连接凭据')
    hosts = []
    for row in discovery.get('host_list', []):
        if not isinstance(row, dict):
            continue
        host, port = row.get('host'), row.get('wss_port')
        if isinstance(host, str) and HOST.fullmatch(host) and type(port) is int and port in {443, 2245} and (host, port) not in hosts:
            hosts.append((host, port))
    if not hosts:
        raise ValueError('B站没有返回可用弹幕服务器')
    auth = packet(7, json.dumps(dict(uid=int(cred.dedeuserid), roomid=real_id, protover=2,
                                     platform='web', type=2, buvid=buvid, key=token)).encode())
    heartbeat = packet(2, b'[object Object]')
    clock = asyncio.get_running_loop().time
    for host, port in hosts[:3]:
        verified = False
        try:
            async with connect(f'wss://{host}:{port}/sub', origin='https://live.bilibili.com',
                               open_timeout=6, close_timeout=1, ping_interval=None, max_size=MAX_FRAME, max_queue=8) as ws:
                await ws.send(auth)
                auth_deadline = clock() + 8
                next_ping = last_pong = 0.0
                while True:
                    now = clock()
                    if verified:
                        if now >= last_pong + 65:
                            raise TimeoutError('弹幕心跳无回执')
                        if now >= next_ping:
                            await ws.send(heartbeat)
                            next_ping = now + 25
                        deadline = min(next_ping, last_pong + 65)
                    else:
                        if now >= auth_deadline:
                            raise TimeoutError('弹幕连接未收到认证回执')
                        deadline = auth_deadline
                    try:
                        async with asyncio.timeout_at(deadline):
                            frame = await ws.recv()
                    except TimeoutError:
                        continue
                    if not isinstance(frame, bytes):
                        continue
                    for op, body in packets(frame):
                        if op == 8 and not verified:
                            reply = json.loads(body)
                            if not isinstance(reply, dict) or reply.get('code') != 0:
                                raise ValueError('B站拒绝弹幕连接认证')
                            verified = True
                            last_pong = clock()
                            on_ready()
                        elif op == 3 and verified:
                            last_pong = clock()
                        elif op == 5 and verified:
                            try:
                                event = json.loads(body)
                            except (ValueError, RecursionError):
                                continue
                            if not isinstance(event, dict):
                                continue
                            if event.get('cmd') in ('LIVE', 'PREPARING'):
                                yield None
                            elif message := owner_message(event, item.uid):
                                yield message
        except (OSError, TimeoutError, ValueError, WebSocketException):
            if verified:
                raise
    raise RuntimeError('弹幕服务器均未通过连接或认证')


class DanmakuFeature:
    def _init_danmaku(self, ctx) -> None:
        self._danmaku_rooms = {}
        self._danmaku_supervisor = None
        self._danmaku_log = logging.getLogger('len_bot.plugins.bilibili.danmaku')

    async def _start_danmaku(self) -> None:
        # The panel reloads the plugin on config changes; chat may change subscribed scenes in-place.
        if any(item.danmaku for item in self.rooms):
            self._danmaku_supervisor = self.ctx.start_task('主播弹幕', self._danmaku_watch())

    async def _stop_danmaku(self) -> None:
        task = self._danmaku_supervisor
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _danmaku_targets(self, item: Subscription) -> tuple[str, ...]:
        return tuple(scene for current in self.rooms if current.danmaku and current.uid == item.uid
                     and current.room_id == item.room_id for scene in self.targets(current)
                     if scene.split(':', 2)[1] == 'group')

    def _danmaku_credentials(self) -> tuple | None:
        config = self.ctx.config
        if not (config['account_read_enabled'] and config['account_uid'] and config['sessdata']):
            return None
        return (config['account_uid'], config['sessdata'], config['buvid3'])

    async def _danmaku_watch(self) -> None:
        running = self._danmaku_rooms
        try:
            while True:
                credentials = self._danmaku_credentials()
                rooms = {item.room_id: item for item in self.rooms if item.danmaku and self._danmaku_targets(item)}
                if rooms and credentials is None:
                    self.report('主播弹幕登录', ValueError('主播弹幕推送需要在B站插件中扫码登录并开启账号读取'))
                for room_id, (item, old, task) in tuple(running.items()):
                    if credentials != old or room_id not in rooms or rooms[room_id].uid != item.uid or task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        del running[room_id]
                if credentials is not None:
                    for room_id, item in rooms.items():
                        if room_id not in running:
                            task = asyncio.create_task(self._danmaku_room(item, credentials))
                            running[room_id] = (item, credentials, task)
                await asyncio.sleep(3)
        finally:
            tasks = [entry[2] for entry in running.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            running.clear()

    async def _danmaku_room(self, item: Subscription, credentials: tuple) -> None:
        ctx = self.ctx
        key = f'danmaku_v1:{item.uid}:{item.room_id}'
        state = Batcher(await ctx.get_kv(key, {}))
        queue = asyncio.Queue(maxsize=128)
        config = dict(zip(('account_uid', 'sessdata', 'buvid3'), credentials))
        clock = asyncio.get_running_loop().time

        async def listen():
            delay = 5
            def ready():
                self._danmaku_log.info('房间 %s 弹幕连接已认证', item.room_id)
            while True:
                started = clock()
                try:
                    identity = await self.sample(item)
                    async with aclosing(room_events(item, identity.room.room_id, config, ready)) as stream:
                        async for message in stream:
                            try:
                                queue.put_nowait((identity.url, message))
                            except asyncio.QueueFull:
                                self.report(f'房间 {item.room_id} 主播弹幕积压', RuntimeError('弹幕队列已满，跳过新事件'))
                except Exception as error:
                    # Don't put discovery data, credentials, chat contents or websocket frames into logs.
                    self.report(f'房间 {item.room_id} 主播弹幕连接', RuntimeError(f'{type(error).__name__}，将自动重连'))
                if clock() - started > 30:
                    delay = 5
                await asyncio.sleep(delay)
                delay = min(delay * 2, 120)

        async def persist():
            if not state.dirty:
                return True
            try:
                await ctx.set_kv(key, state.persisted())
                state.dirty = False
                return True
            except Exception as error:
                self.report(f'房间 {item.room_id} 主播弹幕记账', RuntimeError(type(error).__name__))
                return False

        async def send(url, lines, omitted=0, *, first=False):
            current = next((r for r in self.rooms if r.room_id == item.room_id and r.uid == item.uid), item)
            targets = self._danmaku_targets(item)
            headline = f'{current.name}在直播间发了弹幕' if len(lines) == 1 and not omitted else f'{current.name}的直播间弹幕（{len(lines)+omitted} 条）'
            contents = '\n'.join(lines) if len(lines) == 1 else '\n'.join(f'{i + 1}. {line}' for i, line in enumerate(lines))
            if omitted:
                contents += f'\n（还有 {omitted} 条，超过单次推送上限）'
            parts = [Text(f'{headline}：\n{contents}\n{url}')]

            async def post(scene):
                if scene not in self._danmaku_targets(item) or self._danmaku_credentials() != credentials:
                    return
                try:
                    async with asyncio.timeout(12):
                        mention = first and current.danmaku_first_at_all and not scene.startswith('telegram:')
                        result = await ctx.send_parts(scene, [Mention('all'), *parts] if mention else parts)
                    if (result.status == 'failed' and mention
                            and scene in self._danmaku_targets(item) and self._danmaku_credentials() == credentials):
                        try:
                            async with asyncio.timeout(12):
                                result = await ctx.send_parts(scene, parts)
                        except Exception as error:
                            self.report(f'房间 {item.room_id} 主播弹幕发送', RuntimeError(type(error).__name__))
                            return
                    if result.status not in {'sent', 'simulated'}:
                        self.report(f'房间 {item.room_id} 主播弹幕发送', RuntimeError(f'投递状态 {result.status}，不自动重复发送'))
                except Exception as error:
                    self.report(f'房间 {item.room_id} 主播弹幕发送', RuntimeError(type(error).__name__))
            if self._danmaku_credentials() == credentials:
                await asyncio.gather(*(post(scene) for scene in targets))

        listener = asyncio.create_task(listen())
        fresh = None
        fresh_at = -100.0
        url = f'https://live.bilibili.com/{item.room_id}'
        try:
            while True:
                for _, lines, omitted in state.ready(clock()):
                    if await persist():
                        await send(url, lines, omitted)
                delay = min((max(0.0, w.due - clock()) for w in state.windows.values()), default=10.0)
                try:
                    async with asyncio.timeout(min(delay, 10.0)):
                        url, message = await queue.get()
                except TimeoutError:
                    await persist()
                    continue
                if message is None:
                    fresh = None
                    continue
                if not self._danmaku_targets(item) or (message.id and message.id in state.ids):
                    continue
                seen = ctx.now()
                if message.at is not None and message.at < seen - 120:
                    continue  # never replay the room's old chat after a reconnect
                if fresh is None or clock() - fresh_at >= 2:
                    try:
                        async with asyncio.timeout(8):
                            fresh = await self.sample(item)
                        fresh_at = clock()
                    except Exception as error:
                        fresh = None
                        self.report(f'房间 {item.room_id} 主播弹幕状态核对', RuntimeError(f'{type(error).__name__}，未猜测场次'))
                        continue
                at = message.at if message.at is not None and message.at <= seen + 5 else seen
                if fresh.started_at is not None and at < fresh.started_at.timestamp():
                    continue  # a delayed pre-live message must not consume the new live first
                if not self._danmaku_targets(item) or self._danmaku_credentials() != credentials:
                    continue
                scope = scope_for(fresh, at)
                for _, lines, omitted in state.ready(clock()):
                    if await persist():
                        await send(url, lines, omitted)
                if state.offer(scope, message, clock()) and await persist():
                    await send(url, [message.text], first=True)
        finally:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
