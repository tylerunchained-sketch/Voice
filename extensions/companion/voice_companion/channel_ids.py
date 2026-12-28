"""Platform identity and the legacy source names used by Discord workspaces."""
from dataclasses import dataclass
import re


TEXT_SOURCES = ("discord_text", "channel_text")
VOICE_SOURCES = ("discord_voice", "channel_voice")
SOURCES = TEXT_SOURCES + VOICE_SOURCES


@dataclass(frozen=True)
class ChannelIds:
    name: str = "discord"

    @property
    def discord(self):
        return self.name == "discord"

    def source(self, *, voice):
        return ("discord" if self.discord else "channel") + ("_voice" if voice else "_text")

    def valid(self, value):
        if self.discord:
            return isinstance(value, str) and bool(re.fullmatch("[1-9][0-9]{15,19}", value))
        from voice.models import valid_channel_id
        return valid_channel_id(value)

    def target(self, fields):
        return (all(map(self.valid, fields.values()))
                and (not self.discord or len(set(fields.values())) == len(fields)))

    def precedes(self, message, incoming):
        # Other platforms may use random IDs. Their local confirmation time
        # is checked by the caller and no order can be inferred from the ID.
        return int(message) < int(incoming) if self.discord else message != incoming

    def message_time(self, row):
        if self.discord:
            created = ((int(row["message"]) >> 22) + 1420070400000) / 1000
            if abs(created - row["claimed"]) <= 60:
                return created
        return row["confirmed"] or row["claimed"]
