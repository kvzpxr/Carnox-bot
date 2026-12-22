"""One place that answers every command error.

Covers:
  * no arguments            (`?kick`)            -> tells you which argument is missing + usage
  * wrong arguments         (`?kick fuck u`)     -> tells you WHAT you typed and WHAT was expected
  * missing permissions / cooldowns / not-started economy users
  * database (MongoDB) problems
Cogs should not answer these errors themselves any more - just raise / let them bubble up.
"""
from __future__ import annotations

import time
import traceback
import typing

import discord
from discord.ext import commands

from view.theme import WARNING, DANGER

try:  # motor depends on pymongo, but never crash the bot over an import
    from pymongo.errors import PyMongoError
except Exception:  # pragma: no cover
    class PyMongoError(Exception):
        pass

# What a converter means in plain English.
_TYPE_NAMES: dict[typing.Any, str] = {
    int: "a whole number (e.g. `5`)",
    float: "a number (e.g. `2.5`)",
    bool: "`yes` or `no`",
    discord.Member: "a server member (mention, ID or exact username)",
    discord.User: "a user (mention, ID or exact username)",
    discord.Role: "a role (mention, ID or exact name)",
    discord.TextChannel: "a text channel (mention, ID or exact name)",
    discord.VoiceChannel: "a voice channel (mention, ID or exact name)",
    discord.CategoryChannel: "a category (ID or exact name)",
    discord.abc.GuildChannel: "a channel (mention, ID or exact name)",
    discord.Message: "a message (ID or link)",
    discord.Attachment: "a file attachment",
}


def clean_signature(sig: str) -> str:
    """`<member> [reason=No reason provided.]` -> `<member> [reason]` (drop the default values)."""
    import re
    return re.sub(r"=[^\]>]*(?=[\]>])", "", sig)


def _unwrap(error: Exception) -> Exception:
    while hasattr(error, "original") and getattr(error, "original") is not None and error.original is not error:
        error = error.original
    return error


def _usage(ctx: commands.Context) -> str:
    cmd = ctx.command
    if cmd is None:
        return ""
    if cmd.usage:
        return cmd.usage
    return f"{ctx.clean_prefix}{cmd.qualified_name} {clean_signature(cmd.signature)}".strip()


def _expected(param: commands.Parameter | None) -> str | None:
    if param is None:
        return None
    ann = param.annotation
    origin = typing.get_origin(ann)
    if origin is typing.Union:
        options = [a for a in typing.get_args(ann) if a is not type(None)]
        names = [_TYPE_NAMES.get(a) for a in options]
        names = [n for n in names if n]
        return " or ".join(names) if names else None
    return _TYPE_NAMES.get(ann)


def _fmt_perms(perms: list[str]) -> str:
    return ", ".join(f"`{p.replace('_', ' ').title()}`" for p in perms)


def _embed(title: str, description: str, color: discord.Color = WARNING) -> discord.Embed:
    return discord.Embed(title=title, description=description, color=color)


def _help_hint(ctx: commands.Context) -> str:
    return f"\nNeed more help? Type `{ctx.clean_prefix}help {ctx.command.qualified_name}`" if ctx.command else ""


async def _reply(ctx: commands.Context, embed: discord.Embed, **kwargs):
    try:
        await ctx.send(embed=embed, ephemeral=True, **kwargs)
    except discord.HTTPException:
        pass


