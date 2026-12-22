import asyncio
from datetime import datetime
import discord
from discord import app_commands
from view.theme import DARK_BLUE
from discord.ext import commands
import os
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

# Load environment variables
load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]
catches_col = db["catches"]

TARGET_BOT_ID = 716390085896962058


# Only three counters are stored per member: daily, monthly and all-time.
# Older documents also had weekly / yearly / server_name; those are removed the next time a document is saved.
LEGACY_FIELDS = ("weekly", "yearly", "server_name")


def get_current_date_keys() -> dict:
    """Returns string representations of the current day and month."""
    now = datetime.now()
    return {"day": now.strftime("%Y-%m-%d"), "month": now.strftime("%Y-%m")}


def validate_and_reset_user(user_stats: dict) -> tuple[dict, bool]:
    """Resets the daily / monthly counters if the day / month changed. Returns (updated_stats, was_modified)."""
    current_dates = get_current_date_keys()
    was_modified = False

    for field in LEGACY_FIELDS:
        if field in user_stats:
            user_stats.pop(field)
            was_modified = True

    last = user_stats.get("last_updated") or {}
    if set(last) - {"day", "month"}:
        was_modified = True          # old week / year markers
    last_updated = {"day": last.get("day", ""), "month": last.get("month", "")}
    user_stats["last_updated"] = last_updated

    if last_updated["day"] != current_dates["day"]:
        user_stats["daily"] = 0
        last_updated["day"] = current_dates["day"]
        was_modified = True

    if last_updated["month"] != current_dates["month"]:
        user_stats["monthly"] = 0
        last_updated["month"] = current_dates["month"]
        was_modified = True

    return user_stats, was_modified


