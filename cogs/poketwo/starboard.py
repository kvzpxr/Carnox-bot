import os
import re
import json
from typing import Optional
from dotenv import load_dotenv
import discord
from view.theme import DARK_BLUE
from discord import app_commands
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorClient

# Load environment variables
load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]
starboard_col = db["starboard"]

TARGET_BOT_ID = 716390085896962058

DATA_DIR = "cogs/poketwo/data"
RARE_FILE = os.path.join(DATA_DIR, "rare.json")
REGIONAL_FILE = os.path.join(DATA_DIR, "regional.json")


def get_or_create_set_group(bot: commands.Bot) -> commands.Group:
    cmd = bot.get_command("set")
    if cmd and isinstance(cmd, commands.Group):
        return cmd

    @commands.group(description="Configuration hub for ping roles and starboards. Use ?set <option>.", name="set", invoke_without_command=True)
    @commands.has_permissions(manage_guild=True)
    async def set_group(ctx: commands.Context):
        if ctx.invoked_subcommand is None:
            embed = discord.Embed(
                title="⚙️ Configuration Commands (?set)",
                description=(
                    "**Role Settings:**\n"
                    "• `?set rarole [@role|clear]` - Set Rare Ping Role\n"
                    "• `?set regrole [@role|clear]` - Set Regional Ping Role\n"
                    "• `?set gmaxrole [@role|clear]` - Set GMax Ping Role\n"
                    "• `?set eevosrole [@role|clear]` - Set Eevos Ping Role\n"
                    "• `?set paradoxrole [@role|clear]` - Set Paradox Ping Role\n"
                    "• `?set resrole [@role|clear]` - Set Reserve Ping Role\n\n"
                    "**Starboard Settings:**\n"
                    "• `?set starboard [#channel|clear]` - Unified Starboard (or view all)\n"
                    "• `?set rareboard [#channel|clear]` - Rare Starboard\n"
                    "• `?set regionalboard [#channel|clear]` - Regional Starboard\n"
                    "• `?set shinyboard [#channel|clear]` - Shiny Starboard\n"
                    "• `?set gmaxboard [#channel|clear]` - Gigantamax Starboard\n"
                    "• `?set highivboard [#channel|clear]` - High IV (>90%) Starboard\n"
                    "• `?set lowivboard [#channel|clear]` - Low IV (<10%) Starboard"
                ),
                color=DARK_BLUE
            )
            await ctx.send(embed=embed)

    bot.add_command(set_group)
    return set_group


