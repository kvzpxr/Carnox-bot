import discord
from discord.ext import commands

from view.theme import DARK_BLUE

ALLOWED_USER_IDS = [1480057202654969939]  # Add any other allowed user IDs here


class Owner(commands.Cog, command_attrs=dict(hidden=True, extras={"owner": True})):
    """Bot-owner maintenance commands (excluded from the help menu)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.command(name="reloadcogs", aliases=["reload"], hidden=True, extras={"owner": True})
    async def reload_cogs(self, ctx: commands.Context, cog_name: str = None):
        """Reloads a specific cog or all cogs if no name is provided. (Bot owner only)"""
        is_owner = await self.bot.is_owner(ctx.author)
        if ctx.author.id not in ALLOWED_USER_IDS and not is_owner:
            await ctx.send("❌ You do not have permission to use this command.")
            return

        if cog_name:
            target = next(
                (ext for ext in self.bot.extensions if ext == cog_name or ext.endswith(f".{cog_name}")),
                cog_name,
            )

            try:
                await self.bot.reload_extension(target)
                await ctx.send(f"✅ Successfully reloaded `{target}`")
            except Exception as e:
                await ctx.send(f"❌ Failed to reload `{target}`:\n```{e}```")
        else:
            reloaded, failed = [], []

            for ext in list(self.bot.extensions.keys()):
                try:
                    await self.bot.reload_extension(ext)
                    reloaded.append(ext)
                except Exception as e:
                    failed.append((ext, str(e)))

            embed = discord.Embed(title="🔄 Reload Results", color=DARK_BLUE)
            if reloaded:
                embed.add_field(name="✅ Success", value="\n".join([f"`{c}`" for c in reloaded])[:1024], inline=False)
            if failed:
                embed.add_field(name="❌ Failed", value="\n".join([f"`{c}`: {e}" for c, e in failed])[:1024], inline=False)

            await ctx.send(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(Owner(bot))
