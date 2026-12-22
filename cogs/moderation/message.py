# 4. Message Cog
import discord
from discord.ext import commands
from discord import app_commands
import asyncio
import re
from datetime import datetime, timedelta, timezone
from discord.ext import tasks
from pymongo import UpdateOne, DESCENDING
import os
import typing
from collections import deque
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient
from view.theme import DARK_BLUE
from view import layout as ui
from view.embeds import send_plain

SNIPE_LIMIT = 5          # how many deleted messages are remembered per channel
SNIPE_CONTENT_MAX = 900  # characters shown per deleted message
MAX_REMINDER_SECONDS = 30 * 86400   # maximum reminder duration: 30 days
MAX_SERVER_REMINDERS = 20           # maximum active reminders per server

# Load environment variables
load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]

reminders_col = db["reminders"]
stickies_col = db["stickies"]
stick_reactions_col = db["stick_reactions"]
# One document per member per server with exactly four fields: guild_id, user_id, total (all time), daily (today).
# Yesterday's daily number is never kept: "daily" is set back to 0 at midnight (see _ensure_daily_reset).
message_counts_col = db["message_counts"]

# "Daily" follows the same day boundary as the rest of the bot (midnight UTC+8).
COUNT_TZ = timezone(timedelta(hours=8))
COUNT_FLUSH_SECONDS = 15
DAILY_RESET_ID = "daily_reset"   # the ONE extra document in the collection: remembers the day of the last reset


def today_key() -> str:
    return datetime.now(COUNT_TZ).strftime("%Y-%m-%d")


# ------------------ REMINDER HELPERS ------------------ #

async def get_reminders_from_data(guild_id: str) -> list:
    cursor = reminders_col.find({"guild_id": guild_id})
    return await cursor.to_list(length=None)

async def add_reminder(rem_data: dict):
    await reminders_col.insert_one(rem_data)

async def remove_reminder(guild_id: str, rem_id: int):
    await reminders_col.delete_one({"guild_id": guild_id, "id": rem_id})

# ------------------ STICKY HELPERS ------------------ #

async def get_sticks_from_data(guild_id: str) -> list:
    cursor = stickies_col.find({"guild_id": guild_id})
    return await cursor.to_list(length=None)

async def save_stick_item(guild_id: str, channel_id: int, server_name: str, text: str, message_id: int):
    await stickies_col.update_one(
        {"guild_id": guild_id, "channel_id": channel_id},
        {"$set": {"server_name": server_name, "text": text, "message_id": message_id}},
        upsert=True
    )

async def remove_stick_item(guild_id: str, channel_id: int):
    await stickies_col.delete_one({"guild_id": guild_id, "channel_id": channel_id})

# ------------------ STICK REACTION HELPERS ------------------ #

async def save_stick_reaction(guild_id: str, channel_id: int, emoji: str):
    await stick_reactions_col.update_one(
        {"guild_id": guild_id, "channel_id": channel_id},
        {"$set": {"emoji": emoji}},
        upsert=True
    )

async def remove_stick_reaction(guild_id: str, channel_id: int):
    await stick_reactions_col.delete_one({"guild_id": guild_id, "channel_id": channel_id})

# ------------------ TIME PARSER ------------------ #

def parse_time(time_str: str) -> int | None:
    if not time_str:
        return None

    units = {
        's': 1, 'sec': 1, 'second': 1, 'seconds': 1,
        'm': 60, 'min': 60, 'minute': 60, 'minutes': 60,
        'h': 3600, 'hr': 3600, 'hrs': 3600, 'hour': 3600, 'hours': 3600,
        'd': 86400, 'day': 86400, 'days': 86400,
        'w': 604800, 'wk': 604800, 'wks': 604800, 'week': 604800, 'weeks': 604800,
        'mo': 2592000, 'month': 2592000, 'months': 2592000,
    }

    matches = re.findall(r"(\d+)\s*([a-zA-Z]+)", time_str)
    if not matches:
        return None

    cleaned = re.sub(r"(\d+)\s*([a-zA-Z]+)", "", time_str).strip()
    if cleaned:
        return None

    total_seconds = 0
    for val_str, unit_str in matches:
        unit = unit_str.lower()
        if unit in units:
            total_seconds += int(val_str) * units[unit]
        else:
            return None

    return total_seconds if total_seconds > 0 else None

# ------------------ CONFIRMATION VIEW ------------------ #

