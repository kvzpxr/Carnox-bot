# 3. Members Cog
import discord
from view.theme import DARK_BLUE, SUCCESS
from view import layout as ui
from discord.ext import commands, tasks
from discord import app_commands
import re
from datetime import datetime, timezone, timedelta
import typing
import asyncio
import traceback
import os
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

# Load environment variables
load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]

server_col = db["server_config"]
warns_col = db["warns"]
welcome_col = db["welcome_configs"]
join_history_col = db["join_history"]   # written by the invite tracker: who invited whom
invites_col = db["invites"]             # invite stats per inviter
boost_roles_col = db["boost_role_grants"]   # booster role given to a member -> when it must be removed

BOOST_ROLE_DAYS = 30   # the booster role is removed 1 month after it was given
DEFAULT_BOOST_MESSAGE = "💜 Thank you {mention} for boosting **{server}**!\nWe now have **{boosts}** boosts (level {tier})."
BOOST_PINK = discord.Color.from_rgb(244, 127, 255)

# ------------------ DATABASE HELPERS ------------------ #

async def safe_update_server_data(guild: discord.Guild, key: str, value):
    guild_id = str(guild.id)
    if value is None:
        await server_col.update_one({"_id": guild_id}, {"$unset": {key: ""}})
    else:
        await server_col.update_one(
            {"_id": guild_id},
            {"$set": {"server_id": guild.id, "server_name": guild.name, key: value}},
            upsert=True
        )

async def load_server_data(guild_id: str) -> dict:
    doc = await server_col.find_one({"_id": str(guild_id)})
    return doc or {}

async def get_member_role(guild: discord.Guild) -> discord.Role | None:
    """The "member role" set in /serverconfig (used by lock / hide commands), or None."""
    data = await load_server_data(str(guild.id))
    rid = data.get("member_role_id")
    return guild.get_role(rid) if rid else None

async def load_warns(guild_id: str, user_id: str) -> list:
    doc = await warns_col.find_one({"_id": f"{guild_id}_{user_id}"})
    return doc.get("warnings", []) if doc else []

async def save_user_warns(guild_id: str, user_id: str, username: str, warnings_list: list):
    doc_id = f"{guild_id}_{user_id}"
    if not warnings_list:
        await warns_col.delete_one({"_id": doc_id})
    else:
        await warns_col.update_one(
            {"_id": doc_id},
            {"$set": {"guild_id": guild_id, "user_id": user_id, "username": username, "warnings": warnings_list}},
            upsert=True
        )

async def get_welcome_config(guild_id: str) -> dict:
    doc = await welcome_col.find_one({"_id": guild_id})
    return doc or {}

async def save_welcome_config(guild_id: str, data: dict):
    set_data = {k: v for k, v in data.items() if v is not None}
    unset_data = {k: "" for k, v in data.items() if v is None}
    
    update_ops = {}
    if set_data: update_ops["$set"] = set_data
    if unset_data: update_ops["$unset"] = unset_data
    
    if update_ops:
        await welcome_col.update_one({"_id": guild_id}, update_ops, upsert=True)

# ------------------ UTILS & UI ------------------ #

def parse_time(time_str: str) -> int | None:
    pattern = r"(\d+)\s*(s|sec|second|seconds|m|min|minute|minutes|h|hour|hours|d|day|days|w|week|weeks|mo|month|months)"
    cleaned = re.sub(pattern, "", time_str.lower()).strip()
    if cleaned:
        return None

    matches = re.findall(pattern, time_str.lower())
    if not matches:
        return None

    total_seconds = 0
    for val_str, unit in matches:
        val = int(val_str)
        if unit.startswith("s"):
            total_seconds += val
        elif unit.startswith("m") and not unit.startswith("mo"):
            total_seconds += val * 60
        elif unit.startswith("h"):
            total_seconds += val * 3600
        elif unit.startswith("d"):
            total_seconds += val * 86400
        elif unit.startswith("w"):
            total_seconds += val * 604800
        elif unit.startswith("mo"):
            total_seconds += val * 2592000

    return total_seconds if total_seconds > 0 else None

# --- Warning Embed Helper & Interactive View --- #

def build_warnings_embed(member: discord.Member, warns: list, page: int = 1, per_page: int = 5) -> discord.Embed:
    embed = discord.Embed(
        title=f"Warnings for {member.name}\n({member.id})",
        color=discord.Color.from_rgb(237, 66, 69)
    )
    
    start_idx = (page - 1) * per_page
    current_warns = warns[start_idx : start_idx + per_page]
    
    desc_items = []
    for w in current_warns:
        reason = w.get("reason") or "No reason provided"
        mod = w.get("moderator", "Unknown")
        ts = w.get("timestamp", int(datetime.now(timezone.utc).timestamp()))
        desc_items.append(f"**{reason}**\n**Mod:** {mod} · <t:{ts}:R>")
    
    embed.description = "\n\n".join(desc_items)
    total_pages = max(1, (len(warns) + per_page - 1) // per_page)
    embed.set_footer(text=f"Page {page}/{total_pages} ({len(warns)} warnings)")
    return embed


class WarnsView(discord.ui.View):
    def __init__(self, author: discord.Member, target_member: discord.Member, warns: list, page: int = 1):
        super().__init__(timeout=600.0)
        self.author = author
        self.target_member = target_member
        self.warns = warns
        self.page = page
        self.per_page = 5
        self.update_components()

    def update_components(self):
        self.clear_items()
        start_idx = (self.page - 1) * self.per_page
        current_warns = self.warns[start_idx : start_idx + self.per_page]

        for i, warn in enumerate(current_warns):
            actual_index = start_idx + i
            button = discord.ui.Button(
                style=discord.ButtonStyle.danger,
                emoji="🗑️",
                row=i
            )
            button.callback = self.make_delete_callback(actual_index, warn)
            self.add_item(button)

    def make_delete_callback(self, index: int, warn: dict):
        async def callback(interaction: discord.Interaction):
            if not interaction.user.guild_permissions.moderate_members:
                await interaction.response.send_message("❌ You do not have permission to delete warnings.", ephemeral=True)
                return

            ts = warn.get("timestamp", 0)
            confirm = discord.Embed(
                title="⚠️ Delete this warning?",
                description=f"**{warn.get('reason') or 'No reason provided'}**\n"
                            f"**Mod:** {warn.get('moderator', 'Unknown')} · <t:{ts}:R>\n\n"
                            "This cannot be undone.",
                color=DARK_BLUE
            )
            # Visible to everyone in the channel; it is edited into the result after Confirm / Cancel.
            await interaction.response.send_message(
                embed=confirm, view=ConfirmWarnDeleteView(self, interaction.user, index, warn, interaction.message))

        return callback


class ConfirmWarnDeleteView(discord.ui.View):
    """Ephemeral Confirm / Cancel prompt shown after pressing a warning's trash button."""

    def __init__(self, parent: WarnsView, user: discord.abc.User, index: int, warn: dict, panel_message: discord.Message):
        super().__init__(timeout=60.0)
        self.parent, self.user, self.index, self.warn, self.panel_message = parent, user, index, warn, panel_message

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user.id:
            return True
        await interaction.response.send_message("❌ This confirmation is not for you.", ephemeral=True)
        return False

    @discord.ui.button(label="Confirm Delete", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        parent = self.parent
        guild_id = str(interaction.guild_id)
        user_id = str(parent.target_member.id)

        latest = await load_warns(guild_id, user_id)
        # Make sure the warning at that position is still the one that was shown (the list may have changed).
        if self.index >= len(latest) or latest[self.index].get("timestamp") != self.warn.get("timestamp") \
                or latest[self.index].get("reason") != self.warn.get("reason"):
            return await interaction.response.edit_message(
                embed=discord.Embed(description="⚠️ That warning was already removed or the list changed. Run the command again.",
                                    color=discord.Color.gold()), view=None)

        deleted = latest.pop(self.index)
        await save_user_warns(guild_id, user_id, str(parent.target_member), latest)

        ts = deleted.get("timestamp", int(datetime.now(timezone.utc).timestamp()))
        del_embed = discord.Embed(title="✅ Warning deleted", color=discord.Color.green())
        del_embed.add_field(name="Reason", value=deleted.get("reason") or "No reason provided", inline=False)
        del_embed.add_field(name="Mod", value=deleted.get("moderator", "Unknown"), inline=False)
        del_embed.add_field(name="Date", value=f"<t:{ts}:F>", inline=False)
        del_embed.set_footer(text=f"Deleted by {interaction.user}")
        await interaction.response.edit_message(embed=del_embed, view=None)

        parent.warns = latest
        try:
            if not parent.warns:
                await self.panel_message.edit(embed=discord.Embed(
                    title="No warnings", description="This user has no warnings.",
                    color=discord.Color.from_rgb(237, 66, 69)), view=None)
            else:
                total_pages = max(1, (len(parent.warns) + parent.per_page - 1) // parent.per_page)
                parent.page = min(parent.page, total_pages)
                parent.update_components()
                await self.panel_message.edit(
                    embed=build_warnings_embed(parent.target_member, parent.warns, parent.page, parent.per_page), view=parent)
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(
            embed=discord.Embed(description="❌ Deletion cancelled.", color=discord.Color.red()), view=None)


# --- Welcome message builder (used by real joins AND the preview) --- #

def format_welcome_text(template: str, member: discord.abc.User, guild: discord.Guild, inviter_text: str) -> str:
    return (template.replace("{user}", member.name)
                    .replace("{username}", member.name)
                    .replace("{mention}", member.mention)
                    .replace("{server}", guild.name)
                    .replace("{member_count}", str(guild.member_count))
                    .replace("{inviter}", inviter_text))


def build_welcome_embed(member: discord.abc.User, guild: discord.Guild, config: dict, inviter_text: str = "Unknown") -> discord.Embed:
    template = config.get("message") or "Welcome {mention} to {server}!"
    embed = discord.Embed(
        title=f"Welcome to {guild.name}!",
        description=format_welcome_text(template, member, guild, inviter_text),
        color=DARK_BLUE,
        timestamp=discord.utils.utcnow()
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    if config.get("show_inviter", False):
        embed.add_field(name="📨 Invited by", value=inviter_text, inline=False)
    return embed


async def lookup_inviter_text(guild: discord.Guild, member_id: int) -> str:
    """Reads who invited `member_id` from the invite tracker's data. Gives the tracker a moment to record the join."""
    gid, mid = str(guild.id), str(member_id)
    await asyncio.sleep(2)
    doc = None
    for _ in range(4):
        doc = await join_history_col.find_one({"guild_id": gid, "member_id": mid})
        if doc and doc.get("inviter_id"):
            break
        await asyncio.sleep(1)
    if not doc or not doc.get("inviter_id"):
        return "Unknown"
    inviter_id = doc["inviter_id"]
    stats = await invites_col.find_one({"guild_id": gid, "user_id": inviter_id}) or {}
    total = stats.get("regular", 0) + stats.get("rejoin", 0) + stats.get("bonus", 0) - stats.get("left", 0)
    return f"<@{inviter_id}> ({total} invites)"


def _fmt_duration_in_server(joined_at: datetime | None) -> str:
    if joined_at is None:
        return "Unknown"
    delta = datetime.now(timezone.utc) - joined_at
    days = delta.days
    if days >= 365:
        return f"{days // 365}y {(days % 365) // 30}mo"
    if days >= 30:
        return f"{days // 30}mo {days % 30}d"
    if days >= 1:
        return f"{days}d {delta.seconds // 3600}h"
    hours = delta.seconds // 3600
    return f"{hours}h {(delta.seconds % 3600) // 60}m" if hours else f"{max(1, delta.seconds // 60)}m"


def build_leave_embed(member: discord.abc.User, guild: discord.Guild) -> discord.Embed:
    """The message posted in the leave log channel when somebody leaves (also used by the preview)."""
    embed = discord.Embed(
        title="📤 Member Left",
        description=f"{member.mention} (**{member}**) left the server.",
        color=discord.Color.from_rgb(237, 66, 69),
        timestamp=discord.utils.utcnow())
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="🆔 ID", value=f"`{member.id}`", inline=True)
    embed.add_field(name="🗓️ Account created", value=f"<t:{int(member.created_at.timestamp())}:R>", inline=True)
    joined = getattr(member, "joined_at", None)
    embed.add_field(name="📥 Joined", value=f"<t:{int(joined.timestamp())}:R>" if joined else "*Unknown*", inline=True)
    embed.add_field(name="⏳ Time in server", value=_fmt_duration_in_server(joined), inline=True)
    roles = [r for r in getattr(member, "roles", []) if not r.is_default()]
    if roles:
        roles.sort(key=lambda r: r.position, reverse=True)
        shown = " ".join(r.mention for r in roles[:15]) + (f" *+{len(roles) - 15} more*" if len(roles) > 15 else "")
        embed.add_field(name=f"🏷️ Roles ({len(roles)})", value=shown[:1024], inline=False)
    embed.set_footer(text=f"{guild.member_count} members now")
    return embed


# --- Welcome Configuration Setup Pages --- #

async def build_config_embed(guild: discord.Guild, page: int) -> discord.Embed:
    """Every join setting is visible on every page; the page being edited is marked with 👉."""
    config = await get_welcome_config(str(guild.id))
    marker = lambda n: "👉 " if n == page else ""

    channel_id = config.get("channel_id")
    msg = config.get("message") or "Not configured"
    ghost = config.get("ghost_ping_channels", [])
    role_id = config.get("autorole_id")
    leave_id = config.get("leave_channel_id")

    welcome = ui.section(
        f"{marker(1)}📢 Welcome Message",
        ui.line("Channel", f"<#{channel_id}>" if channel_id else "*Not configured*"),
        ui.line("Inviter", "**Shown** in the welcome message" if config.get("show_inviter", False) else "**Hidden**"),
        ui.line("Message", ""),
        f"```\n{ui.clip(msg, 700)}\n```",
    )
    ghosts = ui.section(
        f"{marker(2)}👻 Ghost Pings",
        ui.line("Channels", ", ".join(f"<#{c}>" for c in ghost) if ghost else "*None selected*"),
        "*New members are pinged and the ping is deleted instantly, so only they get a dismissable notification.*",
    )
    autorole = ui.section(
        f"{marker(3)}🏷️ Autorole",
        ui.line("Role", f"<@&{role_id}>" if role_id else "*None*"),
        "*Given to every member as soon as they join.*",
    )
    leave = ui.section(
        f"{marker(4)}📤 Leave Log",
        ui.line("Channel", f"<#{leave_id}>" if leave_id else "*Not configured*"),
        "*Posts who left, when they joined, how long they stayed and which roles they had.*",
    )
    return ui.embed(
        f"⚙️ Joins Configuration (page {page}/4) — {guild.name}",
        welcome, ghosts, autorole, leave,
        color=DARK_BLUE,
        footer="Everything saves instantly • Placeholders: {user} {username} {mention} {server} {member_count} {inviter}",
    )

async def refresh_config_view(interaction: discord.Interaction, view: discord.ui.View):
    try:
        active_view = view or getattr(interaction.message, "view", None)
        if active_view and hasattr(active_view, "update_items"):
            active_view.config = await get_welcome_config(str(interaction.guild_id))   # pick up what was just saved
            active_view.update_items()

        page = getattr(active_view, "page", 1) if active_view else 1
        embed = await build_config_embed(interaction.guild, page)
        
        if interaction.response.is_done():
            await interaction.followup.edit_message("@original", embed=embed, view=active_view)
        else:
            await interaction.response.edit_message(embed=embed, view=active_view)
    except Exception as e:
        traceback.print_exc()
        err_msg = f"❌ An error occurred: `{e}`"
        if not interaction.response.is_done():
            await interaction.response.send_message(err_msg, ephemeral=True)
        else:
            await interaction.followup.send(err_msg, ephemeral=True)


class WelcomeMessageModal(discord.ui.Modal, title="Edit Welcome Message"):
    def __init__(self, parent_view: "JoinsConfigView", current_msg: str = ""):
        super().__init__()
        self.parent_view = parent_view
        
        default_val = current_msg if (current_msg and current_msg != "Not configured") else ""
        
        self.welcome_text = discord.ui.TextInput(
            label="Welcome Message Text",
            style=discord.TextStyle.paragraph,
            placeholder="Welcome {mention} to {server}!\nYou are our {member_count} member. Invited by {inviter}.",
            default=default_val,
            required=True,
            max_length=1500
        )
        self.add_item(self.welcome_text)

    async def on_submit(self, interaction: discord.Interaction):
        await save_welcome_config(str(interaction.guild_id), {"message": self.welcome_text.value})
        await refresh_config_view(interaction, self.parent_view)


def _defaults(ids, obj_type):
    """Pre-selects the saved values in a select menu (ignored if discord.py can't build them)."""
    try:
        return [discord.Object(id=i, type=obj_type) for i in ids]
    except (TypeError, ValueError):
        return []


class WelcomeChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, current_id=None):
        kwargs = dict(channel_types=[discord.ChannelType.text], placeholder="Select a welcome channel...", min_values=1, max_values=1, row=0)
        if current_id:
            kwargs["default_values"] = _defaults([current_id], discord.TextChannel)
        super().__init__(**kwargs)

    async def callback(self, interaction: discord.Interaction):
        await save_welcome_config(str(interaction.guild_id), {"channel_id": self.values[0].id})
        await refresh_config_view(interaction, self.view)

class GhostPingChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, current_ids=None):
        kwargs = dict(channel_types=[discord.ChannelType.text], placeholder="Select ghost ping channels...", min_values=1, max_values=10, row=0)
        if current_ids:
            kwargs["default_values"] = _defaults(current_ids[:10], discord.TextChannel)
        super().__init__(**kwargs)

    async def callback(self, interaction: discord.Interaction):
        channels = [c.id for c in self.values]
        await save_welcome_config(str(interaction.guild_id), {"ghost_ping_channels": channels})
        await refresh_config_view(interaction, self.view)

class AutoRoleSelect(discord.ui.RoleSelect):
    def __init__(self, current_id=None):
        kwargs = dict(placeholder="Select an autorole...", min_values=1, max_values=1, row=0)
        if current_id:
            kwargs["default_values"] = _defaults([current_id], discord.Role)
        super().__init__(**kwargs)

    async def callback(self, interaction: discord.Interaction):
        role_id = self.values[0].id if self.values else None
        await save_welcome_config(str(interaction.guild_id), {"autorole_id": role_id})
        await refresh_config_view(interaction, self.view)


class LeaveChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, current_id=None):
        kwargs = dict(channel_types=[discord.ChannelType.text, discord.ChannelType.news],
                      placeholder="Select a leave log channel...", min_values=1, max_values=1, row=0)
        if current_id:
            kwargs["default_values"] = _defaults([current_id], discord.TextChannel)
        super().__init__(**kwargs)

    async def callback(self, interaction: discord.Interaction):
        await save_welcome_config(str(interaction.guild_id), {"leave_channel_id": self.values[0].id})
        await refresh_config_view(interaction, self.view)


