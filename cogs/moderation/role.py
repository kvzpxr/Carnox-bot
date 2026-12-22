# 5. Role Cog
import discord
from view.theme import DARK_BLUE
from discord.ext import commands, tasks
from discord import app_commands
import asyncio
import re
import typing
import unicodedata
from datetime import datetime, timedelta, timezone
import os
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

# Load environment variables
load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]

timed_roles_col = db["timed_roles"]
react_roles_col = db["reaction_roles"] # New collection for reaction roles

# ------------------ ROLE LOOKUP (multi-word names) ------------------ #

def find_role(guild: discord.Guild, text: str):
    """Finds a role from free text: a mention, an ID, an exact name (any case), or a unique partial name.
    Returns (role, error_message). Works with names that contain spaces, e.g. `Server Booster`."""
    text = (text or "").strip()
    if not text:
        return None, "Please give a role name."

    m = re.fullmatch(r"<@&(\d+)>|(\d{15,21})", text)
    if m:
        role = guild.get_role(int(m.group(1) or m.group(2)))
        return (role, None) if role else (None, f"Role `{text}` not found.")

    wanted = " ".join(text.lstrip("@").split()).casefold()
    exact = [r for r in guild.roles if " ".join(r.name.split()).casefold() == wanted and not r.is_default()]
    if len(exact) == 1:
        return exact[0], None
    if len(exact) > 1:
        return None, f"More than one role is named `{text}`. Use the role mention or ID instead."

    partial = [r for r in guild.roles if wanted in r.name.casefold() and not r.is_default()]
    if len(partial) == 1:
        return partial[0], None
    if len(partial) > 1:
        names = ", ".join(f"`{r.name}`" for r in partial[:8])
        return None, f"`{text}` matches several roles: {names}. Please be more specific."
    return None, f"Role `{text}` not found."


async def role_autocomplete(interaction: discord.Interaction, current: str):
    current = current.casefold()
    roles = [r for r in interaction.guild.roles if not r.is_default() and current in r.name.casefold()]
    roles.sort(key=lambda r: r.position, reverse=True)
    return [app_commands.Choice(name=r.name[:100], value=r.name[:100]) for r in roles[:25]]


# ------------------ TIMED ROLE HELPERS ------------------ #

async def add_timed_role(guild_id: str, user_id: int, role_id: int, end_time: str):
    await timed_roles_col.update_one(
        {"guild_id": guild_id, "user_id": user_id, "role_id": role_id},
        {"$set": {"end_time": end_time}},
        upsert=True
    )

async def remove_timed_role(guild_id: str, user_id: int, role_id: int):
    await timed_roles_col.delete_one({"guild_id": guild_id, "user_id": user_id, "role_id": role_id})

async def get_all_timed_roles():
    cursor = timed_roles_col.find({})
    return await cursor.to_list(length=None)

# ------------------ REACTION ROLE HELPERS ------------------ #

MESSAGE_LINK_RE = re.compile(r"discord(?:app)?\.com/channels/(\d+|@me)/(\d+)/(\d+)")
RR_MAX_MESSAGES_SHOWN = 8
RR_MAX_PER_MESSAGE = 10
RR_MAX_PER_SERVER = 50
MAX_TIMED_ROLE_SECONDS = 365 * 86400   # maximum timed role duration: 1 year


async def fetch_rr_docs(guild_id: int):
    cursor = react_roles_col.find({"guild_id": guild_id}).sort("message_id", 1)
    return await cursor.to_list(length=None)


def parse_message_ref(text: str, default_channel_id: int | None = None):
    """Accepts a message link or a raw message ID.
    Returns (guild_id | None, channel_id | None, message_id) or None if invalid."""
    text = text.strip()
    m = MESSAGE_LINK_RE.search(text)
    if m:
        gid = None if m.group(1) == "@me" else int(m.group(1))
        return gid, int(m.group(2)), int(m.group(3))
    if text.isdigit():
        return None, default_channel_id, int(text)
    return None


