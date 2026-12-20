"""撤回已启用的 OneBot 群中的指定图片。

先比精确图片 ID 或已下载的首帧指纹；未知图片在后台识别。撤回按群和消息 ID 去重，
不同消息即使发布同一张图也分别处理。首次遇到未知图片仍可能触发模型。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import math
import re
from pathlib import Path

from PIL import Image

from len_bot.next.platform.onebot import OneBotCallError
from len_bot.plugin import ChatMessage, Invocation, Plugin, PluginContext, background, on_message

# pHash 的工作尺寸：缩到 32x32 灰度后做 DCT，取左上 8x8 低频系数。
SIZE = 32
LOW = 8
MAX_IMAGE_BYTES = 20_000_000
# QQ 图片链接的可用期很短，后台只处理这段时间内的新消息。
FRESH_SECONDS = 90
RETRACT_RETRY_SECONDS = 2
DEFAULT_SCAN_LIMIT = 40
# v2 stores successful fingerprints only. Old booleans may include failed downloads.
KV_FINGERPRINTS = "image_fingerprints_v2"
MAX_FINGERPRINTS = 4096
DOWNLOAD_RETRY_SECONDS = 20
STABLE_IMAGE_ID = re.compile(r"[0-9A-F]{32}")


def _retryable_retraction(error: OneBotCallError) -> bool:
    # LenBot 0.4.0 also uses submitted=False for encoding errors and some send failures.
    # Only accept the adapter's known pre-send connection errors; fail closed for other errors.
    if error.submitted is not False:
        return False
    detail = str(error)
    return detail in {
        "OneBot WebSocket is not connected; request was not sent",
        "Verified OneBot WebSocket is no longer connected; request was not sent",
    } or detail.startswith(("ConnectError: ", "ConnectTimeout: ", "PoolTimeout: "))


def _dct_matrix(n: int) -> list[list[float]]:
    rows = []
    for u in range(n):
        scale = (1 / math.sqrt(2)) if u == 0 else 1.0
        rows.append([scale * math.cos((2 * x + 1) * u * math.pi / (2 * n)) * math.sqrt(2 / n)
                     for x in range(n)])
    return rows


COS = _dct_matrix(SIZE)


def _dct2(block: list[list[int]]) -> list[list[float]]:
    rows = [[sum(COS[u][x] * block[y][x] for x in range(SIZE)) for u in range(SIZE)] for y in range(SIZE)]
    return [[sum(COS[v][y] * rows[y][u] for y in range(SIZE)) for v in range(SIZE)] for u in range(SIZE)]


def first_frame(data: bytes) -> Image.Image:
    """动图统一取第一帧，静态图原样返回；视频之类 PIL 打不开的格式会抛异常。"""
    image = Image.open(io.BytesIO(data))
    if getattr(image, "is_animated", False):
        image.seek(0)
    return image.convert("RGB")


def phash(image: Image.Image) -> int:
    """64 位感知指纹：缩到 32x32 灰度 → DCT → 左上 8x8 低频（去掉直流）→ 按中位数二值化。"""
    gray = image.convert("L").resize((SIZE, SIZE), Image.LANCZOS)
    pixels = list(gray.tobytes())
    block = [pixels[row * SIZE:(row + 1) * SIZE] for row in range(SIZE)]
    coefficients = _dct2(block)
    values = [coefficients[u][v] for u in range(LOW) for v in range(LOW)][1:]
    ordered = sorted(values)
    middle = (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2
    bits = 0
    for index, value in enumerate(values):
        if value > middle:
            bits |= 1 << index
    return bits


def hamming(left: int, right: int) -> int:
    return (left ^ right).bit_count()


def image_id(segment_data: dict) -> str:
    """QQ 的图片标识：``file`` 去掉扩展名后的大写值；拿不到时为空串。"""
    name = str(segment_data.get("file") or "")
    return name.rsplit(".", 1)[0].upper() if name else ""


class ImageGuard(Plugin):
    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._home = Path(__file__).parent
        self._library_ids: set[str] = set()
        self._library_hashes: list[int] = []
        self._fingerprints: dict[str, int] = {}
        self._cache_dirty = False
        self._failed_downloads: dict[tuple[str, str, int], float] = {}
        self._retracting: set[tuple[str, str]] = set()
        self._recent_retractions: dict[tuple[str, str], float] = {}
        self._ready = False

    # ---------- 图库 ----------

    def _library(self) -> Path:
        return self._home / "banned"

    def _load_library(self) -> None:
        """读图库：文件名（字节 MD5）进精确表，第一帧 pHash 进感知表。"""
        folder = self._library()
        ids: set[str] = set()
        hashes: list[int] = []
        if folder.is_dir():
            for path in sorted(folder.iterdir()):
                if not path.is_file() or path.suffix.lower() not in {".gif", ".png", ".jpg", ".jpeg", ".webp"}:
                    continue
                data = path.read_bytes()
                ids.add(hashlib.md5(data).hexdigest().upper())
                try:
                    hashes.append(phash(first_frame(data)))
                except Exception as error:
                    self.ctx.log.warning("图库 %s 无法读取：%s", path.name, error)
        self._library_ids, self._library_hashes = ids, hashes
        self._ready = bool(ids or hashes)

    async def start(self) -> None:
        self._load_library()
        stored = await self.ctx.get_kv(KV_FINGERPRINTS, {})
        if isinstance(stored, dict):
            for identifier, fingerprint in stored.items():
                if STABLE_IMAGE_ID.fullmatch(identifier) and type(fingerprint) is int and 0 <= fingerprint < (1 << 63):
                    self._remember(identifier, fingerprint)
            self._cache_dirty = False
        self.ctx.log.info("图片守卫就绪：图库 %d 张，已缓存指纹 %d 张",
                          len(self._library_hashes), len(self._fingerprints))

    def _threshold(self) -> int:
        try:
            return int(self.ctx.config.get("hash_threshold", 8))
        except (TypeError, ValueError):
            return 8

    def _exempt(self, message: ChatMessage) -> bool:
        exempt = self.ctx.config.get("exempt_uids") or []
        return message.sender.uid in {str(item) for item in exempt}

    def _eligible(self, message: ChatMessage) -> bool:
        return (self._ready and message.scene.startswith("onebot:group:") and bool(message.platform_message_id)
                and not message.is_self and not message.recalled and not self._exempt(message))

    def _matches(self, fingerprint: int) -> bool:
        limit = self._threshold()
        return any(hamming(fingerprint, banned) <= limit for banned in self._library_hashes)

    def _remember(self, identifier: str, fingerprint: int) -> None:
        if identifier not in self._fingerprints and len(self._fingerprints) >= MAX_FINGERPRINTS:
            del self._fingerprints[next(iter(self._fingerprints))]
        self._fingerprints[identifier] = fingerprint
        self._cache_dirty = True

    def _known_match(self, message: ChatMessage) -> bool:
        for segment in message.segments:
            if segment.type == "image":
                identifier = image_id(segment.data)
                fingerprint = self._fingerprints.get(identifier)
                if identifier in self._library_ids or (fingerprint is not None and self._matches(fingerprint)):
                    return True
        return False

    def message_probe(self, ctx: PluginContext, message: ChatMessage) -> bool:
        return self._eligible(message) and self._known_match(message)

    async def _retract_once(self, message: ChatMessage) -> str | None:
        scene, message_id = message.scene, message.platform_message_id
        key = (scene, message_id)
        if key in self._retracting or self._recent_retractions.get(key, 0) > self.ctx.host.now():
            return None
        self._retracting.add(key)
        retried = False
        params = {"message_id": message_id}
        try:
            try:
                receipt = await self.ctx.call_action(scene, "delete_msg", params)
            except OneBotCallError as error:
                if not _retryable_retraction(error):
                    raise
                await asyncio.sleep(RETRACT_RETRY_SECONDS)
                if (message.time < self.ctx.host.now() - FRESH_SECONDS or not self._eligible(message)
                        or self.ctx.host.scene_closed(scene)):
                    raise
                # Keep the same dedup lock. The host rechecks scope, permissions and recall state.
                retried = True
                self.ctx.log.info("图片守卫撤回请求未发送，正重试一次")
                receipt = await self.ctx.call_action(scene, "delete_msg", params)
            # The host also validates this. Keep the plugin honest even on an older host or a test adapter.
            if (not isinstance(receipt, dict) or receipt.get("status") != "ok"
                    or type(receipt.get("retcode")) is not int or receipt["retcode"] != 0):
                raise RuntimeError("OneBot 未确认撤回")
        except Exception as error:
            # An uncertain outcome is not success. Never send another request after it.
            self.ctx.log.warning("图片守卫撤回未确认（%s）", type(error).__name__)
            return "已重试一次，撤回仍未确认。" if retried else "撤回未确认，未自动重试。"
        else:
            self.ctx.log.info("图片守卫撤回已获 OneBot 确认")
            return "已撤回。"
        finally:
            self._recent_retractions[key] = self.ctx.host.now() + FRESH_SECONDS
            self._retracting.discard(key)

    @on_message("图库中的图片")
    async def retract(self, ctx: Invocation) -> str | None:
        message = ctx.message
        if message is None or message.scene != ctx.scene or not self.message_probe(ctx.plugin, message):
            return None
        return await self._retract_once(message)

    async def _discover(self, ctx: PluginContext, message: ChatMessage) -> int | None:
        if self._known_match(message):
            return None
        for index, segment in enumerate(message.segments):
            if segment.type != "image":
                continue
            identifier = image_id(segment.data)
            if identifier in self._fingerprints:
                continue
            key = (message.scene, message.platform_message_id, index)
            if self._failed_downloads.get(key, 0) > ctx.host.now():
                continue
            try:
                data = await ctx.fetch_media(message.scene, segment, max_bytes=MAX_IMAGE_BYTES)
                fingerprint = await asyncio.to_thread(lambda: phash(first_frame(data)))
            except Exception as error:
                # An expired link belongs to this message, not to every future post of the image.
                self._failed_downloads[key] = ctx.host.now() + DOWNLOAD_RETRY_SECONDS
                ctx.log.warning("图片守卫识别未完成（%s），未写入图片缓存", type(error).__name__)
                continue
            self._failed_downloads.pop(key, None)
            if STABLE_IMAGE_ID.fullmatch(identifier):
                self._remember(identifier, fingerprint)
            if self._matches(fingerprint):
                return fingerprint
        return None

    @background("10s")
    async def scan(self, ctx: PluginContext) -> None:
        if not self._ready:
            return
        limit = ctx.config.get("scan_limit", DEFAULT_SCAN_LIMIT)
        if type(limit) is not int or not 5 <= limit <= 200:
            limit = DEFAULT_SCAN_LIMIT
        now = ctx.host.now()
        self._failed_downloads = {key: until for key, until in self._failed_downloads.items() if until > now}
        self._recent_retractions = {key: until for key, until in self._recent_retractions.items() if until > now}
        pending: list[tuple[ChatMessage, int | None]] = []
        for scene in ctx.scenes:
            if not scene.startswith("onebot:group:"):
                continue
            # The manifest permits 200; PluginContext.recent_messages caps its wrapper at 100.
            for message in ctx.host.recent_messages(ctx.name, scene, limit):
                if (message.scene != scene or message.time < now - FRESH_SECONDS or not self._eligible(message)
                        or (scene, message.platform_message_id) in self._recent_retractions
                        or (scene, message.platform_message_id) in self._retracting):
                    continue
                pending.append((message, await self._discover(ctx, message)))

        # A later copy with a working link may identify an earlier copy whose link expired.
        # Apply the result to each message in the snapshot, not just to the message that supplied bytes.
        for message, fingerprint in pending:
            matched = (fingerprint is not None and self._matches(fingerprint)) or self._known_match(message)
            if self._eligible(message) and matched:
                await self._retract_once(message)
        if self._cache_dirty:
            await ctx.set_kv(KV_FINGERPRINTS, self._fingerprints)
            self._cache_dirty = False