class ClearSettingButton(discord.ui.Button):
    """Sets one join setting back to 'none'. Greyed out while the setting is already empty."""
    def __init__(self, label: str, key: str, is_set: bool, row: int = 1):
        super().__init__(label=label, style=discord.ButtonStyle.danger, emoji="🗑️", row=row, disabled=not is_set)
        self.key = key

    async def callback(self, interaction: discord.Interaction):
        await save_welcome_config(str(interaction.guild_id), {self.key: None})   # None -> removed from the database
        await refresh_config_view(interaction, self.view)

class SetMessageButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Edit Message", style=discord.ButtonStyle.primary, emoji="✏️", row=1)

    async def callback(self, interaction: discord.Interaction):
        config = await get_welcome_config(str(interaction.guild_id))
        current_msg = config.get("message", "")
        modal = WelcomeMessageModal(parent_view=self.view, current_msg=current_msg)
        await interaction.response.send_modal(modal)

class ToggleInviterButton(discord.ui.Button):
    def __init__(self, shown: bool):
        super().__init__(label="Inviter: Shown" if shown else "Inviter: Hidden",
                         style=discord.ButtonStyle.success if shown else discord.ButtonStyle.secondary,
                         emoji="📨", row=1)

    async def callback(self, interaction: discord.Interaction):
        new_val = not self.view.show_inviter
        self.view.show_inviter = new_val
        await save_welcome_config(str(interaction.guild_id), {"show_inviter": new_val})
        await refresh_config_view(interaction, self.view)


class PreviewButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Preview", style=discord.ButtonStyle.secondary, emoji="👁️", row=1)

    async def callback(self, interaction: discord.Interaction):
        """Ephemeral preview of everything the join system does, built from the saved settings."""
        guild, user = interaction.guild, interaction.user
        config = await get_welcome_config(str(guild.id))
        embeds = [discord.Embed(
            title="👁️ Preview",
            description="This is what happens when someone joins, using you as the sample member.\n*Preview only — nothing was sent to the channel.*",
            color=DARK_BLUE)]

        channel_id = config.get("channel_id")
        if channel_id and config.get("message"):
            embeds.append(build_welcome_embed(user, guild, config, inviter_text=f"{user.mention} (12 invites)"))
            embeds.append(discord.Embed(description=f"📢 Posted in <#{channel_id}>" + ("." if "{mention}" in config.get("message", "") else " (the member is pinged above the embed)."), color=DARK_BLUE))
        else:
            embeds.append(discord.Embed(description="⚠️ No welcome channel/message set yet, so no welcome message is sent.", color=discord.Color.gold()))

        ghost = config.get("ghost_ping_channels", [])
        embeds.append(discord.Embed(
            title="👻 Ghost pings",
            description=("New members are pinged, then the ping is deleted, in: " + ", ".join(f"<#{c}>" for c in ghost)) if ghost else "None selected.",
            color=DARK_BLUE))
        role_id = config.get("autorole_id")
        embeds.append(discord.Embed(
            title="🏷️ Autorole",
            description=f"New members receive <@&{role_id}>." if role_id else "No autorole set.",
            color=DARK_BLUE))
        leave_id = config.get("leave_channel_id")
        if leave_id:
            embeds.append(discord.Embed(title="📤 Leave log", description=f"When someone leaves, this is posted in <#{leave_id}>:", color=DARK_BLUE))
            embeds.append(build_leave_embed(user, guild))
        else:
            embeds.append(discord.Embed(title="📤 Leave log", description="No leave log channel set.", color=DARK_BLUE))
        await interaction.response.send_message(embeds=embeds, ephemeral=True)


class NavButton(discord.ui.Button):
    def __init__(self, label: str, target_page: int, style=discord.ButtonStyle.secondary, emoji=None):
        super().__init__(label=label, style=style, emoji=emoji, row=2)
        self.target_page = target_page

    async def callback(self, interaction: discord.Interaction):
        self.view.page = self.target_page
        await refresh_config_view(interaction, self.view)