class PurgeConfirmView(discord.ui.View):
    def __init__(self, ctx, timeout=600.0):
        super().__init__(timeout=timeout)
        self.ctx = ctx
        self.value = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user != self.ctx.author:
            await interaction.response.send_message("You cannot use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.value = True
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.value = False
        await interaction.response.defer()
        self.stop()

# ------------------ COG CLASS ------------------ #

class Message(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.sticky_locks = {}
        # channel_id -> deque of the most recent deleted messages (newest first)
        self.deleted_messages: dict[int, deque] = {}
        # channel_id -> emoji the bot reacts with on every message (cached so we don't hit the DB per message)
        self.stick_reactions: dict[int, str] = {}
        # (guild_id, user_id) -> messages not yet written to the database (written in batches, not per message)
        self.count_buffer: dict[tuple[int, int], dict[str, int]] = {}
        self.daily_reset_date: str | None = None     # day the "daily" counters were last reset (cached)
        self.daily_reset_lock = asyncio.Lock()

    async def cog_load(self):
        try:
            await message_counts_col.create_index([("guild_id", 1), ("total", -1)])
        except Exception as e:
            print(f"[message] couldn't create the message-count index: {e!r}")
        try:
            # One-off migration of older formats (a field per day, or a daily_date field): keep today's number,
            # drop everything else. Does nothing once every document is converted.
            today = today_key()
            await message_counts_col.update_many(
                {"$or": [{"days": {"$exists": True}}, {"daily_date": {"$exists": True}}]},
                [{"$set": {"daily": {"$cond": [{"$eq": ["$daily_date", today]},
                                               {"$ifNull": ["$daily", 0]},
                                               {"$ifNull": [f"$days.{today}", 0]}]}}},
                 {"$unset": ["days", "daily_date"]}])
            # First run of this version: the counters above are already correct for today.
            await message_counts_col.update_one({"_id": DAILY_RESET_ID}, {"$setOnInsert": {"date": today}}, upsert=True)
        except Exception as e:
            print(f"[message] couldn't convert the old message counts: {e!r}")
        self.flush_counts.start()
        try:
            async for doc in stick_reactions_col.find({}):
                self.stick_reactions[doc["channel_id"]] = doc["emoji"]
        except Exception as e:   # never stop the cog from loading because of the database
            print(f"[message] couldn't load sticky reactions: {e!r}")

    async def cog_unload(self):
        self.flush_counts.cancel()
        await self._flush_counts_now()

    # ------------------ MESSAGE COUNTER ------------------ #

    def _count_message(self, message: discord.Message):
        slot = self.count_buffer.setdefault((message.guild.id, message.author.id), {})
        day = today_key()
        slot[day] = slot.get(day, 0) + 1

    async def _ensure_daily_reset(self) -> str:
        """Sets every member's "daily" back to 0 once per day (midnight UTC+8). Returns today's date key.

        Only the members who actually have a daily number are touched, and the day of the last reset is
        remembered in one single document, so a restart or downtime over midnight can't skip or repeat it.
        """
        today = today_key()
        if self.daily_reset_date == today:
            return today
        async with self.daily_reset_lock:
            if self.daily_reset_date == today:
                return today
            try:
                meta = await message_counts_col.find_one({"_id": DAILY_RESET_ID}) or {}
                if meta.get("date") != today:
                    await message_counts_col.update_many({"daily": {"$gt": 0}}, {"$set": {"daily": 0}})
                    await message_counts_col.update_one({"_id": DAILY_RESET_ID}, {"$set": {"date": today}}, upsert=True)
                self.daily_reset_date = today
            except Exception as e:      # try again on the next flush / lookup
                print(f"[message] couldn't reset the daily message counts: {e!r}")
        return today

    async def _flush_counts_now(self):
        today = await self._ensure_daily_reset()
        if not self.count_buffer:
            return
        buffer, self.count_buffer = self.count_buffer, {}
        ops = []
        for (gid, uid), days in buffer.items():
            # Everything goes into the all-time total; only today's messages go into "daily"
            # (messages from before midnight that are flushed late are not added to the new day).
            ops.append(UpdateOne(
                {"_id": f"{gid}:{uid}"},
                {"$inc": {"total": sum(days.values()), "daily": days.get(today, 0)},
                 "$set": {"guild_id": gid, "user_id": uid}},
                upsert=True))
        try:
            await message_counts_col.bulk_write(ops, ordered=False)
        except Exception as e:      # keep the numbers and retry on the next flush
            print(f"[message] couldn't save message counts: {e!r}")
            for key, days in buffer.items():
                slot = self.count_buffer.setdefault(key, {})
                for day, n in days.items():
                    slot[day] = slot.get(day, 0) + n

    @tasks.loop(seconds=COUNT_FLUSH_SECONDS)
    async def flush_counts(self):
        await self._flush_counts_now()

    async def get_message_stats(self, guild_id: int, user_id: int) -> tuple[int, int, int]:
        """(messages today, total messages, rank by total) - includes messages still waiting in the buffer."""
        today = await self._ensure_daily_reset()
        doc = await message_counts_col.find_one({"_id": f"{guild_id}:{user_id}"}) or {}
        pending = self.count_buffer.get((guild_id, user_id), {})
        total = int(doc.get("total", 0)) + sum(pending.values())
        daily = int(doc.get("daily", 0)) + pending.get(today, 0)
        rank = 0
        if total:
            rank = 1 + await message_counts_col.count_documents({"guild_id": guild_id, "total": {"$gt": total}})
        return daily, total, rank

    async def get_next_reminder_id(self, guild_id: str) -> int:
        reminders = await get_reminders_from_data(guild_id)
        existing_ids = {r["id"] for r in reminders}
        candidate = 1
        while candidate in existing_ids:
            candidate += 1
        return candidate

    async def send_missing_args(self, ctx, usage: str):
        embed = discord.Embed(
            title="⚠️ Missing Arguments",
            description=f"Usage: `{usage}`",
            color=discord.Color.gold()
        )
        await ctx.send(embed=embed, ephemeral=True)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return

        self._count_message(message)

        guild_id = str(message.guild.id)
        channel_id = message.channel.id

        # Sticky reaction: react to every message typed in this channel
        react_emoji = self.stick_reactions.get(channel_id)
        if react_emoji:
            try:
                await message.add_reaction(react_emoji)
            except discord.NotFound:
                pass
            except discord.HTTPException:
                # emoji was deleted / bot lost access -> stop trying instead of failing on every message
                self.stick_reactions.pop(channel_id, None)
                await remove_stick_reaction(guild_id, channel_id)

        sticks = await get_sticks_from_data(guild_id)
        stick_data = next((s for s in sticks if s["channel_id"] == channel_id), None)
        if not stick_data:
            return

        await asyncio.sleep(5)

        sticks = await get_sticks_from_data(guild_id)
        stick_data = next((s for s in sticks if s["channel_id"] == channel_id), None)
        if not stick_data:
            return

        lock = self.sticky_locks.setdefault(channel_id, asyncio.Lock())

        async with lock:
            latest_msg = None
            async for m in message.channel.history(limit=1):
                latest_msg = m

            if latest_msg and latest_msg.id == stick_data["message_id"]:
                return

            try:
                old_msg = await message.channel.fetch_message(stick_data["message_id"])
                await old_msg.delete()
            except Exception:
                pass

            embed = discord.Embed(
                description=f"📌 **Sticky Message**\n\n{stick_data['text']}",
                color=DARK_BLUE
            )
            new_msg = await message.channel.send(embed=embed)
            await save_stick_item(guild_id, channel_id, message.guild.name, stick_data['text'], new_msg.id)

    # ------------------ SNIPE ------------------ #

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message):
        """Remember the last SNIPE_LIMIT deleted messages of every channel."""
        if not message.guild or message.author.bot:
            return
        if not message.content and not message.attachments:
            return

        entry = {
            "author_id": message.author.id,
            "author_name": str(message.author),
            "avatar": message.author.display_avatar.url,
            "content": message.content or "",
            "attachments": [a.url for a in message.attachments],
            "sent_at": message.created_at,
            "deleted_at": datetime.now(timezone.utc),
        }
        self.deleted_messages.setdefault(message.channel.id, deque(maxlen=SNIPE_LIMIT)).appendleft(entry)

    @commands.hybrid_command(
        name="snipe",
        description="Show the 5 most recently deleted messages of a channel.",
        usage="?snipe [#channel]"
    )
    @app_commands.describe(channel="Channel to snipe (defaults to the current channel)")
    @commands.has_permissions(manage_messages=True)
    async def snipe(self, ctx, channel: typing.Optional[discord.TextChannel] = None):
        target = channel or ctx.channel

        # You can only snipe channels you are able to read yourself.
        if not target.permissions_for(ctx.author).view_channel:
            return await ctx.send(embed=discord.Embed(
                title="🔒 Access Denied",
                description=f"You can't view {target.mention}, so you can't snipe it.",
                color=discord.Color.red()
            ), ephemeral=True)

        entries = list(self.deleted_messages.get(target.id, []))
        if not entries:
            return await ctx.send(embed=discord.Embed(
                description=f"🕵️ No recently deleted messages to snipe in {target.mention}.",
                color=DARK_BLUE
            ))

        embed = discord.Embed(
            title=f"🕵️ Sniped Messages — #{target.name}",
            description=f"Showing the last **{len(entries)}** deleted message(s), newest first.",
            color=DARK_BLUE
        )
        for i, e in enumerate(entries, start=1):
            text = e["content"] or "*[no text]*"
            if len(text) > SNIPE_CONTENT_MAX:
                text = text[:SNIPE_CONTENT_MAX] + "…"
            if e["attachments"]:
                text += "\n📎 " + " ".join(f"[file {n}]({u})" for n, u in enumerate(e["attachments"], 1))
            sent = int(e["sent_at"].timestamp())
            deleted = int(e["deleted_at"].timestamp())
            embed.add_field(
                name=f"{i}. {e['author_name']}",
                value=f"{text}\n-# Sent <t:{sent}:R> • Deleted <t:{deleted}:R> • <@{e['author_id']}>",
                inline=False
            )
        embed.set_thumbnail(url=entries[0]["avatar"])
        embed.set_footer(text="Only messages deleted since the bot last started are remembered.")
        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="message",
        aliases=["m"],
        description="Shows how many messages you (or another member) sent in this server: today and in total.",
        usage="?message [@member]"
    )
    @app_commands.describe(member="The member to check (defaults to you)")
    @commands.guild_only()
    async def view_message(self, ctx, member: typing.Optional[discord.Member] = None):
        # Always about the member (default: the author), never about a message that was replied to.
        member = member or ctx.author
        daily, total, rank = await self.get_message_stats(ctx.guild.id, member.id)

        embed = discord.Embed(title=f"💬 Messages — {member.display_name}", color=DARK_BLUE)
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.description = (
            f"📅 **Today:** {daily:,}\n"
            f"🏆 **Total:** {total:,}\n"
            f"📊 **Rank:** {f'#{rank:,}' if rank else '—'}"
        )
        embed.set_footer(text="Messages are counted per server • 'Today' resets at midnight UTC+8")
        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="messageinfo",
        aliases=["minfo", "msginfo"],
        description="View details of a message by providing its ID or replying to it.",
        usage="?messageinfo {message_id} (or reply to a message)"
    )
    @app_commands.describe(message_id="The ID of the message to view (Optional if replying)")
    async def message_info(self, ctx, message_id: str = None):
        target_msg = None
        has_reply = ctx.message and ctx.message.reference

        if not message_id and not has_reply:
            return await self.send_missing_args(ctx, "?messageinfo {message_id} (or reply)")

        if message_id:
            try:
                target_msg = await ctx.channel.fetch_message(int(message_id))
            except Exception:
                return await ctx.send(embed=discord.Embed(description="❌ Message ID not found in this channel.", color=discord.Color.gold()), ephemeral=True)
        elif has_reply:
            try:
                target_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
            except Exception:
                return await ctx.send(embed=discord.Embed(description="❌ Could not fetch the replied message.", color=discord.Color.gold()), ephemeral=True)

        embed = discord.Embed(
            title="📄 Message Details",
            description=target_msg.content if target_msg.content else "*[No text content / Embed or Attachment]*",
            color=DARK_BLUE,
            timestamp=target_msg.created_at
        )
        embed.set_author(name=str(target_msg.author), icon_url=target_msg.author.display_avatar.url)
        embed.add_field(name="Author ID", value=f"`{target_msg.author.id}`", inline=True)
        embed.add_field(name="Message ID", value=f"`{target_msg.id}`", inline=True)
        embed.add_field(name="Channel", value=target_msg.channel.mention, inline=True)
        embed.add_field(name="Jump URL", value=f"[Go to Message]({target_msg.jump_url})", inline=False)

        if target_msg.attachments:
            attachments_list = "\n".join([f"[{att.filename}]({att.url})" for att in target_msg.attachments])
            embed.add_field(name="Attachments", value=attachments_list, inline=False)

        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="stickmessage",
        aliases=["stickmsg"],
        description="Stick a message to the bottom of the channel.",
        usage="?stickmessage {message}"
    )
    @app_commands.describe(message="The message to stick")
    @commands.has_permissions(administrator=True)
    async def stick(self, ctx, *, message: str):
        if not message:
            return await self.send_missing_args(ctx, "?stickmessage {message}")

        try:
            if ctx.message:
                await ctx.message.delete()
        except Exception:
            pass

        guild_id = str(ctx.guild.id)
        channel_id = ctx.channel.id
        sticks = await get_sticks_from_data(guild_id)

        existing_stick = next((s for s in sticks if s["channel_id"] == channel_id), None)
        if existing_stick:
            try:
                old_msg = await ctx.channel.fetch_message(existing_stick["message_id"])
                await old_msg.delete()
            except Exception:
                pass

        embed = discord.Embed(
            description=f"📌 **Sticky Message**\n\n{message}",
            color=DARK_BLUE
        )
        sent_msg = await ctx.send(embed=embed)
        await save_stick_item(guild_id, channel_id, ctx.guild.name, message, sent_msg.id)

    @commands.hybrid_command(
        name="stickreaction",
        aliases=["stickreact"],
        description="React with an emoji to every message typed in this channel.",
        usage="?stickreaction {emoji}"
    )
    @app_commands.describe(emoji="The emoji the bot will react with on every message")
    @commands.has_permissions(administrator=True)
    async def stickreaction(self, ctx, emoji: str):
        if not emoji:
            return await self.send_missing_args(ctx, "?stickreaction {emoji}")
        emoji = emoji.strip()

        # Make sure the bot can really use this emoji before saving it: react to our own confirmation.
        confirm = await ctx.send(embed=discord.Embed(
            description=f"{emoji} Sticky reaction set. I will react with this emoji to every message in {ctx.channel.mention}.\nUse `?unstickreaction` to remove it.",
            color=discord.Color.green()
        ))
        try:
            await confirm.add_reaction(emoji)
        except discord.HTTPException:
            try:
                await confirm.edit(embed=discord.Embed(
                    description="❌ I can't use that emoji. Use a standard emoji or a custom emoji from a server I'm in.",
                    color=discord.Color.red()
                ))
            except discord.HTTPException:
                pass
            return

        self.stick_reactions[ctx.channel.id] = emoji
        await save_stick_reaction(str(ctx.guild.id), ctx.channel.id, emoji)

    @commands.hybrid_command(
        name="unstickreaction",
        aliases=["unstickreact", "delstickreact"],
        description="Stop reacting to every message in this channel."
    )
    @commands.has_permissions(administrator=True)
    async def unstickreaction(self, ctx):
        if ctx.channel.id not in self.stick_reactions:
            return await ctx.send(embed=discord.Embed(description="❌ No sticky reaction in this channel.", color=discord.Color.red()), ephemeral=True)
        self.stick_reactions.pop(ctx.channel.id, None)
        await remove_stick_reaction(str(ctx.guild.id), ctx.channel.id)
        await ctx.send(embed=discord.Embed(description="✅ Sticky reaction removed from this channel.", color=discord.Color.green()))

    @commands.hybrid_command(
        name="unstick",
        aliases=["deletestick", "delstick", "removestick"],
        description="Remove sticky message from the current channel."
    )
    @commands.has_permissions(administrator=True)
    async def unstick(self, ctx):
        guild_id = str(ctx.guild.id)
        channel_id = ctx.channel.id
        sticks = await get_sticks_from_data(guild_id)

        target = next((s for s in sticks if s["channel_id"] == channel_id), None)
        if not target:
            return await ctx.send(embed=discord.Embed(description="❌ No active sticky message in this channel.", color=discord.Color.red()), ephemeral=True)

        try:
            old_msg = await ctx.channel.fetch_message(target["message_id"])
            await old_msg.delete()
        except Exception:
            pass

        await remove_stick_item(guild_id, channel_id)

        try:
            if ctx.message:
                await ctx.message.delete()
        except Exception:
            pass

        await ctx.send(embed=discord.Embed(description="📌 Sticky message removed from this channel.", color=discord.Color.green()), delete_after=5)

    @commands.hybrid_command(
        name="sticks",
        description="View all active sticky messages in this server."
    )
    @commands.has_permissions(administrator=True)
    async def list_sticks(self, ctx):
        guild_id = str(ctx.guild.id)
        sticks = await get_sticks_from_data(guild_id)

        reacts = [(cid, em) for cid, em in self.stick_reactions.items() if ctx.guild.get_channel(cid)]
        if not sticks and not reacts:
            return await ctx.send(embed=discord.Embed(description="📋 No active sticky messages or reactions in this server.", color=DARK_BLUE))

        embed = discord.Embed(
            title=f"📌 Active Sticky Messages - {ctx.guild.name}",
            color=DARK_BLUE
        )

        for s in sticks:
            embed.add_field(
                name=f"Channel: <#{s['channel_id']}>",
                value=f"**Message:** {s['text']}\n**Message ID:** `{s['message_id']}`",
                inline=False
            )

        if reacts:
            embed.add_field(
                name="Sticky Reactions",
                value="\n".join(f"<#{cid}> → {em}" for cid, em in reacts),
                inline=False
            )

        await ctx.send(embed=embed)

    @commands.hybrid_command(name="remind", aliases=["r"], description="Set a reminder (max 30 days, up to 20 active per server).")
    @app_commands.describe(duration="E.g., 1m1s, 10m, 1h, 1day (max 30d)", message="What to remind you about")
    @commands.has_permissions(administrator=True)
    async def remind(self, ctx, duration: str, *, message: str):
        if not duration or not message:
            return await self.send_missing_args(ctx, "?remind {duration} {message}")

        seconds = parse_time(duration)
        if not seconds:
            return await ctx.send(embed=discord.Embed(description="❌ **Invalid format!** Use e.g. `1m1s`, `10sec`, `2hours`, `1day`.", color=discord.Color.red()), ephemeral=True)

        if seconds > MAX_REMINDER_SECONDS:
            return await ctx.send(embed=discord.Embed(description="❌ **Reminder duration cannot exceed 30 days (`30d`).**", color=discord.Color.red()), ephemeral=True)

        guild_id = str(ctx.guild.id)
        active_count = await reminders_col.count_documents({"guild_id": guild_id})
        if active_count >= MAX_SERVER_REMINDERS:
            return await ctx.send(
                embed=discord.Embed(
                    description=f"❌ **This server already has {active_count}/{MAX_SERVER_REMINDERS} active reminders!** Delete one with `{ctx.clean_prefix}deletereminder` or wait for one to finish.",
                    color=discord.Color.red(),
                ),
                ephemeral=True,
            )

        rem_id = await self.get_next_reminder_id(guild_id)
        end_time = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()

        rem_doc = {
            "id": rem_id,
            "author_id": ctx.author.id,
            "username": ctx.author.name,
            "author_name": str(ctx.author),
            "guild_id": guild_id,
            "server_id": ctx.guild.id,
            "server_name": ctx.guild.name,
            "channel_id": ctx.channel.id,
            "message": message,
            "end_time": end_time
        }
        await add_reminder(rem_doc)

        ends_ts = int((datetime.now(timezone.utc) + timedelta(seconds=seconds)).timestamp())
        set_embed = ui.embed(
            "⏰ Reminder Set",
            ui.section(
                "Details",
                ui.line("Reminder ID", f"`#{rem_id}`"),
                ui.line("Message", ui.clip(message, 500)),
                ui.line("Fires", f"<t:{ends_ts}:R> (<t:{ends_ts}:f>)"),
                ui.line("Channel", ctx.channel.mention),
            ),
            color=DARK_BLUE,
            footer=f"Set by {ctx.author.display_name} • delete with {ctx.clean_prefix}deletereminder {rem_id}",
        )
        await ctx.send(embed=set_embed)
        await asyncio.sleep(seconds)

        await remove_reminder(guild_id, rem_id)

        try:
            # Plain text (not an embed) so any ping in the reminder really notifies the person / role.
            await send_plain(ctx.channel, f"🔔 {ctx.author.mention}, reminder: {message}")
        except Exception:
            pass

    @commands.hybrid_command(name="reminders", description="List active server reminders.")
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def list_reminders(self, ctx):
        reminders = await get_reminders_from_data(str(ctx.guild.id))
        if not reminders:
            return await ctx.send(embed=ui.embed(
                "⏰ Active Reminders",
                "There are no active reminders in this server.",
                color=DARK_BLUE,
                footer=f"Create one with {ctx.clean_prefix}remind <duration> <message>"))

        def end_of(r):
            try:
                return datetime.fromisoformat(r["end_time"])
            except (KeyError, ValueError):
                return datetime.now(timezone.utc)

        reminders.sort(key=end_of)   # soonest first
        now = datetime.now(timezone.utc)

        blocks = []
        for r in reminders:
            end_dt = end_of(r)
            ts = int(end_dt.timestamp())
            when = "Due now" if end_dt <= now else f"<t:{ts}:R> (<t:{ts}:f>)"
            channel = f"<#{r['channel_id']}>" if r.get("channel_id") else "Unknown"
            blocks.append("\n".join([
                f"**#{r['id']}** · <@{r['author_id']}>" if r.get("author_id") else f"**#{r['id']}** · {r.get('username', 'Unknown')}",
                ui.line("Message", ui.clip(r.get("message", "—"), 200)),
                ui.line("Fires", when),
                ui.line("Channel", channel),
            ]))

        # Split into pages so a long list never exceeds the embed limit.
        pages, current = [], []
        size = 0
        for block in blocks:
            if current and size + len(block) > 3400:
                pages.append(current)
                current, size = [], 0
            current.append(block)
            size += len(block) + 25
        pages.append(current)

        count = len(reminders)
        for i, page in enumerate(pages, 1):
            title = "⏰ Active Reminders" + (f" ({i}/{len(pages)})" if len(pages) > 1 else "")
            intro = f"**{count}** active reminder{'s' if count != 1 else ''} in **{ctx.guild.name}**, soonest first."
            embed = ui.embed(title, ui.items(page), color=DARK_BLUE, intro=intro if i == 1 else None,
                             footer=f"Delete one with {ctx.clean_prefix}deletereminder <id>")
            await ctx.send(embed=embed)

    @commands.hybrid_command(name="deletereminder", aliases=["delrmd", "delreminder"], description="Delete an active reminder by ID.")
    @app_commands.describe(reminder_id="The ID of the reminder to delete")
    @commands.has_permissions(administrator=True)
    async def deletereminder(self, ctx, reminder_id: int):
        if reminder_id is None:
            return await self.send_missing_args(ctx, "?deletereminder {reminder_id}")

        guild_id = str(ctx.guild.id)
        reminders = await get_reminders_from_data(guild_id)

        target = next((r for r in reminders if r["id"] == reminder_id), None)
        if not target:
            return await ctx.send(embed=discord.Embed(description=f"❌ **Reminder #{reminder_id} not found.**", color=discord.Color.red()), ephemeral=True)

        await remove_reminder(guild_id, reminder_id)

        await ctx.send(embed=discord.Embed(description=f"🗑️ **Reminder #{reminder_id} deleted successfully!**", color=discord.Color.green()))

    @commands.hybrid_command(
        name="pin", 
        description="Pin a message by providing its ID or replying to it.",
        usage="(message id)/reply to a message"
    )
    @app_commands.describe(message_id="The ID of the message to pin (Optional if replying)")
    @commands.has_permissions(administrator=True)
    async def pin(self, ctx, message_id: str = None):
        target_msg = None
        has_reply = ctx.message and ctx.message.reference

        if not message_id and not has_reply:
            return await self.send_missing_args(ctx, "?pin (message id)/reply to a message")

        if message_id:
            try:
                target_msg = await ctx.channel.fetch_message(int(message_id))
            except Exception:
                await ctx.send(embed=discord.Embed(description="❌ Message ID not found.", color=discord.Color.gold()), ephemeral=True)
                return
        elif has_reply:
            target_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)

        try:
            if ctx.message:
                await ctx.message.delete()
        except Exception:
            pass

        await target_msg.pin()
        await ctx.send(embed=discord.Embed(description="📌 Message pinned successfully!", color=discord.Color.green()), delete_after=5)

    @commands.hybrid_command(
        name="unpin", 
        description="Unpin a message by providing its ID or replying to it.",
        usage="(message id)/reply"
    )
    @app_commands.describe(message_id="The ID of the message to unpin (Optional if replying)")
    @commands.has_permissions(administrator=True)
    async def unpin(self, ctx, message_id: str = None):
        target_msg = None
        has_reply = ctx.message and ctx.message.reference

        if not message_id and not has_reply:
            return await self.send_missing_args(ctx, "?unpin (message id)/reply")

        if message_id:
            try:
                target_msg = await ctx.channel.fetch_message(int(message_id))
            except Exception:
                return await ctx.send(embed=discord.Embed(description="❌ Message ID not found.", color=discord.Color.gold()), ephemeral=True)
        elif has_reply:
            target_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)

        try:
            if ctx.message:
                await ctx.message.delete()
        except Exception:
            pass

        await target_msg.unpin()
        await ctx.send(embed=discord.Embed(description="📌 Message unpinned successfully!", color=discord.Color.green()), delete_after=5)

    @commands.hybrid_command(
        name="purge",
        description="Purge messages from the channel, optionally filtered by user.",
        usage="?purge {amount} [@user]"
    )
    @app_commands.describe(
        amount="Number of messages to delete or 'all'",
        member="User whose messages you want to delete (optional)"
    )
    @commands.has_permissions(manage_messages=True)
    async def purge(self, ctx, amount: str, member: discord.Member = None):
        if not amount:
            return await self.send_missing_args(ctx, "?purge {amount} [@user]")

        # Handle reverse argument order in text commands (e.g., ?purge @user all)
        if amount and member is None:
            try:
                converted_member = await commands.MemberConverter().convert(ctx, amount)
                member = converted_member
                amount = "all"
            except Exception:
                pass

        if ctx.interaction:
            await ctx.interaction.response.defer(ephemeral=True)
        else:
            try:
                await ctx.message.delete()
            except Exception:
                pass

        # Discord API cannot bulk delete messages older than 14 days
        cutoff = datetime.now(timezone.utc) - timedelta(days=13, hours=23, minutes=50)

        if amount.lower() == "all":
            # --- CONFIRMATION LOGIC ---
            view = PurgeConfirmView(ctx, timeout=600.0)
            confirm_embed = discord.Embed(
                title="⚠️ Confirm Purge All",
                description=f"Are you sure you want to purge all recent messages{' from ' + member.mention if member else ''}?\n*This confirmation will expire in 10 minutes.*",
                color=discord.Color.red()
            )
            
            if ctx.interaction:
                confirm_msg = await ctx.interaction.followup.send(embed=confirm_embed, view=view, wait=True, ephemeral=True)
            else:
                confirm_msg = await ctx.send(embed=confirm_embed, view=view)
                
            await view.wait()
            
            if view.value is None or view.value is False:
                err_msg = "⏳ Purge timed out." if view.value is None else "❌ Purge cancelled."
                err_embed = discord.Embed(description=err_msg, color=discord.Color.gold())
                
                if ctx.interaction:
                    return await ctx.interaction.followup.edit_message(confirm_msg.id, embed=err_embed, view=None)
                else:
                    return await confirm_msg.edit(embed=err_embed, view=None, delete_after=5)

            # --- PROCEED WITH PURGE ---
            if not ctx.interaction:
                try:
                    await confirm_msg.delete()
                except Exception:
                    pass

            check_func = lambda m: m.created_at > cutoff and (m.author == member if member else True)
            try:
                deleted = await ctx.channel.purge(limit=1000, check=check_func, bulk=True)
            except discord.HTTPException as e:
                msg = f"❌ **Failed to purge messages:** {e.text}"
                if ctx.interaction:
                    return await ctx.interaction.followup.send(embed=discord.Embed(description=msg, color=discord.Color.red()), ephemeral=True)
                return await ctx.send(embed=discord.Embed(description=msg, color=discord.Color.red()), delete_after=5)

            if member:
                msg = f"🧹 **Purged all recent messages from {member.mention}** ({len(deleted)} message(s) deleted)."
            else:
                msg = f"🧹 **Purged all recent messages** ({len(deleted)} message(s) deleted)."
        else:
            try:
                num = int(amount)
                if num <= 0:
                    err_embed = discord.Embed(description="❌ Please specify a number greater than 0.", color=discord.Color.red())
                    if ctx.interaction:
                        return await ctx.interaction.followup.send(embed=err_embed, ephemeral=True)
                    return await ctx.send(embed=err_embed, delete_after=5)
                
                if member:
                    count = 0
                    def check_func(m):
                        nonlocal count
                        if count < num and m.created_at > cutoff and m.author == member:
                            count += 1
                            return True
                        return False

                    deleted = await ctx.channel.purge(limit=500, check=check_func, bulk=True)
                    msg = f"🧹 **Successfully deleted {len(deleted)} message(s) from {member.mention}.**"
                else:
                    deleted = await ctx.channel.purge(limit=num, bulk=True)
                    msg = f"🧹 **Successfully deleted {len(deleted)} message(s).**"

            except ValueError:
                err_embed = discord.Embed(description="❌ Invalid parameter! Provide a number or `all`.", color=discord.Color.red())
                if ctx.interaction:
                    return await ctx.interaction.followup.send(embed=err_embed, ephemeral=True)
                return await ctx.send(embed=err_embed, delete_after=5)
            except discord.HTTPException as e:
                msg = f"❌ **Failed to purge messages:** {e.text}"
                if ctx.interaction:
                    return await ctx.interaction.followup.send(embed=discord.Embed(description=msg, color=discord.Color.red()), ephemeral=True)
                return await ctx.send(embed=discord.Embed(description=msg, color=discord.Color.red()), delete_after=5)

        if ctx.interaction:
            await ctx.interaction.followup.send(embed=discord.Embed(description=msg, color=discord.Color.green()), ephemeral=True)
        else:
            await ctx.send(embed=discord.Embed(description=msg, color=discord.Color.green()), delete_after=5)

    @commands.hybrid_command(
        name="react",
        description="Make the bot react to a message with an emoji.",
        usage="?react {emoji}  (reply to a message, or give a message ID)"
    )
    @app_commands.describe(emoji="The emoji to react with", message_id="Message ID (optional if you reply to a message)")
    @commands.has_permissions(manage_messages=True)
    async def react(self, ctx, emoji: str, message_id: str = None):
        if not emoji:
            return await self.send_missing_args(ctx, "?react {emoji} (reply to a message, or add a message ID)")
        emoji = emoji.strip()

        # Target: the replied-to message, else a given message ID, else the command message itself.
        target = None
        if ctx.message and ctx.message.reference and ctx.message.reference.message_id:
            try:
                target = await ctx.channel.fetch_message(ctx.message.reference.message_id)
            except discord.HTTPException:
                target = None
        if target is None and message_id and message_id.isdigit():
            try:
                target = await ctx.channel.fetch_message(int(message_id))
            except discord.HTTPException:
                return await ctx.send(embed=discord.Embed(description="❌ I couldn't find that message in this channel.", color=discord.Color.red()), ephemeral=True)
        if target is None and ctx.message and not ctx.interaction:
            target = ctx.message
        if target is None:
            return await ctx.send(embed=discord.Embed(description="❌ Give a message ID or reply to a message.", color=discord.Color.red()), ephemeral=True)

        try:
            await target.add_reaction(emoji)
        except discord.HTTPException:
            return await ctx.send(embed=discord.Embed(
                description="❌ I can't use that emoji. Use a standard emoji or a custom emoji from a server I'm in.",
                color=discord.Color.red()), ephemeral=True)

        if ctx.interaction:
            await ctx.interaction.response.send_message(f"✅ Reacted with {emoji}", ephemeral=True)
        elif target is not ctx.message:
            try:
                await ctx.message.delete()     # keep the channel clean when reacting to another message
            except discord.HTTPException:
                pass

    @commands.hybrid_command(
        name="say",
        description="Make the bot say a message, as plain text or inside an embed (-embed)."
    )
    @app_commands.describe(
        message="The message you want the bot to repeat",
        embed="Send the message inside an embed instead of plain text"
    )
    @commands.has_permissions(administrator=True)
    async def say(self, ctx, *, message: str, embed: bool = False):
        # Text command: add -embed (or -e) anywhere in the message to send it as an embed.
        # Slash command: use the `embed` option.
        if message:
            flag = re.compile(r"(?:^|\s)-(?:embed|e)\b", re.IGNORECASE)
            if flag.search(message):
                embed = True
                message = flag.sub(" ", message).strip()
        if not message:
            return await self.send_missing_args(ctx, "?say {message} [-embed]")

        try:
            if ctx.message:
                await ctx.message.delete()
        except Exception:
            pass

        if embed:
            # Embed only: no mention text above it and nobody gets pinged.
            await ctx.channel.send(embed=discord.Embed(description=message[:4096], color=DARK_BLUE),
                                   allowed_mentions=discord.AllowedMentions.none())
        else:
            # Plain text exactly as typed (bypasses the global "everything is an embed" layer).
            await send_plain(ctx.channel, message)
        if ctx.interaction:
            await ctx.interaction.response.send_message("✅ Sent.", ephemeral=True)

async def setup(bot):
    await bot.add_cog(Message(bot))
