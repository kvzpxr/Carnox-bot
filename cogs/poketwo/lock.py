import asyncio
import time
import os
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
import discord
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorClient
from view.theme import DARK_BLUE

# Load environment variables and setup MongoDB for p2config checks
load_dotenv()
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]
toggles_col = db["p2_config"]
lock_messages_col = db["lock_messages"]   # one document per Lock embed, so Unlock keeps working after a restart

TARGET_BOT_ID = 716390085896962058

# Admins must set an auto-unlock time, and it must be between 1 and 24 hours.
MIN_UNLOCK_SECONDS = 1 * 3600
MAX_UNLOCK_SECONDS = 24 * 3600
# Safety net only: a lock document is deleted the moment the channel is unlocked. If that never happens
# (bot offline for a long time, channel deleted ...) MongoDB removes it this long after it should have ended.
LOCK_DOC_GRACE_SECONDS = 24 * 3600

# Who is allowed to unlock when "Restricted Unlock" is ON, per lock category.
# (label shown in the lock embed). Role based categories show the role mention instead.
UNLOCKER_LABELS = {
    "shinyhunt": "Shiny Hunters",
    "collection": "Collectors",
    "reserve": "Reservers",
}
ROLE_LOCK_NAMES = {
    "rare": "Rare",
    "regional": "Regional",
    "gmax": "GMax",
    "eevos": "Eevos",
    "paradox": "Paradox",
}


def describe_unlockers(is_restricted: bool, lock_type: str = None, role_id: int = None) -> str:
    """Text for the 'Who can unlock' line of the lock embed."""
    if not is_restricted:
        return "Everyone"
    if lock_type in UNLOCKER_LABELS:
        return f"{UNLOCKER_LABELS[lock_type]} / Admins / Owner"
    if lock_type in ROLE_LOCK_NAMES:
        who = f"<@&{role_id}> members" if role_id else f"{ROLE_LOCK_NAMES[lock_type]} ping role"
        return f"{who} / Admins / Owner"
    return "Admins / Owner"


def disabled_copy(message: discord.Message) -> discord.ui.View:
    """A greyed-out copy of the buttons currently on `message`."""
    view = discord.ui.View.from_message(message, timeout=None)
    for child in view.children:
        child.disabled = True
    return view


async def save_lock_message(msg: discord.Message, *, is_restricted: bool, allowed_user_ids=None,
                            lock_type: str = None, role_id: int = None, unlock_at: float = None):
    """Remembers who may unlock this specific lock embed (and when it auto-unlocks).

    The document only exists while the channel is locked: every unlock path deletes it.
    """
    ends_in = (unlock_at - time.time()) if unlock_at else MAX_UNLOCK_SECONDS   # manual ?lock has no timer
    await lock_messages_col.update_one(
        {"message_id": msg.id},
        {"$set": {
            "message_id": msg.id, "channel_id": msg.channel.id, "guild_id": msg.guild.id,
            "is_restricted": bool(is_restricted), "allowed_user_ids": list(allowed_user_ids or []),
            "lock_type": lock_type, "role_id": role_id, "unlock_at": unlock_at,
            "expire_at": datetime.now(timezone.utc) + timedelta(seconds=max(ends_in, 0) + LOCK_DOC_GRACE_SECONDS),
        }},
        upsert=True
    )