class JoinsConfigView(discord.ui.View):
    """Everything saves the moment you change it, so there is no Done / Finish button."""
    def __init__(self, author: discord.Member, page: int = 1, show_inviter: bool = False, config: dict | None = None):
        super().__init__(timeout=600.0)
        self.author = author
        self.page = page
        self.show_inviter = show_inviter
        self.config = config or {}
        self.update_items()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user != self.author:
            await interaction.response.send_message("❌ You are not allowed to use these buttons.", ephemeral=True)
            return False
        return True

    def update_items(self):
        self.clear_items()
        cfg = self.config
        if self.page == 1:
            self.add_item(WelcomeChannelSelect(cfg.get("channel_id")))
            self.add_item(SetMessageButton())
            self.add_item(ToggleInviterButton(self.show_inviter))
            self.add_item(PreviewButton())
            self.add_item(ClearSettingButton("Clear Channel", "channel_id", bool(cfg.get("channel_id"))))
            self.add_item(NavButton("Next Page (2/4) ➡️", 2, discord.ButtonStyle.primary))
        elif self.page == 2:
            self.add_item(GhostPingChannelSelect(cfg.get("ghost_ping_channels")))
            self.add_item(PreviewButton())
            self.add_item(ClearSettingButton("Clear Ghost Channels", "ghost_ping_channels", bool(cfg.get("ghost_ping_channels"))))
            self.add_item(NavButton("⬅️ Previous", 1))
            self.add_item(NavButton("Next Page (3/4) ➡️", 3, discord.ButtonStyle.primary))
        elif self.page == 3:
            self.add_item(AutoRoleSelect(cfg.get("autorole_id")))
            self.add_item(PreviewButton())
            self.add_item(ClearSettingButton("Remove Autorole", "autorole_id", bool(cfg.get("autorole_id"))))
            self.add_item(NavButton("⬅️ Previous", 2))
            self.add_item(NavButton("Next Page (4/4) ➡️", 4, discord.ButtonStyle.primary))
        elif self.page == 4:
            self.add_item(LeaveChannelSelect(cfg.get("leave_channel_id")))
            self.add_item(PreviewButton())
            self.add_item(ClearSettingButton("Clear Leave Log", "leave_channel_id", bool(cfg.get("leave_channel_id"))))
            self.add_item(NavButton("⬅️ Previous", 3))


class ConfirmBanView(discord.ui.View):
    def __init__(self, author: discord.Member | discord.User, timeout: float = 600.0):
        super().__init__(timeout=timeout)
        self.author = author
        self.value: bool | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user != self.author:
            await interaction.response.send_message("❌ You are not allowed to use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm Ban", style=discord.ButtonStyle.danger, emoji="⚠️")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.value = True
        self.stop()
        await interaction.response.defer()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.value = False
        self.stop()
        await interaction.response.defer()


# ------------------ AUTOMOD ------------------ #
import time
from collections import deque

automod_col = db["automod_configs"]

AUTOMOD_DEFAULTS = {
    "spam_enabled": False,
    "spam_messages": 5,
    "spam_seconds": 5,
    "spambot_channel_id": None,
    "spambot_action": "warn",       # kick | ban | warn
    "spambot_warning_message_id": None,   # the "DO NOT TYPE HERE" notice posted in the spam-bot channel
    "badwords_enabled": False,
    "badwords_custom": [],
    "ignored_roles": [],
}
SPAMBOT_ACTIONS = {"kick": ("👢", "Kick"), "ban": ("🔨", "Ban"), "warn": ("⚠️", "Warn")}

# A small starter list. Admins add their own words with the "Custom Words" button.
DEFAULT_BAD_WORDS = [
    "fuck", "fucker", "motherfucker", "shit", "bullshit", "bitch", "asshole", "bastard",
    "dick", "cunt", "slut", "whore", "pussy", "cock",
]
_LEET = str.maketrans({"@": "a", "4": "a", "0": "o", "1": "i", "!": "i", "3": "e", "$": "s", "5": "s", "7": "t"})

_automod_cache: dict[str, tuple[float, dict]] = {}
AUTOMOD_CACHE_TTL = 600   # saving a setting clears the cache instantly, so a long TTL keeps every message check off the database


async def get_automod_config(guild_id) -> dict:
    gid = str(guild_id)
    hit = _automod_cache.get(gid)
    if hit and time.monotonic() - hit[0] < AUTOMOD_CACHE_TTL:
        return hit[1]
    doc = await automod_col.find_one({"_id": gid}) or {}
    cfg = {**AUTOMOD_DEFAULTS, **{k: v for k, v in doc.items() if k != "_id"}}
    _automod_cache[gid] = (time.monotonic(), cfg)
    return cfg


async def save_automod_config(guild_id, **changes):
    gid = str(guild_id)
    sets = {k: v for k, v in changes.items() if v is not None}
    unsets = {k: "" for k, v in changes.items() if v is None}
    ops = {}
    if sets:
        ops["$set"] = sets
    if unsets:
        ops["$unset"] = unsets
    if ops:
        await automod_col.update_one({"_id": gid}, ops, upsert=True)
    _automod_cache.pop(gid, None)


_bad_word_regex_cache: dict[tuple, re.Pattern | None] = {}


def _bad_word_regex(custom: list) -> "re.Pattern | None":
    """One compiled pattern for the built-in + custom words (built once, reused for every message)."""
    key = tuple(custom)
    if key not in _bad_word_regex_cache:
        words = {re.sub(r"(.)\1+", r"\1", w.lower().strip()) for w in list(DEFAULT_BAD_WORDS) + list(custom)}
        words = sorted((w for w in words if w), key=len, reverse=True)
        _bad_word_regex_cache[key] = (
            re.compile(r"(?<![a-z])(?:" + "|".join(re.escape(w) for w in words) + r")(?:s|es|ed|ing|er)?(?![a-z])")
            if words else None)
        if len(_bad_word_regex_cache) > 200:      # never grow without limit
            _bad_word_regex_cache.pop(next(iter(_bad_word_regex_cache)))
    return _bad_word_regex_cache[key]


def find_bad_word(text: str, custom: list) -> str | None:
    """Returns the bad word found (handles l33t-speak, stretched letters and plurals) or None."""
    pattern = _bad_word_regex(custom)
    if pattern is None:
        return None
    t = text.lower().translate(_LEET)
    t = re.sub(r"(.)\1+", r"\1", t)
    m = pattern.search(t)
    return m.group(0) if m else None


def spambot_warning_embed(cfg: dict) -> discord.Embed:
    """The notice posted inside the spam-bot channel (\"Deploy Warning\" button)."""
    verb = {"kick": "**kicked**", "ban": "**banned**", "warn": "**warned**"}.get(cfg.get("spambot_action"), "**warned**")
    return discord.Embed(
        title="⛔ DO NOT TYPE HERE",
        description=(f"**THIS CHANNEL IS TO PREVENT SPAM BOTS.**\n\n"
                     f"Anyone who sends a message in this channel will be {verb}."),
        color=discord.Color.red())


def build_automod_embed(guild: discord.Guild, cfg: dict) -> discord.Embed:
    on = lambda v: "🟢 **ON**" if v else "🔴 **OFF**"
    ch = f"<#{cfg['spambot_channel_id']}>" if cfg.get("spambot_channel_id") else "*Not set*"
    emoji, name = SPAMBOT_ACTIONS.get(cfg["spambot_action"], SPAMBOT_ACTIONS["warn"])
    custom = cfg.get("badwords_custom", [])
    roles = " ".join(f"<@&{r}>" for r in cfg.get("ignored_roles", [])) or "*None*"
    deployed = "✅ Posted in the channel" if cfg.get("spambot_warning_message_id") else "⚪ Not posted yet"

    spam = ui.section(
        "🚫 Anti-Spam",
        ui.line("Status", on(cfg["spam_enabled"])),
        ui.line("Limit", f"{cfg['spam_messages']} messages in {cfg['spam_seconds']} seconds"),
        ui.line("Action", "deletes the spam and pings the user: *you are sending messages too quickly*"),
    )
    honeypot = ui.section(
        "🪤 Spam-Bot Channel",
        ui.line("Channel", ch),
        ui.line("Action", f"{emoji} {name}"),
        ui.line("Warning notice", deployed),
        "*Anyone who types in this channel gets the action (admins are exempt).*",
    )
    bad = ui.section(
        "🤬 Bad Words Filter",
        ui.line("Status", on(cfg["badwords_enabled"])),
        ui.line("Words", f"{len(DEFAULT_BAD_WORDS)} built-in + {len(custom)} custom"),
        ui.line("Action", "deletes the message and tells the user to watch their language"),
        ui.line("Custom", ", ".join(f"`{w}`" for w in custom[:15]) + ("…" if len(custom) > 15 else "")) if custom else "",
    )
    ignored = ui.section("🛡️ Ignored Roles", roles, "*Administrators are always ignored.*")
    return ui.embed(f"🛡️ AutoMod Configuration — {guild.name}", spam, honeypot, bad, ignored,
                    color=DARK_BLUE, footer="Everything saves instantly")


class SpamLimitModal(discord.ui.Modal, title="Anti-Spam Limits"):
    def __init__(self, cfg: dict):
        super().__init__()
        self.messages = discord.ui.TextInput(label="Max messages", default=str(cfg["spam_messages"]), max_length=2)
        self.seconds = discord.ui.TextInput(label="Within how many seconds", default=str(cfg["spam_seconds"]), max_length=2)
        self.add_item(self.messages)
        self.add_item(self.seconds)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            m, s = int(self.messages.value), int(self.seconds.value)
            if not (2 <= m <= 20 and 1 <= s <= 60):
                raise ValueError
        except ValueError:
            return await interaction.response.send_message("❌ Messages must be 2-20 and seconds 1-60.", ephemeral=True)
        await save_automod_config(interaction.guild.id, spam_messages=m, spam_seconds=s)
        await AutomodConfigView.refresh(interaction)


class BadWordsModal(discord.ui.Modal, title="Custom Bad Words"):
    def __init__(self, cfg: dict):
        super().__init__()
        self.words = discord.ui.TextInput(
            label="Extra words (comma or new line separated)", style=discord.TextStyle.paragraph,
            default=", ".join(cfg.get("badwords_custom", [])) or None, required=False, max_length=1500,
            placeholder="word1, word2, word3")
        self.add_item(self.words)

    async def on_submit(self, interaction: discord.Interaction):
        raw = re.split(r"[,\n]", self.words.value or "")
        words = list(dict.fromkeys(w.strip().lower()[:30] for w in raw if w.strip()))[:100]
        await save_automod_config(interaction.guild.id, badwords_custom=words if words else [])
        await AutomodConfigView.refresh(interaction)


async def deploy_spambot_warning(guild: discord.Guild, cfg: dict, only_update: bool = False):
    """Posts (or edits in place) the "DO NOT TYPE HERE" notice in the spam-bot channel.

    Returns (message, "posted"/"updated"). With only_update=True nothing new is posted: an already
    posted notice is refreshed, otherwise the call does nothing.
    """
    channel = guild.get_channel(cfg.get("spambot_channel_id") or 0)
    if not isinstance(channel, discord.TextChannel):
        return None, None
    embed = spambot_warning_embed(cfg)
    old_id = cfg.get("spambot_warning_message_id")
    if old_id:
        try:
            msg = await channel.fetch_message(old_id)
            await msg.edit(embed=embed)
            return msg, "updated"
        except (discord.NotFound, discord.Forbidden):
            pass
        except discord.HTTPException:
            if only_update:
                return None, None
    if only_update:
        return None, None
    msg = await channel.send(embed=embed)
    await save_automod_config(guild.id, spambot_warning_message_id=msg.id)
    return msg, "posted"


