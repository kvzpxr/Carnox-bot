import os
import random
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv

import discord
from discord import app_commands
from view.theme import DARK_BLUE
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorClient

# Load environment variables
load_dotenv()

# Custom Exception for Check Failures
class UserNotStarted(commands.CheckFailure):
    pass

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")

mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]
users_col = db["users"]

BASE_BANK_LIMIT = 500000
UPGRADE_PRICE = 50000
UPGRADE_CAPACITY = 250000

SUPERSCRIPT_MAP = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")


async def get_user_data(user_id: int | str, username: str = None, auto_create: bool = True) -> dict | None:
    uid = str(user_id)
    user_data = await users_col.find_one({"_id": uid})

    default_stats = {
        "bj": {"wins": 0, "losses": 0, "played": 0},
        "cf": {"wins": 0, "losses": 0, "played": 0},
        "hl": {"wins": 0, "losses": 0, "played": 0},
        "slot": {"wins": 0, "losses": 0, "played": 0},
        "rps": {"wins": 0, "losses": 0, "played": 0},
    }

    if not user_data:
        if not auto_create:
            return None

        user_data = {
            "_id": uid,
            "username": username or "Unknown",
            "started": False,
            "cash": 0,
            "bank": None,
            "bank_balance": 0,
            "bank_upgrades": 0,
            "time_deposit": None,
            "last_daily": None,
            "streak": 0,
            "inventory": {},
            "xp": 0,
            "level": 1,
            "gamble_stats": default_stats,
        }
        await users_col.insert_one(user_data)
    else:
        updated = False
        if username and user_data.get("username") != username:
            user_data["username"] = username
            updated = True
        if "xp" not in user_data:
            user_data["xp"] = 0
            user_data["level"] = 1
            updated = True
        if "bank_upgrades" not in user_data:
            user_data["bank_upgrades"] = 0
            updated = True
        if "gamble_stats" not in user_data:
            user_data["gamble_stats"] = default_stats
            updated = True
        if "rps" not in user_data.get("gamble_stats", {}):
            user_data["gamble_stats"]["rps"] = {"wins": 0, "losses": 0, "played": 0}
            updated = True
        if updated:
            await save_user_data(uid, user_data)

    return user_data


async def save_user_data(user_id: int | str, user_data: dict):
    uid = str(user_id)
    await users_col.update_one({"_id": uid}, {"$set": user_data}, upsert=True)


def get_max_bank_capacity(user_data):
    if not user_data.get("bank"):
        return 0
    return BASE_BANK_LIMIT + (user_data.get("bank_upgrades", 0) * UPGRADE_CAPACITY)


def get_req_xp(level):
    return 100 * (2 ** (level - 1))


def add_xp(user_data, xp_amount=10):
    current_xp = user_data.get("xp", 0) + xp_amount
    level = user_data.get("level", 1)

    while True:
        req = get_req_xp(level)
        if current_xp >= req:
            current_xp -= req
            level += 1
        else:
            break

    user_data["xp"] = current_xp
    user_data["level"] = level


def get_interest_rates():
    tz_utc_8 = timezone(timedelta(hours=8))
    today_str = datetime.now(tz_utc_8).strftime("%Y-%m-%d")
    rng = random.Random(today_str)

    weekly_rate = round(rng.uniform(3.0, 6.0), 1)
    monthly_rate = round(rng.uniform(3.0, 6.0), 1)

    return weekly_rate, monthly_rate


INVENTORY_ITEMS = {
    "dog": {"name": "Dog", "emoji": "🐕", "rarity": "Common"},
    "cat": {"name": "Cat", "emoji": "🐈", "rarity": "Common"},
    "mouse": {"name": "Mouse", "emoji": "🐀", "rarity": "Common"},
    "snail": {"name": "Snail", "emoji": "🐌", "rarity": "Common"},
    "rabbit": {"name": "Rabbit", "emoji": "🐇", "rarity": "Common"},
    "squirrel": {"name": "Squirrel", "emoji": "🐿️", "rarity": "Wild"},
    "hedgehog": {"name": "Hedgehog", "emoji": "🦔", "rarity": "Wild"},
    "skunk": {"name": "Skunk", "emoji": "🦨", "rarity": "Wild"},
    "turtle": {"name": "Turtle", "emoji": "🐢", "rarity": "Wild"},
    "snake": {"name": "Snake", "emoji": "🐍", "rarity": "Wild"},
    "penguin": {"name": "Penguin", "emoji": "🐧", "rarity": "Wild"},
    "bear": {"name": "Bear", "emoji": "🐻", "rarity": "Primal"},
    "deer": {"name": "Deer", "emoji": "🦌", "rarity": "Primal"},
    "horse": {"name": "Horse", "emoji": "🐎", "rarity": "Primal"},
    "camel": {"name": "Camel", "emoji": "🐪", "rarity": "Primal"},
    "elephant": {"name": "Elephant", "emoji": "🐘", "rarity": "Legendary"},
    "unicorn": {"name": "Unicorn", "emoji": "🦄", "rarity": "Celestial"},
}

RARITY_PRICES = {
    "Common": 10,
    "Wild": 30,
    "Primal": 100,
    "Legendary": 500,
    "Celestial": 1500,
}

RARITY_CONFIG = {
    "Common": {"badge": "🟫 `[C]`", "code": "C"},
    "Wild": {"badge": "🟩 `[W]`", "code": "W"},
    "Primal": {"badge": "🟧 `[P]`", "code": "P"},
    "Legendary": {"badge": "🟪 `[L]`", "code": "L"},
    "Celestial": {"badge": "✨ `[X]`", "code": "X"},
}

