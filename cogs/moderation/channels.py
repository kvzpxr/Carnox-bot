# 2. Channels Cog
import discord
from discord.ext import commands
from discord import app_commands
import typing
import re
import os
from datetime import datetime, timezone, timedelta
from discord.ext import tasks
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient
from cogs.moderation.members import parse_time, get_member_role

load_dotenv()
_mongo = AsyncIOMotorClient(os.getenv("MONGO_URI"))
temp_lock_col = _mongo["discord_bot"]["temp_channel_locks"]   # pending "restore this lock/hide state later" entries

MAX_TEMP_DURATION = 12 * 3600   # 12 hours max for timed lock/unlock/hide/unhide


def temp_lock_key(obj_id: int, target_id: int, kind: str = "lock") -> str:
    # Keep "channel:target" for lock so any already-saved entries stay compatible; suffix ":hide" for visibility timers.
    return f"{obj_id}:{target_id}" if kind == "lock" else f"{obj_id}:{target_id}:{kind}"


async def schedule_perm_restore(obj, entity, perms: dict, seconds: int, kind: str = "lock"):
    """Remember what `perms` were before the command, and put them back after `seconds`.
    If a restore of the same kind is already pending for the same channel/category + target, its ORIGINAL state is kept."""
    key = temp_lock_key(obj.id, entity.id, kind)
    existing = await temp_lock_col.find_one({"_id": key})
    if existing:
        if isinstance(existing.get("perms"), dict):
            perms = existing["perms"]
        elif "previous" in existing:
            perms = {**perms, "send_messages": existing["previous"]}
    await temp_lock_col.update_one(
        {"_id": key},
        {
            "$set": {
                "guild_id": obj.guild.id,
                "channel_id": obj.id,
                "target_id": entity.id,
                "kind": kind,
                "perms": perms,   # {perm_name: True / False / None (= inherit)}
                "expires_at": datetime.now(timezone.utc) + timedelta(seconds=seconds),
            },
            "$unset": {"previous": ""},
        },
        upsert=True,
    )


async def cancel_perm_restore(obj, entity, kind: str = "lock"):
    await temp_lock_col.delete_one({"_id": temp_lock_key(obj.id, entity.id, kind)})


def parse_temp_duration(ctx, duration: typing.Optional[str], slash_cmds: str) -> tuple[typing.Optional[int], typing.Optional[str]]:
    """-> (seconds | None, error_text | None). Duration is a slash-command feature only, capped at 12 hours."""
    if not duration:
        return None, None
    if ctx.interaction is None:
        return None, f"⏱️ Durations are only available with the slash command ({slash_cmds})."
    seconds = parse_time(duration)
    if not seconds:
        return None, "❌ Invalid duration! Use e.g. `30m`, `2h`, `6h`, `12h`."
    if seconds > MAX_TEMP_DURATION:
        return None, "❌ Maximum duration is **12 hours** (`12h`)."
    return seconds, None

def parse_ch_perm_flag(text: str) -> tuple[str, str]:
    pattern = r'-(private|pri|lock)\b'
    match = re.search(pattern, text, re.IGNORECASE)
    perm = "default"
    if match:
        flag = match.group(1).lower()
        if flag in ["private", "pri"]:
            perm = "private"
        elif flag == "lock":
            perm = "lock"
        cleaned = re.sub(pattern, '', text, flags=re.IGNORECASE).strip()
        return cleaned, perm
    return text.strip(), perm

async def update_overwrite(obj, target, reason=None, **perms):
    """Changes ONLY the given permissions of `target` on a channel/category.

    discord.py's set_permissions(target, view_channel=False) REPLACES the whole overwrite of that
    target, wiping every other permission set on it (this is what made "hide -> unhide" silently
    unlock a locked channel). Reading the current overwrite first keeps the rest intact.
    """
    overwrite = obj.overwrites_for(target)
    overwrite.update(**perms)
    if overwrite.is_empty():
        await obj.set_permissions(target, overwrite=None, reason=reason)
    else:
        await obj.set_permissions(target, overwrite=overwrite, reason=reason)


