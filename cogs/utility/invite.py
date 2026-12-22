import discord
from view.theme import DARK_BLUE
from discord.ext import commands
from discord import app_commands
import os
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

# Load environment variables
load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]

# Collections for the invite system
invites_col = db["invites"]              # Tracks stats (regular, left, rejoin, bonus) per user per guild
join_history_col = db["join_history"]    # Tracks who invited whom, and if they've joined before
invites_logs_col = db["invites_logs"]    # Per guild: the log channel + "tracking" (is invite tracking switched on?)

TRACKING_OFF_NOTE = "Invite tracking is OFF in this server, so nothing new is recorded. An admin can turn it on with ?invitetoggle"

# ------------------ MONGODB HELPERS ------------------ #

async def get_log_channel(guild_id: str) -> int | None:
    doc = await invites_logs_col.find_one({"guild_id": guild_id})
    return doc.get("log_channel") if doc else None

async def set_log_channel(guild_id: str, channel_id: int):
    await invites_logs_col.update_one(
        {"guild_id": guild_id},
        {"$set": {"log_channel": channel_id}},
        upsert=True
    )

async def set_tracking(guild_id: str, enabled: bool):
    await invites_logs_col.update_one({"guild_id": guild_id}, {"$set": {"tracking": enabled}}, upsert=True)

async def get_user_stats(guild_id: str, user_id: str) -> dict:
    doc = await invites_col.find_one({"guild_id": guild_id, "user_id": user_id})
    if not doc:
        return {"regular": 0, "left": 0, "rejoin": 0, "bonus": 0}
    return doc

async def update_user_stat(guild_id: str, user_id: str, field: str, amount: int = 1):
    await invites_col.update_one(
        {"guild_id": guild_id, "user_id": user_id},
        {"$inc": {field: amount}},
        upsert=True
    )

async def has_joined_before(guild_id: str, member_id: str) -> bool:
    doc = await join_history_col.find_one({"guild_id": guild_id, "member_id": member_id})
    return doc is not None

async def record_join(guild_id: str, member_id: str, inviter_id: str):
    await join_history_col.update_one(
        {"guild_id": guild_id, "member_id": member_id},
        {"$set": {"inviter_id": inviter_id}},
        upsert=True
    )

async def get_inviter(guild_id: str, member_id: str) -> str | None:
    doc = await join_history_col.find_one({"guild_id": guild_id, "member_id": member_id})
    return doc.get("inviter_id") if doc else None


