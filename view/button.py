"""Button-expiry helpers (view/button.py).

* VIEW_TIMEOUT (10 minutes) is the lifetime of every normal config / confirmation menu.
  Long-lived buttons never expire and keep working after a restart: Unlock (state in MongoDB),
  ticket Close / Delete / Reopen / Transcript and their confirm prompts, ticket panels, giveaway
  Join / View / Leave, and the verify panel. Game buttons keep their own short timer on purpose.
* install() makes every view remember the message it was sent on, and gives views that
  have no on_timeout of their own a default one that greys out their buttons when they expire.
"""
import discord
from discord.ext import commands

VIEW_TIMEOUT = 600.0


async def _default_on_timeout(self: discord.ui.View):
    message = getattr(self, "message", None)
    if message is None:
        return
    for child in self.children:
        if hasattr(child, "disabled"):
            child.disabled = True
    try:
        await message.edit(view=self)
    except (discord.HTTPException, AttributeError):
        pass


def _remember_message(original):
    async def wrapper(self, *args, **kwargs):
        sent = await original(self, *args, **kwargs)
        view = kwargs.get("view")
        if view is not None and sent is not None and getattr(view, "message", None) is None:
            try:
                view.message = sent
            except Exception:
                pass
        return sent
    return wrapper


def install():
    discord.ui.View.on_timeout = _default_on_timeout
    commands.Context.send = _remember_message(commands.Context.send)
    commands.Context.reply = _remember_message(commands.Context.reply)
    from view.embeds import install as install_embeds
    install_embeds()   # every plain-text message becomes an embed
