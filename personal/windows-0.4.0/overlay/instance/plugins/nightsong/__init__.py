"""私聊或群聊点歌时，随机挑一首晚安曲作为语音发送。"""

import asyncio
import random
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from len_bot.plugin import Audio, Invocation, Plugin, PluginContext, Text, regex

# 宿主对整条正文做 fullmatch。要求「想／要／来／放／唱／点／有／听」这类意向词出现在歌名之前，
# 这样「昨天那首晚安曲挺好听」「这首歌是晚安曲吗」这类转述不会被当成点歌；
# 歌名前面允许多达 12 个字的称呼和铺垫（「宝宝我要听今日份…」），后面允许语气词和标点。
PATTERN = (
    r"(?!.*(?:[「」『』“”\"‘’]|[他她你谁]说|说过|转述|什么意思|怎么理解|这句话))"
    r"(?!.*[不别没](?:想听|要听|想|要|来|放|播|点|唱|整|有|听))"
    r"[^\n]{0,12}?"
    r"(?:想听|要听|想|要|来|放|播|点|唱|整|有|听)"
    r"[^\n]{0,8}?"
    r"(?:晚安曲|晚安歌)"
    r"[^\n]{0,12}"
)

SOURCE_SUFFIXES = {".flac", ".mp3", ".m4a", ".aac", ".wav", ".ogg", ".opus"}


class NightSong(Plugin):
    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._home = Path(__file__).parent

    # ---------- 路径 ----------

    def _path(self, key: str, default: str) -> Path:
        raw = str(self.ctx.config.get(key) or default).strip()
        path = Path(raw)
        return path if path.is_absolute() else self._home / path

    def _sources(self) -> list[Path]:
        folder = self._path("audio_dir", "audio")
        if not folder.is_dir():
            return []
        return sorted(p for p in folder.iterdir()
                      if p.is_file() and p.suffix.lower() in SOURCE_SUFFIXES)

    def _cache_dir(self) -> Path:
        folder = self._path("cache_dir", "cache")
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    # ---------- 转码 ----------

    def _convert(self, source: Path, target: Path) -> None:
        """flac/wav 必须转；已经是 aac/m4a 的复制一份并统一命名，方便下次直接命中缓存。"""
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.suffix.lower() in {".m4a", ".aac"}:
            target.write_bytes(source.read_bytes())
            return
        ffmpeg = str(self.ctx.config.get("ffmpeg") or "ffmpeg").strip() or "ffmpeg"
        if "/" in ffmpeg or "\\" in ffmpeg:
            ffmpeg = str(self._path("ffmpeg", "ffmpeg"))
        subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
             "-vn", "-ac", "1", "-ar", "24000", "-c:a", "aac", "-b:a", "64k", str(target)],
            check=True, timeout=300, capture_output=True,
        )

    def _convert_cached(self, source: Path, target: Path) -> None:
        # Only publish complete files. A failed/parallel conversion cannot leave a partial cache hit.
        with TemporaryDirectory(dir=target.parent, prefix=".nightsong-") as folder:
            staged = Path(folder) / target.name
            self._convert(source, staged)
            if not staged.is_file() or staged.stat().st_size == 0:
                raise RuntimeError("转码未生成可用音频")
            staged.replace(target)

    async def _prepare(self, source: Path) -> Path:
        target = self._cache_dir() / (source.stem + ".m4a")
        if target.is_file():
            cached = target.stat()
            if cached.st_size > 0 and cached.st_mtime_ns >= source.stat().st_mtime_ns:
                return target
        await asyncio.to_thread(self._convert_cached, source, target)
        return target

    async def _fail(self, scene: str, reply_to: str | None, reason: str) -> str:
        # Best effort, once only: the same platform fault may also prevent a text reply.
        fallback = str(self.ctx.config.get("fail_reply") or "").strip()
        if not fallback:
            return reason
        try:
            sent = await self.ctx.send_parts(scene, [Text(fallback)], reply_to=reply_to)
        except Exception as error:
            return f"{reason}；文字兜底失败（{type(error).__name__}）"
        if sent.status != "sent":
            return f"{reason}；文字兜底未确认（{sent.status}）"
        return f"{reason}；已发送文字兜底"

    @regex(PATTERN, "被要求来首晚安曲时随机发一首语音")
    async def on_asked(self, ctx: Invocation, match) -> str | None:
        message = ctx.message
        if message is None:
            return None
        scene, reply_to = message.scene, message.platform_message_id
        # Normally checked by the host before it claims the message. Keep a send-side guard too.
        if (scene.split(":", 2)[1] == "group" and self.ctx.config.get("require_mention", True)
                and not any(segment.type == "mention" and str(segment.data.get("user")) == message.bot_id
                            for segment in message.segments)):
            return None

        try:
            sources = self._sources()
        except OSError as error:
            return await self._fail(scene, reply_to, f"无法读取晚安曲目录（{type(error).__name__}）")
        if not sources:
            return await self._fail(scene, reply_to, "晚安曲文件夹里没有可用音频")

        source = random.choice(sources)
        try:
            audio = await self._prepare(source)
        except Exception as error:
            return await self._fail(scene, reply_to, f"转码失败（{type(error).__name__}）")

        try:
            sent = await self.ctx.send_parts(scene, [Audio(str(audio))], reply_to=reply_to)
        except Exception as error:
            return await self._fail(scene, reply_to, f"语音发送失败（{type(error).__name__}）")
        if sent.status != "sent":
            return await self._fail(scene, reply_to, f"语音发送未确认（{sent.status}）")
        return f"发了《{source.stem}》"