class Invite(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.invite_cache = {}
        self.tracking: set[int] = set()   # guild ids where invite tracking is switched on (OFF by default)

    async def cog_load(self):
        async for doc in invites_logs_col.find({"tracking": True}, projection={"guild_id": 1}):
            self.tracking.add(int(doc["guild_id"]))

    async def update_invite_cache(self, guild):
        """Updates the internal cache of invite links and their uses."""
        try:
            invites = await guild.invites()
            self.invite_cache[guild.id] = {invite.code: invite for invite in invites}
        except discord.Forbidden:
            pass

    @commands.Cog.listener()
    async def on_ready(self):
        for guild in self.bot.guilds:
            if guild.id in self.tracking:
                await self.update_invite_cache(guild)

    @commands.Cog.listener()
    async def on_invite_create(self, invite):
        if invite.guild and invite.guild.id in self.tracking:
            await self.update_invite_cache(invite.guild)

    @commands.Cog.listener()
    async def on_invite_delete(self, invite):
        if invite.guild and invite.guild.id in self.tracking:
            await self.update_invite_cache(invite.guild)

    @commands.Cog.listener()
    async def on_member_join(self, member):
        if member.guild.id not in self.tracking:
            return   # tracking is off: ignore every join
        guild = member.guild
        old_invites = self.invite_cache.get(guild.id, {})
        
        try:
            new_invites = await guild.invites()
        except discord.Forbidden:
            return

        # Identify which invite was used
        used_invite = None
        for invite in new_invites:
            if invite.code in old_invites and invite.uses > old_invites[invite.code].uses:
                used_invite = invite
                break
                
        await self.update_invite_cache(guild)

        gid = str(guild.id)
        mid = str(member.id)

        if used_invite and used_invite.inviter:
            inviter = used_invite.inviter
            iid = str(inviter.id)

            # Check if rejoined
            rejoined = await has_joined_before(gid, mid)
            if rejoined:
                await update_user_stat(gid, iid, "rejoin")
                status = "Rejoined"
            else:
                await update_user_stat(gid, iid, "regular")
                status = "Joined"

            # Record join to map to inviter later
            await record_join(gid, mid, iid)

            # Log to channel
            log_channel_id = await get_log_channel(gid)
            if log_channel_id:
                channel = guild.get_channel(log_channel_id)
                if channel:
                    u = await get_user_stats(gid, iid)
                    total = u.get("regular", 0) + u.get("rejoin", 0) + u.get("bonus", 0) - u.get("left", 0)
                    await channel.send(
                        f"📥 **{member.name}** {status.lower()}! Invited by **{inviter.name}** "
                        f"({total} total invites)"
                    )

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        if member.guild.id not in self.tracking:
            return   # tracking is off: ignore every leave
        gid = str(member.guild.id)
        mid = str(member.id)

        # Look up who originally invited them
        inviter_id = await get_inviter(gid, mid)
        if inviter_id:
            await update_user_stat(gid, inviter_id, "left")

            log_channel_id = await get_log_channel(gid)
            if log_channel_id:
                channel = member.guild.get_channel(log_channel_id)
                if channel:
                    u = await get_user_stats(gid, inviter_id)
                    total = u.get("regular", 0) + u.get("rejoin", 0) + u.get("bonus", 0) - u.get("left", 0)
                    await channel.send(
                        f"📤 **{member.name}** left the server. They were invited by <@{inviter_id}> "
                        f"({total} total invites left)"
                    )

    # ------------------ COMMANDS ------------------ #

    @commands.hybrid_command(
        name="invitelogs",
        description="Sets or displays the channel where join/leave invite logs will be sent."
    )
    @app_commands.describe(channel="The channel for invite logs (optional)")
    @commands.has_permissions(manage_guild=True)
    async def invitelogs(self, ctx, channel: discord.TextChannel = None):
        guild_id = str(ctx.guild.id)
        current_log_id = await get_log_channel(guild_id)

        if channel is None:
            if current_log_id:
                ch = ctx.guild.get_channel(current_log_id)
                ch_str = ch.mention if ch else f"<#{current_log_id}>"
                embed = discord.Embed(
                    description=f"ℹ️ Invite logs are currently set to {ch_str}.",
                    color=DARK_BLUE
                )
            else:
                embed = discord.Embed(
                    description="❌ No invite log channel has been set yet.\nUse `?invitelogs #channel` to configure one.",
                    color=discord.Color.red()
                )
        else:
            await set_log_channel(guild_id, channel.id)
            desc = f"✅ Invite logs will now be sent to {channel.mention}."
            if current_log_id and current_log_id != channel.id:
                old_ch = ctx.guild.get_channel(current_log_id)
                old_str = old_ch.mention if old_ch else f"<#{current_log_id}>"
                desc += f"\n*(Previously set channel was {old_str})*"

            embed = discord.Embed(
                description=desc,
                color=discord.Color.green()
            )

        await ctx.send(embed=embed)

    # prefix-only on purpose (not hybrid): the bot is at Discord's limit of 100 global slash commands
    @commands.command(
        name="invitetoggle",
        help="Turns invite tracking on or off for this server (it is OFF until you turn it on)."
    )
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def invitetoggle(self, ctx):
        gid = ctx.guild.id
        enable = gid not in self.tracking
        await set_tracking(str(gid), enable)
        if enable:
            self.tracking.add(gid)
            await self.update_invite_cache(ctx.guild)
            desc = "✅ Invite tracking is now **ON**. New joins and leaves will be recorded from now on."
            if gid not in self.invite_cache:
                desc += "\n⚠️ I can't read this server's invites. Give me the **Manage Server** permission or nothing can be tracked."
            color = discord.Color.green()
        else:
            self.tracking.discard(gid)
            self.invite_cache.pop(gid, None)
            desc = "🛑 Invite tracking is now **OFF**. All joins and leaves are ignored. Existing stats are kept."
            color = discord.Color.red()
        await ctx.send(embed=discord.Embed(description=desc, color=color))

    @commands.hybrid_command(
        name="invites",
        description="Checks your own or another user's invite statistics."
    )
    @app_commands.describe(member="The member to check (optional)")
    async def invites(self, ctx, member: discord.Member = None):
        member = member or ctx.author
        stats = await get_user_stats(str(ctx.guild.id), str(member.id))
        
        regular = stats.get("regular", 0)
        lefts = stats.get("left", 0)
        rejoins = stats.get("rejoin", 0)
        bonus = stats.get("bonus", 0)
        
        total = regular + rejoins + bonus - lefts

        embed = discord.Embed(title=f"✉️ Invites for {member.name}", color=DARK_BLUE)
        if ctx.guild.id not in self.tracking:
            embed.set_footer(text=TRACKING_OFF_NOTE)
        embed.description = (
            f"**Total:** {total}\n"
            f"**Invites:** {regular}\n"
            f"**Rejoins:** {rejoins}\n"
            f"**Lefts:** {lefts}"
        )
        if bonus != 0:
            embed.description += f"\n**Bonus:** {bonus}"
            
        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="invitelb",
        aliases=["ilb"],
        description="Shows the top 10 inviters in the server."
    )
    async def invitelb(self, ctx):
        cursor = invites_col.find({"guild_id": str(ctx.guild.id)})
        users = await cursor.to_list(length=None)

        if not users:
            return await ctx.send(embed=discord.Embed(description="No invite data found for this server yet.", color=DARK_BLUE))

        # Calculate totals and sort
        leaderboard = []
        for u in users:
            total = u.get("regular", 0) + u.get("rejoin", 0) + u.get("bonus", 0) - u.get("left", 0)
            if total > 0:
                leaderboard.append((u["user_id"], total))

        leaderboard.sort(key=lambda x: x[1], reverse=True)

        embed = discord.Embed(title="🏆 Invite Leaderboard", color=DARK_BLUE)
        if ctx.guild.id not in self.tracking:
            embed.set_footer(text=TRACKING_OFF_NOTE)
        description = ""
        
        for i, (uid, total) in enumerate(leaderboard[:10], start=1):
            description += f"**{i}.** <@{uid}> - **{total}** invites\n"

        embed.description = description or "No one has any valid invites yet!"
        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="addinvites",
        description="Adds bonus invites to a user. (Use negative numbers to remove)"
    )
    @app_commands.describe(member="The member to add invites to", amount="Number of invites")
    @commands.has_permissions(administrator=True)
    async def addinvites(self, ctx, member: discord.Member, amount: int):
        await update_user_stat(str(ctx.guild.id), str(member.id), "bonus", amount)

        word = "Added" if amount >= 0 else "Removed"
        embed = discord.Embed(
            description=f"✅ {word} **{abs(amount)}** bonus invites for {member.mention}.",
            color=discord.Color.green()
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="removeinvites",
        aliases=["reminvites", "delinvites"],
        description="Removes bonus invites from a user.",
        usage="?removeinvites {member} {amount}"
    )
    @app_commands.describe(member="The member to remove invites from", amount="Number of invites to remove")
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def removeinvites(self, ctx, member: discord.Member, amount: int):
        if amount <= 0:
            return await ctx.send(embed=discord.Embed(
                description="❌ The amount must be a number above 0. Example: `?removeinvites @user 5`",
                color=discord.Color.red()), ephemeral=True)

        gid, mid = str(ctx.guild.id), str(member.id)
        await update_user_stat(gid, mid, "bonus", -amount)

        stats = await get_user_stats(gid, mid)
        total = stats.get("regular", 0) + stats.get("rejoin", 0) + stats.get("bonus", 0) - stats.get("left", 0)
        await ctx.send(embed=discord.Embed(
            description=f"✅ Removed **{amount}** invite(s) from {member.mention}.\n**New total:** {total}",
            color=discord.Color.green()))

    @commands.hybrid_command(
        name="resetinvite",
        aliases=["resetinvites"],
        description="Resets the invites of the whole server, or of one member. Asks for confirmation.",
        usage="?resetinvite [user]"
    )
    @app_commands.describe(user="Member to reset (leave empty to reset the whole server)")
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def resetinvite(self, ctx, user: discord.User = None):
        gid = str(ctx.guild.id)
        if user is None:
            count = await invites_col.count_documents({"guild_id": gid})
            if count == 0:
                return await ctx.send(embed=discord.Embed(description="There are no invite records to reset in this server.", color=DARK_BLUE))
            embed = discord.Embed(
                title="Reset ALL invites?",
                description=(f"This permanently erases the invite stats of **{count}** member(s) in **{ctx.guild.name}** "
                             f"(invites, rejoins, lefts and bonus invites).\n\nThis cannot be undone."),
                color=discord.Color.red())
        else:
            stats = await get_user_stats(gid, str(user.id))
            total = stats.get("regular", 0) + stats.get("rejoin", 0) + stats.get("bonus", 0) - stats.get("left", 0)
            embed = discord.Embed(
                title=f"Reset invites for {user.name}?",
                description=(f"{user.mention} currently has **{total}** invite(s) "
                             f"({stats.get('regular', 0)} invites, {stats.get('rejoin', 0)} rejoins, "
                             f"{stats.get('left', 0)} lefts, {stats.get('bonus', 0)} bonus).\n\n"
                             f"All of it will be erased. This cannot be undone."),
                color=discord.Color.red())
        view = ResetInviteConfirmView(ctx.author, ctx.guild, user)
        view.message = await ctx.send(embed=embed, view=view)


