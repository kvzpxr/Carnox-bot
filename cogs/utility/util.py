import io
import os
import random
import time
from datetime import datetime, timezone
import discord
from view.theme import DARK_BLUE
from discord.ext import commands
from discord import app_commands
from PIL import Image

class Util(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def send_missing_args(self, ctx, usage: str):
        embed = discord.Embed(
            title="⚠️ Missing Arguments",
            description=f"Usage: `{usage}`",
            color=discord.Color.gold()
        )
        await ctx.send(embed=embed, ephemeral=True)

    @commands.command(name="ping")
    async def ping(self, ctx: commands.Context):
        """Replies with the bot's WebSocket latency in ms."""
        msg = await ctx.send("ping")
        latency = round(self.bot.latency * 1000)
        await msg.edit(content=f"pong {latency}ms")

    @commands.command(name="color")
    async def color(self, ctx: commands.Context, *, color_code: str = None):
        """Generates a square thumbnail image preview for a given or random hex color."""
        if color_code is None:
            color_int = random.randint(0, 0xFFFFFF)
            cleaned_color = f"{color_int:06x}"
        else:
            cleaned_color = color_code.strip("`# ")

        try:
            color_value = int(cleaned_color, 16)
            cleaned_color = f"{color_value:06x}"
        except ValueError:
            await ctx.send("Invalid color format! Please use a valid hex code like `#FF5733`.")
            return

        img = Image.new("RGB", (100, 100), f"#{cleaned_color}")
        
        with io.BytesIO() as image_binary:
            img.save(image_binary, "PNG")
            image_binary.seek(0)
            file = discord.File(fp=image_binary, filename="color.png")
            
            embed = discord.Embed(title=f"Your Color: #{cleaned_color.upper()}")
            embed.set_thumbnail(url="attachment://color.png")
            
            await ctx.send(file=file, embed=embed)

    @commands.hybrid_command(
        name="timedifference", 
        aliases=["timediff"], 
        description="Check the time difference between two messages.",
        usage="?timedifference {message id} {message id}"
    )
    @app_commands.describe(msg1_id="First message ID", msg2_id="Second message ID")
    @commands.has_permissions(administrator=True)
    async def timedifference(self, ctx, msg1_id: str, msg2_id: str):
        if not msg1_id or not msg2_id:
            return await self.send_missing_args(ctx, "?timedifference {message id} {message id}")
        
        try:
            msg1 = await ctx.channel.fetch_message(int(msg1_id))
            msg2 = await ctx.channel.fetch_message(int(msg2_id))
        except ValueError:
            return await ctx.send(embed=discord.Embed(description="❌ Message IDs must be numbers.", color=discord.Color.red()), ephemeral=True)
        except Exception:
            return await ctx.send(embed=discord.Embed(description="❌ Could not fetch one or both messages. Ensure the IDs are correct and belong to this channel.", color=discord.Color.red()), ephemeral=True)
            
        diff = abs(msg1.created_at - msg2.created_at)
        
        days = diff.days
        hours, remainder = divmod(diff.seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        ms = round(diff.microseconds / 1000)
        
        time_parts = []
        if days > 0: time_parts.append(f"{days} days")
        if hours > 0: time_parts.append(f"{hours} hours")
        if minutes > 0: time_parts.append(f"{minutes} minutes")
        if seconds > 0: time_parts.append(f"{seconds} seconds")
        if ms > 0 or not time_parts: time_parts.append(f"{ms} ms")
        
        time_str = ", ".join(time_parts)
        
        embed = discord.Embed(
            title="⏱️ Time Difference",
            description=f"The time difference between [Message 1]({msg1.jump_url}) and [Message 2]({msg2.jump_url}) is:\n**{time_str}**",
            color=DARK_BLUE
        )
        await ctx.send(embed=embed)

    # ------------------ VIEW ALL CONFIG COMMANDS ------------------ #
    @commands.hybrid_command(
        name="viewallconfig",
        aliases=["vac"],
        description="View every config command in the bot.",
    )
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def viewallconfig(self, ctx):
        # Built from the live command list, so renamed / new config commands show up automatically.
        found = {}
        for cmd in self.bot.walk_commands():
            if cmd.hidden or cmd.parent is not None:
                continue
            if "config" in cmd.name.lower() or cmd.name == "starboard":
                found[cmd.qualified_name] = cmd

        prefix = ctx.clean_prefix if ctx.prefix else "?"
        blocks = []
        for cmd in sorted(found.values(), key=lambda c: c.name):
            aliases = ", ".join(f"`{prefix}{a}`" for a in cmd.aliases) or "—"
            desc = (cmd.description or cmd.help or "No description yet.").strip().split("\n")[0]
            slash = " · also `/" + cmd.name + "`" if isinstance(cmd, commands.HybridCommand) else ""
            blocks.append(f"**{prefix}{cmd.name}**{slash}\n▸ **Short:** {aliases}\n▸ {desc}")

        if not blocks:
            return await ctx.send(embed=discord.Embed(description="No config commands found.", color=DARK_BLUE))

        # Split over several embeds if the list is long (embed descriptions hold 4096 characters).
        pages, current = [], ""
        for block in blocks:
            sep = "\n┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n" if current else ""
            if len(current) + len(sep) + len(block) > 3800:
                pages.append(current)
                current, sep = "", ""
            current += sep + block
        pages.append(current)

        for i, text in enumerate(pages, 1):
            embed = discord.Embed(
                title="⚙️ All Config Commands" + (f" ({i}/{len(pages)})" if len(pages) > 1 else ""),
                description=text,
                color=DARK_BLUE,
            )
            if i == len(pages):
                embed.set_footer(text=f"{len(blocks)} config commands • Open one to change its settings")
            await ctx.send(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(Util(bot))