class UnlockView(discord.ui.View):
    """Persistent Unlock button: registered once at startup, never expires, survives restarts.

    All per-lock state (restricted? who is allowed?) is read from MongoDB using the id of the
    message the button is on, instead of being kept in this object.
    """
    def __init__(self, cog=None):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Unlock", style=discord.ButtonStyle.success, custom_id="unlock_channel")
    async def unlock_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        cog = self.cog or interaction.client.get_cog("Lock")
        doc = await lock_messages_col.find_one({"message_id": interaction.message.id}) or {}
        if not doc:
            # Lock embed from before this fix: fall back to the server-wide restricted setting.
            guild_cfg = await toggles_col.find_one({"_id": interaction.guild.id}) or {}
            doc["is_restricted"] = any(
                c.get("restricted", False) for c in guild_cfg.get("locks", {}).values() if isinstance(c, dict)
            )
        is_restricted = doc.get("is_restricted", False)
        allowed_user_ids = doc.get("allowed_user_ids", [])
        lock_type = doc.get("lock_type")
        allowed_role_id = doc.get("role_id")

        target_bot = interaction.guild.get_member(TARGET_BOT_ID)
        if not target_bot:
            try:
                target_bot = await interaction.guild.fetch_member(TARGET_BOT_ID)
            except discord.NotFound:
                return await interaction.response.send_message(
                    embed=discord.Embed(description="❌ Target bot was not found in this server.", color=discord.Color.red()),
                    ephemeral=True)

        # If restricted mode is ON, only admins, server owner, or reservers can unlock
        if is_restricted:
            is_admin = interaction.user.guild_permissions.manage_channels
            is_owner = interaction.guild.owner_id == interaction.user.id
            is_allowed = interaction.user.id in allowed_user_ids
            has_role = bool(allowed_role_id) and any(r.id == allowed_role_id for r in getattr(interaction.user, "roles", []))
            if not (is_admin or is_owner or is_allowed or has_role):
                who = describe_unlockers(True, lock_type, allowed_role_id)
                return await interaction.response.send_message(f"❌ Restricted unlock is enabled for this lock. Only **{who}** can unlock.", ephemeral=True)

        # Check if already unlocked
        perms = interaction.channel.permissions_for(target_bot)
        if perms.view_channel:
            await interaction.message.edit(view=disabled_copy(interaction.message))
            await lock_messages_col.delete_one({"message_id": interaction.message.id})
            embed = discord.Embed(
                description="⚠️ This channel is already unlocked.",
                color=discord.Color.yellow()
            )
            return await interaction.response.send_message(embed=embed)

        await interaction.channel.set_permissions(target_bot, view_channel=True)
        await interaction.message.edit(view=disabled_copy(interaction.message))
        await lock_messages_col.delete_one({"message_id": interaction.message.id})
        
        timestamp = int(time.time())
        embed = discord.Embed(
            description=(
                f"### 🔓 Channel Unlocked\n\n"
                f"**Unlocked by:** {interaction.user.mention}\n"
                f"**Time:** <t:{timestamp}:t> (<t:{timestamp}:R>)"
            ), 
            color=DARK_BLUE
        )
        await interaction.response.send_message(embed=embed)

        if cog and interaction.channel.id in cog.active_locks:
            del cog.active_locks[interaction.channel.id]