class ResetInviteConfirmView(discord.ui.View):
    """Confirm / cancel buttons for ?resetinvite. Only the admin who ran the command can press them."""
    def __init__(self, author: discord.abc.User, guild: discord.Guild, target: discord.abc.User | None):
        super().__init__(timeout=60)
        self.author = author
        self.guild = guild
        self.target = target
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            await interaction.response.send_message("❌ Only the person who ran this command can confirm it.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(
                    embed=discord.Embed(description="⌛ Confirmation timed out. Nothing was reset.", color=discord.Color.greyple()),
                    view=None)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Confirm Reset", style=discord.ButtonStyle.danger, emoji="⚠️")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = str(self.guild.id)
        if self.target is None:
            await invites_col.delete_many({"guild_id": gid})
            # Forget who invited whom, so members leaving later can't push anyone below zero.
            await join_history_col.update_many({"guild_id": gid}, {"$unset": {"inviter_id": ""}})
            text = "✅ All invites in this server have been reset."
        else:
            mid = str(self.target.id)
            await invites_col.delete_one({"guild_id": gid, "user_id": mid})
            await join_history_col.update_many({"guild_id": gid, "inviter_id": mid}, {"$unset": {"inviter_id": ""}})
            text = f"✅ Invites for {self.target.mention} have been reset."
        self.stop()
        await interaction.response.edit_message(embed=discord.Embed(description=text, color=discord.Color.green()), view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(
            embed=discord.Embed(description="❌ Cancelled. Nothing was reset.", color=discord.Color.red()), view=None)


async def setup(bot):
    await bot.add_cog(Invite(bot))