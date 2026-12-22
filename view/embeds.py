"""Global "every bot message is an embed" layer (view/embeds.py).

install() wraps the discord.py send / reply / followup / edit methods so that any message
which only carries plain text is turned into an embed automatically. Messages that already
have an embed are left untouched, so existing embed code keeps working exactly as before.

Pings: a mention inside an embed does NOT notify anyone. Because of that, a plain-text message that
contains a user / role / @everyone mention is deliberately left as ONE normal message: the mention
shows once and pings once. (It used to be split into "pings on top + the same text again in an
embed", which looked like a double ping.)

send_plain() bypasses the conversion completely for the rare message that must stay
plain text even without mentions (e.g. the Pokétwo recognizer).
"""
import functools
import re

import discord
from discord.utils import MISSING

from view.theme import DARK_BLUE, SUCCESS, DANGER, WARNING

_MENTION_RE = re.compile(r"<@[!&]?\d+>|@everyone|@here")
_RED = ("❌", "🚫", "⛔", "🗑")
_GREEN = ("✅", "🎉", "✨", "📥")
_GOLD = ("⚠",)     # only real warnings are gold; ℹ ⏳ 🔒 are neutral -> default blue


def pick_color(text: str) -> discord.Color:
    head = text.lstrip()[:3]
    if head.startswith(_RED):
        return DANGER
    if head.startswith(_GREEN):
        return SUCCESS
    if head.startswith(_GOLD):
        return WARNING
    return DARK_BLUE


def make_embed(text: str) -> discord.Embed:
    return discord.Embed(description=text[:4096], color=pick_color(text))


def _present(kw: dict, name: str) -> bool:
    value = kw.get(name, MISSING)
    return value is not MISSING and value is not None


def _convert(content, kw: dict, editing: bool):
    """Returns (changed, new_content, new_kwargs)."""
    if not isinstance(content, str) or not content.strip():
        return False, content, kw
    if _present(kw, "embed") or _present(kw, "embeds"):
        return False, content, kw
    if _MENTION_RE.search(content):
        return False, content, kw      # one message, one ping: never duplicate a mention into an embed
    new_kw = dict(kw)
    new_kw.pop("embeds", None)
    new_kw["embed"] = make_embed(content)
    return True, None, new_kw


def _wrap_send(original):
    @functools.wraps(original)
    async def wrapper(self, *args, **kwargs):
        content = args[0] if args else kwargs.get("content")
        changed, new_content, new_kw = _convert(content, kwargs, editing=False)
        if changed:
            if args:
                args = (new_content, *args[1:])
                new_kw.pop("content", None)
            else:
                new_kw["content"] = new_content
            kwargs = new_kw
        return await original(self, *args, **kwargs)
    wrapper._embed_layer = True
    return wrapper


def _wrap_edit(original):
    @functools.wraps(original)
    async def wrapper(self, *args, **kwargs):
        changed, new_content, new_kw = _convert(kwargs.get("content"), kwargs, editing=True)
        if changed:
            new_kw["content"] = new_content
            kwargs = new_kw
        return await original(self, *args, **kwargs)
    return wrapper


_ORIGINAL_SEND = None


async def send_plain(target, content=None, **kwargs):
    """Sends `content` exactly as written (no embed conversion)."""
    original = _ORIGINAL_SEND or type(target).send
    return await original(target, content, **kwargs)


def install():
    import discord.abc
    global _ORIGINAL_SEND
    if getattr(discord.abc.Messageable.send, "_embed_layer", False):
        return    # already installed
    _ORIGINAL_SEND = discord.abc.Messageable.send
    discord.abc.Messageable.send = _wrap_send(discord.abc.Messageable.send)
    discord.InteractionResponse.send_message = _wrap_send(discord.InteractionResponse.send_message)
    discord.Webhook.send = _wrap_send(discord.Webhook.send)

    discord.InteractionResponse.edit_message = _wrap_edit(discord.InteractionResponse.edit_message)
    discord.Interaction.edit_original_response = _wrap_edit(discord.Interaction.edit_original_response)
    discord.Message.edit = _wrap_edit(discord.Message.edit)
    discord.Webhook.edit_message = _wrap_edit(discord.Webhook.edit_message)