class Starboard(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        set_group = get_or_create_set_group(self.bot)
        board_cmds = [
            self.unified_starboard,
            self.rare_starboard,
            self.regional_starboard,
            self.shiny_starboard,
            self.gigantamax_starboard,
            self.high_iv_starboard,
            self.low_iv_starboard
        ]
        for cmd in board_cmds:
            if cmd.name not in [c.name for c in set_group.commands]:
                set_group.add_command(cmd)

    def load_local_json(self, filepath: str, default_data=None):
        """Safely loads static local list data (rare/regional lists)."""
        if default_data is None:
            default_data = []
        if os.path.exists(filepath):
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, Exception):
                return default_data
        return default_data

    async def get_guild_config(self, guild_id: str) -> dict:
        """Asynchronously fetches guild configuration from MongoDB."""
        doc = await starboard_col.find_one({"_id": str(guild_id)})
        return doc or {}

    async def update_guild_board(self, guild: discord.Guild, board_type: str, channel_id: int):
        """Asynchronously updates MongoDB starboard configuration."""
        guild_key = str(guild.id)
        
        if board_type == "all":
            update_data = {
                "server_name": guild.name,
                "channels.rare": channel_id,
                "channels.regional": channel_id,
                "channels.shiny": channel_id,
                "channels.gmax": channel_id,
                "channels.high_iv": channel_id,
                "channels.low_iv": channel_id
            }
        else:
            update_data = {
                "server_name": guild.name,
                f"channels.{board_type}": channel_id
            }

        await starboard_col.update_one(
            {"_id": guild_key},
            {"$set": update_data},
            upsert=True
        )

    def build_embed(self, title: str, description: str, color: discord.Color = DARK_BLUE) -> discord.Embed:
        """Utility method to quickly generate standard embeds."""
        embed = discord.Embed(
            title=title,
            description=description,
            color=color
        )
        embed.set_footer(text="Starboard Manager")
        return embed

    def build_starboard_embed(
        self, 
        title: str, 
        user_str: str, 
        pokemon_name: str, 
        level: str, 
        iv: str, 
        image_url: Optional[str] = None,
        color: discord.Color = DARK_BLUE
    ) -> discord.Embed:
        """Generates embed matching the target starboard visual design."""
        iv_formatted = iv if iv.endswith('%') else f"{iv}%"
        
        description = (
            f"**User:** {user_str}\n"
            f"**Pokémon:** {pokemon_name}\n"
            f"**Level:** {level}\n"
            f"**IV:** {iv_formatted}"
        )
        
        embed = discord.Embed(
            title=title,
            description=description,
            color=color
        )
        
        if image_url:
            embed.set_thumbnail(url=image_url)
            
        return embed

    def get_jump_view(self, jump_url: str) -> discord.ui.View:
        """Creates a Jump to Message button view."""
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Jump to Message", url=jump_url))
        return view

    def parse_channel_argument(self, guild: discord.Guild, argument: Optional[str]):
        """Parses a string input into a TextChannel, 'clear', or original string."""
        if not argument:
            return None
            
        arg_clean = argument.strip()
        if arg_clean.lower() in ["clear", "clr", "none", "remove"]:
            return "clear"
        
        # Check channel mention (<#1234567890>)
        match = re.match(r"<#(\d+)>$", arg_clean)
        if match:
            channel_id = int(match.group(1))
            return guild.get_channel(channel_id) or arg_clean

        # Check direct numeric channel ID
        if arg_clean.isdigit():
            return guild.get_channel(int(arg_clean)) or arg_clean

        # Check by channel name
        channel = discord.utils.get(guild.text_channels, name=arg_clean.lstrip('#'))
        if channel:
            return channel

        return arg_clean

    # ------------------ EVENT LISTENER ------------------ #

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.id != TARGET_BOT_ID or not message.guild:
            return

        guild_id = str(message.guild.id)
        guild_config = await self.get_guild_config(guild_id)

        if not guild_config:
            return

        channels = guild_config.get("channels", {}) if isinstance(guild_config.get("channels"), dict) else {}
        
        rare_channel_id = channels.get("rare") or guild_config.get("rare")
        regional_channel_id = channels.get("regional") or guild_config.get("regional")
        shiny_channel_id = channels.get("shiny") or guild_config.get("shiny")
        gmax_channel_id = channels.get("gmax") or guild_config.get("gmax")
        high_iv_channel_id = channels.get("high_iv") or guild_config.get("high_iv")
        low_iv_channel_id = channels.get("low_iv") or guild_config.get("low_iv")

        content = message.content.strip()

        # Strict catch pattern: Must strictly START with 'Congratulations'
        catch_pattern = r"^Congratulations\s+(<@!?\d+>|@[^\n!]+)!\s+You\s+caught\s+a\s+Level\s+(\d+)\s+(.+?)\s*\(([\d\.]+)\%\)!"
        match = re.match(catch_pattern, content)

        rare_pokemon = [p.lower() for p in self.load_local_json(RARE_FILE, [])]
        regional_pokemon = [p.lower() for p in self.load_local_json(REGIONAL_FILE, [])]

        image_url = None
        if message.embeds:
            emb = message.embeds[0]
            if emb.image and emb.image.url:
                image_url = emb.image.url
            elif emb.thumbnail and emb.thumbnail.url:
                image_url = emb.thumbnail.url
        elif message.attachments:
            image_url = message.attachments[0].url

        if match:
            user_str = match.group(1)
            level_str = match.group(2)
            raw_pokemon_name = match.group(3).strip()
            iv_str = match.group(4)
            
            clean_name = re.sub(r"<a?:[\w_]+:\d+>", "", raw_pokemon_name)
            clean_name = re.sub(r"[♀♂]", "", clean_name)
            pokemon_name = re.sub(r"[^\w\s-]", "", clean_name).strip()
            pokemon_lower = pokemon_name.lower()

            is_shiny = "These colors seem unusual... ✨" in content
            is_gmax = "Woah! It seems that this pokémon has the Gigantamax Factor..." in content

            try:
                iv_val = float(iv_str.rstrip('%'))
            except ValueError:
                iv_val = None

            # Handle Low IV Catch (< 10.00%)
            if iv_val is not None and iv_val < 10.00 and low_iv_channel_id:
                target_channel = message.guild.get_channel(low_iv_channel_id)
                if target_channel:
                    embed = self.build_starboard_embed(
                        title="📉 Low IV Catch Detected 📉",
                        user_str=user_str,
                        pokemon_name=pokemon_name,
                        level=level_str,
                        iv=iv_str,
                        image_url=image_url,
                        color=DARK_BLUE
                    )
                    await target_channel.send(embed=embed, view=self.get_jump_view(message.jump_url))

            # Handle High IV Catch (> 90.00%)
            if iv_val is not None and iv_val > 90.00 and high_iv_channel_id:
                target_channel = message.guild.get_channel(high_iv_channel_id)
                if target_channel:
                    embed = self.build_starboard_embed(
                        title="📈 High IV Catch Detected 📈",
                        user_str=user_str,
                        pokemon_name=pokemon_name,
                        level=level_str,
                        iv=iv_str,
                        image_url=image_url,
                        color=DARK_BLUE
                    )
                    await target_channel.send(embed=embed, view=self.get_jump_view(message.jump_url))

            # Handle Shiny Catch
            if is_shiny and shiny_channel_id:
                target_channel = message.guild.get_channel(shiny_channel_id)
                if target_channel:
                    embed = self.build_starboard_embed(
                        title="✨ Shiny Catch Detected ✨",
                        user_str=user_str,
                        pokemon_name=pokemon_name,
                        level=level_str,
                        iv=iv_str,
                        image_url=image_url,
                        color=DARK_BLUE
                    )
                    await target_channel.send(embed=embed, view=self.get_jump_view(message.jump_url))

            # Handle Gigantamax Catch
            if is_gmax and gmax_channel_id:
                target_channel = message.guild.get_channel(gmax_channel_id)
                if target_channel:
                    embed = self.build_starboard_embed(
                        title="💥 Gigantamax Catch Detected 💥",
                        user_str=user_str,
                        pokemon_name=pokemon_name,
                        level=level_str,
                        iv=iv_str,
                        image_url=image_url,
                        color=DARK_BLUE
                    )
                    await target_channel.send(embed=embed, view=self.get_jump_view(message.jump_url))

            # Handle Rare Catch
            if pokemon_lower in rare_pokemon and rare_channel_id:
                target_channel = message.guild.get_channel(rare_channel_id)
                if target_channel:
                    embed = self.build_starboard_embed(
                        title="💎 Rare Catch Detected 💎",
                        user_str=user_str,
                        pokemon_name=pokemon_name,
                        level=level_str,
                        iv=iv_str,
                        image_url=image_url,
                        color=DARK_BLUE
                    )
                    await target_channel.send(embed=embed, view=self.get_jump_view(message.jump_url))

            # Handle Regional Catch
            if pokemon_lower in regional_pokemon and regional_channel_id:
                target_channel = message.guild.get_channel(regional_channel_id)
                if target_channel:
                    embed = self.build_starboard_embed(
                        title="🗺️ Regional Catch Detected 🗺️",
                        user_str=user_str,
                        pokemon_name=pokemon_name,
                        level=level_str,
                        iv=iv_str,
                        image_url=image_url,
                        color=DARK_BLUE
                    )
                    await target_channel.send(embed=embed, view=self.get_jump_view(message.jump_url))

    # ------------------ STARBOARD CONFIGURATION HELPERS & COMMANDS ------------------ #

    async def _handle_board_set(
        self, 
        ctx: commands.Context, 
        board_type: str, 
        board_name: str, 
        raw_channel: Optional[str]
    ):
        if not ctx.guild:
            return await ctx.send("❌ This command can only be used in a server.")

        guild_id = str(ctx.guild.id)

        if raw_channel is None:
            guild_config = await self.get_guild_config(guild_id)
            channels = guild_config.get("channels", {}) if isinstance(guild_config.get("channels"), dict) else {}
            ch_id = channels.get(board_type) or guild_config.get(board_type)
            if ch_id:
                ch = ctx.guild.get_channel(ch_id)
                msg = f"📌 Current {board_name} Starboard: {ch.mention}" if ch else f"📌 Current {board_name} Starboard Channel ID is `{ch_id}`."
            else:
                msg = f"📌 No {board_name} Starboard channel is currently set."
            
            embed = self.build_embed(title=f"{board_name} Starboard", description=msg)
            return await ctx.send(embed=embed)

        parsed = self.parse_channel_argument(ctx.guild, raw_channel)

        if parsed == "clear":
            await starboard_col.update_one(
                {"_id": guild_id},
                {"$unset": {f"channels.{board_type}": "", board_type: ""}}
            )
            embed = self.build_embed(
                title="Starboard Channel Cleared",
                description=f"✨ Cleared {board_name} Starboard channel.",
                color=DARK_BLUE
            )
            return await ctx.send(embed=embed)

        if isinstance(parsed, discord.TextChannel):
            await self.update_guild_board(ctx.guild, board_type, parsed.id)
            embed = self.build_embed(
                title="Starboard Channel Updated",
                description=f"✅ {board_name} Starboard has been set to {parsed.mention}.",
                color=DARK_BLUE
            )
            return await ctx.send(embed=embed)

        embed = self.build_embed(
            title="Command Error",
            description=f"❌ Invalid channel or action: `{raw_channel}`. Please mention a valid text channel or use `clear`.",
            color=discord.Color.red()
        )
        return await ctx.send(embed=embed)

    @commands.hybrid_command(name="starboard", aliases=["board"], description="Views active starboards or sets a single starboard channel for all catches.")
    @app_commands.describe(channel="Mention a #channel or type 'clear'")
    @commands.has_permissions(manage_channels=True)
    async def unified_starboard(self, ctx: commands.Context, channel: Optional[str] = None):
        if not ctx.guild:
            return await ctx.send("❌ This command can only be used in a server.")

        guild_id = str(ctx.guild.id)

        if channel is None:
            guild_config = await self.get_guild_config(guild_id)
            channels = guild_config.get("channels", {}) if isinstance(guild_config.get("channels"), dict) else {}

            rare_id = channels.get("rare") or guild_config.get("rare")
            regional_id = channels.get("regional") or guild_config.get("regional")
            shiny_id = channels.get("shiny") or guild_config.get("shiny")
            gmax_id = channels.get("gmax") or guild_config.get("gmax")
            high_iv_id = channels.get("high_iv") or guild_config.get("high_iv")
            low_iv_id = channels.get("low_iv") or guild_config.get("low_iv")

            rare_str = f"<#{rare_id}>" if rare_id else "*Not Set*"
            regional_str = f"<#{regional_id}>" if regional_id else "*Not Set*"
            shiny_str = f"<#{shiny_id}>" if shiny_id else "*Not Set*"
            gmax_str = f"<#{gmax_id}>" if gmax_id else "*Not Set*"
            high_iv_str = f"<#{high_iv_id}>" if high_iv_id else "*Not Set*"
            low_iv_str = f"<#{low_iv_id}>" if low_iv_id else "*Not Set*"

            embed = self.build_embed(
                title=f"⭐ Starboard Settings for {ctx.guild.name}",
                description=(
                    f"**Rare Starboard:** {rare_str}\n"
                    f"**Regional Starboard:** {regional_str}\n"
                    f"**Shiny Starboard:** {shiny_str}\n"
                    f"**Gigantamax Starboard:** {gmax_str}\n"
                    f"**High IV Starboard:** {high_iv_str}\n"
                    f"**Low IV Starboard:** {low_iv_str}\n\n"
                    f"*Tip: Use `?set starboard #channel` to set all channels at once, or `?set <type>board #channel` for specific channels.*"
                ),
                color=DARK_BLUE
            )
            return await ctx.send(embed=embed)

        parsed = self.parse_channel_argument(ctx.guild, channel)

        if parsed == "clear":
            await starboard_col.update_one(
                {"_id": guild_id},
                {"$unset": {"channels": "", "rare": "", "regional": "", "shiny": "", "gmax": "", "high_iv": "", "low_iv": ""}}
            )
            embed = self.build_embed(
                title="Starboard Cleared",
                description="✨ Cleared all starboard channel settings.",
                color=DARK_BLUE
            )
            return await ctx.send(embed=embed)

        if isinstance(parsed, discord.TextChannel):
            await self.update_guild_board(ctx.guild, "all", parsed.id)
            embed = self.build_embed(
                title="Unified Starboard Channel Updated",
                description=f"✅ Unified starboard set to {parsed.mention}.\nAll rare, regional, shiny, Gigantamax, high IV, and low IV catches will be sent here.",
                color=DARK_BLUE
            )
            return await ctx.send(embed=embed)

        embed = self.build_embed(
            title="Command Error",
            description=f"❌ Invalid channel or action: `{channel}`. Please mention a valid text channel or use `clear`.",
            color=discord.Color.red()
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="rareboard", aliases=["rarestarboard"], description="Sets or views the rare catches starboard.")
    @app_commands.describe(channel="Mention a #channel or type 'clear'")
    @commands.has_permissions(manage_channels=True)
    async def rare_starboard(self, ctx: commands.Context, channel: Optional[str] = None):
        await self._handle_board_set(ctx, "rare", "Rare", channel)

    @commands.hybrid_command(name="regionalboard", aliases=["regionalstarboard"], description="Sets or views the regional catches starboard.")
    @app_commands.describe(channel="Mention a #channel or type 'clear'")
    @commands.has_permissions(manage_channels=True)
    async def regional_starboard(self, ctx: commands.Context, channel: Optional[str] = None):
        await self._handle_board_set(ctx, "regional", "Regional", channel)

    @commands.hybrid_command(name="shinyboard", aliases=["shinystarboard"], description="Sets or views the shiny catches starboard.")
    @app_commands.describe(channel="Mention a #channel or type 'clear'")
    @commands.has_permissions(manage_channels=True)
    async def shiny_starboard(self, ctx: commands.Context, channel: Optional[str] = None):
        await self._handle_board_set(ctx, "shiny", "Shiny", channel)

    @commands.hybrid_command(name="gmaxboard", aliases=["gigantamaxstarboard", "gmaxstarboard"], description="Sets or views the Gigantamax catches starboard.")
    @app_commands.describe(channel="Mention a #channel or type 'clear'")
    @commands.has_permissions(manage_channels=True)
    async def gigantamax_starboard(self, ctx: commands.Context, channel: Optional[str] = None):
        await self._handle_board_set(ctx, "gmax", "Gigantamax", channel)

    @commands.hybrid_command(name="highivboard", aliases=["hivstarboard", "hivboard", "highivstarboard"], description="Sets or views the high IV catches starboard.")
    @app_commands.describe(channel="Mention a #channel or type 'clear'")
    @commands.has_permissions(manage_channels=True)
    async def high_iv_starboard(self, ctx: commands.Context, channel: Optional[str] = None):
        await self._handle_board_set(ctx, "high_iv", "High IV (>90%)", channel)

    @commands.hybrid_command(name="lowivboard", aliases=["livstarboard", "livboard", "lowivstarboard"], description="Sets or views the low IV catches starboard.")
    @app_commands.describe(channel="Mention a #channel or type 'clear'")
    @commands.has_permissions(manage_channels=True)
    async def low_iv_starboard(self, ctx: commands.Context, channel: Optional[str] = None):
        await self._handle_board_set(ctx, "low_iv", "Low IV (<10%)", channel)

    # ------------------ ERROR HANDLER ------------------ #

async def setup(bot: commands.Bot):
    await bot.add_cog(Starboard(bot))