BANKS = {
    "fairfield": {"name": "Fairfield Bank", "price": 10000, "daily_bonus": 300},
    "cantilever": {"name": "Cantilever Bank", "price": 20000, "daily_bonus": 500},
    "central": {"name": "Central Bank", "price": 50000, "daily_bonus": 1000},
}

ALLOWED_DURATIONS = {
    "1w": {"days": 7, "name": "1-Week", "type": "weekly", "multiplier": 1.0},
    "2w": {"days": 14, "name": "2-Week", "type": "weekly", "multiplier": 1.5},
    "1m": {"days": 30, "name": "1-Month", "type": "monthly", "multiplier": 1.0},
    "m": {"days": 30, "name": "1-Month", "type": "monthly", "multiplier": 1.0},
}


class BuyConfirmView(discord.ui.View):

    def __init__(self, author, bank_key, bank_info):
        super().__init__(timeout=600.0)
        self.author = author
        self.bank_key = bank_key
        self.bank_info = bank_info

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user != self.author:
            embed = discord.Embed(
                description="❌ This interaction is not for you!",
                color=discord.Color.red(),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success, emoji="✅")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            child.disabled = True

        user_data = await get_user_data(self.author.id, self.author.name)

        if user_data.get("cash", 0) < self.bank_info["price"]:
            embed = discord.Embed(
                description=f"❌ Insufficient cash! You need **{self.bank_info['price']:,} cash**.",
                color=discord.Color.red(),
            )
            await interaction.response.edit_message(embed=embed, view=self)
            return

        user_data["cash"] -= self.bank_info["price"]
        user_data["bank"] = self.bank_info["name"]
        await save_user_data(self.author.id, user_data)

        max_cap = get_max_bank_capacity(user_data)
        embed = discord.Embed(
            title="🎉 Purchase Confirmed!",
            description=(
                f"Congratulations! You purchased **{self.bank_info['name']}** for"
                f" **{self.bank_info['price']:,} cash**!\n🏦 Initial Storage"
                f" Capacity: **{max_cap:,} cash**"
            ),
            color=discord.Color.green(),
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger, emoji="✖️")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            child.disabled = True

        embed = discord.Embed(description="❌ Purchase canceled.", color=discord.Color.red())
        await interaction.response.edit_message(embed=embed, view=self)


class TransferConfirmView(discord.ui.View):

    def __init__(self, cog, author, member, amount):
        super().__init__(timeout=120.0)
        self.cog = cog
        self.author = author
        self.member = member
        self.amount = amount
        self.message = None
        self.finished = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            embed = discord.Embed(
                description="❌ This interaction is not for you!",
                color=discord.Color.red(),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return False
        return True

    def _lock(self):
        self.finished = True
        for child in self.children:
            child.disabled = True

    async def on_timeout(self):
        if self.finished or not self.message:
            return
        self._lock()
        embed = discord.Embed(description="⌛ Transfer timed out. No cash was sent.", color=discord.Color.red())
        try:
            await self.message.edit(embed=embed, view=self)
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success, emoji="✅")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.finished:
            return await interaction.response.defer()
        self._lock()
        self.stop()

        # Everything is checked again: the balance or game state may have changed since the command was run.
        if self.cog.is_in_active_game(self.author.id):
            embed = discord.Embed(
                description="❌ You cannot transfer money while you have an active game in progress!",
                color=discord.Color.red(),
            )
            return await interaction.response.edit_message(embed=embed, view=self)

        sender_data = await get_user_data(self.author.id, self.author.name)
        recipient_data = await get_user_data(self.member.id, self.member.name, auto_create=False)

        if not recipient_data or not recipient_data.get("started", False):
            embed = discord.Embed(
                description=f"❌ {self.member.mention} hasn't started yet! They must type `?start` first.",
                color=discord.Color.red(),
            )
            return await interaction.response.edit_message(embed=embed, view=self)

        if sender_data.get("cash", 0) < self.amount:
            embed = discord.Embed(
                description="❌ You don't have enough cash in your wallet anymore!",
                color=discord.Color.red(),
            )
            return await interaction.response.edit_message(embed=embed, view=self)

        sender_data["cash"] -= self.amount
        recipient_data["cash"] = recipient_data.get("cash", 0) + self.amount

        await save_user_data(self.author.id, sender_data)
        await save_user_data(self.member.id, recipient_data)

        embed = discord.Embed(
            title="💸 Transfer Successful",
            description=(
                f"Successfully transferred **{self.amount:,} cash** to {self.member.mention}!\n💰 Your"
                f" remaining wallet cash: **{sender_data['cash']:,}**"
            ),
            color=discord.Color.green(),
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger, emoji="✖️")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.finished:
            return await interaction.response.defer()
        self._lock()
        self.stop()
        embed = discord.Embed(description="❌ Transfer canceled. No cash was sent.", color=discord.Color.red())
        await interaction.response.edit_message(embed=embed, view=self)