# ------------------ CONFIRMATION BUTTONS VIEW ------------------ #
class ResetConfirmationView(discord.ui.View):
    def __init__(self, author_id: int, guild_id: str):
        super().__init__(timeout=600.0)
        self.author_id = author_id
        self.guild_id = guild_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("⚠️ Only the person who invoked this command can click these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm Clear", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        result = await catches_col.delete_many({"guild_id": self.guild_id})

        for child in self.children:
            child.disabled = True

        embed = discord.Embed(
            title="🗑️ Catch Data Cleared",
            description=f"All catch data of this server was deleted from the database (**{result.deleted_count}** user records).",
            color=DARK_BLUE,
            timestamp=datetime.now()
        )
        await interaction.response.edit_message(embed=embed, view=self)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            child.disabled = True

        embed = discord.Embed(
            title="❌ Clear Cancelled",
            description="The catch data for this server remains untouched.",
            color=DARK_BLUE,
            timestamp=datetime.now()
        )
        await interaction.response.edit_message(embed=embed, view=self)
        self.stop()


class Catches(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # Create indexes asynchronously on cog load to keep queries fast
        self.bot.loop.create_task(self._create_indexes())

    async def _create_indexes(self):
        """Ensures index on guild_id exists so leaderboard queries stay fast."""
        await catches_col.create_index("guild_id")

    async def get_user_stats(self, guild_id: str, user_id: str, username: str) -> dict:
        """Fetches a user's stats document from MongoDB or creates default data."""
        doc_id = f"{guild_id}_{user_id}"
        doc = await catches_col.find_one({"_id": doc_id})

        if not doc:
            return {
                "_id": doc_id,
                "guild_id": guild_id,
                "user_id": user_id,
                "username": username,
                "daily": 0,
                "monthly": 0,
                "all_time": 0,
                "last_updated": {"day": "", "month": ""}
            }
        return doc

    async def save_user_stats(self, stats: dict):
        """Upserts a user's stats document in MongoDB."""
        data = {k: v for k, v in stats.items() if k not in LEGACY_FIELDS and k != "_id"}
        await catches_col.update_one(
            {"_id": stats["_id"]},
            {"$set": data, "$unset": {field: "" for field in LEGACY_FIELDS}},   # also removes the old weekly / yearly / server_name
            upsert=True
        )

    # --- EVENT LISTENER ---
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.id != TARGET_BOT_ID or not message.guild:
            return

        if "Congratulations" in message.content and "! You caught a Level" in message.content:
            if not message.mentions:
                return

            caught_user = message.mentions[0]
            guild_id_str = str(message.guild.id)
            user_id_str = str(caught_user.id)

            # 1. Fire Discord Embed immediately (fire-and-forget task)
            embed = discord.Embed(
                title="🎉 Catch Recorded!",
                description=f"{caught_user.name} has caught a pokemon!",
                color=DARK_BLUE,
                timestamp=datetime.now()
            )
            embed.set_footer(text="Pokétwo Catch Tracker")
            
            # Fire and detach—do NOT await this here
            self.bot.loop.create_task(message.channel.send(embed=embed))

            # 2. Process database write in the background
            self.bot.loop.create_task(
                self._process_catch_db_update(guild_id_str, user_id_str, caught_user.name, message.guild.name)
            )

    async def _process_catch_db_update(self, guild_id: str, user_id: str, username: str, server_name: str):
        """Separate async worker method to update MongoDB off the main event loop path."""
        user_stats = await self.get_user_stats(guild_id, user_id, username)
        user_stats, _ = validate_and_reset_user(user_stats)
        user_stats["username"] = username
        user_stats["daily"] = user_stats.get("daily", 0) + 1
        user_stats["monthly"] = user_stats.get("monthly", 0) + 1
        user_stats["all_time"] = user_stats.get("all_time", 0) + 1

        await self.save_user_stats(user_stats)

    # --- COMMAND 1: VIEW INDIVIDUAL USER CATCHES ---
    @commands.hybrid_command(
        name="catches",
        aliases=["c", "mycatches", "usercatches"],
        description="View your own or another user's catch statistics."
    )
    @app_commands.describe(member="Member whose catches to view (defaults to you)")
    async def catches(self, ctx: commands.Context, member: discord.Member = None):
        """Allows users to view their own (or another member's) catch breakdown."""
        if not ctx.guild:
            await ctx.send("This command can only be used inside a server!")
            return

        target = member or ctx.author
        guild_id_str = str(ctx.guild.id)
        user_id_str = str(target.id)

        # Fetch and validate date periods
        user_stats = await self.get_user_stats(guild_id_str, user_id_str, target.name)
        user_stats, was_modified = validate_and_reset_user(user_stats)
        
        if was_modified:
            await self.save_user_stats(user_stats)

        embed = discord.Embed(
            title=f"🎣 Catch Stats — {target.display_name}",
            color=DARK_BLUE,
            timestamp=datetime.now()
        )
        embed.set_thumbnail(url=target.display_avatar.url)
        
        embed.add_field(name="📅 Daily", value=f"**{user_stats.get('daily', 0)}** catches", inline=True)
        embed.add_field(name="📆 Monthly", value=f"**{user_stats.get('monthly', 0)}** catches", inline=True)
        embed.add_field(name="🏆 All-Time", value=f"**{user_stats.get('all_time', 0)}** catches", inline=True)

        embed.set_footer(text=f"Requested by {ctx.author.display_name}", icon_url=ctx.author.display_avatar.url)

        await ctx.send(embed=embed)

    # --- COMMAND 2: CATCH LEADERBOARD ---
    @commands.hybrid_command(
        name="catchleaderboard",
        aliases=["clb"],
        description="View the catch leaderboard for a time period, or clear it."
    )
    @app_commands.describe(timeframe="Which period to show (defaults to all-time)")
    @app_commands.choices(timeframe=[
        app_commands.Choice(name="Daily - catches today", value="d"),
        app_commands.Choice(name="Monthly - catches this month", value="m"),
        app_commands.Choice(name="All-time - every catch ever", value="a"),
        app_commands.Choice(name="Clear - delete ALL catch data (asks to confirm)", value="clear"),
    ])
    async def catch_leaderboard(self, ctx: commands.Context, timeframe: str = "alltime"):
        if not ctx.guild:
            await ctx.send("This command can only be used inside a server!")
            return

        guild_id_str = str(ctx.guild.id)
        tf = timeframe.lower() if timeframe else "alltime"

        # Handle Clear Option (?clb clear). "reset" still works as an alias.
        if tf in ("clear", "reset"):
            if not ctx.author.guild_permissions.administrator:
                await ctx.send("❌ Only an administrator can clear the catch data.")
                return
            view = ResetConfirmationView(author_id=ctx.author.id, guild_id=guild_id_str)
            embed = discord.Embed(
                title="⚠️ Confirm Catch Data Clear",
                description="Are you sure you want to delete **ALL** recorded catch data for this server? It is also removed from the database.\n\n**This action cannot be undone!**",
                color=discord.Color.red(),
                timestamp=datetime.now()
            )
            await ctx.send(embed=embed, view=view)
            return

        timeframe_map = {
            "d": ("daily", "Daily"), "daily": ("daily", "Daily"),
            "m": ("monthly", "Monthly"), "monthly": ("monthly", "Monthly"),
            "a": ("all_time", "All-Time"), "alltime": ("all_time", "All-Time"), "all_time": ("all_time", "All-Time")
        }

        if tf not in timeframe_map:
            await ctx.send("❌ **Invalid timeframe!** Please use: `d` (daily), `m` (monthly), `a` (alltime), or `clear`.")
            return

        stat_key, title_timeframe = timeframe_map[tf]

        cursor = catches_col.find({"guild_id": guild_id_str})
        users_docs = await cursor.to_list(length=None)

        if not users_docs:
            await ctx.send("No catches have been recorded in this server yet!")
            return

        leaderboard_data = []

        for stats in users_docs:
            updated_stats, was_modified = validate_and_reset_user(stats)
            if was_modified:
                await self.save_user_stats(updated_stats)

            count = updated_stats.get(stat_key, 0)
            if count > 0:
                username = updated_stats.get("username", "Unknown User")
                leaderboard_data.append((updated_stats["user_id"], username, count))

        if not leaderboard_data:
            await ctx.send(f"No catches recorded for the **{title_timeframe}** timeframe in this server.")
            return

        leaderboard_data.sort(key=lambda x: x[2], reverse=True)

        embed = discord.Embed(
            title=f"🏆 {title_timeframe} Catch Leaderboard",
            color=DARK_BLUE,
            timestamp=datetime.now()
        )

        description_lines = []
        for rank, (_, username, count) in enumerate(leaderboard_data[:10], start=1):
            medal = "🥇 " if rank == 1 else "🥈 " if rank == 2 else "🥉 " if rank == 3 else f"`#{rank}` "
            description_lines.append(f"{medal}**{username}** — **{count}** catch{'es' if count > 1 else ''}")

        embed.description = "\n".join(description_lines)
        embed.set_footer(text=f"Requested by {ctx.author.display_name}", icon_url=ctx.author.display_avatar.url)

        await ctx.send(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(Catches(bot))