async def handle_command_error(ctx: commands.Context, error: Exception):
    """Turn any command error into a clear embed. Returns nothing."""
    bot = ctx.bot
    error = _unwrap(error) if not isinstance(error, (commands.CommandNotFound,)) else error

    # Unknown command -> stay silent (the prefix is a single character, people type it by accident).
    if isinstance(error, commands.CommandNotFound):
        return

    # ---------------- Economy: user has not used ?start ---------------- #
    if type(error).__name__ == "UserNotStarted":
        return await _reply(ctx, _embed(
            "🚀 You haven't started yet",
            "Type `?start` or use `/start` to create your account first.", DANGER))

    # ---------------- No arguments ---------------- #
    if isinstance(error, commands.MissingRequiredArgument):
        name = error.param.name.replace("_", " ")
        expected = _expected(error.param)
        desc = f"You didn't give me **{name}**."
        if expected:
            desc += f" I need {expected}."
        desc += f"\n\n**Usage:** `{_usage(ctx)}`" + _help_hint(ctx)
        return await _reply(ctx, _embed("⚠️ Missing Argument", desc))

    if isinstance(error, commands.TooManyArguments):
        return await _reply(ctx, _embed(
            "⚠️ Too Many Arguments",
            f"That's more than this command accepts.\n\n**Usage:** `{_usage(ctx)}`" + _help_hint(ctx)))

    # ---------------- Wrong arguments ---------------- #
    typed = getattr(ctx, "current_argument", None)
    typed_txt = f"`{typed}`" if typed else "that"

    if isinstance(error, commands.MemberNotFound):
        desc = f"I couldn't find a member matching `{error.argument}` in this server."
    elif isinstance(error, commands.UserNotFound):
        desc = f"I couldn't find a user matching `{error.argument}`."
    elif isinstance(error, commands.RoleNotFound):
        desc = f"I couldn't find a role matching `{error.argument}`."
    elif isinstance(error, (commands.ChannelNotFound, commands.ThreadNotFound)):
        desc = f"I couldn't find a channel matching `{error.argument}` here."
    elif isinstance(error, commands.ChannelNotReadable):
        desc = f"I can't read {error.argument.mention}. Give me access to it first."
    elif isinstance(error, commands.MessageNotFound):
        desc = f"I couldn't find a message matching `{error.argument}`."
    elif isinstance(error, commands.BadBoolArgument):
        desc = f"`{error.argument}` isn't a yes/no answer. Use `yes`/`no`, `on`/`off` or `true`/`false`."
    elif isinstance(error, commands.BadLiteralArgument):
        opts = ", ".join(f"`{o}`" for o in error.literals)
        desc = f"{typed_txt} isn't one of the allowed options: {opts}."
    elif isinstance(error, commands.BadUnionArgument):
        names = [getattr(c, "__name__", str(c)) for c in error.converters]
        desc = f"{typed_txt} doesn't match any accepted type ({' / '.join(names)})."
        expected = _expected(error.param)
        if expected:
            desc += f" I need {expected}."
    elif isinstance(error, (commands.ExpectedClosingQuoteError, commands.UnexpectedQuoteError,
                            commands.InvalidEndOfQuotedStringError)):
        desc = "There's a stray quote (`\"`) in your message. Close it or remove it."
    elif isinstance(error, commands.BadArgument):
        param = getattr(ctx, "current_parameter", None)
        expected = _expected(param)
        pname = f" for **{param.name.replace('_', ' ')}**" if param else ""
        desc = f"{typed_txt} isn't a valid value{pname}."
        if expected:
            desc += f" I need {expected}."
    elif isinstance(error, commands.UserInputError):
        desc = str(error) or "Something about your input wasn't right."
    else:
        desc = None

    if desc is not None:
        return await _reply(ctx, _embed(
            "⚠️ Invalid Argument", f"{desc}\n\n**Usage:** `{_usage(ctx)}`" + _help_hint(ctx)))

    # ---------------- Permissions / checks ---------------- #
    if isinstance(error, commands.MissingPermissions):
        return await _reply(ctx, _embed(
            "🔒 Access Denied",
            f"You need {_fmt_perms(error.missing_permissions)} to use this command.", DANGER))
    if isinstance(error, commands.BotMissingPermissions):
        return await _reply(ctx, _embed(
            "🤖 I'm Missing Permissions",
            f"Please give me {_fmt_perms(error.missing_permissions)} and try again.", DANGER))
    if isinstance(error, (commands.MissingRole, commands.MissingAnyRole)):
        return await _reply(ctx, _embed("🔒 Access Denied", "You don't have the role required for this command.", DANGER))
    if isinstance(error, commands.NotOwner):
        return await _reply(ctx, _embed("🔒 Access Denied", "Only the bot owner can use this command.", DANGER))
    if isinstance(error, (commands.NoPrivateMessage, commands.PrivateMessageOnly)):
        return await _reply(ctx, _embed("⚠️ Wrong Place", "This command only works inside a server.", DANGER))
    if isinstance(error, commands.DisabledCommand):
        return await _reply(ctx, _embed("⚠️ Disabled", "This command is currently disabled.", DANGER))
    if isinstance(error, commands.MaxConcurrencyReached):
        return await _reply(ctx, _embed("⏳ Already Running", "Finish your current one of these first.", WARNING))

    # ---------------- Cooldown (one warning per cooldown window, no spam) ---------------- #
    if isinstance(error, commands.CommandOnCooldown):
        warned = bot.__dict__.setdefault("_cooldown_warned", {})
        key = (ctx.author.id, ctx.command.qualified_name)
        now = time.time()
        if warned.get(key, 0) > now:
            return
        warned[key] = now + error.retry_after
        end = int(now + error.retry_after)
        embed = _embed(
            "⏱️ Slow Down",
            f"**{ctx.author.display_name}**, try `{ctx.command.qualified_name}` again <t:{end}:R>.",
            discord.Color.orange())
        try:
            await ctx.send(embed=embed, delete_after=max(error.retry_after, 3), ephemeral=True)
        except discord.HTTPException:
            pass
        return

    if isinstance(error, commands.CheckFailure):
        return await _reply(ctx, _embed("🔒 Access Denied", "You can't use this command here.", DANGER))

    # ---------------- Database / Discord / unknown ---------------- #
    if isinstance(error, PyMongoError):
        print(f"[DB ERROR] in '{ctx.command}': {error!r}")
        return await _reply(ctx, _embed(
            "🗄️ Database Unavailable",
            "I couldn't load or save your data right now. Nothing was changed - please try again in a moment.",
            DANGER))

    if isinstance(error, discord.Forbidden):
        return await _reply(ctx, _embed(
            "🤖 Discord Said No",
            "I don't have permission to do that. Check my permissions and that my role is above the target's role.",
            DANGER))

    if isinstance(error, discord.NotFound):
        return await _reply(ctx, _embed("⚠️ Not Found", "That message, channel or member no longer exists.", WARNING))

    print(f"Unhandled error in command '{ctx.command}':")
    traceback.print_exception(type(error), error, error.__traceback__)
    await _reply(ctx, _embed(
        "❌ Something Went Wrong",
        "That didn't work and I'm not sure why. It has been logged - please try again.", DANGER))