class Economy(commands.Cog):

    def __init__(self, bot):
        self.bot = bot

    def is_in_active_game(self, user_id: int) -> bool:
        return hasattr(self.bot, "active_games") and user_id in self.bot.active_games

    async def cog_before_invoke(self, ctx):
        user_data = await get_user_data(ctx.author.id, ctx.author.name)
        add_xp(user_data, 10)
        await save_user_data(ctx.author.id, user_data)

    async def cog_check(self, ctx):
        if ctx.command.name == "start":
            return True
        user_data = await get_user_data(ctx.author.id, ctx.author.name)
        if not user_data.get("started", False):
            raise UserNotStarted()
        return True

    @commands.hybrid_command(description="Create your economy account and begin your journey.")
    async def start(self, ctx):
        user_data = await get_user_data(ctx.author.id, ctx.author.name)
        if user_data.get("started", False):
            embed = discord.Embed(
                description=" You have already started your journey!",
                color=discord.Color.gold(),
            )
            await ctx.send(embed=embed)
            return

        user_data["started"] = True
        await save_user_data(ctx.author.id, user_data)

        embed = discord.Embed(
            description=(
                f" Welcome to the game, {ctx.author.mention}! Your account has been"
                " created. Type `?balance` or `?daily` to get started!"
            ),
            color=discord.Color.green(),
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(description="View your level and XP progress.", aliases=["lvl"])
    async def level(self, ctx):
        user_data = await get_user_data(ctx.author.id, ctx.author.name)
        level = user_data.get("level", 1)
        xp = user_data.get("xp", 0)
        req_xp = get_req_xp(level)

        progress = int((xp / req_xp) * 10)
        progress_bar = "🟦" * progress + "⬜" * (10 - progress)

        embed = discord.Embed(
            title=f"📊 {ctx.author.display_name}'s Level & XP",
            color=DARK_BLUE,
        )
        embed.add_field(name="⭐ Level", value=f"**Level {level}**", inline=True)
        embed.add_field(
            name="✨ XP Progress",
            value=f"**{xp}/{req_xp} XP** (+10 XP per command)",
            inline=True,
        )
        embed.add_field(name="Progress", value=f"`[{progress_bar}]`", inline=False)
        embed.set_thumbnail(url=ctx.author.display_avatar.url)

        await ctx.send(embed=embed)

    @commands.hybrid_command(description="View your economy profile or another member's.", aliases=["prof"])
    @app_commands.describe(member="Member whose profile to view (defaults to you)")
    async def profile(self, ctx, member: discord.Member = None):
        target = member or ctx.author
        user_data = await get_user_data(target.id, target.name)

        cash_amount = user_data.get("cash", 0)
        bank_balance = user_data.get("bank_balance", 0)
        max_capacity = get_max_bank_capacity(user_data)
        streak_days = user_data.get("streak", 0)
        level = user_data.get("level", 1)
        xp = user_data.get("xp", 0)
        req_xp = get_req_xp(level)

        stats = user_data.get("gamble_stats", {})

        def format_wr(game_key):
            g = stats.get(game_key, {"wins": 0, "losses": 0, "played": 0})
            played = g.get("played", 0)
            wins = g.get("wins", 0)
            losses = g.get("losses", 0)
            if played == 0:
                return "`0.0%` (0W / 0L)"
            wr = (wins / played) * 100
            return f"`{wr:.1f}%` ({wins}W / {losses}L)"

        embed = discord.Embed(
            title=f"👤 {target.display_name}'s Profile", color=DARK_BLUE
        )
        embed.add_field(name="Username", value=f"`{target.name}`", inline=True)
        embed.add_field(
            name="⭐ Level", value=f"**Lvl {level}** ({xp}/{req_xp} XP)", inline=True
        )
        embed.add_field(name="🔥 Streak", value=f"**{streak_days}** days", inline=True)

        embed.add_field(name="💰 Wallet Cash", value=f"**{cash_amount:,}**", inline=True)
        bank_display = (
            f"**{bank_balance:,}** / **{max_capacity:,}**"
            if user_data.get("bank")
            else "**No Bank**"
        )
        embed.add_field(name="🏦 Bank Balance", value=bank_display, inline=True)
        embed.add_field(
            name="💎 Total Net Worth",
            value=f"**{cash_amount + bank_balance:,}**",
            inline=True,
        )

        embed.add_field(
            name="🎰 Gambling Win Rates",
            value=(
                f"🃏 **Blackjack:** {format_wr('bj')}\n"
                f"🪙 **Coinflip:** {format_wr('cf')}\n"
                f"🎴 **HighLow:** {format_wr('hl')}\n"
                f"🎰 **Slot Machine:** {format_wr('slot')}\n"
                f"✂️ **Rock-Paper-Scissors:** {format_wr('rps')}"
            ),
            inline=False,
        )

        embed.set_thumbnail(url=target.display_avatar.url)
        embed.set_footer(
            text=f"Requested by {ctx.author.display_name}",
            icon_url=ctx.author.display_avatar.url,
        )

        await ctx.send(embed=embed)

    @commands.hybrid_command(description="Check your cash and bank balance.", aliases=["bal", "cash"])
    async def balance(self, ctx):
        user_data = await get_user_data(ctx.author.id, ctx.author.name)
        cash_amount = user_data.get("cash", 0)
        bank_name = user_data.get("bank")
        bank_balance = user_data.get("bank_balance", 0)
        max_capacity = get_max_bank_capacity(user_data)
        time_dep = user_data.get("time_deposit")
        upgrades = user_data.get("bank_upgrades", 0)

        embed = discord.Embed(title="🏦 Balance Details", color=DARK_BLUE)
        embed.add_field(
            name="💰 Wallet Balance", value=f"**{cash_amount:,}** cash", inline=False
        )

        if bank_name:
            upgrade_str = (
                f" *(+{upgrades} upgrade{'s' if upgrades != 1 else ''})*"
                if upgrades > 0
                else ""
            )
            embed.add_field(
                name=f"🏦 {bank_name}",
                value=(
                    f"**{bank_balance:,}** / **{max_capacity:,}**"
                    f" cash{upgrade_str}"
                ),
                inline=False,
            )
            if time_dep:
                now_ts = datetime.now(timezone.utc).timestamp()
                principal = time_dep["amount"]
                rate = time_dep["rate"]
                expected = int(principal * (1 + rate / 100))

                if now_ts >= time_dep["end_time"]:
                    td_status = (
                        f"**{principal:,} cash** (+{rate}% -> **{expected:,}**)\n🟢 *Ready"
                        " to claim! Type `?timedeposit`*"
                    )
                else:
                    remaining = int(time_dep["end_time"] - now_ts)
                    days = remaining // 86400
                    hours = (remaining % 86400) // 3600
                    td_status = (
                        f"**{principal:,} cash** (+{rate}% -> **{expected:,}**)\n⏳"
                        f" *Matures in {days}d {hours}h*"
                    )

                embed.add_field(name="🔒 Time Deposit", value=td_status, inline=False)
        else:
            embed.add_field(
                name="🏦 Bank",
                value="*No bank purchased yet (`?shop` to buy)*",
                inline=False,
            )

        embed.set_thumbnail(url=ctx.author.display_avatar.url)
        embed.set_author(
            name=ctx.author.display_name, icon_url=ctx.author.display_avatar.url
        )
        embed.set_footer(text="Keep playing to earn more! 💸")

        await ctx.send(embed=embed)

    @commands.hybrid_command(description="Claim your daily cash reward.")
    async def daily(self, ctx):
        user_data = await get_user_data(ctx.author.id, ctx.author.name)

        tz_utc_8 = timezone(timedelta(hours=8))
        now = datetime.now(tz_utc_8)
        today_str = now.strftime("%Y-%m-%d")

        if user_data.get("last_daily") == today_str:
            embed = discord.Embed(
                description=(
                    "❌ You already claimed your daily cash today! Come back tomorrow."
                ),
                color=DARK_BLUE,
            )
            await ctx.send(embed=embed)
            return

        if user_data.get("last_daily"):
            last_date = datetime.strptime(user_data["last_daily"], "%Y-%m-%d").date()
            if (now.date() - last_date).days == 1:
                user_data["streak"] = user_data.get("streak", 0) + 1
            else:
                user_data["streak"] = 0
        else:
            user_data["streak"] = 0

        base_reward = 1000 + (100 * user_data["streak"])

        user_bank = user_data.get("bank")
        bank_bonus = 0
        for bank_info in BANKS.values():
            if bank_info["name"] == user_bank:
                bank_bonus = bank_info.get("daily_bonus", 0)
                break

        reward = base_reward + bank_bonus
        user_data["cash"] = user_data.get("cash", 0) + reward
        user_data["last_daily"] = today_str

        await save_user_data(ctx.author.id, user_data)

        bonus_text = (
            f" (Includes **+{bank_bonus:,}** cash bank bonus!)" if bank_bonus > 0 else ""
        )
        embed = discord.Embed(
            title="🎁 Daily Reward Claimed!",
            description=(
                f"You claimed your daily reward of **{reward:,} cash**!{bonus_text}\nStreak:"
                f" **{user_data['streak']}** days\nTotal Wallet Cash: **{user_data['cash']:,}**"
            ),
            color=DARK_BLUE,
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(description="Browse the shop (banks and upgrades).")
    async def shop(self, ctx):
        embed = discord.Embed(title="🏬 Bank Shop", color=DARK_BLUE)
        embed.description = (
            "Purchase a bank or upgrade your storage limit!\nUse `?buy <item> [quantity]` to"
            " purchase."
        )

        for key, bank in BANKS.items():
            embed.add_field(
                name=f"🏦 {bank['name']}",
                value=(
                    f"💰 Price: **{bank['price']:,}** cash\n🎁 Daily Perk:"
                    f" **+{bank['daily_bonus']:,}** cash/day\n🔒 Base Storage:"
                    f" **{BASE_BANK_LIMIT:,}** cash\nCommand: `?buy {key}`"
                ),
                inline=False,
            )

        embed.add_field(
            name="📦 Bank Upgrade",
            value=(
                f"💰 Price: **{UPGRADE_PRICE:,}** cash each\n📈 Perk:"
                f" +**{UPGRADE_CAPACITY:,}** bank deposit capacity per upgrade\nCommand: `?buy bank"
                " upgrade [quantity]`"
            ),
            inline=False,
        )

        embed.set_footer(text="Buy a bank to safely hold your cash!")
        await ctx.send(embed=embed)

    @commands.hybrid_command(description="Buy an item from the shop.")
    @app_commands.describe(item_name="Item to buy, optionally followed by a quantity (e.g. bank upgrade 2)")
    async def buy(self, ctx, *, item_name: str):
        if not item_name:
            embed = discord.Embed(
                description=(
                    "❌ Please specify what you want to buy!\nExamples: `?buy fairfield` or `?buy"
                    " bank upgrade 2`"
                ),
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        parts = item_name.strip().split()
        quantity = 1

        if len(parts) > 1 and parts[-1].isdigit():
            quantity = int(parts[-1])
            clean_item = " ".join(parts[:-1]).lower().strip()
        else:
            clean_item = item_name.lower().strip()

        if clean_item in ["bank upgrade", "upgrade", "bank_upgrade", "bankupgrade"]:
            if quantity <= 0:
                embed = discord.Embed(
                    description="❌ Quantity must be at least 1!",
                    color=discord.Color.red(),
                )
                await ctx.send(embed=embed)
                return

            user_data = await get_user_data(ctx.author.id, ctx.author.name)

            if not user_data.get("bank"):
                embed = discord.Embed(
                    description=(
                        "❌ You must own a bank before buying bank upgrades! Check `?shop`."
                    ),
                    color=discord.Color.red(),
                )
                await ctx.send(embed=embed)
                return

            total_cost = UPGRADE_PRICE * quantity
            if user_data.get("cash", 0) < total_cost:
                embed = discord.Embed(
                    description=(
                        f"❌ Insufficient cash! You need **{total_cost:,} cash** to buy"
                        f" **{quantity}x Bank Upgrade(s)**."
                    ),
                    color=discord.Color.red(),
                )
                await ctx.send(embed=embed)
                return

            user_data["cash"] -= total_cost
            user_data["bank_upgrades"] = user_data.get("bank_upgrades", 0) + quantity
            await save_user_data(ctx.author.id, user_data)

            new_capacity = get_max_bank_capacity(user_data)
            embed = discord.Embed(
                title="🎉 Bank Upgrade Purchased!",
                description=(
                    f"Successfully bought **{quantity}x Bank Upgrade(s)** for"
                    f" **{total_cost:,} cash**!\n📈 Total Upgrades Owned:"
                    f" **{user_data['bank_upgrades']}**\n🏦 New Max Bank Capacity:"
                    f" **{new_capacity:,} cash**"
                ),
                color=discord.Color.green(),
            )
            await ctx.send(embed=embed)
            return

        bank_key = clean_item.replace(" bank", "").strip()
        if bank_key not in BANKS:
            embed = discord.Embed(
                description="❌ Invalid item! Check `?shop` for available banks and upgrades.",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        bank_info = BANKS[bank_key]
        user_data = await get_user_data(ctx.author.id, ctx.author.name)

        if user_data.get("bank") == bank_info["name"]:
            embed = discord.Embed(
                description=f"❌ You already own **{bank_info['name']}**!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        if user_data.get("cash", 0) < bank_info["price"]:
            embed = discord.Embed(
                description=(
                    f"❌ Insufficient cash! You need **{bank_info['price']:,} cash** to buy"
                    f" {bank_info['name']}."
                ),
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        current_bank = user_data.get("bank")
        warning_msg = (
            f"\n\n⚠️ **WARNING:** You currently own **{current_bank}**. Purchasing **{bank_info['name']}** will replace and overwrite your existing bank!"
            if current_bank
            else ""
        )

        embed = discord.Embed(
            title="🛒 Confirm Purchase",
            description=(
                f"Are you sure you want to buy **{bank_info['name']}** for"
                f" **{bank_info['price']:,} cash**?{warning_msg}"
            ),
            color=discord.Color.gold(),
        )
        view = BuyConfirmView(ctx.author, bank_key, bank_info)
        await ctx.send(embed=embed, view=view)

    @commands.hybrid_command(description="Move cash from your wallet into your bank.", aliases=["dep"])
    @app_commands.describe(amount="Amount to deposit, or all")
    async def deposit(self, ctx, amount: str):
        if self.is_in_active_game(ctx.author.id):
            embed = discord.Embed(
                description="❌ You cannot deposit money while you have an active game in progress!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        user_data = await get_user_data(ctx.author.id, ctx.author.name)

        if not user_data.get("bank"):
            embed = discord.Embed(
                description="❌ You don't have a bank! Buy one first using `?shop`.",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        if not amount:
            embed = discord.Embed(
                description=(
                    "❌ Please specify an amount to deposit! Example: `?deposit 500` or `?deposit"
                    " all`."
                ),
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        cash_bal = user_data.get("cash", 0)
        current_bank = user_data.get("bank_balance", 0)
        max_capacity = get_max_bank_capacity(user_data)
        available_space = max_capacity - current_bank

        if available_space <= 0:
            embed = discord.Embed(
                description=(
                    f"❌ Your bank is full! (**{current_bank:,}** / **{max_capacity:,}** cash)\nBuy"
                    " bank upgrades using `?buy bank upgrade` to hold more!"
                ),
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        if amount.lower() in ["all", "max"]:
            dep_amount = min(cash_bal, available_space)
        else:
            try:
                dep_amount = int(amount)
            except ValueError:
                embed = discord.Embed(
                    description="❌ Invalid amount format! Enter a number or 'all'.",
                    color=discord.Color.red(),
                )
                await ctx.send(embed=embed)
                return

        if dep_amount <= 0:
            embed = discord.Embed(
                description="❌ You must deposit more than 0 cash!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        if cash_bal < dep_amount:
            embed = discord.Embed(
                description="❌ You don't have enough cash in your wallet!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        if current_bank + dep_amount > max_capacity:
            embed = discord.Embed(
                description=(
                    "❌ Deposit exceeds your bank capacity!\nYour bank can only fit"
                    f" **{available_space:,} cash** more (**{current_bank:,}** /"
                    f" **{max_capacity:,}**)."
                ),
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        user_data["cash"] -= dep_amount
        user_data["bank_balance"] = current_bank + dep_amount
        await save_user_data(ctx.author.id, user_data)

        embed = discord.Embed(
            title="🏦 Cash Deposited",
            description=(
                f"Successfully deposited **{dep_amount:,} cash** into"
                f" **{user_data['bank']}**!\n💰 Wallet: **{user_data['cash']:,}** | 🏦 Bank:"
                f" **{user_data['bank_balance']:,}** / **{max_capacity:,}**"
            ),
            color=discord.Color.green(),
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(description="Take cash out of your bank.", aliases=["with", "wd"])
    @app_commands.describe(amount="Amount to withdraw, or all")
    async def withdraw(self, ctx, amount: str):
        if self.is_in_active_game(ctx.author.id):
            embed = discord.Embed(
                description="❌ You cannot withdraw money while you have an active game in progress!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        user_data = await get_user_data(ctx.author.id, ctx.author.name)

        if not user_data.get("bank"):
            embed = discord.Embed(
                description="❌ You don't have a bank! Buy one first using `?shop`.",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        if not amount:
            embed = discord.Embed(
                description=(
                    "❌ Please specify an amount to withdraw! Example: `?withdraw 500` or `?withdraw"
                    " all`."
                ),
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        bank_bal = user_data.get("bank_balance", 0)
        if amount.lower() in ["all", "max"]:
            wd_amount = bank_bal
        else:
            try:
                wd_amount = int(amount)
            except ValueError:
                embed = discord.Embed(
                    description="❌ Invalid amount format! Enter a number or 'all'.",
                    color=discord.Color.red(),
                )
                await ctx.send(embed=embed)
                return

        if wd_amount <= 0:
            embed = discord.Embed(
                description="❌ You must withdraw more than 0 cash!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        if bank_bal < wd_amount:
            embed = discord.Embed(
                description="❌ You don't have enough cash in your bank balance!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        user_data["bank_balance"] -= wd_amount
        user_data["cash"] = user_data.get("cash", 0) + wd_amount
        await save_user_data(ctx.author.id, user_data)

        embed = discord.Embed(
            title="🏦 Cash Withdrawn",
            description=(
                f"Successfully withdrew **{wd_amount:,} cash** from **{user_data['bank']}**!\n💰"
                f" Wallet: **{user_data['cash']:,}** | 🏦 Bank: **{user_data['bank_balance']:,}**"
            ),
            color=discord.Color.green(),
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(description="Send cash to another member.", aliases=["give"])
    @app_commands.describe(amount="Amount of cash to send, or all", member="Member who receives the cash")
    async def transfer(self, ctx, amount: str, member: discord.Member):
        if self.is_in_active_game(ctx.author.id):
            embed = discord.Embed(
                description="❌ You cannot transfer money while you have an active game in progress!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        if not amount or not member:
            embed = discord.Embed(
                description=(
                    "❌ Usage: `?transfer <amount> @user`\nExample: `?transfer 500 @User` or"
                    " `?transfer all @User`"
                ),
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        if member.id == ctx.author.id:
            embed = discord.Embed(
                description="❌ You cannot transfer cash to yourself!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        if member.bot:
            embed = discord.Embed(
                description="❌ You cannot transfer cash to bots!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        sender_data = await get_user_data(ctx.author.id, ctx.author.name)
        recipient_data = await get_user_data(member.id, member.name, auto_create=False)

        if not recipient_data or not recipient_data.get("started", False):
            embed = discord.Embed(
                description=(
                    f"❌ {member.mention} hasn't started yet! They must type `?start` first."
                ),
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        cash_bal = sender_data.get("cash", 0)
        if amount.lower() in ["all", "max"]:
            transfer_amount = cash_bal
        else:
            try:
                transfer_amount = int(amount)
            except ValueError:
                embed = discord.Embed(
                    description="❌ Invalid amount format! Enter a valid number or 'all'.",
                    color=discord.Color.red(),
                )
                await ctx.send(embed=embed)
                return

        if transfer_amount <= 0:
            embed = discord.Embed(
                description="❌ You must transfer more than 0 cash!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        if cash_bal < transfer_amount:
            embed = discord.Embed(
                description="❌ You don't have enough cash in your wallet!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        embed = discord.Embed(
            title="💸 Confirm Transfer",
            description=(
                f"Are you sure you want to send **{transfer_amount:,} cash** to {member.mention}?\n"
                f"💰 Wallet after transfer: **{cash_bal - transfer_amount:,}**"
            ),
            color=discord.Color.gold(),
        )
        view = TransferConfirmView(self, ctx.author, member, transfer_amount)
        view.message = await ctx.send(embed=embed, view=view)

    @commands.hybrid_command(description="View the bank interest rates for time deposits.", aliases=["rates", "rate"])
    async def interest(self, ctx):
        w_rate, m_rate = get_interest_rates()

        embed = discord.Embed(
            title="📈 Daily Bank Interest Rates", color=DARK_BLUE
        )

        embed.description = "📈 *Daily interest rates range from 3.0% to 6.0%.*"
        embed.add_field(
            name="📅 Weekly Base Rate", value=f"**{w_rate}%** per week", inline=True
        )
        embed.add_field(
            name="📆 Monthly Base Rate",
            value=f"**{m_rate}%** per month",
            inline=True,
        )
        embed.add_field(
            name="🔒 How Time Deposit Works",
            value=(
                "Deposit funds using `?timedeposit <1w|2w|1m> <amount>` to lock in today's"
                " interest rate!"
            ),
            inline=False,
        )
        embed.set_footer(text="Rates update daily at midnight UTC+8.")
        await ctx.send(embed=embed)

    @commands.hybrid_command(description="Lock cash in a time deposit for guaranteed interest.", aliases=["timedep"])
    @app_commands.describe(duration="Deposit length (see the interest command for options)", amount="Amount to lock, or all")
    async def timedeposit(self, ctx, duration: str = None, amount: str = None):
        user_data = await get_user_data(ctx.author.id, ctx.author.name)

        if not user_data.get("bank"):
            embed = discord.Embed(
                description="❌ You don't have a bank! Purchase one in `?shop` first.",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        existing_td = user_data.get("time_deposit")
        now_ts = datetime.now(timezone.utc).timestamp()

        if existing_td:
            end_ts = existing_td["end_time"]
            if now_ts >= end_ts:
                principal = existing_td["amount"]
                rate = existing_td["rate"]
                payout = int(principal * (1 + rate / 100))

                user_data["bank_balance"] = user_data.get("bank_balance", 0) + payout
                user_data["time_deposit"] = None
                await save_user_data(ctx.author.id, user_data)

                embed = discord.Embed(
                    title="🎉 Time Deposit Matured!",
                    description=(
                        f"Your deposit of **{principal:,} cash** at **{rate}% interest** has"
                        f" completed.\n**{payout:,} cash** was automatically added to your"
                        f" **{user_data['bank']}**!"
                    ),
                    color=discord.Color.green(),
                )
                await ctx.send(embed=embed)
                return
            else:
                remaining_seconds = int(end_ts - now_ts)
                days = remaining_seconds // 86400
                hours = (remaining_seconds % 86400) // 3600
                minutes = (remaining_seconds % 3600) // 60

                time_str = (
                    f"{days}d {hours}h {minutes}m" if days > 0 else f"{hours}h {minutes}m"
                )
                embed = discord.Embed(
                    title="⏳ Active Time Deposit",
                    description=(
                        f"You have an active **{existing_td['duration_type']}** deposit of"
                        f" **{existing_td['amount']:,} cash**.\nTime remaining: **{time_str}**."
                        " Money cannot be withdrawn until maturity!"
                    ),
                    color=discord.Color.gold(),
                )
                await ctx.send(embed=embed)
                return

        if not duration or not amount:
            embed = discord.Embed(
                description=(
                    "❌ Usage: `?timedeposit <1w|2w|1m> <amount>`\nExample: `?timedeposit 1w"
                    " 1000`"
                ),
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        dur_lower = duration.lower()
        if dur_lower not in ALLOWED_DURATIONS:
            embed = discord.Embed(
                description=(
                    "❌ Invalid duration! Allowed durations are strictly **`1w`**, **`2w`**, or"
                    " **`1m`**."
                ),
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        dur_info = ALLOWED_DURATIONS[dur_lower]
        days = dur_info["days"]
        dur_name = dur_info["name"]

        cash_bal = user_data.get("cash", 0)
        if amount.lower() in ["all", "max"]:
            dep_amount = cash_bal
        else:
            try:
                dep_amount = int(amount)
            except ValueError:
                embed = discord.Embed(
                    description="❌ Invalid amount format!", color=discord.Color.red()
                )
                await ctx.send(embed=embed)
                return

        if dep_amount <= 0 or cash_bal < dep_amount:
            embed = discord.Embed(
                description="❌ Invalid amount or insufficient cash in wallet!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        w_rate, m_rate = get_interest_rates()
        if dur_info["type"] == "weekly":
            effective_rate = round(w_rate * dur_info["multiplier"], 1)
        else:
            effective_rate = m_rate

        end_time = (datetime.now(timezone.utc) + timedelta(days=days)).timestamp()
        expected_payout = int(dep_amount * (1 + effective_rate / 100))

        user_data["cash"] -= dep_amount
        user_data["time_deposit"] = {
            "amount": dep_amount,
            "start_time": now_ts,
            "end_time": end_time,
            "duration_type": dur_name,
            "rate": effective_rate,
        }
        await save_user_data(ctx.author.id, user_data)

        embed = discord.Embed(
            title="🔒 Time Deposit Created",
            description=(
                f"Created a **{dur_name} Time Deposit** of **{dep_amount:,} cash** at"
                f" **{effective_rate}% interest**!\nYou will collect **{expected_payout:,}"
                f" cash** when the timer ends in **{days} days**."
            ),
            color=discord.Color.green(),
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(description="View the animals you have collected.")
    async def zoo(self, ctx):
        user_data = await get_user_data(ctx.author.id, ctx.author.name)
        user_inventory = user_data.get("inventory", {})

        lines = [f"🌱 🌿 🌳 **{ctx.author.display_name}'s zoo!** 🌳 🌿 🌱\n"]

        rarity_summaries = []

        for rarity, config in RARITY_CONFIG.items():
            badge = config["badge"]
            code = config["code"]

            rarity_items = [
                (item_id, item_info)
                for item_id, item_info in INVENTORY_ITEMS.items()
                if item_info["rarity"] == rarity
            ]

            if not rarity_items:
                continue

            total_rarity_count = sum(user_inventory.get(item_id, 0) for item_id, _ in rarity_items)
            rarity_summaries.append(f"{code}-{total_rarity_count:,}")

            formatted_items = []
            for item_id, item_info in rarity_items:
                qty = user_inventory.get(item_id, 0)
                super_qty = str(qty).translate(SUPERSCRIPT_MAP)
                formatted_items.append(f"{item_info['emoji']}{super_qty}")

            chunk_size = 5
            for i in range(0, len(formatted_items), chunk_size):
                chunk_str = " ".join(formatted_items[i : i + chunk_size])
                if i == 0:
                    lines.append(f"{badge}  {chunk_str}")
                else:
                    lines.append(f"└─  {chunk_str}")

        lines.append("\n" + " • ".join(rarity_summaries))

        await ctx.send("\n".join(lines))

    @commands.hybrid_command(description="Sell animals from your zoo.")
    @app_commands.describe(item_name="Animal, rarity (e.g. common, wild) or all", amount="How many to sell (default 1)")
    async def sell(self, ctx, item_name: str, amount: str = "1"):
        if not item_name:
            embed = discord.Embed(
                description=(
                    "❌ Usage: `?sell <item|rarity|all> [amount]`\nExamples: `?sell dog`,"
                    " `?sell common`, `?sell wild`, `?sell all`"
                ),
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        user_data = await get_user_data(ctx.author.id, ctx.author.name)
        inventory = user_data.get("inventory", {})

        # Sell All Animals
        if item_name.lower() == "all":
            total_earned = 0
            items_sold_count = 0

            for item_id, qty in list(inventory.items()):
                if qty > 0 and item_id in INVENTORY_ITEMS:
                    rarity = INVENTORY_ITEMS[item_id]["rarity"]
                    price_per_item = RARITY_PRICES.get(rarity, 0)
                    total_earned += price_per_item * qty
                    items_sold_count += qty
                    inventory[item_id] = 0

            if items_sold_count == 0:
                embed = discord.Embed(
                    description="❌ You have no animals in your inventory to sell!",
                    color=discord.Color.red(),
                )
                await ctx.send(embed=embed)
                return

            user_data["cash"] = user_data.get("cash", 0) + total_earned
            await save_user_data(ctx.author.id, user_data)

            embed = discord.Embed(
                title="💰 Sold Entire Zoo!",
                description=(
                    f"You sold **{items_sold_count} animals** for **{total_earned:,} cash**!"
                ),
                color=discord.Color.green(),
            )
            await ctx.send(embed=embed)
            return

        # Sell By Rarity Tier
        rarities_map = {r.lower(): r for r in RARITY_PRICES.keys()}
        if item_name.lower() in rarities_map:
            target_rarity = rarities_map[item_name.lower()]
            total_earned = 0
            items_sold_count = 0

            for item_id, qty in list(inventory.items()):
                if qty > 0 and item_id in INVENTORY_ITEMS:
                    if INVENTORY_ITEMS[item_id]["rarity"] == target_rarity:
                        price_per_item = RARITY_PRICES.get(target_rarity, 0)
                        total_earned += price_per_item * qty
                        items_sold_count += qty
                        inventory[item_id] = 0

            if items_sold_count == 0:
                embed = discord.Embed(
                    description=(
                        f"❌ You have no **{target_rarity}** animals in your inventory to sell!"
                    ),
                    color=discord.Color.red(),
                )
                await ctx.send(embed=embed)
                return

            user_data["cash"] = user_data.get("cash", 0) + total_earned
            await save_user_data(ctx.author.id, user_data)

            embed = discord.Embed(
                title=f"💰 Sold All {target_rarity} Animals!",
                description=(
                    f"You sold **{items_sold_count}x [{target_rarity}] animals** for"
                    f" **{total_earned:,} cash**!"
                ),
                color=discord.Color.green(),
            )
            await ctx.send(embed=embed)
            return

        # Sell Specific Animal
        target_item_id = None
        for key, info in INVENTORY_ITEMS.items():
            if item_name.lower() in [key.lower(), info["name"].lower()]:
                target_item_id = key
                break

        if not target_item_id:
            embed = discord.Embed(
                description=(
                    "❌ Invalid animal name or rarity! Check `?zoo` to see your animals."
                ),
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        current_qty = inventory.get(target_item_id, 0)
        if current_qty <= 0:
            embed = discord.Embed(
                description=f"❌ You don't own any **{INVENTORY_ITEMS[target_item_id]['name']}s**!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        if amount.lower() in ["all", "max"]:
            sell_qty = current_qty
        else:
            try:
                sell_qty = int(amount)
            except ValueError:
                embed = discord.Embed(
                    description="❌ Invalid sell quantity format!",
                    color=discord.Color.red(),
                )
                await ctx.send(embed=embed)
                return

        if sell_qty <= 0:
            embed = discord.Embed(
                description="❌ You must sell at least 1 animal!",
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        if sell_qty > current_qty:
            embed = discord.Embed(
                description=(
                    f"❌ You only have **{current_qty}**"
                    f" {INVENTORY_ITEMS[target_item_id]['name']}(s)!"
                ),
                color=discord.Color.red(),
            )
            await ctx.send(embed=embed)
            return

        item_info = INVENTORY_ITEMS[target_item_id]
        price_per_unit = RARITY_PRICES[item_info["rarity"]]
        total_payout = price_per_unit * sell_qty

        inventory[target_item_id] -= sell_qty
        user_data["cash"] = user_data.get("cash", 0) + total_payout
        await save_user_data(ctx.author.id, user_data)

        embed = discord.Embed(
            title="💵 Animal Sold",
            description=(
                f"Sold **{sell_qty}x {item_info['emoji']} {item_info['name']}**"
                f" [{item_info['rarity']}] for **{total_payout:,} cash**! ({price_per_unit:,} cash"
                " each)"
            ),
            color=discord.Color.green(),
        )
        await ctx.send(embed=embed)


async def setup(bot):
    await bot.add_cog(Economy(bot))