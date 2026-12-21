"""Local, voluntary exploration. No polling task, credentials or network at import."""
from ._block import Block
from ._delivery import Delivery
from ._journal import QUIET, local_datetime
from ._turn import Interrupted, permitted

__all__ = ["Solitude", "local_datetime"]


class Solitude(Delivery):
    """Run at host-supplied idle and delivery opportunities in the daily session."""

    async def explore(self, *, audience, available, ask=None, ask_turn=None, session="",
                      public=None, quiet_seconds=None):
        if (not self.enabled(audience) or self.options.get("worker_enabled") is not True
                or not self.limit):
            return {"status": "off"}
        try:
            seconds = self.idle(audience, available, quiet_seconds=quiet_seconds)
            if not permitted(available):
                return {"status": "busy"}
            block = Block(self, audience, available, ask, ask_turn, session, public)
            if seconds < QUIET or not (ask or ask_turn):
                block.recovery()
                return {"status": "waiting"}
            return {"status": await block.run()}
        except Interrupted:
            return {"status": "interrupted"}
        except Exception as error:
            # Do not persist provider errors, arguments, prompts, browser pages or user text.
            return {"status": "deferred", "error": type(error).__name__}

    async def tick(self, *, audience, available, ask=None, ask_turn=None, session="",
                   public=None, send=None, deliverable=None, quiet_seconds=None):
        common = dict(audience=audience, available=available, ask=ask, ask_turn=ask_turn,
                      session=session, quiet_seconds=quiet_seconds)
        exploration = await self.explore(public=public, **common)
        delivery = await self.deliver(send=send, deliverable=deliverable, **common)
        return dict(exploration=exploration, delivery=delivery)
