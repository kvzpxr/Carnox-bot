# 1. Category Cog
import discord
from discord.ext import commands
from discord import app_commands
import typing
import re
from datetime import datetime, timezone
from cogs.moderation.members import get_member_role, parse_time
from cogs.moderation.channels import (
    parse_temp_duration,
    schedule_perm_restore,
    cancel_perm_restore,
)

async def update_overwrite(obj, target, **perms):
    """Changes ONLY the given permissions of `target` (set_permissions(**perms) would replace the
    whole overwrite and wipe e.g. a lock when hiding / unhiding)."""
    overwrite = obj.overwrites_for(target)
    overwrite.update(**perms)
    if overwrite.is_empty():
        await obj.set_permissions(target, overwrite=None)
    else:
        await obj.set_permissions(target, overwrite=overwrite)

def parse_cat_perm_flag(text: str) -> tuple[str, str]:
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

class DeleteCategoryView(discord.ui.View):
    def __init__(self, author, category, bot):
        super().__init__(timeout=600.0)
        self.author = author
        self.category = category
        self.bot = bot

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

    @discord.ui.button(label="Delete Category & Channels", style=discord.ButtonStyle.danger)
    async def delete_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(embed=discord.Embed(description="💥 Deleted all category and channels inside", color=discord.Color.green()), view=self)
        
        for channel in self.category.channels:
            await channel.delete(reason=f"Deleted by {interaction.user}")
        await self.category.delete(reason=f"Deleted by {interaction.user}")
        self.stop()

    @discord.ui.button(label="Delete Category Only", style=discord.ButtonStyle.primary)
    async def delete_cat_only(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(embed=discord.Embed(description="💥 Deleted the category only.", color=discord.Color.green()), view=self)
        
        await self.category.delete(reason=f"Deleted by {interaction.user}")
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(embed=discord.Embed(description="❌ Deletion cancelled.", color=discord.Color.gold()), view=self)
        self.stop()

class Category(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="createcategory", aliases=["ccat"], description="Create a category: ?createcategory {name} [-lock | -private(pri)]")
    @app_commands.describe(name="Name of the category and optional flag (-lock or -private)")
    @commands.has_permissions(manage_channels=True)
    async def create_category(self, ctx, *, name: str):
        if not name and ctx.interaction is None:
            return await ctx.send(embed=discord.Embed(
                title="⚠️ Missing Arguments",
                description=f"Usage: `{ctx.prefix}createcategory {{name}} [-lock | -private(pri)]`",
                color=discord.Color.gold()
            ))

        raw_input = name or ""
        cat_name, target_perm = parse_cat_perm_flag(raw_input)

        if not cat_name:
            return await ctx.send(embed=discord.Embed(title="⚠️ Missing Category Name", color=discord.Color.gold()))

        guild = ctx.guild
        overwrites = {}

        if target_perm == "private":
            overwrites[guild.default_role] = discord.PermissionOverwrite(view_channel=False)
        elif target_perm == "lock":
            overwrites[guild.default_role] = discord.PermissionOverwrite(send_messages=False, connect=False)

        new_category = await guild.create_category(name=cat_name, overwrites=overwrites)
        await ctx.send(embed=discord.Embed(description=f"📁 Created category **{new_category.name}** (Perms: `{target_perm}`)", color=discord.Color.green()))

    @commands.hybrid_command(name="deletecategory", aliases=["dcat"], description="Delete a category: ?deletecategory [name]")
    @app_commands.describe(category="The category to delete (defaults to current category)")
    @commands.has_permissions(manage_channels=True)
    async def delete_category(self, ctx, *, category: typing.Optional[str] = None):
        if category:
            search_term = category
            target_cat = discord.utils.find(
                lambda c: c.name.lower() == search_term.lower() or str(c.id) == search_term,
                ctx.guild.categories
            )
        else:
            target_cat = ctx.channel.category

        if not target_cat:
            return await ctx.send(embed=discord.Embed(
                title="❌ Category Not Found",
                description=f"Could not find category `{category or 'Current Channel Category'}`.",
                color=discord.Color.red()
            ))

        embed = discord.Embed(
            title="Category Deletion Confirmation",
            description=f"Do you want to delete category **{target_cat.name}**?\nChoose whether to delete the channels inside as well.",
            color=discord.Color.red()
        )
        view = DeleteCategoryView(ctx.author, target_cat, self.bot)
        view.message = await ctx.send(embed=embed, view=view)

    @commands.hybrid_command(name="renamecategory", aliases=["rcat"], description="Rename a category: ?renamecategory {org cat name}, {new cat name}")
    @app_commands.describe(names="Original category name and new name separated by comma")
    @commands.has_permissions(manage_channels=True)
    async def rename_category(self, ctx, *, names: str):
        if not names or "," not in names:
            return await ctx.send(embed=discord.Embed(
                title="⚠️ Missing Arguments",
                description=f"Usage: `{ctx.prefix}renamecategory {{org cat name}}, {{new cat name}}`",
                color=discord.Color.gold()
            ))

        parts = names.split(",", 1)
        old_str = parts[0].strip()
        new_name = parts[1].strip()

        target_cat = discord.utils.find(
            lambda c: c.name.lower() == old_str.lower() or str(c.id) == old_str,
            ctx.guild.categories
        )

        if not target_cat:
            return await ctx.send(embed=discord.Embed(
                title="❌ Category Not Found",
                description=f"Could not find category `{old_str}`.",
                color=discord.Color.red()
            ))

        old_name = target_cat.name
        await target_cat.edit(name=new_name)
        await ctx.send(embed=discord.Embed(description=f"✏️ Renamed category **{old_name}** to **{new_name}**", color=discord.Color.green()))

    @staticmethod
    def _resolve_cat_and_duration(ctx, category: typing.Optional[str], duration: typing.Optional[str], slash_cmds: str):
        """Resolves (target_cat | None, seconds | None, error_embed | None), preserving multi-word prefix category names."""
        if ctx.interaction is None and category and duration:
            combined = f"{category} {duration}".strip()
            matched_combined = discord.utils.find(
                lambda c: c.name.lower() == combined.lower() or str(c.id) == combined,
                ctx.guild.categories,
            )
            if matched_combined or not parse_time(duration):
                category, duration = combined, None
        elif ctx.interaction is None and category and not duration:
            # e.g. ?lcat 2h when no category is named "2h"
            matched = discord.utils.find(
                lambda c: c.name.lower() == category.lower() or str(c.id) == category,
                ctx.guild.categories,
            )
            if not matched and parse_time(category):
                category, duration = None, category

        seconds, err = parse_temp_duration(ctx, duration, slash_cmds)
        if err:
            return None, None, discord.Embed(description=err, color=discord.Color.red())

        if category:
            target_cat = discord.utils.find(
                lambda c: c.name.lower() == category.lower() or str(c.id) == category,
                ctx.guild.categories,
            )
        else:
            target_cat = getattr(ctx.channel, "category", None)

        if not target_cat:
            return None, None, discord.Embed(
                title="❌ Category Not Found",
                description=f"Could not find category `{category or 'Current Channel Category'}`.",
                color=discord.Color.red(),
            )
        return target_cat, seconds, None

    @commands.hybrid_command(name="hidecategory", aliases=["hcat"], description="Hide a category from @everyone (slash: optional duration, max 12h).")
    @app_commands.describe(category="The category to hide (defaults to current category)",
                           duration="Unhide automatically after this long, max 12h, e.g. 30m, 2h, 12h (slash command only)")
    @commands.has_permissions(manage_channels=True)
    async def hide_category(self, ctx, category: typing.Optional[str] = None, *, duration: typing.Optional[str] = None):
        target_cat, seconds, err_embed = self._resolve_cat_and_duration(ctx, category, duration, "`/hidecategory` / `/unhidecategory`")
        if err_embed:
            return await ctx.send(embed=err_embed, ephemeral=True)

        entity = await get_member_role(ctx.guild) or ctx.guild.default_role
        previous = target_cat.overwrites_for(entity).view_channel
        await update_overwrite(target_cat, entity, view_channel=False)
        text = f"🙈 Category **{target_cat.name}** is now hidden for {entity.mention if not entity.is_default() else '@everyone'}."
        if seconds:
            await schedule_perm_restore(target_cat, entity, {"view_channel": previous}, seconds, kind="hide")
            text += f"\n⏱️ It will unhide automatically <t:{int(datetime.now(timezone.utc).timestamp()) + seconds}:R>."
        else:
            await cancel_perm_restore(target_cat, entity, kind="hide")
        await ctx.send(embed=discord.Embed(description=text, color=discord.Color.green()))

    @commands.hybrid_command(name="unhidecategory", aliases=["uhcat"], description="Unhide a category for @everyone (slash: optional duration, max 12h).")
    @app_commands.describe(category="The category to unhide (defaults to current category)",
                           duration="Hide again automatically after this long, max 12h, e.g. 30m, 2h, 12h (slash command only)")
    @commands.has_permissions(manage_channels=True)
    async def unhide_category(self, ctx, category: typing.Optional[str] = None, *, duration: typing.Optional[str] = None):
        target_cat, seconds, err_embed = self._resolve_cat_and_duration(ctx, category, duration, "`/hidecategory` / `/unhidecategory`")
        if err_embed:
            return await ctx.send(embed=err_embed, ephemeral=True)

        entity = await get_member_role(ctx.guild) or ctx.guild.default_role
        previous = target_cat.overwrites_for(entity).view_channel
        await update_overwrite(target_cat, entity, view_channel=True)
        text = f"👁️ Category **{target_cat.name}** is now visible for {entity.mention if not entity.is_default() else '@everyone'}."
        if seconds:
            await schedule_perm_restore(target_cat, entity, {"view_channel": previous}, seconds, kind="hide")
            text += f"\n⏱️ It will go back to its previous state <t:{int(datetime.now(timezone.utc).timestamp()) + seconds}:R>."
        else:
            await cancel_perm_restore(target_cat, entity, kind="hide")
        await ctx.send(embed=discord.Embed(description=text, color=discord.Color.green()))

    @commands.hybrid_command(name="lockcategory", aliases=["lcat"], description="Lock a category for @everyone (slash: optional duration, max 12h).")
    @app_commands.describe(category="The category to lock (defaults to current category)",
                           duration="Unlock automatically after this long, max 12h, e.g. 30m, 2h, 12h (slash command only)")
    @commands.has_permissions(manage_channels=True)
    async def lock_category(self, ctx, category: typing.Optional[str] = None, *, duration: typing.Optional[str] = None):
        target_cat, seconds, err_embed = self._resolve_cat_and_duration(ctx, category, duration, "`/lockcategory` / `/unlockcategory`")
        if err_embed:
            return await ctx.send(embed=err_embed, ephemeral=True)

        entity = await get_member_role(ctx.guild) or ctx.guild.default_role
        ow = target_cat.overwrites_for(entity)
        previous_perms = {"send_messages": ow.send_messages, "connect": ow.connect}
        await update_overwrite(target_cat, entity, send_messages=False, connect=False)
        text = f"🔒 Category **{target_cat.name}** has been locked for {entity.mention if not entity.is_default() else '@everyone'}."
        if seconds:
            await schedule_perm_restore(target_cat, entity, previous_perms, seconds, kind="lock")
            text += f"\n⏱️ It will unlock automatically <t:{int(datetime.now(timezone.utc).timestamp()) + seconds}:R>."
        else:
            await cancel_perm_restore(target_cat, entity, kind="lock")
        await ctx.send(embed=discord.Embed(description=text, color=discord.Color.green()))

    @commands.hybrid_command(name="unlockcategory", aliases=["ucat"], description="Unlock a category for @everyone (slash: optional duration, max 12h).")
    @app_commands.describe(category="The category to unlock (defaults to current category)",
                           duration="Lock again automatically after this long, max 12h, e.g. 30m, 2h, 12h (slash command only)")
    @commands.has_permissions(manage_channels=True)
    async def unlock_category(self, ctx, category: typing.Optional[str] = None, *, duration: typing.Optional[str] = None):
        target_cat, seconds, err_embed = self._resolve_cat_and_duration(ctx, category, duration, "`/lockcategory` / `/unlockcategory`")
        if err_embed:
            return await ctx.send(embed=err_embed, ephemeral=True)

        entity = await get_member_role(ctx.guild) or ctx.guild.default_role
        ow = target_cat.overwrites_for(entity)
        previous_perms = {"send_messages": ow.send_messages, "connect": ow.connect}
        await update_overwrite(target_cat, entity, send_messages=True, connect=True)
        text = f"🔓 Category **{target_cat.name}** has been unlocked for {entity.mention if not entity.is_default() else '@everyone'}."
        if seconds:
            await schedule_perm_restore(target_cat, entity, previous_perms, seconds, kind="lock")
            text += f"\n⏱️ It will go back to its previous state <t:{int(datetime.now(timezone.utc).timestamp()) + seconds}:R>."
        else:
            await cancel_perm_restore(target_cat, entity, kind="lock")
        await ctx.send(embed=discord.Embed(description=text, color=discord.Color.green()))

async def setup(bot):
    await bot.add_cog(Category(bot))