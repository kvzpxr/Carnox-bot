import random
import time

import discord
from discord.ext import commands

from view.theme import DARK_BLUE

# MongoDB helpers live in economy.py (same "users" collection)
from cogs.users.economy import get_user_data, save_user_data, add_xp


# Custom Exception for Check Failures
class UserNotStarted(commands.CheckFailure):
    pass


# ============= INVENTORY ITEMS =============

INVENTORY_ITEMS = {
    "dog": {"name": "Dog", "emoji": "🐕", "rarity": "Common", "weight": 50},
    "cat": {"name": "Cat", "emoji": "🐈", "rarity": "Common", "weight": 50},
    "mouse": {"name": "Mouse", "emoji": "🐀", "rarity": "Common", "weight": 50},
    "snail": {"name": "Snail", "emoji": "🐌", "rarity": "Common", "weight": 50},
    "rabbit": {"name": "Rabbit", "emoji": "🐇", "rarity": "Common", "weight": 50},
    "squirrel": {
        "name": "Squirrel",
        "emoji": "🐿️",
        "rarity": "Wild",
        "weight": 25,
    },
    "hedgehog": {
        "name": "Hedgehog",
        "emoji": "🦔",
        "rarity": "Wild",
        "weight": 25,
    },
    "skunk": {"name": "Skunk", "emoji": "🦨", "rarity": "Wild", "weight": 25},
    "turtle": {"name": "Turtle", "emoji": "🐢", "rarity": "Wild", "weight": 25},
    "snake": {"name": "Snake", "emoji": "🐍", "rarity": "Wild", "weight": 25},
    "penguin": {"name": "Penguin", "emoji": "🐧", "rarity": "Wild", "weight": 25},
    "bear": {"name": "Bear", "emoji": "🐻", "rarity": "Primal", "weight": 10},
    "deer": {"name": "Deer", "emoji": "🦌", "rarity": "Primal", "weight": 10},
    "horse": {"name": "Horse", "emoji": "🐎", "rarity": "Primal", "weight": 10},
    "camel": {"name": "Camel", "emoji": "🐪", "rarity": "Primal", "weight": 10},
    "elephant": {
        "name": "Elephant",
        "emoji": "🐘",
        "rarity": "Legendary",
        "weight": 3,
    },
    "unicorn": {
        "name": "Unicorn",
        "emoji": "🦄",
        "rarity": "Celestial",
        "weight": 1,
    },
}


# ============= GAME COG =============

class Game(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.cooldown_warnings = {}
    
    async def cog_before_invoke(self, ctx):
        user_data = await get_user_data(ctx.author.id, ctx.author.name)
        add_xp(user_data, 10)
        await save_user_data(ctx.author.id, user_data)

    async def cog_check(self, ctx):
        user_data = await get_user_data(ctx.author.id, ctx.author.name)
        if not user_data.get("started", False):
            raise UserNotStarted()
        return True
    
    @commands.hybrid_command()
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def hunt(self, ctx):
        """Hunt for animals."""
        user_data = await get_user_data(ctx.author.id, ctx.author.name)
        
        if "inventory" not in user_data:
            user_data["inventory"] = {}
        
        # Weighted random selection
        animal_ids = list(INVENTORY_ITEMS.keys())
        weights = [INVENTORY_ITEMS[aid]["weight"] for aid in animal_ids]
        animal_id = random.choices(animal_ids, weights=weights, k=1)[0]
        
        item_data = INVENTORY_ITEMS[animal_id]
        name = item_data["name"]
        emoji = item_data["emoji"]
        rarity = item_data["rarity"]
        
        user_data["inventory"][animal_id] = (
            user_data["inventory"].get(animal_id, 0) + 1
        )
        
        await save_user_data(ctx.author.id, user_data)
        
        embed = discord.Embed(
            description=(
                f"🤠 **{ctx.author.name}** went hunting and caught a **[{rarity}]**"
                f" {emoji} **{name}**!"
            ),
            color=DARK_BLUE,
        )
        await ctx.send(embed=embed)
    
    @commands.hybrid_command()
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def fish(self, ctx):
        """Fish for animals."""
        user_data = await get_user_data(ctx.author.id, ctx.author.name)
        
        if "inventory" not in user_data:
            user_data["inventory"] = {}
        
        animal_ids = list(INVENTORY_ITEMS.keys())
        weights = [INVENTORY_ITEMS[aid]["weight"] for aid in animal_ids]
        animal_id = random.choices(animal_ids, weights=weights, k=1)[0]
        
        item_data = INVENTORY_ITEMS[animal_id]
        name = item_data["name"]
        emoji = item_data["emoji"]
        rarity = item_data["rarity"]
        
        user_data["inventory"][animal_id] = (
            user_data["inventory"].get(animal_id, 0) + 1
        )
        await save_user_data(ctx.author.id, user_data)
        
        embed = discord.Embed(
            description=(
                f"🎣 **{ctx.author.name}** went fishing and caught a **[{rarity}]**"
                f" {emoji} **{name}**!"
            ),
            color=DARK_BLUE,
        )
        await ctx.send(embed=embed)
    
    @commands.hybrid_command()
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def dig(self, ctx):
        """Dig for cash."""
        user_data = await get_user_data(ctx.author.id, ctx.author.name)
        gained = random.randint(200, 500)
        user_data["cash"] = user_data.get("cash", 0) + gained
        await save_user_data(ctx.author.id, user_data)
        
        embed = discord.Embed(
            description=f"⛏️ You dug around and found **{gained:,} cash**!",
            color=DARK_BLUE,
        )
        await ctx.send(embed=embed)
    
    @commands.hybrid_command()
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def beg(self, ctx):
        """Beg for cash."""
        user_data = await get_user_data(ctx.author.id, ctx.author.name)
        gained = random.randint(100, 300)
        user_data["cash"] = user_data.get("cash", 0) + gained
        await save_user_data(ctx.author.id, user_data)
        
        embed = discord.Embed(
            description=f"🥺 A kind stranger gave you **{gained:,} cash**!",
            color=DARK_BLUE,
        )
        await ctx.send(embed=embed)


async def setup(bot):
    await bot.add_cog(Game(bot))