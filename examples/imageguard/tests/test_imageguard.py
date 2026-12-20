import shutil
import tomllib
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

import pytest
from packaging.specifiers import SpecifierSet

from len_bot.plugin import Invocation, Segment, on_message
from len_bot.plugin_testing import PluginTest

ROOT = Path(__file__).parents[1]
KNOWN = "ab" * 16
IMAGE = Segment("image", {"file": KNOWN.upper() + ".gif"})
CONFIG = {"blocked_ids": [KNOWN]}


def test_manifest():
    assert (ROOT / "plugin.toml").is_file()
    manifest = tomllib.loads((ROOT / "plugin.toml").read_text(encoding="utf-8"))
    assert manifest["permissions"] == ["moderate"]
    assert manifest["chat_platforms"] == ["onebot"]
    assert "0.4.0" not in SpecifierSet(manifest["requires_lenbot"])
    if version("len-bot") == "0.4.0":
        with pytest.raises(ValueError, match="requires host"):
            PluginTest(ROOT)


@pytest.fixture
def package(tmp_path):
    directory = tmp_path / "imageguard"
    directory.mkdir()
    shutil.copyfile(ROOT / "__init__.py", directory / "__init__.py")
    text = (ROOT / "plugin.toml").read_text(encoding="utf-8")
    # 仅为带新接口、版本号尚未更新的开发宿主调整临时副本。
    if version("len-bot") == "0.4.0" and callable(on_message) and hasattr(Invocation, "recall_message"):
        spec = tomllib.loads(text)["requires_lenbot"]
        text = text.replace(f'"{spec}"', '"==0.4.0"', 1)
    (directory / "plugin.toml").write_text(text, encoding="utf-8")
    return directory


@pytest.mark.asyncio
async def test_empty_list_and_unknown_files_pass_through(package):
    async with PluginTest(package) as bot:
        assert not await bot.message("", parts=[IMAGE], message_id="1")
    async with PluginTest(package, config=CONFIG) as bot:
        assert not await bot.message(KNOWN, message_id="2")
        for i, value in enumerate((None, 123, "cd" * 16, KNOWN + ".png.bak", "dir/" + KNOWN), 3):
            image = Segment("image", {"file": value})
            assert not await bot.message("", parts=[image], message_id=str(i))
        assert not bot.deliveries and not bot.events()


@pytest.mark.asyncio
async def test_exempt_sender_private_chat_and_self_pass_through(package):
    private = "onebot:private:70001"
    config = dict(CONFIG, exempt_uids=["onebot:70002"])
    async with PluginTest(package, config=config, scenes=["onebot:group:80001", private]) as bot:
        assert not await bot.message("", parts=[IMAGE], sender="onebot:70002", message_id="1")
        assert not await bot.message("", parts=[IMAGE], sender="onebot:90001", message_id="2")
        assert not await bot.message("", parts=[IMAGE], scene=private, message_id="3")


@pytest.mark.asyncio
async def test_recall_once_per_matching_message(package):
    seen = []

    async def recall(ctx):
        seen.append(ctx.message.platform_message_id)

    async with PluginTest(package, config=CONFIG) as bot:
        with patch.object(Invocation, "recall_message", recall):
            assert await bot.message("附图", parts=[IMAGE, IMAGE], message_id="-42")
            assert await bot.message("", parts=[Segment("image", {"file": KNOWN})], message_id="43")
        assert seen == ["-42", "43"]
        assert "已确认" in bot.events()[0]["content"]
        assert not bot.deliveries


@pytest.mark.asyncio
async def test_simulation_and_unconfirmed_recall_never_report_success(package):
    async with PluginTest(package, config=CONFIG) as bot:
        assert await bot.message("", parts=[IMAGE], message_id="1")
        for i, error in enumerate((ValueError("sensitive"), RuntimeError("sensitive")), 2):
            with patch.object(Invocation, "recall_message", side_effect=error) as recall:
                assert await bot.message("", parts=[IMAGE], message_id=str(i))
                recall.assert_awaited_once_with()
        assert len(bot.events()) == 3
        for event in bot.events():
            assert "未确认" in event["content"] and "已确认" not in event["content"]
            assert "sensitive" not in event["content"] and KNOWN not in event["content"].lower()
        assert not bot.deliveries
