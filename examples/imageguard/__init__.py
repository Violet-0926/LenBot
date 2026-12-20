"""按 OneBot 图片段的已知文件标识匹配，不下载图片。"""

import re

from len_bot.plugin import ChatMessage, Invocation, Plugin, PluginContext, on_message

IMAGE_FILE = re.compile(r"([0-9a-fA-F]{32})(?:\.[a-zA-Z0-9]+)?")


class ImageGuard(Plugin):
    async def start(self) -> None:
        self.blocked = {item.strip().lower() for item in self.ctx.config["blocked_ids"]}
        self.exempt = {item.strip() for item in self.ctx.config["exempt_uids"]}

    def message_probe(self, ctx: PluginContext, message: ChatMessage) -> bool:
        if not self.blocked or message.sender.uid in self.exempt or not message.platform_message_id:
            return False
        for segment in message.segments:
            if segment.type != "image":
                continue
            file = segment.data.get("file")
            if isinstance(file, str) and (match := IMAGE_FILE.fullmatch(file)):
                if match[1].lower() in self.blocked:
                    return True
        return False

    @on_message("匹配已知图片 ID")
    async def retract(self, ctx: Invocation) -> str:
        try:
            await ctx.recall_message()
        except (PermissionError, ValueError, RuntimeError):
            return "图片守卫未确认撤回，未重试。"
        return "OneBot 已确认撤回请求。"