class DeleteChannelView(discord.ui.View):
    def __init__(self, author, channel):
        super().__init__(timeout=600.0)
        self.author = author
        self.channel = channel

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user != self.author:
            await interaction.response.send_message("❌ This confirmation is not for you.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        try:
            await self.message.edit(view=self)
        except Exception:
            pass

    @discord.ui.button(label="Confirm Delete", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(embed=discord.Embed(description=f"💥 Deleted **#{self.channel.name}**.", color=discord.Color.green()), view=self)
        await self.channel.delete(reason=f"Deleted by {interaction.user}")
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(embed=discord.Embed(description="❌ Deletion cancelled.", color=discord.Color.gold()), view=self)
        self.stop()

class SyncConfirmView(discord.ui.View):
    """Confirmation for the sync commands. `channels` is the list of channels that will be synced."""
    def __init__(self, author, channels, scope_label):
        super().__init__(timeout=120.0)
        self.author = author
        self.channels = channels
        self.scope_label = scope_label
        self.message = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user != self.author:
            await interaction.response.send_message("❌ This confirmation is not for you.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        try:
            await self.message.edit(embed=discord.Embed(description="⌛ Sync confirmation timed out. Nothing was changed.", color=discord.Color.gold()), view=self)
        except Exception:
            pass

    @discord.ui.button(label="Confirm Sync", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            embed=discord.Embed(description="⏳ Syncing permissions...", color=discord.Color.blurple()), view=self)
        self.stop()

        synced, already, failed = 0, 0, []
        for chan in self.channels:
            if chan.permissions_synced:
                already += 1
                continue
            try:
                await chan.edit(sync_permissions=True, reason=f"Sync {self.scope_label} (by {interaction.user})")
                synced += 1
            except (discord.Forbidden, discord.HTTPException):
                failed.append(chan)

        lines = [f"✅ **Synced:** {synced}", f"▸ **Already in sync:** {already}"]
        if failed:
            lines.append(f"❌ **Failed (missing access):** {', '.join(c.mention for c in failed[:20])}"
                         + (f" and {len(failed) - 20} more" if len(failed) > 20 else ""))
        embed = discord.Embed(title="🔄 Channels Synced", description="\n".join(lines),
                              color=discord.Color.red() if failed and not synced else discord.Color.green())
        embed.set_footer(text=f"Scope: {self.scope_label}")
        await interaction.edit_original_response(embed=embed, view=self)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            embed=discord.Embed(description="❌ Sync cancelled. Nothing was changed.", color=discord.Color.gold()), view=self)
        self.stop()


class Channels(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.restore_locks.start()

    def cog_unload(self):
        self.restore_locks.cancel()

    # ---------- timed lock / unlock / hide / unhide ----------
    @tasks.loop(seconds=15)
    async def restore_locks(self):
        now = datetime.now(timezone.utc)
        async for doc in temp_lock_col.find({"expires_at": {"$lte": now}}):
            try:
                guild = self.bot.get_guild(doc["guild_id"])
                chan = guild.get_channel(doc["channel_id"]) if guild else None
                if chan is not None:
                    entity = guild.get_role(doc["target_id"]) or guild.get_member(doc["target_id"])
                    if entity is not None:
                        perms = doc.get("perms")
                        if not isinstance(perms, dict):
                            perms = {"send_messages": doc.get("previous")}
                        await update_overwrite(chan, entity, reason="Timed lock/hide expired", **perms)
            except discord.HTTPException:
                pass
            except Exception as e:
                print(f"[channels] restore failed for {doc.get('_id')}: {e}")
            await temp_lock_col.delete_one({"_id": doc["_id"]})

    @restore_locks.before_loop
    async def _wait_ready(self):
        await self.bot.wait_until_ready()

    async def _get_target_and_channel(
        self,
        ctx,
        target: typing.Optional[typing.Union[discord.Member, discord.Role]],
        channel: typing.Optional[discord.TextChannel]
    ) -> tuple[typing.Union[discord.Member, discord.Role], discord.TextChannel]:
        # No target given -> the member role from /serverconfig when one is set, else @everyone.
        if target is not None:
            entity = target
        else:
            entity = await get_member_role(ctx.guild) or ctx.guild.default_role
        chan = channel if channel is not None else ctx.channel
        return entity, chan

    @commands.hybrid_command(name="createchannel", aliases=["cch"], description="Create a channel: ?createchannel {name}, (category) -(lock/private(pri))")
    @app_commands.describe(details="Channel details: name, category -(lock/private)")
    @commands.has_permissions(manage_channels=True)
    async def create_channel(self, ctx, *, details: str):
        if not details and ctx.interaction is None:
            return await ctx.send(embed=discord.Embed(
                title="⚠️ Missing Arguments",
                description=f"Usage: `{ctx.prefix}createchannel {{name}}, (category) -(lock/private(pri))`",
                color=discord.Color.gold()
            ))

        cleaned_input, target_perm = parse_ch_perm_flag(details or "")

        target_cat = None
        if "," in cleaned_input:
            parts = cleaned_input.split(",", 1)
            target_name = parts[0].strip()
            cat_str = parts[1].strip()

            if cat_str:
                target_cat = discord.utils.find(
                    lambda c: c.name.lower() == cat_str.lower() or str(c.id) == cat_str,
                    ctx.guild.categories
                )
                if not target_cat:
                    return await ctx.send(embed=discord.Embed(
                        title="❌ Category Not Found",
                        description=f"Could not find category `{cat_str}`.",
                        color=discord.Color.red()
                    ))
        else:
            target_name = cleaned_input
            target_cat = ctx.channel.category if isinstance(ctx.channel, discord.TextChannel) else None

        if not target_name:
            return await ctx.send(embed=discord.Embed(title="⚠️ Missing Channel Name", color=discord.Color.gold()))

        channel_name = target_name.lower().replace(" ", "-")
        guild = ctx.guild
        overwrites = {}

        if target_perm == "private":
            overwrites[guild.default_role] = discord.PermissionOverwrite(view_channel=False)
        elif target_perm == "lock":
            overwrites[guild.default_role] = discord.PermissionOverwrite(send_messages=False)

        new_channel = await guild.create_text_channel(name=channel_name, category=target_cat, overwrites=overwrites)
        cat_info = f" in **{target_cat.name}**" if target_cat else ""
        await ctx.send(embed=discord.Embed(description=f"🆕 Created {new_channel.mention}{cat_info} (Perms: `{target_perm}`)", color=discord.Color.green()))

    @commands.hybrid_command(name="deletechannel", aliases=["dch"], description="Delete a channel: ?deletechannel [name]")
    @app_commands.describe(channel="The channel to delete (defaults to current channel)")
    @commands.has_permissions(manage_channels=True)
    async def delete_channel(self, ctx, *, channel: typing.Optional[str] = None):
        if channel:
            search_term = channel
            clean_name = search_term.lstrip("#").lower().replace(" ", "-")

            target_chan = discord.utils.find(
                lambda ch: ch.name.lower() == clean_name or str(ch.id) == search_term or f"<#{ch.id}>" == search_term,
                ctx.guild.text_channels
            )
        else:
            target_chan = ctx.channel

        if not target_chan:
            return await ctx.send(embed=discord.Embed(
                title="❌ Channel Not Found",
                description=f"Could not find channel `{channel or 'Current Channel'}`.",
                color=discord.Color.red()
            ))

        embed = discord.Embed(title="Confirm Deletion", description=f"Are you sure you want to delete {target_chan.mention}?", color=discord.Color.red())
        view = DeleteChannelView(ctx.author, target_chan)
        view.message = await ctx.send(embed=embed, view=view)

    @commands.hybrid_command(name="renamechannel", aliases=["rch"], description="Rename a channel: ?rch #channel {new name} or ?rch {new name}")
    @app_commands.describe(names="Channel (optional) and new name")
    @commands.has_permissions(manage_channels=True)
    async def rename_channel(self, ctx, *, names: str):
        if not names:
            return await ctx.send(embed=discord.Embed(
                title="⚠️ Missing Arguments",
                description=f"Usage:\n`{ctx.prefix}rch #channel {{new name}}`\n`{ctx.prefix}rch {{new name}}`",
                color=discord.Color.gold()
            ))

        parts = names.strip().split(maxsplit=1)
        target_chan = None
        new_name = names.strip()

        if len(parts) == 2:
            first_token = parts[0]
            clean_token = first_token.lstrip("#").lower().replace(" ", "-")

            found_chan = discord.utils.find(
                lambda ch: ch.name.lower() == clean_token or str(ch.id) == first_token or f"<#{ch.id}>" == first_token,
                ctx.guild.text_channels
            )

            if found_chan:
                target_chan = found_chan
                new_name = parts[1].strip()

        if not target_chan:
            target_chan = ctx.channel

        old_name = target_chan.name
        safe_name = new_name.lower().replace(" ", "-")
        await target_chan.edit(name=safe_name)
        await ctx.send(embed=discord.Embed(description=f"✏️ Renamed **#{old_name}** to {target_chan.mention}", color=discord.Color.green()))

    @commands.hybrid_command(name="hidechannel", aliases=["hch"], description="Hide a channel from @everyone, a member, or a role (slash: optional duration, max 12h).")
    @app_commands.describe(target="Member or role to hide the channel from", channel="The channel to hide (optional)",
                           duration="Unhide automatically after this long, max 12h, e.g. 30m, 2h, 12h (slash command only)")
    @commands.has_permissions(manage_channels=True)
    async def hide_channel(
        self,
        ctx,
        target: typing.Optional[typing.Union[discord.Member, discord.Role]] = None,
        channel: typing.Optional[discord.TextChannel] = None,
        duration: typing.Optional[str] = None
    ):
        seconds, err = parse_temp_duration(ctx, duration, "`/hidechannel` / `/unhidechannel`")
        if err:
            return await ctx.send(embed=discord.Embed(description=err, color=discord.Color.red()), ephemeral=True)
        entity, chan = await self._get_target_and_channel(ctx, target, channel)
        previous = chan.overwrites_for(entity).view_channel
        await update_overwrite(chan, entity, view_channel=False)
        entity_name = entity.mention if entity != ctx.guild.default_role else "@everyone"
        text = f"🙈 {chan.mention} is now hidden for {entity_name}."
        if seconds:
            await schedule_perm_restore(chan, entity, {"view_channel": previous}, seconds, kind="hide")
            text += f"\n⏱️ It will unhide automatically <t:{int(datetime.now(timezone.utc).timestamp()) + seconds}:R>."
        else:
            await cancel_perm_restore(chan, entity, kind="hide")
        await ctx.send(embed=discord.Embed(description=text, color=discord.Color.green()))

    @commands.hybrid_command(name="unhidechannel", aliases=["uhch"], description="Unhide a channel for @everyone, a member, or a role (slash: optional duration, max 12h).")
    @app_commands.describe(target="Member or role to unhide the channel for", channel="The channel to unhide (optional)",
                           duration="Hide again automatically after this long, max 12h, e.g. 30m, 2h, 12h (slash command only)")
    @commands.has_permissions(manage_channels=True)
    async def unhide_channel(
        self,
        ctx,
        target: typing.Optional[typing.Union[discord.Member, discord.Role]] = None,
        channel: typing.Optional[discord.TextChannel] = None,
        duration: typing.Optional[str] = None
    ):
        seconds, err = parse_temp_duration(ctx, duration, "`/hidechannel` / `/unhidechannel`")
        if err:
            return await ctx.send(embed=discord.Embed(description=err, color=discord.Color.red()), ephemeral=True)
        entity, chan = await self._get_target_and_channel(ctx, target, channel)
        previous = chan.overwrites_for(entity).view_channel
        await update_overwrite(chan, entity, view_channel=True)
        entity_name = entity.mention if entity != ctx.guild.default_role else "@everyone"
        text = f"👁️ {chan.mention} is now visible for {entity_name}."
        if seconds:
            await schedule_perm_restore(chan, entity, {"view_channel": previous}, seconds, kind="hide")
            text += f"\n⏱️ It will go back to its previous state <t:{int(datetime.now(timezone.utc).timestamp()) + seconds}:R>."
        else:
            await cancel_perm_restore(chan, entity, kind="hide")
        await ctx.send(embed=discord.Embed(description=text, color=discord.Color.green()))

    @commands.hybrid_command(name="lockchannel", aliases=["lch"], description="Lock a channel for @everyone, a member, or a role (slash: optional duration, max 12h).")
    @app_commands.describe(target="Member or role to lock out", channel="The channel to lock (optional)",
                           duration="Unlock automatically after this long, max 12h, e.g. 30m, 2h, 12h (slash command only)")
    @commands.has_permissions(manage_channels=True)
    async def lock_channel(
        self,
        ctx,
        target: typing.Optional[typing.Union[discord.Member, discord.Role]] = None,
        channel: typing.Optional[discord.TextChannel] = None,
        duration: typing.Optional[str] = None
    ):
        seconds, err = parse_temp_duration(ctx, duration, "`/lockchannel` / `/unlockchannel`")
        if err:
            return await ctx.send(embed=discord.Embed(description=err, color=discord.Color.red()), ephemeral=True)
        entity, chan = await self._get_target_and_channel(ctx, target, channel)
        previous = chan.overwrites_for(entity).send_messages
        await update_overwrite(chan, entity, send_messages=False)
        entity_name = entity.mention if entity != ctx.guild.default_role else "@everyone"
        text = f"🔒 {chan.mention} has been locked for {entity_name}."
        if seconds:
            await schedule_perm_restore(chan, entity, {"send_messages": previous}, seconds, kind="lock")
            text += f"\n⏱️ It will unlock automatically <t:{int(datetime.now(timezone.utc).timestamp()) + seconds}:R>."
        else:
            await cancel_perm_restore(chan, entity, kind="lock")   # a permanent lock replaces any pending timer
        await ctx.send(embed=discord.Embed(description=text, color=discord.Color.green()))

    @commands.hybrid_command(name="unlockchannel", aliases=["uch"], description="Unlock a channel for @everyone, a member, or a role (slash: optional duration, max 12h).")
    @app_commands.describe(target="Member or role to unlock for", channel="The channel to unlock (optional)",
                           duration="Lock again automatically after this long, max 12h, e.g. 30m, 2h, 12h (slash command only)")
    @commands.has_permissions(manage_channels=True)
    async def unlock_channel(
        self,
        ctx,
        target: typing.Optional[typing.Union[discord.Member, discord.Role]] = None,
        channel: typing.Optional[discord.TextChannel] = None,
        duration: typing.Optional[str] = None
    ):
        seconds, err = parse_temp_duration(ctx, duration, "`/lockchannel` / `/unlockchannel`")
        if err:
            return await ctx.send(embed=discord.Embed(description=err, color=discord.Color.red()), ephemeral=True)
        entity, chan = await self._get_target_and_channel(ctx, target, channel)
        previous = chan.overwrites_for(entity).send_messages
        await update_overwrite(chan, entity, send_messages=True)
        entity_name = entity.mention if entity != ctx.guild.default_role else "@everyone"
        text = f"🔓 {chan.mention} has been unlocked for {entity_name}."
        if seconds:
            await schedule_perm_restore(chan, entity, {"send_messages": previous}, seconds, kind="lock")
            text += f"\n⏱️ It will go back to its previous state <t:{int(datetime.now(timezone.utc).timestamp()) + seconds}:R>."
        else:
            await cancel_perm_restore(chan, entity, kind="lock")
        await ctx.send(embed=discord.Embed(description=text, color=discord.Color.green()))

    @commands.hybrid_command(
        name="syncallcategory", aliases=["sac"],
        description="Sync every channel's permissions with its category (channels without a category are untouched)."
    )
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def sync_all_category(self, ctx):
        """Syncs the permissions of every channel to its category (asks for confirmation first)."""
        targets = [c for c in ctx.guild.channels
                   if not isinstance(c, discord.CategoryChannel) and c.category is not None]
        no_category = sum(1 for c in ctx.guild.channels
                          if not isinstance(c, discord.CategoryChannel) and c.category is None)
        if not targets:
            return await ctx.send(embed=discord.Embed(description="❌ There are no channels inside a category to sync.", color=discord.Color.red()))

        view = SyncConfirmView(ctx.author, targets, "all categories")
        embed = discord.Embed(
            title="⚠️ Confirm Sync All Categories",
            description=(f"This will reset the permissions of **{len(targets)}** channel(s) to match their category.\n"
                         f"Custom channel permissions will be **overwritten**.\n"
                         f"▸ Channels without a category (**{no_category}**) are left unchanged.\n\n"
                         f"Do you want to continue?"),
            color=discord.Color.orange())
        view.message = await ctx.send(embed=embed, view=view)

    @commands.hybrid_command(
        name="syncthiscategory", aliases=["stc"],
        description="Sync the permissions of every channel in this category to the category's permissions."
    )
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def sync_this_category(self, ctx):
        """Syncs every channel of the category you run this in (asks for confirmation first)."""
        category = getattr(ctx.channel, "category", None)
        if category is None and isinstance(ctx.channel, discord.Thread):
            category = ctx.channel.parent.category if ctx.channel.parent else None
        if category is None:
            return await ctx.send(embed=discord.Embed(description="❌ This channel is not inside a category.", color=discord.Color.red()))
        targets = list(category.channels)
        if not targets:
            return await ctx.send(embed=discord.Embed(description="❌ This category has no channels to sync.", color=discord.Color.red()))

        view = SyncConfirmView(ctx.author, targets, f"category {category.name}")
        embed = discord.Embed(
            title="⚠️ Confirm Sync This Category",
            description=(f"This will reset the permissions of **{len(targets)}** channel(s) in **{category.name}** "
                         f"to match the category.\nCustom channel permissions will be **overwritten**.\n\n"
                         f"Do you want to continue?"),
            color=discord.Color.orange())
        view.message = await ctx.send(embed=embed, view=view)


async def setup(bot):
    await bot.add_cog(Channels(bot))