async def resolve_channel(guild: discord.Guild, channel_id: int | None):
    if not channel_id:
        return None
    channel = guild.get_channel_or_thread(channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(channel_id)
        except discord.HTTPException:
            return None
    return channel if hasattr(channel, "fetch_message") else None


def message_preview(msg: discord.Message) -> str:
    text = msg.content
    if not text and msg.embeds:
        text = msg.embeds[0].description or msg.embeds[0].title or ""
    text = " ".join((text or "*(no text)*").split())
    return text[:80] + ("…" if len(text) > 80 else "")


def build_rr_embed(guild: discord.Guild, docs: list) -> discord.Embed:
    embed = discord.Embed(title="🎭 Reaction Roles", color=DARK_BLUE)

    if not docs:
        embed.description = (
            "Nothing configured yet — let's change that!\n\n"
            "➕ **Add** — attach a role to a message that already exists\n"
            "✨ **Create** — post a brand new reaction role message"
        )
        embed.set_footer(text="Only members with Manage Roles can use this panel")
        return embed

    grouped: dict[int, list] = {}
    for d in docs:
        grouped.setdefault(d["message_id"], []).append(d)

    embed.description = (
        "➕ **Add**  •  ✨ **Create**  •  🗑️ **Delete**  •  🔄 **Refresh**  •  ♻️ **Reset**"
    )

    for i, (message_id, entries) in enumerate(grouped.items()):
        if i >= RR_MAX_MESSAGES_SHOWN:
            break
        channel_id = next((e.get("channel_id") for e in entries if e.get("channel_id")), None)
        if channel_id:
            url = f"https://discord.com/channels/{guild.id}/{channel_id}/{message_id}"
            header = f"<#{channel_id}> • [Jump to message]({url})"
        else:
            header = f"Message ID: `{message_id}`"

        lines = [header]
        for e in entries:
            role = guild.get_role(e["role_id"])
            lines.append(f"{e['emoji']}  ➜  {role.mention if role else '⚠️ *deleted role*'}")

        value = "\n".join(lines)
        if len(value) > 1024:
            value = value[:1020] + "…"
        embed.add_field(name=f"📌 Message {i + 1}", value=value, inline=False)

    hidden = len(grouped) - RR_MAX_MESSAGES_SHOWN
    footer = f"{len(docs)}/{RR_MAX_PER_SERVER} reaction role(s) on {len(grouped)} message(s) • max {RR_MAX_PER_MESSAGE}/message"
    if hidden > 0:
        footer += f" • {hidden} more not shown"
    embed.set_footer(text=footer)
    return embed


async def update_rr_panel(guild: discord.Guild, panel_msg: discord.Message):
    if not panel_msg or not guild:
        return
    docs = await fetch_rr_docs(guild.id)
    try:
        await panel_msg.edit(embed=build_rr_embed(guild, docs))
    except Exception:
        pass

# ------------------ PARSERS & VALIDATION ------------------ #

def is_valid_emoji(emoji_str: str) -> bool:
    emoji_str = emoji_str.strip()
    # Check for custom Discord emoji pattern: <:name:id> or <a:name:id>
    if re.match(r"^<a?:[a-zA-Z0-9_]{2,32}:\d{17,20}>$", emoji_str):
        return True
    
    # Check for standard Unicode emoji characters
    if any(unicodedata.category(c) in ("So", "Sk") or ord(c) > 0x2300 for c in emoji_str):
        return True
        
    return False

class DeleteRoleView(discord.ui.View):
    def __init__(self, author, role):
        super().__init__(timeout=600.0) # 10 minutes timeout
        self.author = author
        self.role = role

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user != self.author:
            await interaction.response.send_message("❌ This confirmation is not for you.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        try:
            if hasattr(self, 'message') and self.message:
                await self.message.edit(view=self)
        except Exception:
            pass

    @discord.ui.button(label="Confirm Delete", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children: child.disabled = True
        role_name = self.role.name
        try:
            await self.role.delete(reason=f"Deleted by {interaction.user}")
            await interaction.response.edit_message(embed=discord.Embed(description=f"🗑️ Role **{role_name}** deleted.", color=discord.Color.green()), view=self)
        except discord.Forbidden:
            await interaction.response.edit_message(embed=discord.Embed(description=f"❌ Failed to delete **{role_name}**. Missing permissions or role is higher than the bot.", color=discord.Color.red()), view=self)
        except discord.HTTPException as e:
            await interaction.response.edit_message(embed=discord.Embed(description=f"❌ An error occurred while deleting **{role_name}**: `{e}`", color=discord.Color.red()), view=self)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(embed=discord.Embed(description="❌ Deletion cancelled.", color=discord.Color.gold()), view=self)
        self.stop()

def parse_time(time_str: str) -> int | None:
    match = re.match(r"^(\d+)\s*(s|sec|second|seconds|m|min|minute|minutes|h|hour|hours|d|day|days|w|week|weeks|mo|month|months|y|year|years)$", time_str.lower())
    if not match: return None
    val, unit = match.groups()
    val = int(val)
    if unit.startswith("s"): return val
    elif unit.startswith("m") and not unit.startswith("mo"): return val * 60
    elif unit.startswith("h"): return val * 3600
    elif unit.startswith("d"): return val * 86400
    elif unit.startswith("w"): return val * 604800
    elif unit.startswith("mo"): return val * 2592000
    elif unit.startswith("y"): return val * 31536000
    return None

def parse_color(color_str: str) -> discord.Color | None:
    if not color_str or color_str.lower() in ("default", "none", "clear"):
        return discord.Color.default()

    c = color_str.lower().strip().replace("_", " ")

    color_map = {
        "red": discord.Color.red(),
        "orange": discord.Color.orange(),
        "yellow": discord.Color.yellow(),
        "green": discord.Color.green(),
        "blue": discord.Color.blue(),
        "purple": discord.Color.purple(),
        "pink": discord.Color.from_rgb(255, 105, 180),
        "teal": discord.Color.teal(),
        "magenta": discord.Color.magenta(),
        "gold": discord.Color.gold(),
        "blurple": discord.Color.blurple(),
        "light red": discord.Color.from_rgb(255, 120, 120),
        "light orange": discord.Color.from_rgb(255, 180, 100),
        "light yellow": discord.Color.from_rgb(255, 255, 153),
        "light green": discord.Color.from_rgb(144, 238, 144),
        "light blue": discord.Color.from_rgb(173, 216, 230),
        "light purple": discord.Color.from_rgb(221, 160, 221),
        "light pink": discord.Color.from_rgb(255, 182, 193),
        "dark red": discord.Color.dark_red(),
        "dark orange": discord.Color.dark_orange(),
        "dark yellow": discord.Color.from_rgb(180, 180, 0),
        "dark green": discord.Color.dark_green(),
        "dark blue": discord.Color.dark_blue(),
        "dark purple": discord.Color.dark_purple(),
        "dark magenta": discord.Color.dark_magenta(),
        "dark teal": discord.Color.dark_teal(),
        "dark gold": discord.Color.dark_gold(),
    }

    if c in color_map:
        return color_map[c]

    hex_code = c.lstrip("#")
    if len(hex_code) == 6:
        try:
            return discord.Color(int(hex_code, 16))
        except ValueError:
            pass

    return None


# ------------------ REACTION ROLE UI ------------------ #

class RRBaseView(discord.ui.View):
    """Shared behaviour: optional author lock + 10 min timeout that greys out the controls."""

    def __init__(self, author: discord.abc.User | None = None):
        super().__init__(timeout=600.0)
        self.author = author
        self.message = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.author and interaction.user.id != self.author.id:
            await interaction.response.send_message("❌ This menu belongs to someone else.", ephemeral=True)
            return False
        return True

    def disable_all(self):
        for child in self.children:
            child.disabled = True

    async def on_timeout(self):
        self.disable_all()
        try:
            if self.message:
                await self.message.edit(view=self)
        except Exception:
            pass


# ---------- Setup wizard (used by both "Add" and "Create") ---------- #

class RRMessageModal(discord.ui.Modal):
    """Add mode: message link/ID + emoji."""

    def __init__(self, wizard: "RRSetupWizard"):
        super().__init__(title="Message & Emoji")
        self.wizard = wizard
        self.message_ref = discord.ui.TextInput(
            label="Message link or ID",
            placeholder="Right-click the message → Copy Message Link",
            min_length=15, max_length=120,
            default=wizard.message_ref_text,
        )
        self.emoji = discord.ui.TextInput(
            label="Emoji",
            placeholder="👍  or  <:custom:123456789012345678>",
            max_length=64,
            default=wizard.emoji,
        )
        self.add_item(self.message_ref)
        self.add_item(self.emoji)

    async def on_submit(self, interaction: discord.Interaction):
        w = self.wizard
        ref = parse_message_ref(self.message_ref.value, interaction.channel_id)
        emoji_val = self.emoji.value.strip()

        if ref is None:
            w.notice = "❌ That isn't a valid message link or ID."
            return await interaction.response.edit_message(embed=w.render(), view=w)

        guild_id, channel_id, message_id = ref
        if guild_id is not None and guild_id != interaction.guild.id:
            w.notice = "❌ That message link belongs to a different server."
            return await interaction.response.edit_message(embed=w.render(), view=w)

        if not is_valid_emoji(emoji_val):
            w.notice = "❌ Invalid emoji. Use a standard emoji (👍) or a custom one (`<:name:id>`)."
            return await interaction.response.edit_message(embed=w.render(), view=w)

        channel = await resolve_channel(interaction.guild, channel_id)
        if channel is None:
            w.notice = "❌ I can't access that channel."
            return await interaction.response.edit_message(embed=w.render(), view=w)

        try:
            msg = await channel.fetch_message(message_id)
        except discord.NotFound:
            w.notice = (f"❌ Message not found in {channel.mention}. "
                        "If it's in another channel, paste the **message link** instead of the ID.")
            return await interaction.response.edit_message(embed=w.render(), view=w)
        except discord.HTTPException:
            w.notice = "❌ I couldn't read that message (missing permissions?)."
            return await interaction.response.edit_message(embed=w.render(), view=w)

        msg_rr_count = await react_roles_col.count_documents({"guild_id": interaction.guild.id, "message_id": msg.id})
        if msg_rr_count >= RR_MAX_PER_MESSAGE:
            w.notice = f"❌ That message already has **{msg_rr_count}/{RR_MAX_PER_MESSAGE}** reaction roles (maximum {RR_MAX_PER_MESSAGE} per message)."
            return await interaction.response.edit_message(embed=w.render(), view=w)

        w.message_ref_text = self.message_ref.value.strip()
        w.message_id = msg.id
        w.channel_id = channel.id
        w.preview = message_preview(msg)
        w.emoji = emoji_val
        await interaction.response.edit_message(embed=w.render(), view=w)


class RRWriteModal(discord.ui.Modal):
    """Create mode: message title/body + emoji."""

    def __init__(self, wizard: "RRSetupWizard"):
        super().__init__(title="Write the Message")
        self.wizard = wizard
        self.title_in = discord.ui.TextInput(
            label="Title (optional)", required=False, max_length=200,
            placeholder="🎮 Pick your roles", default=wizard.title_text,
        )
        self.body_in = discord.ui.TextInput(
            label="Message", style=discord.TextStyle.paragraph,
            placeholder="React below to get a role!", max_length=2000,
            default=wizard.body,
        )
        self.emoji = discord.ui.TextInput(
            label="Emoji", placeholder="👍  or  <:custom:123456789012345678>",
            max_length=64, default=wizard.emoji,
        )
        self.add_item(self.title_in)
        self.add_item(self.body_in)
        self.add_item(self.emoji)

    async def on_submit(self, interaction: discord.Interaction):
        w = self.wizard
        emoji_val = self.emoji.value.strip()
        if not is_valid_emoji(emoji_val):
            w.notice = "❌ Invalid emoji. Use a standard emoji (👍) or a custom one (`<:name:id>`)."
            return await interaction.response.edit_message(embed=w.render(), view=w)

        w.title_text = self.title_in.value.strip() or None
        w.body = self.body_in.value
        w.emoji = emoji_val
        await interaction.response.edit_message(embed=w.render(), view=w)


class RRSetupWizard(RRBaseView):
    """One ephemeral message with a live checklist. mode = 'add' | 'create'."""

    def __init__(self, author, mode: str, panel_message: discord.Message = None, default_channel_id: int = None):
        super().__init__(author)
        self.mode = mode
        self.panel_message = panel_message
        self.notice = None

        # shared state
        self.emoji = None
        self.role = None
        self.channel_id = default_channel_id

        # add-mode state
        self.message_id = None
        self.message_ref_text = None
        self.preview = None

        # create-mode state
        self.title_text = None
        self.body = None
        self.as_embed = True

        self._build()
        self._sync()

    # ----- layout ----- #
    def _build(self):
        creating = self.mode == "create"

        if creating:
            self.channel_select = discord.ui.ChannelSelect(
                placeholder="Channel to post in (default: this channel)",
                channel_types=[discord.ChannelType.text, discord.ChannelType.news],
                row=0,
            )
            self.channel_select.callback = self.on_channel
            self.add_item(self.channel_select)

        self.role_select = discord.ui.RoleSelect(
            placeholder="Role to give when members react...",
            row=1 if creating else 0,
        )
        self.role_select.callback = self.on_role
        self.add_item(self.role_select)

        btn_row = 2 if creating else 1

        self.edit_btn = discord.ui.Button(
            label="Write Message & Emoji" if creating else "Set Message & Emoji",
            emoji="📝", style=discord.ButtonStyle.primary, row=btn_row,
        )
        self.edit_btn.callback = self.on_edit
        self.add_item(self.edit_btn)

        if creating:
            self.style_btn = discord.ui.Button(label="Style: Embed", emoji="🖼️", style=discord.ButtonStyle.secondary, row=btn_row)
            self.style_btn.callback = self.on_style
            self.add_item(self.style_btn)

        self.confirm_btn = discord.ui.Button(label="Confirm", emoji="✅", style=discord.ButtonStyle.success, row=btn_row, disabled=True)
        self.confirm_btn.callback = self.on_confirm
        self.add_item(self.confirm_btn)

        self.cancel_btn = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary, row=btn_row)
        self.cancel_btn.callback = self.on_cancel
        self.add_item(self.cancel_btn)

    def is_ready(self) -> bool:
        if self.mode == "add":
            return bool(self.message_id and self.emoji and self.role)
        return bool(self.body and self.emoji and self.role and self.channel_id)

    def _sync(self):
        self.confirm_btn.disabled = not self.is_ready()
        if self.mode == "create":
            self.style_btn.label = "Style: Embed" if self.as_embed else "Style: Plain text"

    # ----- rendering ----- #
    @staticmethod
    def _line(done: bool, label: str, value: str, hint: str) -> str:
        return f"{'✅' if done else '⬜'} **{label}** — {value if done else f'*{hint}*'}"

    def render(self) -> discord.Embed:
        self._sync()
        guild_id = self.panel_message.guild.id if self.panel_message and self.panel_message.guild else None

        if self.mode == "add":
            embed = discord.Embed(
                title="➕ Add a Reaction Role",
                description="Attach a role to a message that **already exists**.\nComplete the steps, then press **Confirm**.",
                color=DARK_BLUE,
            )
            if self.message_id and self.channel_id and guild_id:
                url = f"https://discord.com/channels/{guild_id}/{self.channel_id}/{self.message_id}"
                msg_value = f"[Jump to message]({url})\n> {self.preview}"
            else:
                msg_value = f"`{self.message_id}`"
            lines = [
                self._line(bool(self.message_id), "Message", msg_value, "press “Set Message & Emoji”"),
                self._line(bool(self.emoji), "Emoji", str(self.emoji), "press “Set Message & Emoji”"),
                self._line(bool(self.role), "Role", self.role.mention if self.role else "", "pick one from the menu"),
            ]
        else:
            embed = discord.Embed(
                title="✨ Create a Reaction Role Message",
                description="I'll post a new message and add the reaction for you.\nComplete the steps, then press **Confirm**.",
                color=DARK_BLUE,
            )
            if self.body:
                head = f"**{self.title_text}**\n" if self.title_text else ""
                body_preview = " ".join(self.body.split())
                body_preview = body_preview[:120] + ("…" if len(body_preview) > 120 else "")
                msg_value = f"{head}> {body_preview}"
            else:
                msg_value = ""
            lines = [
                self._line(bool(self.channel_id), "Channel", f"<#{self.channel_id}>", "pick a channel"),
                self._line(bool(self.body), "Message", msg_value, "press “Write Message & Emoji”"),
                self._line(bool(self.emoji), "Emoji", str(self.emoji), "press “Write Message & Emoji”"),
                self._line(bool(self.role), "Role", self.role.mention if self.role else "", "pick one from the menu"),
                f"🎨 **Style** — {'Embed' if self.as_embed else 'Plain text'}",
            ]

        embed.add_field(name="Checklist", value="\n".join(lines), inline=False)

        if self.notice:
            embed.add_field(name="⚠️ Heads up", value=self.notice, inline=False)
            self.notice = None

        embed.set_footer(text="Only you can see this • expires in 10 minutes")
        return embed

    # ----- callbacks ----- #
    async def on_channel(self, interaction: discord.Interaction):
        self.channel_id = self.channel_select.values[0].id
        await interaction.response.edit_message(embed=self.render(), view=self)

    async def on_role(self, interaction: discord.Interaction):
        role = self.role_select.values[0]
        me = interaction.guild.me

        if role.is_default() or role.managed:
            self.notice = f"❌ {role.mention} can't be assigned (it's @everyone or managed by an integration)."
        elif role >= me.top_role:
            self.notice = f"❌ {role.mention} is higher than (or equal to) my top role. Move my role above it first."
        else:
            self.role = role
        await interaction.response.edit_message(embed=self.render(), view=self)

    async def on_edit(self, interaction: discord.Interaction):
        modal = RRMessageModal(self) if self.mode == "add" else RRWriteModal(self)
        await interaction.response.send_modal(modal)

    async def on_style(self, interaction: discord.Interaction):
        self.as_embed = not self.as_embed
        await interaction.response.edit_message(embed=self.render(), view=self)

    async def on_cancel(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            embed=discord.Embed(description="❌ Setup cancelled.", color=discord.Color.gold()), view=None
        )
        self.stop()

    async def on_confirm(self, interaction: discord.Interaction):
        await interaction.response.defer()
        guild = interaction.guild

        channel = await resolve_channel(guild, self.channel_id)
        if channel is None:
            self.notice = "❌ I can't access that channel."
            return await interaction.edit_original_response(embed=self.render(), view=self)

        try:
            server_count = await react_roles_col.count_documents({"guild_id": guild.id})
            if server_count >= RR_MAX_PER_SERVER:
                self.notice = f"❌ This server already has **{server_count}/{RR_MAX_PER_SERVER}** reaction roles (maximum {RR_MAX_PER_SERVER} per server)."
                return await interaction.edit_original_response(embed=self.render(), view=self)

            existing_id = self.message_id if self.mode == "add" else None
            if existing_id:
                msg_count = await react_roles_col.count_documents({"guild_id": guild.id, "message_id": existing_id})
                if msg_count >= RR_MAX_PER_MESSAGE:
                    self.notice = f"❌ That message already has **{msg_count}/{RR_MAX_PER_MESSAGE}** reaction roles (maximum {RR_MAX_PER_MESSAGE} per message)."
                    return await interaction.edit_original_response(embed=self.render(), view=self)
                dup = await react_roles_col.find_one({"guild_id": guild.id, "message_id": existing_id, "emoji": self.emoji})
                if dup:
                    other = guild.get_role(dup["role_id"])
                    self.notice = f"❌ {self.emoji} is already linked to {other.mention if other else 'a role'} on that message."
                    return await interaction.edit_original_response(embed=self.render(), view=self)
                msg = await channel.fetch_message(existing_id)
            else:
                if self.as_embed:
                    embed = discord.Embed(title=self.title_text, description=self.body, color=DARK_BLUE)
                    msg = await channel.send(embed=embed)
                else:
                    content = f"**{self.title_text}**\n{self.body}" if self.title_text else self.body
                    msg = await channel.send(content)

            await msg.add_reaction(self.emoji)
            await react_roles_col.insert_one({
                "guild_id": guild.id,
                "channel_id": channel.id,
                "message_id": msg.id,
                "emoji": str(self.emoji),
                "role_id": self.role.id,
            })
        except Exception as e:
            self.notice = f"❌ Something went wrong: `{e}`"
            return await interaction.edit_original_response(embed=self.render(), view=self)

        url = f"https://discord.com/channels/{guild.id}/{channel.id}/{msg.id}"
        done = discord.Embed(
            title="✅ Reaction role ready" if self.mode == "add" else "✅ Reaction role message posted",
            description=f"{self.emoji}  ➜  {self.role.mention}\n[Jump to message]({url})",
            color=discord.Color.green(),
        )
        await interaction.edit_original_response(embed=done, view=None)
        self.stop()
        await update_rr_panel(guild, self.panel_message)


# ---------- Delete flow ---------- #

class RRDeleteSelectView(RRBaseView):
    """Pick the reaction role to remove from a dropdown (no more typing IDs)."""

    def __init__(self, author, guild: discord.Guild, docs: list, panel_message: discord.Message = None):
        super().__init__(author)
        self.docs = docs[:25]
        self.panel_message = panel_message

        options = []
        for i, d in enumerate(self.docs):
            role = guild.get_role(d["role_id"])
            ch = guild.get_channel(d.get("channel_id") or 0)
            where = f"#{ch.name}" if ch else "unknown channel"
            try:
                emoji = discord.PartialEmoji.from_str(d["emoji"])
            except Exception:
                emoji = None
            options.append(discord.SelectOption(
                label=(role.name if role else "Deleted role")[:100],
                description=f"{where} • message {d['message_id']}"[:100],
                value=str(i),
                emoji=emoji,
            ))

        self.select = discord.ui.Select(placeholder="Choose the reaction role to remove...", options=options)
        self.select.callback = self.on_pick
        self.add_item(self.select)

    async def on_pick(self, interaction: discord.Interaction):
        doc = self.docs[int(self.select.values[0])]
        role = interaction.guild.get_role(doc["role_id"])
        channel_id = doc.get("channel_id")
        where = (f"[Jump to message](https://discord.com/channels/{interaction.guild.id}/{channel_id}/{doc['message_id']})"
                 if channel_id else f"Message ID `{doc['message_id']}`")

        embed = discord.Embed(
            title="🗑️ Remove reaction role",
            description=(
                f"{doc['emoji']}  ➜  {role.mention if role else '*deleted role*'}\n{where}\n\n"
                "🗑️ **Delete Message** — deletes the whole message and *all* its reaction roles\n"
                "🧹 **Remove This Only** — keeps the message, clears this emoji and stops it giving the role"
            ),
            color=discord.Color.red(),
        )
        view = RRDeleteActionView(interaction.user, doc, self.panel_message)
        await interaction.response.edit_message(embed=embed, view=view)
        view.message = await interaction.original_response()
        self.stop()


class RRDeleteActionView(RRBaseView):
    def __init__(self, author, doc: dict, panel_message: discord.Message = None):
        super().__init__(author)
        self.doc = doc
        self.panel_message = panel_message

    async def _fetch_message(self, interaction: discord.Interaction):
        channel = await resolve_channel(interaction.guild, self.doc.get("channel_id") or interaction.channel_id)
        if channel is None:
            raise RuntimeError("channel not accessible")
        return await channel.fetch_message(self.doc["message_id"])

    @discord.ui.button(label="Delete Message", emoji="🗑️", style=discord.ButtonStyle.danger)
    async def delete_msg(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        gid, mid = interaction.guild.id, self.doc["message_id"]
        try:
            msg = await self._fetch_message(interaction)
            await msg.delete()
            await react_roles_col.delete_many({"guild_id": gid, "message_id": mid})
            text = "✅ Message and all its reaction roles were deleted."
        except Exception as e:
            await react_roles_col.delete_one({"guild_id": gid, "message_id": mid, "emoji": self.doc["emoji"]})
            text = f"⚠️ Reaction role removed from the database, but I couldn't delete the message: `{e}`"
        await interaction.edit_original_response(content=text, embed=None, view=None)
        self.stop()
        await update_rr_panel(interaction.guild, self.panel_message)

    @discord.ui.button(label="Remove This Only", emoji="🧹", style=discord.ButtonStyle.secondary)
    async def remove_db(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await react_roles_col.delete_one({
            "guild_id": interaction.guild.id,
            "message_id": self.doc["message_id"],
            "emoji": self.doc["emoji"],
        })
        try:
            msg = await self._fetch_message(interaction)
            await msg.clear_reaction(self.doc["emoji"])
            text = "✅ Reaction role removed and the reaction was cleared."
        except Exception:
            text = "✅ Reaction role removed from the database."
        await interaction.edit_original_response(content=text, embed=None, view=None)
        self.stop()
        await update_rr_panel(interaction.guild, self.panel_message)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            embed=discord.Embed(description="❌ Cancelled.", color=discord.Color.gold()), view=None
        )
        self.stop()


# ---------- Reset flow ---------- #

class RRResetConfirmView(RRBaseView):
    def __init__(self, author, panel_message: discord.Message = None):
        super().__init__(author)
        self.panel_message = panel_message

    @discord.ui.button(label="Confirm Reset", emoji="♻️", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        result = await react_roles_col.delete_many({"guild_id": interaction.guild.id})
        await interaction.response.edit_message(
            content=None,
            embed=discord.Embed(description=f"✅ Removed **{result.deleted_count}** reaction role(s) from this server.", color=discord.Color.green()),
            view=None,
        )
        self.stop()
        await update_rr_panel(interaction.guild, self.panel_message)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content=None, embed=discord.Embed(description="❌ Reset cancelled.", color=discord.Color.gold()), view=None
        )
        self.stop()


# ---------- Main panel ---------- #

class ReactRolePanel(RRBaseView):
    def __init__(self):
        super().__init__(author=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.manage_roles:
            await interaction.response.send_message("🔒 You need the **Manage Roles** permission to use this panel.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Add", emoji="➕", style=discord.ButtonStyle.primary, custom_id="rr_add")
    async def add_rr(self, interaction: discord.Interaction, button: discord.ui.Button):
        count = await react_roles_col.count_documents({"guild_id": interaction.guild.id})
        if count >= RR_MAX_PER_SERVER:
            return await interaction.response.send_message(
                f"❌ This server already has **{count}/{RR_MAX_PER_SERVER}** reaction roles! Delete some before adding more.",
                ephemeral=True,
            )
        wizard = RRSetupWizard(interaction.user, "add", self.message, interaction.channel_id)
        await interaction.response.send_message(embed=wizard.render(), view=wizard, ephemeral=True)
        wizard.message = await interaction.original_response()

    @discord.ui.button(label="Create", emoji="✨", style=discord.ButtonStyle.success, custom_id="rr_create")
    async def create_rr(self, interaction: discord.Interaction, button: discord.ui.Button):
        count = await react_roles_col.count_documents({"guild_id": interaction.guild.id})
        if count >= RR_MAX_PER_SERVER:
            return await interaction.response.send_message(
                f"❌ This server already has **{count}/{RR_MAX_PER_SERVER}** reaction roles! Delete some before creating more.",
                ephemeral=True,
            )
        wizard = RRSetupWizard(interaction.user, "create", self.message, interaction.channel_id)
        await interaction.response.send_message(embed=wizard.render(), view=wizard, ephemeral=True)
        wizard.message = await interaction.original_response()

    @discord.ui.button(label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="rr_delete")
    async def delete_rr(self, interaction: discord.Interaction, button: discord.ui.Button):
        docs = await fetch_rr_docs(interaction.guild.id)
        if not docs:
            return await interaction.response.send_message("ℹ️ There are no reaction roles to delete.", ephemeral=True)
        view = RRDeleteSelectView(interaction.user, interaction.guild, docs, self.message)
        note = "\n*Showing the first 25 only.*" if len(docs) > 25 else ""
        await interaction.response.send_message(f"Select the reaction role you want to remove:{note}", view=view, ephemeral=True)
        view.message = await interaction.original_response()

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="rr_refresh")
    async def refresh_rr(self, interaction: discord.Interaction, button: discord.ui.Button):
        docs = await fetch_rr_docs(interaction.guild.id)
        await interaction.response.edit_message(embed=build_rr_embed(interaction.guild, docs), view=self)

    @discord.ui.button(label="Preview", emoji="👁️", style=discord.ButtonStyle.secondary, custom_id="rr_preview", row=1)
    async def preview_rr(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Ephemeral preview of what members experience on each reaction-role message."""
        docs = await fetch_rr_docs(interaction.guild.id)
        if not docs:
            return await interaction.response.send_message(
                embed=discord.Embed(description="ℹ️ Nothing to preview yet. Use **Add** or **Create** first.", color=DARK_BLUE),
                ephemeral=True)
        grouped: dict[int, list] = {}
        for d in docs:
            grouped.setdefault(d["message_id"], []).append(d)
        embeds = [discord.Embed(title="👁️ Preview",
                                description="What members see and get on each reaction role message.\n*Preview only — nothing was changed.*",
                                color=DARK_BLUE)]
        for i, (message_id, entries) in enumerate(grouped.items()):
            if i >= 8:
                break
            lines = []
            for e in entries:
                role = interaction.guild.get_role(e["role_id"])
                lines.append(f"React with {e['emoji']} → get {role.mention if role else '⚠️ *deleted role*'}")
            lines.append("*Removing the reaction removes the role.*")
            embeds.append(discord.Embed(title=f"📌 Message {i + 1}", description="\n".join(lines), color=DARK_BLUE))
        await interaction.response.send_message(embeds=embeds, ephemeral=True)

    @discord.ui.button(label="Reset", emoji="♻️", style=discord.ButtonStyle.secondary, custom_id="rr_reset")
    async def reset_rr(self, interaction: discord.Interaction, button: discord.ui.Button):
        count = await react_roles_col.count_documents({"guild_id": interaction.guild.id})
        if count == 0:
            return await interaction.response.send_message("ℹ️ There's nothing to reset.", ephemeral=True)
        view = RRResetConfirmView(interaction.user, self.message)
        await interaction.response.send_message(
            f"⚠️ This will remove **all {count}** reaction role(s) from this server. Messages and reactions stay, but they'll stop giving roles.",
            view=view, ephemeral=True,
        )
        view.message = await interaction.original_response()


class Role(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.active_panels = {} # Tracks {guild_id: ReactRolePanel view}
        self.check_roles_loop.start()

    def cog_unload(self):
        self.check_roles_loop.cancel()

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if payload.user_id == self.bot.user.id:
            return
        doc = await react_roles_col.find_one({"guild_id": payload.guild_id, "message_id": payload.message_id, "emoji": str(payload.emoji)})
        if doc:
            guild = self.bot.get_guild(payload.guild_id)
            if guild:
                role = guild.get_role(doc["role_id"])
                member = guild.get_member(payload.user_id)
                if role and member:
                    try:
                        await member.add_roles(role)
                    except discord.Forbidden:
                        pass

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        if payload.user_id == self.bot.user.id:
            return
        doc = await react_roles_col.find_one({"guild_id": payload.guild_id, "message_id": payload.message_id, "emoji": str(payload.emoji)})
        if doc:
            guild = self.bot.get_guild(payload.guild_id)
            if guild:
                role = guild.get_role(doc["role_id"])
                member = guild.get_member(payload.user_id)
                if role and member:
                    try:
                        await member.remove_roles(role)
                    except discord.Forbidden:
                        pass

    @tasks.loop(seconds=15)
    async def check_roles_loop(self):
        timed_roles = await get_all_timed_roles()
        now = datetime.now(timezone.utc)

        for tr in timed_roles:
            end_dt = datetime.fromisoformat(tr["end_time"])
            if now >= end_dt:
                guild_id = int(tr["guild_id"])
                user_id = tr["user_id"]
                role_id = tr["role_id"]

                guild = self.bot.get_guild(guild_id)
                if guild:
                    member = guild.get_member(user_id)
                    role = guild.get_role(role_id)
                    if member and role:
                        try:
                            await member.remove_roles(role)
                        except Exception:
                            pass
                await remove_timed_role(tr["guild_id"], user_id, role_id)

    @check_roles_loop.before_loop
    async def before_check_roles(self):
        await self.bot.wait_until_ready()

    @commands.hybrid_command(name="reactroleconfig", aliases=["rrconfig"], description="Open the reaction roles configuration panel.")
    @commands.has_permissions(manage_roles=True)
    async def react_role_config(self, ctx: commands.Context):
        # Disable the previous active panel in this server, if any
        old_view = self.active_panels.get(ctx.guild.id)
        if old_view:
            try:
                old_view.disable_all()
                await old_view.message.edit(view=old_view)
                old_view.stop()
            except Exception:
                pass

        docs = await fetch_rr_docs(ctx.guild.id)
        view = ReactRolePanel()
        view.message = await ctx.send(embed=build_rr_embed(ctx.guild, docs), view=view)
        self.active_panels[ctx.guild.id] = view

    @commands.hybrid_command(name="createrole", aliases=["cr"], description="Create a new role with custom name, optional color, and permission preset.")
    @app_commands.describe(
        name="Name of the role",
        color="Role color (e.g. light red, dark green, #ff0000)",
        perm_level="Permission preset for the new role (default: no special permissions)"
    )
    @app_commands.choices(perm_level=[
        app_commands.Choice(name="Default - no special permissions", value="-default"),
        app_commands.Choice(name="Member - view, send messages, connect, speak", value="-member"),
        app_commands.Choice(name="Admin - full Administrator permission", value="-admin"),
    ])
    @commands.has_permissions(manage_roles=True)
    async def create_role(self, ctx: commands.Context, name: str, color: str = "default", perm_level: str = "default"):
        if ctx.interaction is None:
            raw_text = ctx.message.content
            cmd_used = ctx.invoked_with
            match = re.search(re.escape(cmd_used), raw_text, re.IGNORECASE)
            
            if match:
                raw_args = raw_text[match.end():].strip()
                if raw_args:
                    perm_match = re.search(r'(?:\s+|^)-\S+', raw_args)
                    if perm_match:
                        perm_level = perm_match.group().strip()
                        raw_args = (raw_args[:perm_match.start()] + raw_args[perm_match.end():]).strip()

                    if "," in raw_args:
                        parts = raw_args.split(",", 1)
                        name = parts[0].strip()
                        color = parts[1].strip()
                    else:
                        name = raw_args.strip()
                        color = "default"

        role_color = parse_color(color)
        if role_color is None:
            return await ctx.send(embed=discord.Embed(
                description=f"❌ Invalid color `{color}`. Use standard/light/dark color names or a hex code (e.g. `#FF0000`).",
                color=discord.Color.red()
            ))

        perm_lower = perm_level.lower()

        if perm_lower in ("default", "-default"):
            perms = discord.Permissions()
            display_perm = "default"
        elif perm_lower == "-member":
            perms = discord.Permissions(view_channel=True, send_messages=True, connect=True, speak=True)
            display_perm = "member"
        elif perm_lower == "-admin":
            perms = discord.Permissions(administrator=True)
            display_perm = "admin"
        else:
            return await ctx.send(embed=discord.Embed(
                description=f"❌ Invalid permission flag `{perm_level}`. Permission presets must include a hyphen prefix: `-member` or `-admin`.",
                color=discord.Color.red()
            ))

        role = await ctx.guild.create_role(name=name, permissions=perms, color=role_color)
        
        embed_color = role.color if role.color.value != 0 else discord.Color.green()
        await ctx.send(embed=discord.Embed(
            description=f"✅ Created role **{role.name}** with **{display_perm}** permissions.",
            color=embed_color
        ))

    @commands.hybrid_command(name="giverole", aliases=["gr"], description="Assign a role to a member (optional timed duration, max 1y).")
    @app_commands.describe(member="Member to give the role to", role_args="The role name and optional duration, max 1y (e.g. 'Admin 1d', 'VIP 30d')")
    @commands.has_permissions(manage_roles=True)
    async def give_role(self, ctx, member: discord.Member, *, role_args: str):
        args_split = role_args.rsplit(' ', 1)
        role_name = role_args
        duration = None
        seconds = None

        if len(args_split) == 2:
            potential_duration = args_split[1]
            parsed = parse_time(potential_duration)
            if parsed:
                role_name = args_split[0]
                duration = potential_duration
                seconds = parsed

        role, error = find_role(ctx.guild, role_name)
        if not role:
            await ctx.send(embed=discord.Embed(description=f"❌ {error}", color=discord.Color.red()))
            return

        if seconds and seconds > MAX_TIMED_ROLE_SECONDS:
            await ctx.send(embed=discord.Embed(
                description="❌ Timed role duration cannot exceed **1 year** (`1y` / `365d`).",
                color=discord.Color.red(),
            ))
            return

        await member.add_roles(role)
        guild_id = str(ctx.guild.id)

        if duration and seconds:
            end_time = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
            await add_timed_role(guild_id, member.id, role.id, end_time)

            await ctx.send(embed=discord.Embed(description=f"✅ Assigned **{role.name}** to **{member.display_name}** for `{duration}`.", color=discord.Color.green()))
            await asyncio.sleep(seconds)

            try:
                await member.remove_roles(role)
            except Exception:
                pass
            await remove_timed_role(guild_id, member.id, role.id)
            return

        await ctx.send(embed=discord.Embed(description=f"✅ Assigned **{role.name}** to **{member.display_name}** permanently.", color=discord.Color.green()))

    @commands.hybrid_command(name="removerole", aliases=["rr"], description="Remove a role from a member.")
    @commands.has_permissions(manage_roles=True)
    @app_commands.describe(member="Member to remove the role from", role_name="Role to remove (names with spaces work)")
    @app_commands.autocomplete(role_name=role_autocomplete)
    async def remove_role(self, ctx, member: discord.Member, *, role_name: str):
        role, error = find_role(ctx.guild, role_name)
        if not role:
            return await ctx.send(embed=discord.Embed(description=f"❌ {error}", color=discord.Color.red()))

        if role not in member.roles:
            return await ctx.send(embed=discord.Embed(
                description=f"⚠️ {member.mention} doesn't have **{role.name}**.", color=discord.Color.gold()))

        try:
            await member.remove_roles(role, reason=f"Removed by {ctx.author}")
        except discord.Forbidden:
            return await ctx.send(embed=discord.Embed(
                description=f"❌ I can't remove **{role.name}**: it is higher than (or equal to) my highest role, or managed by an integration.",
                color=discord.Color.red()))

        await remove_timed_role(str(ctx.guild.id), member.id, role.id)
        await ctx.send(embed=discord.Embed(description=f"🗑️ Removed **{role.name}** from {member.mention}.", color=discord.Color.green()))

    @commands.hybrid_command(name="deleterole", aliases=["dr"], description="Delete a server role.")
    @commands.has_permissions(manage_roles=True)
    @app_commands.describe(role_name="Name of the role to delete")
    async def delete_role(self, ctx, *, role_name: str):
        role = discord.utils.get(ctx.guild.roles, name=role_name)
        
        if not role:
            try:
                role = await commands.RoleConverter().convert(ctx, role_name)
            except commands.RoleNotFound:
                return await ctx.send(embed=discord.Embed(
                    description=f"❌ No such role found: `{role_name}`.",
                    color=discord.Color.red()
                ))

        if role.is_default():
            return await ctx.send(embed=discord.Embed(
                description="❌ Cannot delete the `@everyone` role.",
                color=discord.Color.red()
            ))

        if role >= ctx.guild.me.top_role:
            return await ctx.send(embed=discord.Embed(
                description=f"❌ I cannot delete **{role.name}** because it is higher than or equal to my highest role.",
                color=discord.Color.red()
            ))

        if ctx.author != ctx.guild.owner and role >= ctx.author.top_role:
            return await ctx.send(embed=discord.Embed(
                description=f"❌ You cannot delete **{role.name}** because it is higher than or equal to your highest role.",
                color=discord.Color.red()
            ))

        if role.managed:
            return await ctx.send(embed=discord.Embed(
                description=f"❌ **{role.name}** is an integration-managed role and cannot be deleted manually.",
                color=discord.Color.red()
            ))

        embed = discord.Embed(
            title="Confirm Deletion",
            description=f"Are you sure you want to delete the role **{role.name}**?",
            color=discord.Color.red()
        )
        view = DeleteRoleView(ctx.author, role)
        view.message = await ctx.send(embed=embed, view=view)

async def setup(bot):
    await bot.add_cog(Role(bot))