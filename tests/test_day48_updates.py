"""Day 4-8 SWOD48 sourcing and twice-daily issuance regression tests."""

from unittest.mock import AsyncMock, MagicMock, patch

from cogs.outlooks import OutlooksCog
from config import SPC_URLS
from utils.state import BotState


def test_day48_uses_spc_outlook_latest_graphic():
    assert SPC_URLS["48"] == ["https://www.spc.noaa.gov/products/outlook/day48prob.gif"]


async def test_auto_post_spc48_posts_separate_daily_issuances(tmp_path):
    """A later 2130 UTC SWOD48 image must not be swallowed as 'already posted'."""
    url = "https://www.spc.noaa.gov/products/outlook/day48prob.gif"
    image = tmp_path / "day48prob.gif"
    image.write_bytes(b"GIF89a")

    bot = MagicMock()
    bot.state = BotState()
    bot.state.is_primary = True
    bot.get_channel.return_value = MagicMock()
    bot.wait_until_ready = AsyncMock()

    cog = OutlooksCog(bot)
    safe_send = AsyncMock(return_value=MagicMock())
    set_posted_urls = AsyncMock()

    with patch("cogs.outlooks.SPC_URLS", {"48": [url]}), patch(
        "cogs.outlooks.check_partial_updates_parallel",
        new_callable=AsyncMock,
        side_effect=[
            (1, 1, {url: (b"morning", None)}),
            (1, 1, {url: (b"afternoon", None)}),
        ],
    ), patch(
        "cogs.outlooks.save_downloaded_images",
        new_callable=AsyncMock,
        return_value=[str(image)],
    ), patch("cogs.outlooks.safe_send", safe_send), patch(
        "cogs.outlooks.safe_create_thread", new_callable=AsyncMock, return_value=None
    ), patch("cogs.outlooks.set_posted_urls", set_posted_urls), patch(
        "cogs.ai_summaries._fetch_outlook_text", new_callable=AsyncMock, return_value=None
    ), patch("cogs.ai_summaries.autopost_outlook_summary", new_callable=AsyncMock):
        await cog.auto_post_spc48()
        await cog.auto_post_spc48()

    assert safe_send.await_count == 2
    assert set_posted_urls.await_count == 2
    set_posted_urls.assert_any_await("day48", [url])
