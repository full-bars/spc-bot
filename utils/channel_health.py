"""Where the bot posts, and whether it can post there."""

from __future__ import annotations

from dataclasses import dataclass, field

from config import (
    DEV_CHANNEL_ID,
    FFW_CHANNEL_ID,
    HEALTH_CHANNEL_ID,
    MODELS_CHANNEL_ID,
    SOUNDING_CHANNEL_ID,
    SPC_CHANNEL_ID,
    SPS_CHANNEL_ID,
    SURVEYS_CHANNEL_ID,
    SVR_CHANNEL_ID,
    TOR_CHANNEL_ID,
    TROPICAL_CHANNEL_ID,
    WARNINGS_CHANNEL_ID,
    WEATHER_CHAT_CHANNEL_ID,
)
from utils.state_store import get_state

REQUIRED_PERMS = ("view_channel", "send_messages", "embed_links", "attach_files")

# (label, override state key, configured channel)
_DESTINATIONS = (
    ("Tornado Warning", "warning_channel:tor", TOR_CHANNEL_ID),
    ("Severe Thunderstorm Warning", "warning_channel:svr", SVR_CHANNEL_ID),
    ("Flash Flood Warning", "warning_channel:ffw", FFW_CHANNEL_ID),
    ("Special Weather Statement", "warning_channel:sps", SPS_CHANNEL_ID),
    ("Storm reports", None, WARNINGS_CHANNEL_ID),
    ("Damage surveys", None, SURVEYS_CHANNEL_ID),
    ("Outlooks, watches and MDs", None, SPC_CHANNEL_ID),
    ("Model graphics", None, MODELS_CHANNEL_ID),
    ("Soundings", None, SOUNDING_CHANNEL_ID),
    ("Surface fronts", None, WEATHER_CHAT_CHANNEL_ID),
    ("Tropical", "warning_channel:tropical", TROPICAL_CHANNEL_ID),
    ("Bot health alerts", None, HEALTH_CHANNEL_ID),
    ("Developer alerts", None, DEV_CHANNEL_ID),
)


@dataclass
class Destination:
    label: str
    channel_id: int
    overridden: bool = False
    disabled: bool = False
    found: bool = True
    missing: list[str] = field(default_factory=list)
    lost_override: int = 0

    @property
    def broken(self) -> bool:
        return not self.disabled and (not self.found or bool(self.missing))

    def line(self) -> str:
        if self.disabled:
            return f"**{self.label}**: 🔕 Disabled"
        where = f"<#{self.channel_id}>" + ("" if self.overridden else " *(default)*")
        if not self.found:
            return f"❌ **{self.label}**: {where}, channel not found (`{self.channel_id}`)"
        if self.missing:
            names = ", ".join(p.replace("_", " ").title() for p in self.missing)
            return f"❌ **{self.label}**: {where}, missing {names} (`{self.channel_id}`)"
        note = ""
        if self.lost_override:
            note = f" (the `/enablewarnings` channel `{self.lost_override}` is gone)"
        return f"✅ **{self.label}**: {where}{note}"


def missing_perms(channel) -> list[str]:
    """Permissions the bot lacks to post in ``channel``."""
    guild = getattr(channel, "guild", None)
    if not guild or not guild.me:
        return []
    perms = channel.permissions_for(guild.me)
    return [p for p in REQUIRED_PERMS if not getattr(perms, p, False)]


async def channel_report(bot) -> list[Destination]:
    report = []
    for label, state_key, default_id in _DESTINATIONS:
        override = await get_state(state_key) if state_key else None
        if override == "disabled":
            report.append(Destination(label, 0, disabled=True))
            continue
        override_id = int(override) if override else 0
        channel = bot.get_channel(override_id) if override_id else None
        dest = Destination(label, override_id if channel else int(str(default_id)), bool(channel))
        if override_id and not channel:
            dest.lost_override = override_id
        channel = channel or bot.get_channel(dest.channel_id)
        if channel is None:
            dest.found = False
        else:
            dest.missing = missing_perms(channel)
        report.append(dest)
    return report