class AutomodConfigView(discord.ui.View):
    def __init__(self, author: discord.Member, cfg: dict):
        super().__init__(timeout=600.0)
        self.author = author
        self.cfg = cfg

        ch_kwargs = dict(channel_types=[discord.ChannelType.text], placeholder="🪤 Spam-bot channel (anyone typing there is punished)",
                         min_values=1, max_values=1, row=0)
        try:
            cid = cfg.get("spambot_channel_id")
            ch_sel = discord.ui.ChannelSelect(default_values=[discord.Object(id=cid, type=discord.TextChannel)], **ch_kwargs) if cid else discord.ui.ChannelSelect(**ch_kwargs)
        except (TypeError, ValueError):
            ch_sel = discord.ui.ChannelSelect(**ch_kwargs)
        ch_sel.callback = self.channel_cb
        self.add_item(ch_sel)

        act_sel = discord.ui.Select(
            placeholder="⚖️ Spam-bot channel action",
            options=[discord.SelectOption(label=name, value=k, emoji=e, default=(cfg["spambot_action"] == k))
                     for k, (e, name) in SPAMBOT_ACTIONS.items()],
            row=1)
        act_sel.callback = self.action_cb
        self.add_item(act_sel)

        role_kwargs = dict(placeholder="🛡️ Roles ignored by automod", min_values=0, max_values=10, row=2)
        try:
            ids = cfg.get("ignored_roles", [])[:10]
            role_sel = discord.ui.RoleSelect(default_values=[discord.Object(id=r, type=discord.Role) for r in ids], **role_kwargs) if ids else discord.ui.RoleSelect(**role_kwargs)
        except (TypeError, ValueError):
            role_sel = discord.ui.RoleSelect(**role_kwargs)
        role_sel.callback = self.roles_cb
        self.add_item(role_sel)

        self.toggle_spam.label = f"Anti-Spam: {'ON' if cfg['spam_enabled'] else 'OFF'}"
        self.toggle_spam.style = discord.ButtonStyle.success if cfg["spam_enabled"] else discord.ButtonStyle.secondary
        self.toggle_bad.label = f"Bad Words: {'ON' if cfg['badwords_enabled'] else 'OFF'}"
        self.toggle_bad.style = discord.ButtonStyle.success if cfg["badwords_enabled"] else discord.ButtonStyle.secondary
        self.clear_ch.disabled = not cfg.get("spambot_channel_id")
        self.deploy_warning.disabled = not cfg.get("spambot_channel_id")
        self.deploy_warning.label = "Update Warning" if cfg.get("spambot_warning_message_id") else "Deploy Warning"

    @staticmethod
    async def refresh(interaction: discord.Interaction):
        cfg = await get_automod_config(interaction.guild.id)
        view = AutomodConfigView(interaction.user, cfg)
        embed = build_automod_embed(interaction.guild, cfg)
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=embed, view=view)
        else:
            await interaction.response.edit_message(embed=embed, view=view)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user != self.author:
            await interaction.response.send_message("❌ You are not allowed to use these controls.", ephemeral=True)
            return False
        return True

    async def channel_cb(self, interaction: discord.Interaction):
        await save_automod_config(interaction.guild.id, spambot_channel_id=int(interaction.data["values"][0]),
                                  spambot_warning_message_id=None)   # the old notice belongs to the old channel
        await self.refresh(interaction)

    async def action_cb(self, interaction: discord.Interaction):
        await save_automod_config(interaction.guild.id, spambot_action=interaction.data["values"][0])
        cfg = await get_automod_config(interaction.guild.id)
        await deploy_spambot_warning(interaction.guild, cfg, only_update=True)   # keep the posted notice in sync
        await self.refresh(interaction)

    async def roles_cb(self, interaction: discord.Interaction):
        await save_automod_config(interaction.guild.id, ignored_roles=[int(v) for v in interaction.data["values"]])
        await self.refresh(interaction)

    @discord.ui.button(label="Anti-Spam", row=3)
    async def toggle_spam(self, interaction: discord.Interaction, button: discord.ui.Button):
        await save_automod_config(interaction.guild.id, spam_enabled=not self.cfg["spam_enabled"])
        await self.refresh(interaction)

    @discord.ui.button(label="Spam Limits", style=discord.ButtonStyle.primary, emoji="⏱️", row=3)
    async def spam_limits(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SpamLimitModal(self.cfg))

    @discord.ui.button(label="Bad Words", row=3)
    async def toggle_bad(self, interaction: discord.Interaction, button: discord.ui.Button):
        await save_automod_config(interaction.guild.id, badwords_enabled=not self.cfg["badwords_enabled"])
        await self.refresh(interaction)

    @discord.ui.button(label="Custom Words", style=discord.ButtonStyle.primary, emoji="✏️", row=3)
    async def custom_words(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(BadWordsModal(self.cfg))

    @discord.ui.button(label="Deploy Warning", style=discord.ButtonStyle.success, emoji="🚀", row=4)
    async def deploy_warning(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = await get_automod_config(interaction.guild.id)
        channel = interaction.guild.get_channel(cfg.get("spambot_channel_id") or 0)
        if not isinstance(channel, discord.TextChannel):
            return await interaction.response.send_message("❌ Pick the **spam-bot channel** first.", ephemeral=True)
        try:
            msg, verb = await deploy_spambot_warning(interaction.guild, cfg)
        except discord.Forbidden:
            return await interaction.response.send_message(f"❌ I can't send messages in {channel.mention}.", ephemeral=True)
        except discord.HTTPException as e:
            return await interaction.response.send_message(f"❌ Couldn't post the warning: `{e.text}`", ephemeral=True)
        await interaction.response.defer()
        await interaction.followup.send(f"✅ Warning {verb} in {channel.mention} — [jump to it]({msg.jump_url})", ephemeral=True)
        await self.refresh(interaction)

    @discord.ui.button(label="Clear Spam-Bot Channel", style=discord.ButtonStyle.danger, emoji="🗑️", row=4)
    async def clear_ch(self, interaction: discord.Interaction, button: discord.ui.Button):
        await save_automod_config(interaction.guild.id, spambot_channel_id=None, spambot_warning_message_id=None)
        await self.refresh(interaction)


# ------------------ SERVER CONFIG: mute role + warn punishments ------------------ #

DEFAULT_COUNT_FORMAT = "Members: {count}"


def format_count_name(fmt: str, count: int) -> str:
    return (fmt or DEFAULT_COUNT_FORMAT).replace("{count}", str(count))[:100]


class CountFormatModal(discord.ui.Modal, title="Member Counter Name"):
    def __init__(self, parent: "ServerConfigView", current: str):
        super().__init__(timeout=600.0)
        self.parent = parent
        self.fmt = discord.ui.TextInput(label="Channel name ({count} = member number)", default=current,
                                        placeholder="Members: {count}", max_length=90)
        self.add_item(self.fmt)

    async def on_submit(self, interaction: discord.Interaction):
        value = self.fmt.value.strip()
        if "{count}" not in value:
            return await interaction.response.send_message("❌ The name must contain `{count}`, e.g. `Members: {count}`.", ephemeral=True)
        await safe_update_server_data(interaction.guild, "member_count_format", value)
        cog = interaction.client.get_cog("Members")
        if cog:
            cog.schedule_count_update(interaction.guild, force=True)
        await self.parent.refresh(interaction)


WARN_ACTIONS = {"mute": ("🔇", "Mute"), "timeout": ("⏳", "Timeout"), "kick": ("👢", "Kick"), "ban": ("🔨", "Ban")}
MAX_USER_WARNS = 10
MAX_WARN_RULES = 10
MUTE_OVERWRITE = discord.PermissionOverwrite(send_messages=False, add_reactions=False, connect=True, speak=False)


def fmt_duration(seconds: int | None) -> str:
    if not seconds:
        return "permanent"
    parts = []
    for name, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= size:
            parts.append(f"{seconds // size}{name}")
            seconds %= size
    return "".join(parts)


def describe_rule(rule: dict) -> str:
    emoji, name = WARN_ACTIONS.get(rule["action"], ("⚖️", rule["action"].title()))
    dur = ""
    if rule["action"] in ("mute", "timeout"):
        dur = f" for **{fmt_duration(rule['duration'])}**" if rule.get("duration") else " (**permanent**)"
    return f"**{rule['warns']}** warns → {emoji} {name}{dur}"


def get_warn_rules(data: dict) -> list:
    return sorted(data.get("warn_rules", []), key=lambda r: r["warns"])


def get_mute_role(guild: discord.Guild, data: dict) -> discord.Role | None:
    role_id = data.get("mute_role_id")
    return guild.get_role(role_id) if role_id else None


async def apply_mute_overwrites(guild: discord.Guild, role: discord.Role) -> int:
    """Denies send messages / reactions / speaking for the mute role everywhere. Returns how many places."""
    count = 0
    for category in guild.categories:
        await category.set_permissions(role, overwrite=MUTE_OVERWRITE)
        count += 1
    for channel in guild.channels:
        if channel.category is None and not isinstance(channel, discord.CategoryChannel):
            await channel.set_permissions(role, overwrite=MUTE_OVERWRITE)
            count += 1
    return count


async def remove_mute_overwrites(guild: discord.Guild, role: discord.Role) -> int:
    removed = 0
    for channel in list(guild.channels):
        if role in channel.overwrites:
            await channel.set_permissions(role, overwrite=None)
            removed += 1
    return removed


def format_boost_text(template: str, member: discord.abc.User, guild: discord.Guild) -> str:
    return (template.replace("{user}", member.name)
                    .replace("{username}", member.name)
                    .replace("{mention}", member.mention)
                    .replace("{server}", guild.name)
                    .replace("{boosts}", str(guild.premium_subscription_count or 0))
                    .replace("{tier}", str(guild.premium_tier)))


def build_boost_embed(member: discord.abc.User, guild: discord.Guild, data: dict) -> discord.Embed:
    """The thank-you posted when somebody boosts (also used by the preview)."""
    template = data.get("boost_message") or DEFAULT_BOOST_MESSAGE
    embed = discord.Embed(title="🚀 New Server Boost!", description=format_boost_text(template, member, guild)[:4000],
                          color=BOOST_PINK, timestamp=discord.utils.utcnow())
    embed.set_thumbnail(url=member.display_avatar.url)
    return embed


def build_serverconfig_embed(guild: discord.Guild, data: dict) -> discord.Embed:
    role = get_mute_role(guild, data)
    if role:
        mute = ui.section(
            "🔇 Mute Role",
            ui.line("Role", role.mention),
            ui.line("Locks", "❌ Send Messages · ❌ Add Reactions · ❌ Speak"),
            ui.line("Where", "every category and every channel outside a category"),
            ui.line("Still allowed", "👁️ View Channels · 🔊 Connect (can listen)"),
        )
    elif data.get("mute_role_id"):
        mute = ui.section("🔇 Mute Role", "⚠️ The saved mute role no longer exists — pick a new one below.")
    else:
        mute = ui.section("🔇 Mute Role", "*Not set — pick a role below. It is locked in every channel automatically.*")

    rules = get_warn_rules(data)
    if rules:
        rows = [f"▸ {describe_rule(r)}" for r in rules]
        uses_mute = any(r["action"] == "mute" for r in rules)
        if uses_mute and not role:
            rows.append("⚠️ A rule uses **Mute** but no mute role is set.")
    else:
        rows = ["*No rules — warnings only get saved.*"]
    warns = ui.section("⚠️ Warn Punishments", *rows,
                       "*The punishment runs automatically when a member reaches that many warnings.*")

    # member counter voice channel
    counter_ch = guild.get_channel(data.get("member_count_channel_id") or 0)
    fmt = data.get("member_count_format") or DEFAULT_COUNT_FORMAT
    if counter_ch:
        counter = ui.section(
            "👥 Member Counter",
            ui.line("Voice channel", counter_ch.mention),
            ui.line("Name format", f"`{fmt}`"),
            ui.line("Preview", f"`{format_count_name(fmt, guild.member_count)}`"),
            "*Updates when a member joins or leaves (Discord limits channel renames, so it can lag a little).*")
    elif data.get("member_count_channel_id"):
        counter = ui.section("👥 Member Counter", "⚠️ The saved voice channel no longer exists — pick a new one below.")
    else:
        counter = ui.section("👥 Member Counter", "*Not set — pick a voice channel below and I will rename it to the member count.*")

    # booster role
    boost_role = guild.get_role(data.get("boost_role_id") or 0)
    if boost_role:
        boost = ui.section("🚀 Booster Role", ui.line("Role", boost_role.mention),
                           "*Given to a member automatically when they boost the server and removed again after 1 month.*")
    elif data.get("boost_role_id"):
        boost = ui.section("🚀 Booster Role", "⚠️ The saved booster role no longer exists — pick a new one below.")
    else:
        boost = ui.section("🚀 Booster Role", "*Not set — pick a role below. It is given to members when they boost the server (removed after 1 month).*")

    # booster message
    boost_ch = guild.get_channel(data.get("boost_message_channel_id") or 0)
    if boost_ch:
        boost_msg = ui.section("💜 Booster Message", ui.line("Channel", boost_ch.mention), ui.line("Message", ""),
                               f"```\n{ui.clip(data.get('boost_message') or DEFAULT_BOOST_MESSAGE, 300)}\n```")
    elif data.get("boost_message_channel_id"):
        boost_msg = ui.section("💜 Booster Message", "⚠️ The saved channel no longer exists — set a new one with **Booster Message**.")
    else:
        boost_msg = ui.section("💜 Booster Message", "*Not set — press **Booster Message** to pick a channel. A thank-you is posted there when someone boosts.*")

    # member role (used by the lock / hide commands)
    member_role = guild.get_role(data.get("member_role_id") or 0)
    if member_role:
        member = ui.section("👤 Member Role", ui.line("Role", member_role.mention),
                            "*Lock / hide commands (channel & category) change THIS role's permissions "
                            "(send messages, see channel, connect) instead of @everyone.*")
    elif data.get("member_role_id"):
        member = ui.section("👤 Member Role", "⚠️ The saved member role no longer exists — pick a new one below.")
    else:
        member = ui.section("👤 Member Role", "*Not set — lock / hide commands use @everyone. Pick the role your members have.*")

    return ui.embed(f"⚙️ Server Configuration — {guild.name}", mute, warns, counter, boost, boost_msg, member,
                    color=DARK_BLUE, footer="Everything saves instantly")


class WarnRuleModal(discord.ui.Modal, title="Add Warn Punishment"):
    def __init__(self, parent: "ServerConfigView"):
        super().__init__(timeout=600.0)
        self.parent = parent
        self.count = discord.ui.TextInput(label=f"Number of warnings (1-{MAX_USER_WARNS})", placeholder="e.g. 3", max_length=2)
        self.action = discord.ui.TextInput(label="Action (mute / timeout / kick / ban)", placeholder="timeout", max_length=7)
        self.duration = discord.ui.TextInput(label="Duration (mute / timeout only)", placeholder="e.g. 1d, 2h, 30m — empty = permanent mute",
                                             required=False, max_length=20)
        for item in (self.count, self.action, self.duration):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        async def fail(msg):
            await interaction.response.send_message(f"❌ {msg}", ephemeral=True)

        if not self.count.value.strip().isdigit() or not 1 <= int(self.count.value) <= MAX_USER_WARNS:
            return await fail(f"The number of warnings must be between **1** and **{MAX_USER_WARNS}**.")
        warns = int(self.count.value)
        action = self.action.value.strip().lower()
        if action not in WARN_ACTIONS:
            return await fail("Action must be `mute`, `timeout`, `kick` or `ban`.")

        seconds = None
        if action in ("mute", "timeout"):
            if self.duration.value.strip():
                seconds = parse_time(self.duration.value)
                if not seconds:
                    return await fail("Invalid duration! Use e.g. `30m`, `2h`, `1d`.")
            elif action == "timeout":
                return await fail("A timeout needs a duration (e.g. `1d`).")
            if action == "timeout" and seconds > 2419200:
                return await fail("A timeout cannot be longer than **28 days**.")

        data = await load_server_data(str(interaction.guild.id))
        rules = [r for r in data.get("warn_rules", []) if r["warns"] != warns]   # one rule per warn count
        if len(rules) >= MAX_WARN_RULES:
            return await fail(f"You can have at most {MAX_WARN_RULES} rules.")
        rules.append({"warns": warns, "action": action, "duration": seconds})
        await safe_update_server_data(interaction.guild, "warn_rules", rules)
        await self.parent.refresh(interaction)


class BoostMessageModal(discord.ui.Modal, title="Edit Booster Message"):
    def __init__(self, parent: "BoostMessageView"):
        super().__init__(timeout=600.0)
        self.parent = parent
        self.text = discord.ui.TextInput(
            label="Message (blank = default)", style=discord.TextStyle.paragraph, required=False, max_length=1500,
            default=(parent.data.get("boost_message") or DEFAULT_BOOST_MESSAGE)[:1500],
            placeholder="Thanks {mention} for boosting {server}! We have {boosts} boosts.")
        self.add_item(self.text)

    async def on_submit(self, interaction: discord.Interaction):
        value = self.text.value.strip() or None
        await safe_update_server_data(interaction.guild, "boost_message", value)
        await self.parent.redraw(interaction)


class BoostMessageView(discord.ui.View):
    """Ephemeral panel opened by the "Booster Message" button of /serverconfig."""

    def __init__(self, author: discord.Member, panel_message: discord.Message, data: dict):
        super().__init__(timeout=600.0)
        self.author, self.panel_message, self.data = author, panel_message, data
        kwargs = dict(channel_types=[discord.ChannelType.text, discord.ChannelType.news], min_values=0, max_values=1, row=0,
                      placeholder="📢 Channel for the booster message (deselect to turn off)")
        cid = data.get("boost_message_channel_id")
        try:
            sel = discord.ui.ChannelSelect(default_values=[discord.Object(id=cid, type=discord.TextChannel)], **kwargs) if cid else discord.ui.ChannelSelect(**kwargs)
        except (TypeError, ValueError):
            sel = discord.ui.ChannelSelect(**kwargs)
        sel.callback = self.channel_picked
        self.add_item(sel)
        self.edit_btn.disabled = False
        self.preview_btn.disabled = not cid

    def embed(self, guild: discord.Guild) -> discord.Embed:
        cid = self.data.get("boost_message_channel_id")
        text = self.data.get("boost_message") or DEFAULT_BOOST_MESSAGE
        return ui.embed(
            "💜 Booster Message",
            ui.line("Channel", f"<#{cid}>" if cid else "*Off — pick a channel below*"),
            ui.line("Message", "`Custom`" if self.data.get("boost_message") else "`Default`"),
            f"```\n{ui.clip(text, 700)}\n```",
            "*Placeholders:* `{mention}` `{user}` `{server}` `{boosts}` `{tier}`",
            color=BOOST_PINK, footer="Everything saves instantly")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user != self.author:
            await interaction.response.send_message("❌ You are not allowed to use these controls.", ephemeral=True)
            return False
        return True

    async def _refresh_main_panel(self, guild: discord.Guild):
        data = await load_server_data(str(guild.id))
        self.data = data
        try:
            await self.panel_message.edit(embed=build_serverconfig_embed(guild, data), view=ServerConfigView(self.author, data))
        except discord.HTTPException:
            pass

    async def redraw(self, interaction: discord.Interaction):
        await self._refresh_main_panel(interaction.guild)
        view = BoostMessageView(self.author, self.panel_message, self.data)
        embed = view.embed(interaction.guild)
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=embed, view=view)
        else:
            await interaction.response.edit_message(embed=embed, view=view)

    async def channel_picked(self, interaction: discord.Interaction):
        values = interaction.data.get("values") or []
        if not values:
            await safe_update_server_data(interaction.guild, "boost_message_channel_id", None)
            return await self.redraw(interaction)
        channel = interaction.guild.get_channel(int(values[0]))
        if channel is None or not channel.permissions_for(interaction.guild.me).send_messages:
            return await interaction.response.send_message("❌ I can't send messages in that channel. Give me **Send Messages** there first.", ephemeral=True)
        await safe_update_server_data(interaction.guild, "boost_message_channel_id", channel.id)
        await self.redraw(interaction)

    @discord.ui.button(label="Edit Message", style=discord.ButtonStyle.primary, emoji="✏️", row=1)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(BoostMessageModal(self))

    @discord.ui.button(label="Preview", style=discord.ButtonStyle.secondary, emoji="👁️", row=1)
    async def preview_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        cid = self.data.get("boost_message_channel_id")
        await interaction.response.send_message(
            embeds=[discord.Embed(description=f"Posted in <#{cid}> when someone boosts. *Preview only — nothing was sent.*", color=DARK_BLUE),
                    build_boost_embed(interaction.user, interaction.guild, self.data)],
            ephemeral=True)

    @discord.ui.button(label="Reset Message", style=discord.ButtonStyle.secondary, emoji="🔄", row=1)
    async def reset_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_update_server_data(interaction.guild, "boost_message", None)
        await self.redraw(interaction)


class MemberRolePickView(discord.ui.View):
    """Ephemeral role picker opened by the "Member Role" button of /serverconfig."""

    def __init__(self, author: discord.Member, panel_message: discord.Message, current_id: int | None):
        super().__init__(timeout=600.0)
        self.author, self.panel_message = author, panel_message
        kwargs = dict(placeholder="👤 Member role (lock / hide commands use it)", min_values=0, max_values=1)
        try:
            sel = discord.ui.RoleSelect(default_values=[discord.Object(id=current_id, type=discord.Role)], **kwargs) if current_id else discord.ui.RoleSelect(**kwargs)
        except (TypeError, ValueError):
            sel = discord.ui.RoleSelect(**kwargs)
        sel.callback = self.picked
        self.add_item(sel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user != self.author:
            await interaction.response.send_message("❌ You are not allowed to use these controls.", ephemeral=True)
            return False
        return True

    async def picked(self, interaction: discord.Interaction):
        values = interaction.data.get("values") or []
        guild = interaction.guild
        if values:
            role = guild.get_role(int(values[0]))
            if role is None or role.managed:
                return await interaction.response.send_message("❌ Pick a normal role (not a bot/integration role).", ephemeral=True)
            if role.is_default():
                values = []      # picking @everyone = "no member role"
        if values:
            await safe_update_server_data(guild, "member_role_id", role.id)
            text = f"✅ Member role set to {role.mention}. Lock / hide commands now change this role's permissions."
        else:
            await safe_update_server_data(guild, "member_role_id", None)
            text = "✅ Member role cleared. Lock / hide commands use @everyone again."
        await interaction.response.edit_message(embed=discord.Embed(description=text, color=SUCCESS), view=None)
        self.stop()
        data = await load_server_data(str(guild.id))
        try:
            await self.panel_message.edit(embed=build_serverconfig_embed(guild, data), view=ServerConfigView(self.author, data))
        except discord.HTTPException:
            pass


class ServerConfigView(discord.ui.View):
    def __init__(self, author: discord.Member, data: dict):
        super().__init__(timeout=600.0)
        self.author = author
        self.data = data
        rules = get_warn_rules(data)

        role_kwargs = dict(placeholder="🔇 Mute role (locked in every channel) — deselect to clear", min_values=0, max_values=1, row=0)
        try:
            rid = data.get("mute_role_id")
            role_sel = discord.ui.RoleSelect(default_values=[discord.Object(id=rid, type=discord.Role)], **role_kwargs) if rid else discord.ui.RoleSelect(**role_kwargs)
        except (TypeError, ValueError):
            role_sel = discord.ui.RoleSelect(**role_kwargs)
        role_sel.callback = self.mute_role_cb
        self.add_item(role_sel)

        if rules:
            rm = discord.ui.Select(
                placeholder="🗑️ Remove a warn punishment",
                options=[discord.SelectOption(label=f"{r['warns']} warns → {WARN_ACTIONS[r['action']][1]}"
                                                    + (f" ({fmt_duration(r.get('duration'))})" if r["action"] in ("mute", "timeout") else ""),
                                              value=str(r["warns"]), emoji=WARN_ACTIONS[r["action"]][0])
                         for r in rules],
                row=1)
            rm.callback = self.remove_rule_cb
            self.add_item(rm)

        vc_kwargs = dict(channel_types=[discord.ChannelType.voice], placeholder="👥 Voice channel to show the member count",
                         min_values=0, max_values=1, row=3)
        try:
            cid = data.get("member_count_channel_id")
            vc_sel = discord.ui.ChannelSelect(default_values=[discord.Object(id=cid, type=discord.VoiceChannel)], **vc_kwargs) if cid else discord.ui.ChannelSelect(**vc_kwargs)
        except (TypeError, ValueError):
            vc_sel = discord.ui.ChannelSelect(**vc_kwargs)
        vc_sel.callback = self.counter_channel_cb
        self.add_item(vc_sel)

        boost_kwargs = dict(placeholder="🚀 Role given to members who boost the server", min_values=0, max_values=1, row=4)
        try:
            bid = data.get("boost_role_id")
            boost_sel = discord.ui.RoleSelect(default_values=[discord.Object(id=bid, type=discord.Role)], **boost_kwargs) if bid else discord.ui.RoleSelect(**boost_kwargs)
        except (TypeError, ValueError):
            boost_sel = discord.ui.RoleSelect(**boost_kwargs)
        boost_sel.callback = self.boost_role_cb
        self.add_item(boost_sel)

        self.count_format.disabled = not data.get("member_count_channel_id")
        self.clear_rules.disabled = not rules
        self.add_rule.disabled = len(rules) >= MAX_WARN_RULES

    async def refresh(self, interaction: discord.Interaction):
        data = await load_server_data(str(interaction.guild.id))
        view = ServerConfigView(interaction.user, data)
        embed = build_serverconfig_embed(interaction.guild, data)
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=embed, view=view)
        else:
            await interaction.response.edit_message(embed=embed, view=view)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user != self.author:
            await interaction.response.send_message("❌ You are not allowed to use these controls.", ephemeral=True)
            return False
        return True

    async def clear_mute_role(self, interaction: discord.Interaction):
        await interaction.response.defer()
        role = get_mute_role(interaction.guild, self.data)
        if role:
            try:
                await remove_mute_overwrites(interaction.guild, role)
            except discord.Forbidden:
                return await interaction.followup.send("❌ I couldn't remove the role's channel overrides (missing permissions).", ephemeral=True)
        await safe_update_server_data(interaction.guild, "mute_role_id", None)
        await safe_update_server_data(interaction.guild, "mute_role_name", None)
        await self.refresh(interaction)

    async def mute_role_cb(self, interaction: discord.Interaction):
        values = interaction.data.get("values") or []
        if not values:           # deselected -> clear the mute role
            return await self.clear_mute_role(interaction)
        role = interaction.guild.get_role(int(values[0]))
        if role is None or role.is_default() or role.managed:
            return await interaction.response.send_message("❌ Pick a normal role (not @everyone or a bot/integration role).", ephemeral=True)
        if role >= interaction.guild.me.top_role:
            return await interaction.response.send_message("❌ That role is higher than (or equal to) my top role, so I couldn't give it to anyone.", ephemeral=True)

        await interaction.response.defer()   # applying the overwrites can take a while
        old = get_mute_role(interaction.guild, self.data)
        try:
            if old and old != role:
                await remove_mute_overwrites(interaction.guild, old)
            await apply_mute_overwrites(interaction.guild, role)
        except discord.Forbidden:
            return await interaction.followup.send("❌ I need **Manage Channels** / **Manage Roles** to set this up.", ephemeral=True)
        await safe_update_server_data(interaction.guild, "mute_role_id", role.id)
        await safe_update_server_data(interaction.guild, "mute_role_name", role.name)
        await self.refresh(interaction)

    async def remove_rule_cb(self, interaction: discord.Interaction):
        warns = int(interaction.data["values"][0])
        data = await load_server_data(str(interaction.guild.id))
        rules = [r for r in data.get("warn_rules", []) if r["warns"] != warns]
        await safe_update_server_data(interaction.guild, "warn_rules", rules or None)
        await self.refresh(interaction)

    async def counter_channel_cb(self, interaction: discord.Interaction):
        values = interaction.data.get("values") or []
        if not values:     # deselected -> clear
            await safe_update_server_data(interaction.guild, "member_count_channel_id", None)
            return await self.refresh(interaction)
        channel = interaction.guild.get_channel(int(values[0]))
        if not isinstance(channel, discord.VoiceChannel):
            return await interaction.response.send_message("❌ Pick a normal **voice channel**.", ephemeral=True)
        if not channel.permissions_for(interaction.guild.me).manage_channels:
            return await interaction.response.send_message(f"❌ I need **Manage Channels** in {channel.mention} to rename it.", ephemeral=True)
        await safe_update_server_data(interaction.guild, "member_count_channel_id", channel.id)
        cog = interaction.client.get_cog("Members")
        if cog:
            cog.schedule_count_update(interaction.guild, force=True)
        await self.refresh(interaction)

    async def boost_role_cb(self, interaction: discord.Interaction):
        values = interaction.data.get("values") or []
        if not values:
            await safe_update_server_data(interaction.guild, "boost_role_id", None)
            return await self.refresh(interaction)
        role = interaction.guild.get_role(int(values[0]))
        if role is None or role.is_default() or role.managed:
            return await interaction.response.send_message("❌ Pick a normal role (not @everyone or a bot/integration role).", ephemeral=True)
        if role >= interaction.guild.me.top_role:
            return await interaction.response.send_message("❌ That role is higher than (or equal to) my top role, so I couldn't give it to anyone.", ephemeral=True)
        await safe_update_server_data(interaction.guild, "boost_role_id", role.id)
        await self.refresh(interaction)

    @discord.ui.button(label="Counter Name", style=discord.ButtonStyle.secondary, emoji="✏️", row=2)
    async def count_format(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(CountFormatModal(self, self.data.get("member_count_format") or DEFAULT_COUNT_FORMAT))

    @discord.ui.button(label="Member Role", style=discord.ButtonStyle.secondary, emoji="👤", row=2)
    async def member_role_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        data = await load_server_data(str(interaction.guild.id))
        await interaction.response.send_message(
            embed=discord.Embed(
                title="👤 Member Role",
                description="Pick the role your members have. Lock / hide commands (channel & category) will change "
                            "**this role's** permissions instead of @everyone.\nDeselect it to go back to @everyone.",
                color=DARK_BLUE),
            view=MemberRolePickView(self.author, interaction.message, data.get("member_role_id")),
            ephemeral=True)

    @discord.ui.button(label="Add Warn Punishment", style=discord.ButtonStyle.primary, emoji="➕", row=2)
    async def add_rule(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(WarnRuleModal(self))

    @discord.ui.button(label="Clear Warn Punishments", style=discord.ButtonStyle.danger, emoji="🗑️", row=2)
    async def clear_rules(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_update_server_data(interaction.guild, "warn_rules", None)
        await self.refresh(interaction)

    @discord.ui.button(label="Booster Message", style=discord.ButtonStyle.primary, emoji="💜", row=2)
    async def boost_message_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        data = await load_server_data(str(interaction.guild.id))
        view = BoostMessageView(self.author, interaction.message, data)
        await interaction.response.send_message(embed=view.embed(interaction.guild), view=view, ephemeral=True)


async def run_warn_punishment(guild: discord.Guild, member: discord.Member, rule: dict, data: dict, total_warns: int) -> str:
    """Applies a warn rule to `member`. Returns one line describing what happened (or why it failed)."""
    action, seconds = rule["action"], rule.get("duration")
    reason = f"Automatic: reached {total_warns} warnings"
    emoji, name = WARN_ACTIONS[action]
    try:
        if action == "timeout":
            await member.timeout(discord.utils.utcnow() + timedelta(seconds=seconds), reason=reason)
        elif action == "mute":
            role = get_mute_role(guild, data)
            if not role:
                return "⚠️ Auto-mute skipped: no mute role is set (`/serverconfig`)."
            await member.add_roles(role, reason=reason)
            if seconds:
                async def unmute_later():
                    await asyncio.sleep(seconds)
                    try:
                        fresh = guild.get_member(member.id)
                        if fresh and role in fresh.roles:
                            await fresh.remove_roles(role, reason="Temporary mute duration expired.")
                    except discord.HTTPException:
                        pass
                asyncio.create_task(unmute_later())
        elif action == "kick":
            await member.kick(reason=reason)
        elif action == "ban":
            await member.ban(reason=reason)
    except discord.HTTPException as e:
        return f"⚠️ Auto-{name.lower()} failed: {e}"
    dur = f" for `{fmt_duration(seconds)}`" if action in ("mute", "timeout") else ""
    return f"{emoji} **Automatic punishment:** {name}{dur} ({total_warns} warnings)."


class Members(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.spam_tracker: dict = {}   # (guild_id, user_id) -> deque[(time, message)]
        self.spam_notice: dict = {}    # (guild_id, user_id) -> last notice time
        self._count_tasks: dict = {}   # guild_id -> pending member-counter rename task
        self._count_last: dict = {}    # guild_id -> monotonic time of the last rename
        self.boost_role_expiry.start()

    def cog_unload(self):
        self.boost_role_expiry.cancel()

    # ---- member counter voice channel ----
    COUNT_MIN_GAP = 30   # seconds between renames (Discord allows only 2 renames / 10 min per channel)

    def schedule_count_update(self, guild: discord.Guild, force: bool = False):
        task = self._count_tasks.get(guild.id)
        if task and not task.done():
            return      # a rename is already queued; it reads the member count when it runs
        self._count_tasks[guild.id] = asyncio.create_task(self._update_count(guild, force))

    async def _update_count(self, guild: discord.Guild, force: bool):
        try:
            data = await load_server_data(str(guild.id))
            if not data.get("member_count_channel_id"):
                return
            if not force:
                wait = self._count_last.get(guild.id, 0) + self.COUNT_MIN_GAP - asyncio.get_running_loop().time()
                if wait > 0:
                    await asyncio.sleep(wait)
            guild = self.bot.get_guild(guild.id) or guild
            channel = guild.get_channel(data["member_count_channel_id"])
            if not isinstance(channel, discord.VoiceChannel):
                return
            name = format_count_name(data.get("member_count_format"), guild.member_count)
            if channel.name != name:
                await channel.edit(name=name, reason="Member counter")
                self._count_last[guild.id] = asyncio.get_running_loop().time()
        except (discord.Forbidden, discord.HTTPException) as e:
            print(f"[member counter] {guild.id}: {e!r}")
        except Exception as e:
            print(f"[member counter] unexpected error: {e!r}")

    @commands.Cog.listener()
    async def on_ready(self):
        for guild in self.bot.guilds:
            self.schedule_count_update(guild)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        self.schedule_count_update(member.guild)
        config = await get_welcome_config(str(member.guild.id))
        leave_id = config.get("leave_channel_id")
        channel = member.guild.get_channel(leave_id) if leave_id else None
        if channel is not None:
            try:
                await channel.send(embed=build_leave_embed(member, member.guild))
            except (discord.Forbidden, discord.HTTPException) as e:
                print(f"[leave log] {member.guild.id}: {e!r}")

    # ---- booster role (given when a member boosts, removed again after 1 month) ----
    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if before.premium_since is not None or after.premium_since is None:
            return      # only react to "just started boosting"
        data = await load_server_data(str(after.guild.id))

        # 1) booster message
        channel = after.guild.get_channel(data.get("boost_message_channel_id") or 0)
        if channel is not None:
            try:
                await channel.send(content=after.mention, embed=build_boost_embed(after, after.guild, data),
                                   allowed_mentions=discord.AllowedMentions(users=[after]))
            except (discord.Forbidden, discord.HTTPException) as e:
                print(f"[boost message] {after.guild.id}: {e!r}")

        # 2) booster role (removed again after BOOST_ROLE_DAYS)
        role = after.guild.get_role(data.get("boost_role_id") or 0)
        if role is None:
            return
        try:
            if role not in after.roles:
                await after.add_roles(role, reason="Boosted the server")
            await boost_roles_col.update_one(
                {"_id": f"{after.guild.id}:{after.id}"},
                {"$set": {"guild_id": after.guild.id, "user_id": after.id, "role_id": role.id,
                          "expires_at": datetime.now(timezone.utc) + timedelta(days=BOOST_ROLE_DAYS)}},
                upsert=True)
        except (discord.Forbidden, discord.HTTPException) as e:
            print(f"[boost role] {after.guild.id}: {e!r}")

    @tasks.loop(minutes=10)
    async def boost_role_expiry(self):
        now = datetime.now(timezone.utc)
        async for doc in boost_roles_col.find({"expires_at": {"$lte": now}}):
            try:
                guild = self.bot.get_guild(doc["guild_id"])
                if guild is not None:
                    member = guild.get_member(doc["user_id"])
                    role = guild.get_role(doc["role_id"])
                    if member is not None and role is not None and role in member.roles:
                        await member.remove_roles(role, reason=f"Booster role expired ({BOOST_ROLE_DAYS} days)")
            except discord.HTTPException as e:
                print(f"[boost role] expiry failed {doc.get('_id')}: {e!r}")
            except Exception as e:
                print(f"[boost role] unexpected error: {e!r}")
            await boost_roles_col.delete_one({"_id": doc["_id"]})

    @boost_role_expiry.before_loop
    async def _boost_wait_ready(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        self.schedule_count_update(member.guild)
        guild_id = str(member.guild.id)
        config = await get_welcome_config(guild_id)

        role_id = config.get("autorole_id")
        if role_id:
            role = member.guild.get_role(role_id)
            if role:
                try:
                    await member.add_roles(role, reason="Auto-role on join")
                except (discord.Forbidden, discord.HTTPException):
                    pass

        ghost_channels = config.get("ghost_ping_channels", [])
        for ch_id in ghost_channels:
            g_channel = member.guild.get_channel(ch_id)
            if g_channel:
                try:
                    ping = await g_channel.send(member.mention)
                    await ping.delete()
                except (discord.Forbidden, discord.HTTPException):
                    pass

        channel_id = config.get("channel_id")
        welcome_msg = config.get("message")

        if channel_id and welcome_msg:
            channel = member.guild.get_channel(channel_id)
            if channel:
                needs_inviter = config.get("show_inviter", False) or "{inviter}" in welcome_msg
                inviter_text = await lookup_inviter_text(member.guild, member.id) if needs_inviter else "Unknown"
                embed = build_welcome_embed(member, member.guild, config, inviter_text)

                # A mention inside an embed never notifies anyone, so the member is always pinged in the
                # message content itself (even when the template also shows {mention} in the embed).
                try:
                    await channel.send(content=member.mention, embed=embed,
                                       allowed_mentions=discord.AllowedMentions(users=[member]))
                except (discord.Forbidden, discord.HTTPException):
                    pass

    @commands.hybrid_command(
        name="membercount",
        aliases=["mc"],
        description="Displays the total member count of the server."
    )
    async def membercount(self, ctx):
        if not ctx.guild:
            await ctx.send("This command can only be used in a server.")
            return
            
        guild = ctx.guild
        if not guild.chunked:
            try:
                await guild.chunk()
            except Exception:
                pass
        total = guild.member_count or len(guild.members)
        bots = sum(1 for m in guild.members if m.bot)
        humans = max(0, total - bots)

        embed = discord.Embed(
            title="📊 Server Member Count",
            description=f"**{guild.name}** has a total of **{total:,}** members.",
            color=DARK_BLUE
        )
        embed.add_field(name="👥 Members", value=f"**{humans:,}**", inline=True)
        embed.add_field(name="🤖 Bots", value=f"**{bots:,}**", inline=True)
        embed.add_field(name="📈 Total", value=f"**{total:,}**", inline=True)
        embed.set_footer(text=f"Requested by {ctx.author}", icon_url=ctx.author.display_avatar.url)
        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="joinsconfig",
        aliases=["jconfig"],
        description="Configure welcome message, ghost pings, autorole and the leave log."
    )
    @commands.has_permissions(administrator=True)
    async def joinsconfig(self, ctx):
        embed = await build_config_embed(ctx.guild, page=1)
        config = await get_welcome_config(str(ctx.guild.id))
        view = JoinsConfigView(author=ctx.author, page=1, show_inviter=config.get("show_inviter", False), config=config)
        await ctx.send(embed=embed, view=view)

    # ------------------ AUTOMOD ------------------ #

    @commands.hybrid_command(
        name="automodconfig",
        aliases=["amconfig"],
        description="Configure anti-spam, the spam-bot channel and the bad words filter."
    )
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def automodconfig(self, ctx):
        cfg = await get_automod_config(ctx.guild.id)
        await ctx.send(embed=build_automod_embed(ctx.guild, cfg), view=AutomodConfigView(ctx.author, cfg))

    async def _notice(self, channel: discord.abc.Messageable, text: str, seconds: int = 6):
        """One short message (a mention in it pings once and is not repeated anywhere), removed after a few seconds."""
        try:
            await channel.send(text, delete_after=seconds)
        except discord.HTTPException:
            pass

    async def _safe_delete(self, message: discord.Message):
        try:
            await message.delete()
        except discord.HTTPException:
            pass

    async def _delete_many(self, messages: list):
        by_channel: dict = {}
        for m in messages:
            by_channel.setdefault(m.channel, []).append(m)

        async def purge(channel, msgs):
            try:
                if len(msgs) == 1:
                    await msgs[0].delete()
                else:
                    await channel.delete_messages(msgs)
            except discord.HTTPException:
                await asyncio.gather(*(self._safe_delete(m) for m in msgs))

        await asyncio.gather(*(purge(c, m) for c, m in by_channel.items()))

    async def _punish_spambot(self, message: discord.Message, action: str):
        member, guild = message.author, message.guild
        reason = "Typed in the spam-bot channel (AutoMod)"
        delete_task = asyncio.create_task(self._safe_delete(message))     # delete immediately, don't wait for the rest

        if member == guild.owner or member.top_role >= guild.me.top_role:
            await delete_task
            return await self._notice(message.channel, f"⚠️ {member.mention} typed here, but I can't punish someone with a role equal to or higher than mine.")

        if action == "warn":
            warns = await load_warns(str(guild.id), str(member.id))
            if len(warns) >= MAX_USER_WARNS:
                await delete_task
                return await self._notice(
                    message.channel,
                    f"⚠️ {member.mention} already has **{len(warns)}** warnings (maximum of {MAX_USER_WARNS} reached)!",
                    10,
                )
            warns.append({"reason": reason, "moderator": str(guild.me), "timestamp": int(datetime.now(timezone.utc).timestamp())})

            async def dm_warn():
                try:
                    await member.send(embed=discord.Embed(title=f"⚠️ You were warned in {guild.name}", description=reason, color=discord.Color.gold()))
                except discord.HTTPException:
                    pass

            await asyncio.gather(
                delete_task,
                save_user_warns(str(guild.id), str(member.id), str(member), warns),
                dm_warn(),
                self._notice(message.channel, f"⚠️ {member.mention} was warned for typing in the spam-bot channel.", 10),
            )
            return

        verb = "kicked from" if action == "kick" else "banned from"
        try:
            await member.send(embed=discord.Embed(title=f"You were {verb} {guild.name}", description=reason, color=discord.Color.red()))
        except discord.HTTPException:
            pass
        try:
            if action == "kick":
                await guild.kick(member, reason=reason)
            else:
                await guild.ban(member, reason=reason, delete_message_seconds=3600)
        except discord.HTTPException as e:
            await delete_task
            return await self._notice(message.channel, f"❌ Couldn't {action} {member.mention}: {e.text}")
        await delete_task
        await self._notice(message.channel, f"🔨 **{member}** was {verb} the server for typing in the spam-bot channel.", 10)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild or not isinstance(message.author, discord.Member):
            return
        member = message.author
        cfg = await get_automod_config(message.guild.id)

        # cheapest checks first: nothing enabled -> leave immediately
        if not (cfg.get("spambot_channel_id") or cfg["badwords_enabled"] or cfg["spam_enabled"]):
            return
        if member.guild_permissions.administrator or any(r.id in cfg["ignored_roles"] for r in member.roles):
            return

        # 1) spam-bot (honeypot) channel
        if cfg.get("spambot_channel_id") and message.channel.id == cfg["spambot_channel_id"]:
            return await self._punish_spambot(message, cfg["spambot_action"])

        # 2) bad words: delete and answer at the same time (the reply doesn't wait for the delete)
        if cfg["badwords_enabled"] and message.content and find_bad_word(message.content, cfg["badwords_custom"]):
            return await asyncio.gather(
                self._safe_delete(message),
                self._notice(message.channel, f"🚫 {member.mention}, watch your language!"),
            )

        # 3) anti-spam: N messages within S seconds
        if cfg["spam_enabled"]:
            key = (message.guild.id, member.id)
            now = time.monotonic()
            window = self.spam_tracker.setdefault(key, deque())
            window.append((now, message))
            while window and now - window[0][0] > cfg["spam_seconds"]:
                window.popleft()
            if len(window) >= cfg["spam_messages"]:
                spam = [m for _, m in window]
                window.clear()
                tasks = [self._delete_many(spam)]
                if now - self.spam_notice.get(key, 0) > 5:
                    self.spam_notice[key] = now
                    tasks.append(self._notice(message.channel, f"⚠️ {member.mention}, you are sending messages too quickly!"))
                await asyncio.gather(*tasks)

    @commands.hybrid_command(name="kick", description="Kick a member from the server and send them a DM.")
    @app_commands.describe(member="Member to kick", reason="Reason for kicking")
    @commands.has_permissions(kick_members=True)
    async def kick(self, ctx, member: discord.Member, *, reason: str = "No reason provided."):
        if member == ctx.author:
            await ctx.send(embed=discord.Embed(description="❌ You cannot kick yourself.", color=discord.Color.red()))
            return

        if member.top_role >= ctx.author.top_role and ctx.author != ctx.guild.owner:
            await ctx.send(embed=discord.Embed(description="❌ You cannot kick someone with an equal or higher role than yours.", color=discord.Color.red()))
            return

        if member.top_role >= ctx.guild.me.top_role:
            await ctx.send(embed=discord.Embed(description="❌ I cannot kick someone with an equal or higher role than mine.", color=discord.Color.red()))
            return

        dm_sent = True
        try:
            dm_embed = discord.Embed(
                title=f" You have been kicked from {ctx.guild.name}",
                color=discord.Color.red(),
                timestamp=datetime.now(timezone.utc)
            )
            dm_embed.add_field(name="Reason", value=reason, inline=False)
            await member.send(embed=dm_embed)
        except Exception:
            dm_sent = False

        await member.kick(reason=reason)

        desc = f"👢 Kicked **{member.mention}** (`{member.id}`).\n**Reason:** {reason}"
        if not dm_sent:
            desc += "\n*(Failed to send DM to the user)*"

        await ctx.send(embed=discord.Embed(description=desc, color=discord.Color.green()))

    @commands.hybrid_command(name="ban", description="Ban a member from the server and send them a DM.")
    @app_commands.describe(member="Member to ban", reason="Reason for banning")
    @commands.has_permissions(ban_members=True)
    async def ban(self, ctx, member: discord.Member, *, reason: str = "No reason provided."):
        if member == ctx.author:
            await ctx.send(embed=discord.Embed(description="❌ You cannot ban yourself.", color=discord.Color.red()))
            return

        if member.top_role >= ctx.author.top_role and ctx.author != ctx.guild.owner:
            await ctx.send(embed=discord.Embed(description="❌ You cannot ban someone with an equal or higher role than yours.", color=discord.Color.red()))
            return

        if member.top_role >= ctx.guild.me.top_role:
            await ctx.send(embed=discord.Embed(description="❌ I cannot ban someone with an equal or higher role than mine.", color=discord.Color.red()))
            return

        confirm_embed = discord.Embed(
            title="⚠️ Confirm Ban",
            description=f"Are you sure you want to ban **{member.mention}** (`{member.id}`)?\n**Reason:** {reason}",
            color=discord.Color.gold()
        )
        view = ConfirmBanView(author=ctx.author)
        confirm_msg = await ctx.send(embed=confirm_embed, view=view)

        await view.wait()

        if view.value is None:
            await confirm_msg.edit(
                embed=discord.Embed(description="⏱️ Ban request timed out.", color=discord.Color.red()),
                view=None
            )
            return

        if not view.value:
            await confirm_msg.edit(
                embed=discord.Embed(description="❌ Ban action cancelled.", color=discord.Color.red()),
                view=None
            )
            return

        dm_sent = True
        try:
            dm_embed = discord.Embed(
                title=f"⛔ You have been banned from {ctx.guild.name}",
                color=discord.Color.red(),
                timestamp=datetime.now(timezone.utc)
            )
            dm_embed.add_field(name="Reason", value=reason, inline=False)
            await member.send(embed=dm_embed)
        except Exception:
            dm_sent = False

        await member.ban(reason=reason)

        desc = f"🔨 Banned **{member.mention}** (`{member.id}`).\n**Reason:** {reason}"
        if not dm_sent:
            desc += "\n*(Failed to send DM to the user)*"

        await confirm_msg.edit(embed=discord.Embed(description=desc, color=discord.Color.green()), view=None)

    @commands.hybrid_command(name="nickname", aliases=["nick"], description="Change a member's nickname.")
    @app_commands.describe(member="Member to change nickname for", nickname="New nickname")
    @commands.has_permissions(manage_nicknames=True)
    async def nickname(self, ctx, member: discord.Member, *, nickname: str):
        old_nick = member.display_name
        await member.edit(nick=nickname)
        await ctx.send(embed=discord.Embed(
            description=f"✏️ Changed nickname for **{member.mention}** from `{old_nick}` to `{nickname}`.",
            color=discord.Color.green()
        ))

    @commands.hybrid_command(name="nicknamereset", aliases=["nickreset"], description="Reset a member's nickname back to default.")
    @app_commands.describe(member="Member to reset nickname for")
    @commands.has_permissions(manage_nicknames=True)
    async def nicknamereset(self, ctx, member: discord.Member):
        await member.edit(nick=None)
        await ctx.send(embed=discord.Embed(
            description=f"🔄 Reset nickname for **{member.mention}**.",
            color=discord.Color.green()
        ))

    @commands.hybrid_command(name="whois", aliases=["who"], description="Displays user info including account creation, joined date, username, and roles.")
    @app_commands.describe(user="User or Member to inspect (mention or User ID)")
    async def whois(self, ctx, user: typing.Optional[discord.User] = None):
        target = user or ctx.author

        if ctx.guild:
            guild_member = ctx.guild.get_member(target.id)
            if guild_member:
                target = guild_member

        if isinstance(target, discord.Member):
            roles = [role.mention for role in reversed(target.roles) if role.name != "@everyone"]
            roles_display = ", ".join(roles) if roles else "None"
            role_count = len(roles)

            if target.joined_at:
                joined_ts = int(target.joined_at.timestamp())
                joined_at = f"<t:{joined_ts}:F> (<t:{joined_ts}:R>)"
            else:
                joined_at = "Unknown"

            embed_color = target.color if target.color != discord.Color.default() else DARK_BLUE
        else:
            roles_display = "User is not in this server"
            role_count = 0
            joined_at = "User is not in this server"
            embed_color = DARK_BLUE

        created_ts = int(target.created_at.timestamp())
        created_at = f"<t:{created_ts}:F> (<t:{created_ts}:R>)"

        embed = discord.Embed(
            title=f"👤 User Info - {target}",
            color=embed_color,
            timestamp=datetime.now(timezone.utc)
        )
        embed.set_thumbnail(url=target.display_avatar.url)
        embed.add_field(name="Username", value=f"`{target.name}`", inline=True)
        embed.add_field(name="Display Name", value=f"`{target.display_name}`", inline=True)
        embed.add_field(name="User ID", value=f"`{target.id}`", inline=True)
        embed.add_field(name="Account Created", value=created_at, inline=False)
        embed.add_field(name="Joined Server", value=joined_at, inline=False)
        embed.add_field(name=f"Roles ({role_count})", value=roles_display, inline=False)
        embed.set_footer(text=f"Requested by {ctx.author}", icon_url=ctx.author.display_avatar.url)

        await ctx.send(embed=embed)
        
    # ------------------ SERVER CONFIG (mute role, warn punishments, member counter, booster role) ------------------ #

    @commands.hybrid_command(
        name="serverconfig",
        aliases=["srvconfig"],
        description="Configure the mute role, warn punishments, member counter, booster role and booster message."
    )
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def serverconfig(self, ctx):
        data = await load_server_data(str(ctx.guild.id))
        await ctx.send(embed=build_serverconfig_embed(ctx.guild, data), view=ServerConfigView(ctx.author, data))

    @commands.hybrid_command(name="mute", description="Mute a member.")
    @app_commands.describe(member="Member to mute", duration="Optional duration (e.g. 10m, 1h)", reason="Reason for mute")
    @commands.has_permissions(manage_roles=True)
    async def mute(self, ctx, member: discord.Member, duration: typing.Optional[str] = None, *, reason: str = None):
        actual_duration_seconds = None
        actual_reason = "No reason provided."
        display_duration = None

        if duration:
            parsed_seconds = parse_time(duration)
            if parsed_seconds:
                actual_duration_seconds = parsed_seconds
                display_duration = duration
                if reason:
                    actual_reason = reason
            else:
                actual_reason = f"{duration} {reason}" if reason else duration
        elif reason:
            actual_reason = reason

        data = await load_server_data(str(ctx.guild.id))
        role_id = data.get("mute_role_id")
        mute_role = ctx.guild.get_role(role_id) if role_id else discord.utils.get(ctx.guild.roles, name="Muted")

        if not mute_role:
            await ctx.send(embed=discord.Embed(description="⚠️ Mute role not configured! Set it via `/serverconfig`.", color=discord.Color.gold()))
            return

        await member.add_roles(mute_role, reason=actual_reason)
        
        desc = f"🔇 Muted **{member.mention}**."
        if display_duration:
            desc = f"🔇 Muted **{member.mention}** for `{display_duration}`."
        desc += f"\n**Reason:** {actual_reason}"
        
        await ctx.send(embed=discord.Embed(description=desc, color=discord.Color.green()))

        if actual_duration_seconds:
            await asyncio.sleep(actual_duration_seconds)
            if mute_role in member.roles:
                await member.remove_roles(mute_role, reason="Temporary mute duration expired.")

    @commands.hybrid_command(name="unmute", description="Unmute a member.")
    @commands.has_permissions(manage_roles=True)
    @app_commands.describe(member="Member to unmute")
    async def unmute(self, ctx, member: discord.Member):
        data = await load_server_data(str(ctx.guild.id))
        role_id = data.get("mute_role_id")
        mute_role = ctx.guild.get_role(role_id) if role_id else discord.utils.get(ctx.guild.roles, name="Muted")

        if mute_role and mute_role in member.roles:
            await member.remove_roles(mute_role)
            await ctx.send(embed=discord.Embed(description=f"🔊 Unmuted **{member.mention}**.", color=discord.Color.green()))
        else:
            await ctx.send(embed=discord.Embed(description="⚠️ Member is not muted.", color=discord.Color.gold()))

    @commands.hybrid_command(name="timeout", description="Timeout a member for a set duration.")
    @app_commands.describe(member="Member to timeout", duration="E.g. 10m, 1h", reason="Reason")
    @commands.has_permissions(moderate_members=True)
    async def timeout(self, ctx, member: discord.Member, duration: str, *, reason: str = "No reason provided"):
        if member == ctx.author:
            await ctx.send(embed=discord.Embed(description="❌ You cannot timeout yourself.", color=discord.Color.red()))
            return

        if member.top_role >= ctx.author.top_role and ctx.author != ctx.guild.owner:
            await ctx.send(embed=discord.Embed(description="❌ You cannot timeout someone with an equal or higher role than yours.", color=discord.Color.red()))
            return

        if member.top_role >= ctx.guild.me.top_role:
            await ctx.send(embed=discord.Embed(description="❌ I cannot timeout someone with an equal or higher role than mine.", color=discord.Color.red()))
            return

        seconds = parse_time(duration)
        if not seconds:
            await ctx.send(embed=discord.Embed(description="❌ Invalid duration! Use `s`, `m`, `h`, `d`, `w`.", color=discord.Color.red()))
            return

        if seconds > 2419200:
            await ctx.send(embed=discord.Embed(description="❌ Duration cannot exceed 28 days.", color=discord.Color.red()))
            return

        until = discord.utils.utcnow() + timedelta(seconds=seconds)
        
        try:
            await member.timeout(until, reason=reason)
            await ctx.send(embed=discord.Embed(description=f"⏳ Timed out **{member.mention}** for `{duration}`.\n**Reason:** {reason}", color=discord.Color.green()))
        except discord.HTTPException as e:
            await ctx.send(embed=discord.Embed(description=f"❌ Failed to timeout member: {e}", color=discord.Color.red()))

    @commands.hybrid_command(name="warn", description="Warn a member and save the reason.")
    @app_commands.describe(member="Member to warn", reason="Reason for the warning")
    @commands.has_permissions(moderate_members=True)
    async def warn(self, ctx, member: discord.Member, *, reason: typing.Optional[str] = None):
        if member == ctx.author:
            await ctx.send(embed=discord.Embed(description="❌ You cannot warn yourself.", color=discord.Color.red()))
            return

        if member.bot:
            await ctx.send(embed=discord.Embed(description="❌ You cannot warn bots.", color=discord.Color.red()))
            return

        if member.top_role >= ctx.author.top_role and ctx.author != ctx.guild.owner:
            await ctx.send(embed=discord.Embed(description="❌ You cannot warn someone with an equal or higher role than yours.", color=discord.Color.red()))
            return

        if member.top_role >= ctx.guild.me.top_role:
            await ctx.send(embed=discord.Embed(description="❌ I cannot warn someone with an equal or higher role than mine.", color=discord.Color.red()))
            return

        actual_reason = reason or "No reason provided."
        guild_id = str(ctx.guild.id)
        user_id = str(member.id)
        warnings = await load_warns(guild_id, user_id)

        if len(warnings) >= MAX_USER_WARNS:
            await ctx.send(embed=discord.Embed(
                description=f"⚠️ **{member.mention}** already has **{len(warnings)}** warnings! (Maximum of **{MAX_USER_WARNS}** warnings reached.)",
                color=discord.Color.red()
            ))
            return

        now_ts = int(datetime.now(timezone.utc).timestamp())

        warnings.append({
            "reason": actual_reason,
            "moderator": str(ctx.author),
            "timestamp": now_ts
        })

        await save_user_warns(guild_id, user_id, str(member), warnings)

        dm_sent = True
        try:
            dm_embed = discord.Embed(
                title=f"⚠️ You were warned in {ctx.guild.name}",
                color=discord.Color.red(),
                timestamp=datetime.now(timezone.utc)
            )
            dm_embed.add_field(name="Reason", value=actual_reason, inline=False)
            await member.send(embed=dm_embed)
        except Exception:
            dm_sent = False

        if reason:
            desc = f"✅ ***{member.name} has been warned for {reason}.***"
        else:
            desc = f"✅ ***{member.name} has been warned.***"

        if not dm_sent:
            desc += "\n*(Failed to send DM to the user)*"

        # automatic punishment from /serverconfig (e.g. 3 warns = 1d timeout)
        rule = next((r for r in get_warn_rules(await load_server_data(guild_id)) if r["warns"] == len(warnings)), None)
        if rule:
            data = await load_server_data(guild_id)
            desc += "\n" + await run_warn_punishment(ctx.guild, member, rule, data, len(warnings))

        embed = discord.Embed(
            description=desc,
            color=discord.Color.green()
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="warnings", aliases=["warns"], description="Shows all warnings of a user.")
    @app_commands.describe(member="Member to check")
    @commands.has_permissions(moderate_members=True)
    async def warnings(self, ctx, member: discord.Member):
        guild_id = str(ctx.guild.id)
        user_id = str(member.id)
        warns = await load_warns(guild_id, user_id)

        if not warns:
            embed = discord.Embed(
                title="No warnings",
                description="This user has no warnings.",
                color=discord.Color.from_rgb(237, 66, 69)
            )
            await ctx.send(embed=embed)
            return

        embed = build_warnings_embed(member, warns, page=1)
        view = WarnsView(author=ctx.author, target_member=member, warns=warns, page=1)
            
        await ctx.send(embed=embed, view=view)


async def setup(bot):
    await bot.add_cog(Members(bot))