class Lock(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.active_locks = {}

    async def cog_load(self):
        # Register the Unlock button ONCE so every old and new lock embed keeps working after a restart.
        self.bot.add_view(UnlockView(self))
        await lock_messages_col.create_index("expire_at", expireAfterSeconds=0)
        try:
            # One-off cleanup: old versions kept every finished lock (flagged active=False) for 90 days.
            await lock_messages_col.delete_many({"active": False})
        except Exception as e:
            print(f"[lock] couldn't clean up finished lock documents: {e!r}")
        self.bot.loop.create_task(self._restore_pending_unlocks())

    async def _restore_pending_unlocks(self):
        """Auto-unlock timers live in memory, so re-arm the ones that were interrupted by a restart."""
        await self.bot.wait_until_ready()
        async for doc in lock_messages_col.find({"unlock_at": {"$ne": None}}):
            channel = self.bot.get_channel(doc["channel_id"])
            if channel is None:
                await lock_messages_col.delete_one({"_id": doc["_id"]})   # channel is gone, nothing to unlock
                continue
            target_bot = channel.guild.get_member(TARGET_BOT_ID)
            if target_bot is None:
                continue
            remaining = max(1, int(doc["unlock_at"] - time.time()))
            self.bot.loop.create_task(self.auto_unlock_channel(channel, target_bot, remaining, doc["message_id"]))

    # ------------------ FUNCTION 1: AUTO-LOCK (Handles Lock Delay) ------------------ #
    async def auto_lock(
        self, 
        channel: discord.TextChannel, 
        lock_delay: int = 0, 
        unlock_delay: int = 0, 
        lock_type: str = None, 
        allowed_user_ids: list[int] = None
    ):
        """Waits for lock_delay (if set) and locks the channel from the target bot."""
        # An auto-unlock time is mandatory (1 to 24 hours); never lock without one.
        unlock_delay = min(max(int(unlock_delay or MAX_UNLOCK_SECONDS), MIN_UNLOCK_SECONDS), MAX_UNLOCK_SECONDS)
        target_bot = channel.guild.get_member(TARGET_BOT_ID)
        if not target_bot:
            try:
                target_bot = await channel.guild.fetch_member(TARGET_BOT_ID)
            except discord.NotFound:
                return

        # Wait for the configured lock delay before locking
        if lock_delay > 0:
            warning_msg = await channel.send(f"⏳ Locking in {lock_delay} seconds...")
            
            def check(m):
                return (
                    m.channel.id == channel.id and
                    m.author.id == TARGET_BOT_ID and
                    "congratulations" in m.content.lower() and
                    "you caught a level" in m.content.lower()
                )
            
            try:
                # Wait for the catch message until lock_delay expires
                await self.bot.wait_for('message', check=check, timeout=lock_delay)
                
                try:
                    await warning_msg.delete()
                except discord.HTTPException:
                    pass
                return
            
            except asyncio.TimeoutError:
                try:
                    await warning_msg.delete()
                except discord.HTTPException:
                    pass

        await channel.set_permissions(target_bot, view_channel=False)
        
        # Check if restricted unlock is active in this server's p2config for this lock type
        guild_cfg = await toggles_col.find_one({"_id": channel.guild.id}) or {}
        locks_cfg = guild_cfg.get("locks", {})
        
        # Only THIS category's "Restricted Unlock" setting matters. (Previously any other
        # restricted category made every lock look restricted.)
        section_cfg = locks_cfg.get(lock_type) if lock_type else None
        is_restricted = bool(section_cfg.get("restricted", False)) if isinstance(section_cfg, dict) else False

        role_id = guild_cfg.get(lock_type) if lock_type in ROLE_LOCK_NAMES else None
        who_can_unlock = describe_unlockers(is_restricted, lock_type, role_id)
        
        timestamp = int(time.time())
        embed = discord.Embed(
            description=(
                f"### 🔒 Channel Locked\n\n"
                f"**Locked:** <t:{timestamp}:t> (<t:{timestamp}:R>)\n"
                f"**Who can unlock:** {who_can_unlock}"
            ), 
            color=DARK_BLUE
        )
        
        view = UnlockView(self)
        msg = await channel.send(embed=embed, view=view)
        self.active_locks[channel.id] = (view, msg)
        await save_lock_message(
            msg, is_restricted=is_restricted, allowed_user_ids=allowed_user_ids, lock_type=lock_type,
            role_id=role_id, unlock_at=time.time() + unlock_delay,
        )

        self.bot.loop.create_task(self.auto_unlock_channel(channel, target_bot, unlock_delay, msg.id))

    # ------------------ FUNCTION 2: AUTO-UNLOCK (Handles Auto-Unlock Timer) ------------------ #
    async def auto_unlock_channel(self, channel: discord.TextChannel, target_bot: discord.Member, duration: int, message_id: int = None):
        """Waits for duration seconds and restores target bot permissions."""
        await asyncio.sleep(duration)
        if message_id:
            doc = await lock_messages_col.find_one({"message_id": message_id})
            if not doc:
                return   # someone already unlocked it by hand (that deletes the document)
            await lock_messages_col.delete_one({"message_id": message_id})
        perms = channel.permissions_for(target_bot)
        if not perms.view_channel:
            await channel.set_permissions(target_bot, view_channel=True)
            
            timestamp = int(time.time())
            embed = discord.Embed(
                description=(
                    f"### 🔓 Channel Auto-Unlocked\n\n"
                    f"**Unlocked:** <t:{timestamp}:t> (<t:{timestamp}:R>)\n"
                    f"**Reason:** Auto-unlock timer completed"
                ), 
                color=DARK_BLUE
            )
            await channel.send(embed=embed)
            
            try:
                if message_id:
                    lock_msg = await channel.fetch_message(message_id)
                    await lock_msg.edit(view=disabled_copy(lock_msg))
            except discord.HTTPException:
                pass
            self.active_locks.pop(channel.id, None)

    @commands.hybrid_command(name="lock", aliases=["l"], description="Locks the channel from the target bot.")
    async def lock(self, ctx):
        target_bot = ctx.guild.get_member(TARGET_BOT_ID)
        if not target_bot:
            try:
                target_bot = await ctx.guild.fetch_member(TARGET_BOT_ID)
            except discord.NotFound:
                return await ctx.send("❌ Target bot was not found in this server.")

        guild_cfg = await toggles_col.find_one({"_id": ctx.guild.id}) or {}
        locks_cfg = guild_cfg.get("locks", {})
        is_restricted = any(
            cfg.get("restricted", False)
            for cfg in locks_cfg.values()
            if isinstance(cfg, dict)
        )

        if is_restricted:
            is_admin = ctx.author.guild_permissions.manage_channels
            is_owner = ctx.guild.owner_id == ctx.author.id
            if not (is_admin or is_owner):
                return await ctx.send("❌ Restricted mode is ON. Only admins or owner can lock.")

        # Check if already locked
        perms = ctx.channel.permissions_for(target_bot)
        if not perms.view_channel:
            embed = discord.Embed(
                description="⚠️ This channel is already locked.",
                color=discord.Color.yellow()
            )
            return await ctx.send(embed=embed)

        await ctx.channel.set_permissions(target_bot, view_channel=False)
        
        who_can_unlock = "Owner / Admins" if is_restricted else "Everyone"
        timestamp = int(time.time())
        embed = discord.Embed(
            description=(
                f"### 🔒 Channel Locked\n\n"
                f"**Locked by:** {ctx.author.mention}\n"
                f"**Time:** <t:{timestamp}:t> (<t:{timestamp}:R>)\n"
                f"**Who can unlock:** {who_can_unlock}"
            ), 
            color=DARK_BLUE
        )
        
        view = UnlockView(self)
        msg = await ctx.send(embed=embed, view=view)
        self.active_locks[ctx.channel.id] = (view, msg)
        await save_lock_message(msg, is_restricted=is_restricted)

    @commands.hybrid_command(name="unlock", aliases=["u"], description="Unlocks the channel for the target bot.")
    async def unlock(self, ctx):
        target_bot = ctx.guild.get_member(TARGET_BOT_ID)
        if not target_bot:
            try:
                target_bot = await ctx.guild.fetch_member(TARGET_BOT_ID)
            except discord.NotFound:
                return await ctx.send("❌ Target bot was not found in this server.")

        guild_cfg = await toggles_col.find_one({"_id": ctx.guild.id}) or {}
        locks_cfg = guild_cfg.get("locks", {})
        is_restricted = any(
            cfg.get("restricted", False)
            for cfg in locks_cfg.values()
            if isinstance(cfg, dict)
        )

        if is_restricted:
            is_admin = ctx.author.guild_permissions.manage_channels
            is_owner = ctx.guild.owner_id == ctx.author.id
            if not (is_admin or is_owner):
                return await ctx.send("❌ Restricted mode is ON. Only admins or owner can unlock.")

        # Check if already unlocked
        perms = ctx.channel.permissions_for(target_bot)
        if perms.view_channel:
            embed = discord.Embed(
                description="⚠️ This channel is already unlocked.",
                color=discord.Color.yellow()
            )
            return await ctx.send(embed=embed)

        await ctx.channel.set_permissions(target_bot, view_channel=True)
        
        timestamp = int(time.time())
        embed = discord.Embed(
            description=(
                f"### 🔓 Channel Unlocked\n\n"
                f"**Unlocked by:** {ctx.author.mention}\n"
                f"**Time:** <t:{timestamp}:t> (<t:{timestamp}:R>)"
            ), 
            color=DARK_BLUE
        )
        await ctx.send(embed=embed)

        # Grey out the Unlock button of every lock embed still active in this channel, then forget them
        # (works for locks created before a restart too, because the state is in MongoDB).
        async for doc in lock_messages_col.find({"channel_id": ctx.channel.id}):
            try:
                old = await ctx.channel.fetch_message(doc["message_id"])
                await old.edit(view=disabled_copy(old))
            except discord.HTTPException:
                pass
        await lock_messages_col.delete_many({"channel_id": ctx.channel.id})
        self.active_locks.pop(ctx.channel.id, None)

async def setup(bot):
    await bot.add_cog(Lock(bot))