import io
import re
import time
import asyncio
import os
import chat_exporter
from dotenv import load_dotenv
import discord
from view.theme import DARK_BLUE, DANGER, SUCCESS, WARNING
from view import layout as ui
from discord import app_commands
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReturnDocument

# Load environment variables
load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]

ticket_col = db["ticket_config"]

# ------------------ CONSTANTS ------------------ #
MAX_PANELS = 2           # maximum ticket panels a server can create
MAX_USER_TICKETS = 2     # maximum concurrent tickets one member can have open in a server
TICKET_COOLDOWN = 60     # seconds a member must wait between creating tickets
MAX_BUTTONS = 5          # a panel shown as buttons keeps to one row of 5
MAX_SELECT_OPTIONS = 25  # a panel shown as a dropdown menu can hold up to 25 options
DISPLAY_MODES = {"buttons": ("🔘", "Buttons"), "select": ("📋", "Dropdown menu")}
SELECT_PLACEHOLDER = "🎫 Select a ticket type to open one..."
MAX_QUESTIONS = 5        # Discord modals allow 5 inputs
MAX_QUESTION_LEN = 45    # Discord modal label limit
DEFAULT_COLOR = "#1F3F8F"  # dark blue (matches theme.DARK_BLUE)
_LEGACY_DEFAULT_COLOR = "#4169e1"  # old default saved in existing panels -> shown as the new default
DEFAULT_QUESTION = "What do you need help with?"
DEFAULT_WELCOME = "Thanks for opening a ticket! A staff member will be with you shortly."

# key -> (discord style, display name, emoji)
STYLE_INFO = {
    "primary":   (discord.ButtonStyle.primary,   "Blue",  "🔵"),
    "success":   (discord.ButtonStyle.success,   "Green", "🟢"),
    "secondary": (discord.ButtonStyle.secondary, "Grey",  "⚪"),
    "danger":    (discord.ButtonStyle.danger,    "Red",   "🔴"),
}
STYLE_ORDER = list(STYLE_INFO.keys())


# ------------------ DATA MODEL HELPERS ------------------ #
def make_question(text: str, required: bool = True) -> dict:
    return {"text": text.strip()[:MAX_QUESTION_LEN], "required": bool(required)}


def normalize_questions(b: dict) -> dict:
    """Old panels stored questions as plain strings (always required). Upgrade them in place."""
    out = []
    for q in b.get("questions") or []:
        if isinstance(q, str):
            q = {"text": q, "required": True}
        if isinstance(q, dict) and q.get("text"):
            out.append(make_question(q["text"], q.get("required", True)))
    b["questions"] = out[:MAX_QUESTIONS]
    return b


def question_line(q: dict) -> str:
    return f"{'🔴' if q.get('required', True) else '⚪'} {q['text']}"


def form_summary(b: dict) -> str:
    qs = b.get("questions") or []
    if not (b.get("form_enabled") and qs):
        return "Off"
    req = sum(1 for q in qs if q.get("required", True))
    return f"{len(qs)} question(s) · {req} required"


def default_button(key: str, label: str = "Support", emoji: str = "🎫") -> dict:
    return {
        "key": key,
        "label": label,
        "emoji": emoji,
        "style": "primary",
        "category_id": None,
        "roles": [],
        "welcome": DEFAULT_WELCOME,
        "form_enabled": True,
        "questions": [make_question(DEFAULT_QUESTION)],
    }


def normalize_panel(panel: dict) -> dict:
    """Migrates the old layout (num_buttons + button1..N) to the new `buttons` list."""
    if "buttons" in panel:
        for b in panel["buttons"]:
            normalize_questions(b)
        return panel

    buttons = []
    for i in range(1, panel.get("num_buttons", 1) + 1):
        old = panel.get(f"button{i}", {})
        b = default_button(f"button{i}", label=f"Button {i}", emoji=None)
        b.update({k: v for k, v in old.items() if k in ("label", "emoji", "category_id", "roles", "welcome")})
        b["style"] = STYLE_ORDER[(i - 1) % 4]   # keeps the look of already-deployed panels
        b["form_enabled"] = False
        b["questions"] = []
        buttons.append(b)

    for k in [k for k in panel if re.fullmatch(r"button\d+", k)]:
        panel.pop(k)
    panel.pop("num_buttons", None)
    panel["buttons"] = buttons
    return panel


def get_button(panel: dict, key: str):
    return next((b for b in panel.get("buttons", []) if b.get("key") == key), None)


def next_button_key(panel: dict) -> str:
    nums = [int(m.group(1)) for b in panel["buttons"] if (m := re.fullmatch(r"button(\d+)", b["key"]))]
    return f"button{max(nums, default=0) + 1}"


def parse_color(color_str: str) -> discord.Color:
    if not color_str or color_str.strip().lower() == _LEGACY_DEFAULT_COLOR:
        return DARK_BLUE
    color_str = color_str.strip().lstrip('#')
    try:
        return discord.Color(int(color_str, 16))
    except ValueError:
        return DARK_BLUE


def normalize_hex(value: str):
    value = (value or "").strip().lstrip("#")
    return f"#{value.upper()}" if re.fullmatch(r"[0-9a-fA-F]{6}", value) else None


def clean_emoji(value: str):
    """Returns the emoji if it looks valid, else None."""
    value = (value or "").strip()
    if not value:
        return None
    if discord.PartialEmoji.from_str(value).id:   # custom emoji <:name:id>
        return value
    return value if not value.isascii() else None  # plain text like "abc" is not an emoji


def display_mode(panel: dict) -> str:
    return panel.get("display") if panel.get("display") in DISPLAY_MODES else "buttons"


def max_items(panel: dict) -> int:
    return MAX_SELECT_OPTIONS if display_mode(panel) == "select" else MAX_BUTTONS


def button_display(b: dict) -> str:
    return f"{b.get('emoji') + ' ' if b.get('emoji') else ''}{b.get('label', 'Button')}"


def panel_issues(panel: dict, guild: discord.Guild = None):
    """Returns (blockers, warnings). Blockers stop deployment."""
    blockers, warnings = [], []

    def exists(cid):
        if not cid:
            return False
        return guild.get_channel(cid) is not None if guild else True

    if not exists(panel.get("channel_id")):
        blockers.append("Pick the **channel** to post the panel in.")
    for b in panel.get("buttons", []):
        if not exists(b.get("category_id")):
            blockers.append(f"**{b['label']}**: pick a ticket **category**.")
        elif not b.get("roles"):
            warnings.append(f"**{b['label']}**: no support roles set (only admins will see tickets).")
    return blockers, warnings


# ------------------ DATABASE HELPERS ------------------ #
async def load_guild_config(guild_id: str) -> dict:
    doc = await ticket_col.find_one({"_id": str(guild_id)}) or {"_id": str(guild_id)}
    doc.setdefault("ticket_counter", 0)
    panels = doc.setdefault("panels", {})
    for panel in panels.values():
        normalize_panel(panel)
    return doc


async def save_guild_config(guild_id: str, config: dict):
    # Never write ticket_counter back: the dashboard holds a stale copy and would
    # reset the counter (duplicate ticket numbers) every time you changed a setting.
    data = {k: v for k, v in config.items() if k not in ("_id", "ticket_counter")}
    await ticket_col.update_one({"_id": str(guild_id)}, {"$set": data}, upsert=True)


async def reset_guild_config(guild_id: str) -> dict:
    await ticket_col.update_one(
        {"_id": str(guild_id)},
        {"$set": {"panels": {}}, "$unset": {"transcript_channel_id": ""}},
        upsert=True
    )
    return await load_guild_config(guild_id)


async def get_next_ticket_number(guild_id: str) -> int:
    doc = await ticket_col.find_one_and_update(
        {"_id": str(guild_id)},
        {"$inc": {"ticket_counter": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER
    )
    return doc.get("ticket_counter", 1)


# ------------------ ADMIN & TICKET CONTROLS ------------------ #
def info_embed(text: str, color: discord.Color = DARK_BLUE, title: str = None) -> discord.Embed:
    return discord.Embed(title=title, description=text, color=color)


def is_ticket_channel(channel) -> bool:
    topic = getattr(channel, "topic", None) or ""
    return "Ticket Owner ID: " in topic


class ConfirmDeleteView(discord.ui.View):
    """Persistent (never expires, survives restarts): it keeps no state, it acts on the channel it is in."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Confirm Delete", style=discord.ButtonStyle.danger, custom_id="persistent_confirm_delete_btn")
    async def confirm_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_ticket_channel(interaction.channel):
            return await interaction.response.send_message(embed=info_embed("❌ This is not a ticket channel.", DANGER), ephemeral=True)
        await interaction.response.edit_message(
            embed=info_embed("🗑️ Deleting this ticket channel in 5 seconds...", DANGER), view=None)
        await asyncio.sleep(5)
        try:
            await interaction.channel.delete(reason=f"Ticket deleted by {interaction.user.name}")
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, custom_id="persistent_cancel_delete_btn")
    async def cancel_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        try:
            await interaction.message.delete()   # no "cancelled" message, the prompt just disappears
        except discord.HTTPException:
            pass


class TranscriptLinkView(discord.ui.View):
    """Kept only so the 'View Transcript' button on OLD transcript messages answers politely.

    The online viewer was removed: it relied on a third-party website and Discord's expiring
    attachment links, and it failed with an error. New transcripts have no such button; the saved
    .html file is simply opened in a browser.
    """
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="View Transcript", style=discord.ButtonStyle.primary, custom_id="persistent_transcript_view_btn")
    async def view_transcript(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            embed=info_embed("The online viewer was removed.\nDownload the attached **.html** file and open it in your browser to read the transcript.",
                             WARNING, "📄 Transcript"),
            ephemeral=True)


class AdminTicketControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger, emoji="🗑️", custom_id="persistent_admin_delete_btn")
    async def delete_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            embed=info_embed("Are you sure you want to delete this ticket channel?\nThis cannot be undone.", DANGER, "🗑️ Delete Ticket"),
            view=ConfirmDeleteView(), ephemeral=False)

    @discord.ui.button(label="Transcript", style=discord.ButtonStyle.secondary, emoji="📄", custom_id="persistent_admin_transcript_btn")
    async def save_transcript(self, interaction: discord.Interaction, button: discord.ui.Button):
        # 1) post a PUBLIC loading message (everyone in the ticket sees it), 2) edit that same message when done
        await interaction.response.send_message(
            embed=info_embed(f"⏳ {interaction.user.mention} is saving the transcript...", DARK_BLUE, "📄 Saving Transcript"))

        async def finish(text: str, color: discord.Color, title: str):
            await interaction.edit_original_response(embed=info_embed(text, color, title))

        guild_config = await load_guild_config(str(interaction.guild.id))
        trans_channel_id = guild_config.get("transcript_channel_id")
        if not trans_channel_id:
            return await finish("No transcript channel is configured for this server.", DANGER, "❌ Transcript Failed")

        trans_channel = interaction.guild.get_channel(trans_channel_id)
        if not trans_channel:
            return await finish("The configured transcript channel could not be found.", DANGER, "❌ Transcript Failed")

        try:
            transcript = await chat_exporter.export(
                interaction.channel,
                limit=500,
                tz_info="UTC",
                guild=interaction.guild,
                bot=interaction.client
            )
        except Exception as e:
            print(f"[ticket] transcript export failed: {e!r}")
            transcript = None

        if transcript is None:
            return await finish("Failed to generate the transcript.", DANGER, "❌ Transcript Failed")

        file = discord.File(
            io.BytesIO(transcript.encode("utf-8")),
            filename=f"transcript-{interaction.channel.name}.html"
        )

        embed = discord.Embed(
            title="Ticket Transcript Saved",
            description=(
                f"**Ticket Channel:** `{interaction.channel.name}`\n"
                f"**Saved By:** {interaction.user.mention}\n\n"
                "Download the attached **.html** file and open it in your browser to read it."
            ),
            color=DARK_BLUE
        )

        try:
            await trans_channel.send(embed=embed, file=file)
        except discord.HTTPException as e:
            return await finish(f"Couldn't send the transcript: {e.text}", DANGER, "❌ Transcript Failed")

        await finish(f"Transcript saved in {trans_channel.mention} by {interaction.user.mention}.", SUCCESS, "✅ Transcript Saved")

    @discord.ui.button(label="Reopen", style=discord.ButtonStyle.success, emoji="🔓", custom_id="persistent_admin_reopen_btn")
    async def reopen_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        owner_id = int(interaction.channel.topic.split("Ticket Owner ID: ")[1]) if interaction.channel.topic and "Ticket Owner ID: " in interaction.channel.topic else None
        if owner_id and (owner := interaction.guild.get_member(owner_id)):
            await interaction.channel.set_permissions(owner, read_messages=True, send_messages=True)
        await interaction.channel.send(embed=discord.Embed(title="🔓 Ticket Reopened", description=f"Ticket reopened by {interaction.user.mention}.", color=discord.Color.green()))
        await interaction.message.delete()


class ConfirmCloseView(discord.ui.View):
    """Persistent (never expires, survives restarts): stateless, acts on the channel it is in."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Confirm Close", style=discord.ButtonStyle.danger, custom_id="persistent_confirm_close_btn")
    async def confirm_close(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_ticket_channel(interaction.channel):
            return await interaction.response.send_message(embed=info_embed("❌ This is not a ticket channel.", DANGER), ephemeral=True)
        owner_id = int(interaction.channel.topic.split("Ticket Owner ID: ")[1]) if interaction.channel.topic and "Ticket Owner ID: " in interaction.channel.topic else None
        if owner_id and (owner := interaction.guild.get_member(owner_id)):
            await interaction.channel.set_permissions(owner, read_messages=False)

        close_embed = discord.Embed(
            title="🔒 Ticket Closed",
            description=f"Ticket closed by {interaction.user.mention}.",
            color=DARK_BLUE
        )
        await interaction.response.edit_message(content=None, embed=close_embed, view=None)

        admin_embed = discord.Embed(
            title="🛠️ Admin Controls",
            description="Select an admin control action below.",
            color=DARK_BLUE
        )
        await interaction.channel.send(embed=admin_embed, view=AdminTicketControlView())

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, custom_id="persistent_cancel_close_btn")
    async def cancel_close(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        try:
            await interaction.message.delete()   # no "cancelled" message, the prompt just disappears
        except discord.HTTPException:
            pass


def confirm_close_embed() -> discord.Embed:
    return info_embed("Are you sure you want to close this ticket?", WARNING, "🔒 Close Ticket")


class CloseTicketView(discord.ui.View):
    """Close + Claim buttons under the ticket's welcome message (persistent).

    `claimed_by` is only used when the message is re-sent after a claim (it greys the Claim button out
    and shows who has the ticket); the registered persistent instance is always built without it.
    """
    def __init__(self, claimed_by: str = None, show_claim: bool = True):
        super().__init__(timeout=None)
        if not show_claim:
            self.remove_item(self.claim_ticket)      # panel has the claim button switched off
        elif claimed_by:
            self.claim_ticket.label = f"Claimed by {claimed_by}"[:80]
            self.claim_ticket.disabled = True
            self.claim_ticket.style = discord.ButtonStyle.secondary

    @discord.ui.button(label="Close Ticket", style=discord.ButtonStyle.danger, custom_id="persistent_close_ticket_btn")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(embed=confirm_close_embed(), view=ConfirmCloseView(), ephemeral=False)

    @discord.ui.button(label="Claim", style=discord.ButtonStyle.success, emoji="🙋", custom_id="persistent_claim_ticket_btn")
    async def claim_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Only admins can claim a ticket.
        perms = getattr(interaction.user, "guild_permissions", None)
        if not perms or not perms.administrator:
            return await interaction.response.send_message(
                embed=info_embed("Only **admins** can claim a ticket.", DANGER), ephemeral=True)

        # The button is replaced by a greyed-out "Claimed by ..." one, so it can't be claimed twice.
        await interaction.response.edit_message(view=CloseTicketView(claimed_by=interaction.user.display_name))
        await interaction.channel.send(embed=info_embed(f"🙋 Ticket claimed by {interaction.user.mention}", SUCCESS))


# ------------------ TICKET CREATION LOGIC ------------------ #
_ticket_cooldowns: dict[tuple[int, int], float] = {}   # (guild_id, user_id) -> monotonic expiry
_creating_tickets: set[tuple[int, int]] = set()        # guards against rapid double-click race conditions


def get_user_ticket_channels(guild: discord.Guild, user_id: int) -> list[discord.TextChannel]:
    """All existing ticket channels in `guild` owned by `user_id`."""
    uid_str = str(user_id)
    out = []
    for ch in guild.text_channels:
        if ch.topic and "Ticket Owner ID: " in ch.topic:
            owner_part = ch.topic.split("Ticket Owner ID: ", 1)[1].splitlines()[0].strip()
            if owner_part == uid_str:
                out.append(ch)
    return out


def check_ticket_limits(guild: discord.Guild, user: discord.abc.User) -> str | None:
    """Returns an error message if `user` hit the concurrent ticket cap or creation cooldown, else None."""
    key = (guild.id, user.id)
    if key in _creating_tickets:
        return "⏳ Your ticket is already being created — please wait a moment."

    existing = get_user_ticket_channels(guild, user.id)
    if len(existing) >= MAX_USER_TICKETS:
        visible = [ch.mention for ch in existing if ch.permissions_for(user).view_channel]
        where = f" ({', '.join(visible)})" if visible else ""
        return (
            f"❌ You already have **{len(existing)}/{MAX_USER_TICKETS}** active tickets{where}. "
            "Please wait until one is resolved before creating another."
        )

    now_mono = time.monotonic()
    until = _ticket_cooldowns.get(key, 0.0)
    if now_mono < until:
        retry_ts = int(time.time() + (until - now_mono)) + 1
        return f"⏳ You are on ticket cooldown — you can open another ticket <t:{retry_ts}:R>."
    return None


class TicketFormModal(discord.ui.Modal):
    """The form users fill in after clicking a ticket button. Optional questions can be left empty."""

    def __init__(self, panel: dict, btn: dict):
        super().__init__(title=button_display(btn)[:45] or "Open a Ticket")
        self.panel = panel
        self.btn = btn
        self.questions = btn.get("questions", [])[:MAX_QUESTIONS]
        self.inputs = []
        for q in self.questions:
            required = q.get("required", True)
            label = q["text"]
            if not required:
                label = (label if len(label) <= 33 else label[:32] + "…") + " (optional)"
            ti = discord.ui.TextInput(
                label=label[:45],
                style=discord.TextStyle.short,
                placeholder="Type your answer here..." if required else "Optional - you can leave this empty",
                max_length=150,
                required=required
            )
            self.add_item(ti)
            self.inputs.append(ti)

    async def on_submit(self, interaction: discord.Interaction):
        answers = [(q["text"], ti.value) for q, ti in zip(self.questions, self.inputs)]
        await create_ticket(interaction, self.panel, self.btn, answers)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        print(f"[ticket] form error: {error!r}")
        msg = "Something went wrong while creating your ticket. Please try again."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)


async def reset_panel_select(message: discord.Message, panel_id: str, panel: dict):
    """A dropdown keeps showing the chosen option; put the panel back to its fresh state so the
    same option can be picked again."""
    try:
        await message.edit(view=build_panel_deploy_view(panel_id, panel))
    except discord.HTTPException:
        pass


async def handle_ticket_button(interaction: discord.Interaction, panel_id: str, button_key: str, from_select: bool = False):
    """Entry point when a user clicks a ticket button / picks a ticket option on a deployed panel."""
    guild_config = await load_guild_config(str(interaction.guild.id))
    panel = guild_config.get("panels", {}).get(panel_id)
    btn = get_button(panel, button_key) if panel else None

    if not panel or not btn:
        return await interaction.response.send_message("This panel is no longer configured.", ephemeral=True)

    if from_select and interaction.message:
        asyncio.create_task(reset_panel_select(interaction.message, panel_id, panel))

    limit_err = check_ticket_limits(interaction.guild, interaction.user)
    if limit_err:
        return await interaction.response.send_message(limit_err, ephemeral=True)

    # Form enabled -> ask the questions first; the ticket is created when the form is submitted.
    if btn.get("form_enabled") and btn.get("questions"):
        return await interaction.response.send_modal(TicketFormModal(panel, btn))

    await create_ticket(interaction, panel, btn)


async def create_ticket(interaction: discord.Interaction, panel: dict, btn: dict, answers: list = None):
    guild = interaction.guild
    limit_err = check_ticket_limits(guild, interaction.user)
    if limit_err:
        return await interaction.response.send_message(limit_err, ephemeral=True)

    key = (guild.id, interaction.user.id)
    _creating_tickets.add(key)
    try:
        await interaction.response.send_message("Creating ticket...", ephemeral=True)

        support_role_ids = btn.get("roles", [])
        welcome_desc = btn.get("welcome") or DEFAULT_WELCOME

        category = guild.get_channel(btn.get("category_id") or 0)
        if not isinstance(category, discord.CategoryChannel):
            return await interaction.edit_original_response(content="The ticket category for this button could not be found.")

        counter = await get_next_ticket_number(str(guild.id))
        formatted_number = f"{counter:04d}"
        channel_name = f"ticket-{formatted_number}"

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(read_messages=False),
            interaction.user: discord.PermissionOverwrite(read_messages=True, send_messages=True, attach_files=True, embed_links=True),
            guild.me: discord.PermissionOverwrite(read_messages=True, send_messages=True, manage_channels=True)
        }

        for role_id in support_role_ids:
            if role := guild.get_role(role_id):
                overwrites[role] = discord.PermissionOverwrite(read_messages=True, send_messages=True, attach_files=True, embed_links=True)

        try:
            ticket_channel = await guild.create_text_channel(
                name=channel_name, category=category, overwrites=overwrites,
                topic=f"Ticket Owner ID: {interaction.user.id}",
                reason=f"Ticket #{formatted_number} created by {interaction.user.name}"
            )
        except discord.Forbidden:
            return await interaction.edit_original_response(content="I don't have permission to create channels in that category.")
        except discord.HTTPException as e:
            return await interaction.edit_original_response(content=f"Couldn't create the ticket channel: {e.text}")

        _ticket_cooldowns[key] = time.monotonic() + TICKET_COOLDOWN
        if len(_ticket_cooldowns) > 2000:
            now_mono = time.monotonic()
            for k, exp in list(_ticket_cooldowns.items()):
                if exp <= now_mono:
                    _ticket_cooldowns.pop(k, None)

        embed_color = parse_color(panel.get("embed_color"))
        welcome_embed = discord.Embed(title=f"Ticket #{formatted_number}", description=welcome_desc, color=embed_color)
        welcome_embed.set_footer(text="Click the button below to close this ticket.")
        embeds = [welcome_embed]

        # The user's form answers are posted straight into the new ticket channel.
        if answers:
            form_embed = discord.Embed(title="📋 Ticket Information", color=embed_color)
            form_embed.set_author(name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url)
            for question, answer in answers:
                form_embed.add_field(name=question[:256], value=answer[:1024] or "*Not answered*", inline=False)
            embeds.append(form_embed)

        await ticket_channel.send(embeds=embeds, view=CloseTicketView(show_claim=panel.get("claim_enabled", True)),
                                  allowed_mentions=discord.AllowedMentions.none())
        await interaction.edit_original_response(content=f"Ticket created! Head over to {ticket_channel.mention}")
    finally:
        _creating_tickets.discard(key)


def build_live_panel_embed(panel: dict) -> discord.Embed:
    embed = discord.Embed(
        title=panel.get("name", "Panel"),
        description=panel.get("description", "Select a button below to open a ticket."),
        color=parse_color(panel.get("embed_color"))
    )
    footer = (panel.get("footer") or "").strip()
    if footer:
        embed.set_footer(text=footer[:2048])
    return embed


def build_panel_deploy_view(panel_id: str, panel: dict, disabled: bool = False) -> discord.ui.View:
    """The live panel: a row of buttons or ONE dropdown menu, depending on the panel's display style."""
    view = discord.ui.View(timeout=None)
    buttons = panel.get("buttons", [])
    if display_mode(panel) == "select":
        options = []
        for b in buttons[:MAX_SELECT_OPTIONS]:
            kwargs = dict(label=(b.get("label") or "Open Ticket")[:100], value=b["key"])
            if b.get("description"):
                kwargs["description"] = b["description"][:100]
            if b.get("emoji"):
                kwargs["emoji"] = b["emoji"]
            options.append(discord.SelectOption(**kwargs))
        view.add_item(discord.ui.Select(
            placeholder=SELECT_PLACEHOLDER, options=options, min_values=1, max_values=1,
            custom_id=f"tkt_select:{panel_id}", disabled=disabled))
        return view

    for b in buttons[:MAX_BUTTONS]:
        style = STYLE_INFO.get(b.get("style"), STYLE_INFO["primary"])[0]
        view.add_item(discord.ui.Button(
            label=b.get("label", "Open Ticket"),
            emoji=b.get("emoji") or None,
            style=style,
            custom_id=f"tkt_create:{panel_id}:{b['key']}",
            disabled=disabled
        ))
    return view


# ------------------ EMBED BUILDERS ------------------ #
def _bar(done: int, total: int, width: int = 10) -> str:
    filled = round(width * done / total) if total else width
    return "█" * filled + "░" * (width - filled)


def build_dashboard_embed(guild_config: dict) -> discord.Embed:
    panels = guild_config.get("panels", {})
    live = sum(1 for p in panels.values() if p.get("message_id"))

    howto = ui.section(
        "📖 How to set up",
        "`1` ➕ Create a panel from the menu below",
        "`2` 🔘 Edit its options (category, roles, form)",
        "`3` 🚀 Pick a channel and a style (buttons or dropdown), then **Deploy**",
    )
    t_chan = f"<#{guild_config['transcript_channel_id']}>" if guild_config.get("transcript_channel_id") else "❌ Not set"
    global_settings = ui.section("🌐 Global Settings", ui.line("Transcript channel", t_chan))

    if panels:
        blocks = []
        for p in list(panels.values())[:10]:
            blockers, _ = panel_issues(p)
            if blockers:
                status = "⚠️ needs setup"
            elif p.get("message_id"):
                status = f"🟢 live in <#{p.get('deployed_channel_id')}>"
            else:
                status = "⚪ not deployed"
            icon, mode_name = DISPLAY_MODES[display_mode(p)]
            blocks.append("\n".join([
                f"**🎫 {p.get('name', 'Panel')}**",
                ui.line("Options", f"{len(p['buttons'])} · {icon} {mode_name}"),
                ui.line("Status", status),
            ]))
        if len(panels) > 10:
            blocks.append(f"*…and {len(panels) - 10} more*")
        panel_list = ui.section(f"📋 Panels ({len(panels)}/{MAX_PANELS} · {live} live)", ui.items(blocks))
    else:
        panel_list = ui.section("📋 Panels", "*No panels yet. Use the menu below to create one!*")

    return ui.embed("🎫 Ticket System Dashboard", howto, global_settings, panel_list,
                    color=DARK_BLUE, footer="Only administrators can use this menu • Everything saves instantly")


def build_panel_embed(guild_config: dict, panel_id: str) -> discord.Embed:
    panel = guild_config["panels"][panel_id]
    p_chan = f"<#{panel['channel_id']}>" if panel.get("channel_id") else "❌ Not set"
    status = f"🟢 Live in <#{panel.get('deployed_channel_id')}>" if panel.get("message_id") else "⚪ Not deployed yet"
    icon, mode_name = DISPLAY_MODES[display_mode(panel)]

    settings = ui.section(
        "⚙️ Panel Settings",
        ui.line("Title", f"**{panel.get('name', 'Panel')}**"),
        ui.line("Description", ui.clip(panel.get("description") or "*No description*", 250)),
        ui.line("Post in", p_chan),
        ui.line("Style", f"{icon} **{mode_name}** — members open a ticket with a {'button' if display_mode(panel) == 'buttons' else 'dropdown option'}"),
        ui.line("Color", f"`{panel.get('embed_color', DEFAULT_COLOR)}`"),
        ui.line("Footer", f"`{ui.clip(panel['footer'], 100)}`" if panel.get("footer") else "*None*"),
        ui.line("Claim button", "🟢 **ON** — admins can claim a ticket" if panel.get("claim_enabled", True) else "🔴 **OFF** — tickets have no claim button"),
        ui.line("Status", status),
    )

    blocks = []
    for i, b in enumerate(panel["buttons"], 1):
        cat = f"<#{b['category_id']}>" if b.get("category_id") else "❌ none"
        style_emoji = STYLE_INFO.get(b.get("style"), STYLE_INFO["primary"])[2]
        roles = " ".join(f"<@&{r}>" for r in b.get("roles", [])) or "⚠️ none"
        rows = [
            f"**{i}. {button_display(b)}**" + (f" {style_emoji}" if display_mode(panel) == "buttons" else ""),
            ui.line("Category", cat),
            ui.line("Support roles", roles),
            ui.line("Form", form_summary(b)),
        ]
        if display_mode(panel) == "select":
            rows.insert(1, ui.line("Dropdown text", b.get("description") or "*none*"))
        blocks.append("\n".join(rows))
    options = ui.section(f"🔘 Options ({len(panel['buttons'])}/{max_items(panel)})", ui.items(blocks))

    blockers, warnings = panel_issues(panel)
    total = 1 + len(panel["buttons"])
    done = total - len(blockers)
    todo = [f"❌ {t}" for t in blockers] + [f"⚠️ {t}" for t in warnings]
    checklist = ui.section(
        f"📝 Setup Checklist  `{_bar(done, total)}` {done}/{total}",
        "\n".join(todo) if todo else "✅ Everything is set. Hit **Deploy Panel** to post it!")

    return ui.embed(f"🎫 {panel.get('name', 'Panel')}", settings, options, checklist,
                    color=parse_color(panel.get("embed_color")), author="Dashboard › Panel",
                    footer="Everything saves instantly")


def build_button_embed(guild_config: dict, panel_id: str, key: str) -> discord.Embed:
    panel = guild_config["panels"][panel_id]
    b = get_button(panel, key)
    style_name, style_emoji = STYLE_INFO.get(b.get("style"), STYLE_INFO["primary"])[1:]
    in_select = display_mode(panel) == "select"

    appearance = ui.section(
        "🎨 Appearance",
        ui.line("Label", f"**{b.get('label')}**"),
        ui.line("Emoji", b.get("emoji") or "None"),
        ui.line("Color", f"{style_emoji} {style_name}" + ("  *(only used when the panel is shown as buttons)*" if in_select else "")),
        ui.line("Dropdown text", b.get("description") or "*none*") if in_select else "",
    )
    cat = f"<#{b['category_id']}>" if b.get("category_id") else "❌ Not set"
    roles = " ".join(f"<@&{r}>" for r in b.get("roles", [])) or "⚠️ None"
    tickets = ui.section("🎟️ Tickets", ui.line("Category", cat), ui.line("Support roles", roles))

    welcome_text = b.get("welcome") or DEFAULT_WELCOME
    welcome = ui.section("👋 Welcome Message", f"> {ui.clip(welcome_text, 500)}")

    qs = b.get("questions") or []
    if b.get("form_enabled") and qs:
        body = "\n".join(f"`{i}.` {question_line(q)}" for i, q in enumerate(qs, 1))
        form = ui.section(f"📋 Form — ON ({form_summary(b)})", body, "🔴 required · ⚪ optional")
    else:
        form = ui.section("📋 Form — OFF", "The ticket is created instantly when it is chosen.")

    return ui.embed(f"🔘 {button_display(b)}", appearance, tickets, welcome, form,
                    color=parse_color(panel.get("embed_color")),
                    author=f"Dashboard › {panel.get('name', 'Panel')} › Option", footer="Everything saves instantly")


def build_questions_embed(guild_config: dict, panel_id: str, key: str, selected: int) -> discord.Embed:
    panel = guild_config["panels"][panel_id]
    b = get_button(panel, key)
    qs = b.get("questions") or []
    intro = ui.section("ℹ️ How it works",
                       "Members answer these in a pop-up before their ticket is created.",
                       "Pick a question in the menu, then edit it or flip **required / optional**.")
    if qs:
        lines = []
        for i, q in enumerate(qs):
            pointer = "▶" if i == selected else "\u2003"
            tag = "**Required**" if q.get("required", True) else "Optional"
            lines.append(f"{pointer} `{i + 1}.` {question_line(q)} — {tag}")
        questions = ui.section(f"❓ Questions ({len(qs)}/{MAX_QUESTIONS})", "\n".join(lines))
    else:
        questions = ui.section("❓ Questions (0)", "*No questions yet. Press **Add**.*")
    state = "ON" if b.get("form_enabled") and qs else "OFF"
    return ui.embed(f"📋 Form Questions — {button_display(b)}", intro, questions,
                    color=parse_color(panel.get("embed_color")),
                    author=f"Dashboard › {panel.get('name', 'Panel')} › {b.get('label')} › Questions",
                    footer=f"Form is {state} • max {MAX_QUESTIONS} questions • {MAX_QUESTION_LEN} characters each (Discord limits)")


# ------------------ PREVIEW BUILDERS ------------------ #
def build_panel_preview_view(panel: dict) -> discord.ui.View:
    """Same buttons / dropdown as the live panel, but greyed out (preview only)."""
    try:
        view = build_panel_deploy_view("preview", panel, disabled=True)
    except (TypeError, ValueError):   # e.g. an invalid emoji: fall back to plain labels
        view = discord.ui.View(timeout=300)
        for b in panel.get("buttons", [])[:MAX_BUTTONS]:
            view.add_item(discord.ui.Button(label=b.get("label", "Open Ticket"), disabled=True))
    view.timeout = 300
    return view


def build_ticket_preview_embeds(panel: dict, btn: dict, user: discord.abc.User) -> list:
    """What the user sees inside a freshly created ticket (welcome + their form answers)."""
    color = parse_color(panel.get("embed_color"))
    welcome = discord.Embed(title="Ticket #0001", description=btn.get("welcome") or DEFAULT_WELCOME, color=color)
    welcome.set_footer(text="Click the button below to close this ticket.")
    embeds = [welcome]
    if btn.get("form_enabled") and btn.get("questions"):
        form = discord.Embed(title="📋 Ticket Information", color=color)
        form.set_author(name=user.display_name, icon_url=user.display_avatar.url)
        for q in btn["questions"]:
            tag = "" if q.get("required", True) else " (optional)"
            form.add_field(name=f"{q['text']}{tag}"[:256], value="*(the user's answer appears here)*", inline=False)
        embeds.append(form)
    return embeds


async def send_preview(interaction: discord.Interaction, header: str, embeds: list, view: discord.ui.View = None):
    """Ephemeral preview: only the admin who clicked sees it. Nothing is posted publicly."""
    banner = info_embed(f"{header}\n*Preview only — nothing was posted or saved.*", DARK_BLUE, "👁️ Preview")
    await interaction.response.send_message(embeds=[banner, *embeds][:10], view=view or discord.utils.MISSING, ephemeral=True)


# ------------------ UI HELPERS ------------------ #
async def show(interaction: discord.Interaction, embed: discord.Embed, view: discord.ui.View):
    await interaction.response.edit_message(content=None, embed=embed, view=view)


def make_channel_select(placeholder, channel_types, current_id, row, callback, channel_cls):
    kwargs = dict(channel_types=channel_types, placeholder=placeholder, row=row)
    sel = None
    if current_id:
        try:
            sel = discord.ui.ChannelSelect(default_values=[discord.Object(id=current_id, type=channel_cls)], **kwargs)
        except (TypeError, ValueError):
            sel = None
    sel = sel or discord.ui.ChannelSelect(**kwargs)
    sel.callback = callback
    return sel


def make_role_select(placeholder, current_ids, row, callback):
    kwargs = dict(placeholder=placeholder, min_values=0, max_values=10, row=row)
    sel = None
    if current_ids:
        try:
            sel = discord.ui.RoleSelect(default_values=[discord.Object(id=r, type=discord.Role) for r in current_ids[:10]], **kwargs)
        except (TypeError, ValueError):
            sel = None
    sel = sel or discord.ui.RoleSelect(**kwargs)
    sel.callback = callback
    return sel


class ConfigView(discord.ui.View):
    """Base for all dashboard views. Only administrators can click."""

    def __init__(self, guild_config: dict, timeout: float = 600):
        super().__init__(timeout=timeout)
        self.guild_config = guild_config

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.guild_permissions.administrator:
            return True
        await interaction.response.send_message("Only administrators can use this menu.", ephemeral=True)
        return False


# ------------------ MODALS ------------------ #
class PanelTextModal(discord.ui.Modal):
    """Create a panel (panel_id=None) or edit its title / description / color."""

    def __init__(self, guild_config: dict, panel_id: str = None):
        is_new = panel_id is None
        super().__init__(title="Create New Panel" if is_new else "Edit Panel")
        self.guild_config = guild_config
        self.panel_id = panel_id
        panel = {} if is_new else guild_config["panels"][panel_id]

        self.name_input = discord.ui.TextInput(label="Panel Title", default=panel.get("name", "Support Tickets"), max_length=50)
        self.desc_input = discord.ui.TextInput(label="Panel Description", style=discord.TextStyle.paragraph,
                                               default=panel.get("description", "Click a button below to open a ticket."), max_length=500)
        self.color_input = discord.ui.TextInput(label="Embed Color (hex)", default=panel.get("embed_color", DEFAULT_COLOR),
                                                placeholder="#4169E1", max_length=7, required=False)
        self.footer_input = discord.ui.TextInput(label="Footer (small text under the panel)", default=panel.get("footer") or None,
                                                 placeholder="Leave empty for no footer", max_length=100, required=False)
        for item in (self.name_input, self.desc_input, self.color_input, self.footer_input):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        color = normalize_hex(self.color_input.value)
        if self.panel_id is None:
            if len(self.guild_config.get("panels", {})) >= MAX_PANELS:
                return await interaction.response.send_message(
                    f"❌ You can only create up to **{MAX_PANELS}** ticket panels.", ephemeral=True)
            self.panel_id = f"panel_{int(time.time())}"
            self.guild_config["panels"][self.panel_id] = {
                "name": self.name_input.value,
                "description": self.desc_input.value,
                "embed_color": color or DEFAULT_COLOR,
                "footer": self.footer_input.value.strip() or None,
                "channel_id": None,
                "buttons": [default_button("button1")],   # starts with a ready-to-use "Support" button
            }
        else:
            panel = self.guild_config["panels"][self.panel_id]
            panel["name"] = self.name_input.value
            panel["description"] = self.desc_input.value
            panel["footer"] = self.footer_input.value.strip() or None
            if color:
                panel["embed_color"] = color

        await save_guild_config(interaction.guild.id, self.guild_config)
        await show(interaction, build_panel_embed(self.guild_config, self.panel_id), PanelView(self.guild_config, self.panel_id))
        if self.color_input.value.strip() and not color:
            await interaction.followup.send("⚠️ That color isn't a valid 6-digit hex code, so the previous color was kept.", ephemeral=True)


class ButtonTextModal(discord.ui.Modal):
    def __init__(self, guild_config: dict, panel_id: str, key: str):
        super().__init__(title="Edit Button")
        self.guild_config = guild_config
        self.panel_id = panel_id
        self.key = key
        b = get_button(guild_config["panels"][panel_id], key)

        self.label_input = discord.ui.TextInput(label="Button Label", default=b.get("label"), max_length=30)
        self.emoji_input = discord.ui.TextInput(label="Emoji (optional)", default=b.get("emoji"), placeholder="🎫", max_length=40, required=False)
        self.desc_input = discord.ui.TextInput(label="Dropdown description (optional)", default=b.get("description") or None,
                                               placeholder="Short text shown under the name when the panel is a dropdown", max_length=100, required=False)
        self.welcome_input = discord.ui.TextInput(label="Welcome Message (shown inside the ticket)", style=discord.TextStyle.paragraph,
                                                  default=b.get("welcome") or DEFAULT_WELCOME, max_length=1000)
        for item in (self.label_input, self.emoji_input, self.desc_input, self.welcome_input):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        b = get_button(self.guild_config["panels"][self.panel_id], self.key)
        b["label"] = self.label_input.value
        b["welcome"] = self.welcome_input.value
        b["description"] = self.desc_input.value.strip() or None

        raw_emoji = self.emoji_input.value.strip()
        emoji = clean_emoji(raw_emoji)
        b["emoji"] = emoji

        await save_guild_config(interaction.guild.id, self.guild_config)
        await show(interaction, build_button_embed(self.guild_config, self.panel_id, self.key),
                   ButtonConfigView(self.guild_config, self.panel_id, self.key))
        if raw_emoji and not emoji:
            await interaction.followup.send("⚠️ That doesn't look like an emoji, so it was ignored.", ephemeral=True)


class QuestionModal(discord.ui.Modal):
    """Add a question (index=None) or edit one, including whether it is required."""

    def __init__(self, guild_config: dict, panel_id: str, key: str, index: int = None):
        super().__init__(title="Add Question" if index is None else "Edit Question")
        self.guild_config = guild_config
        self.panel_id = panel_id
        self.key = key
        self.index = index
        b = get_button(guild_config["panels"][panel_id], key)
        current = b["questions"][index] if index is not None else {"text": "", "required": True}

        self.text_input = discord.ui.TextInput(label="Question", default=current["text"] or None,
                                               placeholder="e.g. What is your problem?", max_length=MAX_QUESTION_LEN)
        self.required_input = discord.ui.TextInput(label="Required? (yes / no)", default="yes" if current["required"] else "no",
                                                   placeholder="yes = must answer, no = can skip", max_length=3)
        self.add_item(self.text_input)
        self.add_item(self.required_input)

    async def on_submit(self, interaction: discord.Interaction):
        b = get_button(self.guild_config["panels"][self.panel_id], self.key)
        required = self.required_input.value.strip().lower() not in ("no", "n", "false", "0", "optional")
        q = make_question(self.text_input.value, required)
        if self.index is None:
            if len(b["questions"]) >= MAX_QUESTIONS:
                return await interaction.response.send_message(f"❌ You can only have {MAX_QUESTIONS} questions.", ephemeral=True)
            b["questions"].append(q)
            sel = len(b["questions"]) - 1
            b["form_enabled"] = True
        else:
            b["questions"][self.index] = q
            sel = self.index
        await save_guild_config(interaction.guild.id, self.guild_config)
        await show(interaction, build_questions_embed(self.guild_config, self.panel_id, self.key, sel),
                   QuestionsView(self.guild_config, self.panel_id, self.key, sel))


# ------------------ DASHBOARD (HOME) ------------------ #
class TicketDashboardView(ConfigView):
    def __init__(self, guild_config: dict):
        super().__init__(guild_config)

        panels = guild_config.get("panels", {})
        options = []
        if len(panels) < MAX_PANELS:
            options.append(discord.SelectOption(label="Create New Panel", value="create_new", emoji="➕",
                                                description="Set up a new ticket panel"))
        for p_id, p in list(panels.items())[:24]:
            state = "Live" if p.get("message_id") else "Not deployed"
            options.append(discord.SelectOption(label=p.get("name", "Unnamed Panel")[:100], value=p_id, emoji="🎫",
                                                description=f"{len(p['buttons'])} button(s) • {state}"))

        select = discord.ui.Select(placeholder="Select a panel to edit, or create a new one...", options=options, row=0)
        select.callback = self.panel_select_callback
        self.add_item(select)

    async def panel_select_callback(self, interaction: discord.Interaction):
        selected = interaction.data["values"][0]
        if selected == "create_new":
            await interaction.response.send_modal(PanelTextModal(self.guild_config))
        else:
            await show(interaction, build_panel_embed(self.guild_config, selected), PanelView(self.guild_config, selected))

    @discord.ui.button(label="Global Settings", style=discord.ButtonStyle.secondary, emoji="🌐", row=1)
    async def gen_settings(self, interaction: discord.Interaction, button: discord.ui.Button):
        await show(interaction, build_dashboard_embed(self.guild_config), GlobalSettingsView(self.guild_config))


# ------------------ PANEL EDITOR (one screen) ------------------ #
async def deploy_panel(interaction: discord.Interaction, guild_config: dict, panel_id: str):
    panel = guild_config["panels"][panel_id]
    blockers, _ = panel_issues(panel, interaction.guild)
    if blockers:
        return await interaction.response.send_message("❌ Can't deploy yet:\n" + "\n".join(f"• {b}" for b in blockers), ephemeral=True)

    channel = interaction.guild.get_channel(panel["channel_id"])
    if not isinstance(channel, discord.TextChannel):
        return await interaction.response.send_message("❌ The selected channel must be a text channel.", ephemeral=True)

    await interaction.response.defer()
    embed = build_live_panel_embed(panel)
    view = build_panel_deploy_view(panel_id, panel)

    try:
        existing = None
        if panel.get("message_id") and panel.get("deployed_channel_id") == channel.id:
            try:
                existing = await channel.fetch_message(panel["message_id"])
            except discord.NotFound:
                existing = None

        if existing:
            await existing.edit(embed=embed, view=view)   # update in place, no duplicate panels
            msg, verb = existing, "updated"
        else:
            msg, verb = await channel.send(embed=embed, view=view), "deployed"
            old_ch_id, old_msg_id = panel.get("deployed_channel_id"), panel.get("message_id")
            if old_msg_id and old_ch_id and old_ch_id != channel.id:   # panel moved: clean up the old one
                if old_ch := interaction.guild.get_channel(old_ch_id):
                    try:
                        await old_ch.get_partial_message(old_msg_id).delete()
                    except discord.HTTPException:
                        pass
    except discord.HTTPException as e:
        return await interaction.followup.send(
            f"❌ Discord rejected the panel: `{e.text}`\nCheck the button emojis and that I can post in {channel.mention}.",
            ephemeral=True
        )

    panel["message_id"] = msg.id
    panel["deployed_channel_id"] = channel.id
    await save_guild_config(interaction.guild.id, guild_config)
    await interaction.edit_original_response(
        content=f"✅ Panel {verb} in {channel.mention} — [jump to it]({msg.jump_url})",
        embed=build_panel_embed(guild_config, panel_id),
        view=PanelView(guild_config, panel_id)
    )


class PanelView(ConfigView):
    def __init__(self, guild_config: dict, panel_id: str):
        super().__init__(guild_config)
        self.panel_id = panel_id
        panel = guild_config["panels"][panel_id]

        # Row 0: pick a button to edit (or add one)
        options = []
        for b in panel["buttons"]:
            options.append(discord.SelectOption(
                label=f"{b.get('emoji') or '🔘'} {b['label']}"[:100], value=b["key"],
                description=(f"Form: {form_summary(b)}" if b.get("category_id") else "⚠ No category set yet")[:100]
            ))
        if len(panel["buttons"]) < max_items(panel):
            options.append(discord.SelectOption(label="Add Option", value="__add__", emoji="➕", description="Add another ticket button / dropdown option"))
        btn_select = discord.ui.Select(placeholder="✏️ Edit an option (category, roles, form...)", options=options[:25], row=0)
        btn_select.callback = self.button_select_callback
        self.add_item(btn_select)

        # Row 1: panel channel
        self.add_item(make_channel_select("📍 Channel to post this panel in", [discord.ChannelType.text],
                                          panel.get("channel_id"), 1, self.channel_callback, discord.TextChannel))

        self.deploy.label = "Update Live Panel" if panel.get("message_id") else "Deploy Panel"
        icon, mode_name = DISPLAY_MODES[display_mode(panel)]
        self.toggle_style.label = f"Style: {mode_name}"
        self.toggle_style.emoji = icon
        claim_on = panel.get("claim_enabled", True)
        self.toggle_claim.label = "Claim Button: ON" if claim_on else "Claim Button: OFF"
        self.toggle_claim.style = discord.ButtonStyle.success if claim_on else discord.ButtonStyle.secondary

    async def button_select_callback(self, interaction: discord.Interaction):
        key = interaction.data["values"][0]
        panel = self.guild_config["panels"][self.panel_id]
        if key == "__add__":
            key = next_button_key(panel)
            n = len(panel["buttons"]) + 1
            panel["buttons"].append(default_button(key, label=f"Button {n}", emoji=None))
            await save_guild_config(interaction.guild.id, self.guild_config)
        await show(interaction, build_button_embed(self.guild_config, self.panel_id, key),
                   ButtonConfigView(self.guild_config, self.panel_id, key))

    async def channel_callback(self, interaction: discord.Interaction):
        self.guild_config["panels"][self.panel_id]["channel_id"] = int(interaction.data["values"][0])
        await save_guild_config(interaction.guild.id, self.guild_config)
        await show(interaction, build_panel_embed(self.guild_config, self.panel_id), PanelView(self.guild_config, self.panel_id))

    @discord.ui.button(label="Edit Panel", style=discord.ButtonStyle.secondary, emoji="📝", row=2)
    async def edit_text(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(PanelTextModal(self.guild_config, self.panel_id))

    @discord.ui.button(label="Deploy Panel", style=discord.ButtonStyle.success, emoji="🚀", row=2)
    async def deploy(self, interaction: discord.Interaction, button: discord.ui.Button):
        await deploy_panel(interaction, self.guild_config, self.panel_id)

    @discord.ui.button(label="Preview", style=discord.ButtonStyle.secondary, emoji="👁️", row=2)
    async def preview_panel(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.guild_config["panels"][self.panel_id]
        await send_preview(interaction, "This is how the panel will look when deployed:",
                           [build_live_panel_embed(panel)], build_panel_preview_view(panel))

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger, emoji="🗑️", row=2)
    async def delete_panel(self, interaction: discord.Interaction, button: discord.ui.Button):
        confirm_view = ConfirmDeletePanelView(self.guild_config, self.panel_id)
        warning_embed = discord.Embed(
            title="⚠️ Warning: Delete Panel",
            description="Are you sure you want to delete this panel?\n\n**The live panel message will be removed too. This cannot be undone.**",
            color=discord.Color.red()
        )
        await show(interaction, warning_embed, confirm_view)
        confirm_view.message = interaction.message

    @discord.ui.button(label="Dashboard", style=discord.ButtonStyle.secondary, emoji="⬅️", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await show(interaction, build_dashboard_embed(self.guild_config), TicketDashboardView(self.guild_config))

    @discord.ui.button(label="Style", style=discord.ButtonStyle.primary, row=3)
    async def toggle_style(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Buttons <-> dropdown menu. Saved instantly; hit Update Live Panel to apply it to the posted panel."""
        panel = self.guild_config["panels"][self.panel_id]
        if display_mode(panel) == "select":
            if len(panel["buttons"]) > MAX_BUTTONS:
                return await interaction.response.send_message(
                    f"❌ A panel shown as buttons holds at most {MAX_BUTTONS} options. Remove some options first.", ephemeral=True)
            panel["display"] = "buttons"
        else:
            panel["display"] = "select"
        await save_guild_config(interaction.guild.id, self.guild_config)
        await show(interaction, build_panel_embed(self.guild_config, self.panel_id), PanelView(self.guild_config, self.panel_id))


    @discord.ui.button(label="Reorder Options", style=discord.ButtonStyle.primary, emoji="↕️", row=3)
    async def reorder(self, interaction: discord.Interaction, button: discord.ui.Button):
        await show(interaction, build_reorder_embed(self.guild_config, self.panel_id, 0),
                   ReorderView(self.guild_config, self.panel_id, 0))

    @discord.ui.button(label="Claim Button", style=discord.ButtonStyle.success, emoji="🙋", row=3)
    async def toggle_claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Turns the admin Claim button on / off for tickets opened from this panel (new tickets only)."""
        panel = self.guild_config["panels"][self.panel_id]
        panel["claim_enabled"] = not panel.get("claim_enabled", True)
        await save_guild_config(interaction.guild.id, self.guild_config)
        await show(interaction, build_panel_embed(self.guild_config, self.panel_id), PanelView(self.guild_config, self.panel_id))


# ------------------ BUTTON EDITOR (one screen) ------------------ #
class ButtonConfigView(ConfigView):
    def __init__(self, guild_config: dict, panel_id: str, key: str):
        super().__init__(guild_config)
        self.panel_id = panel_id
        self.key = key
        b = self.btn

        self.add_item(make_role_select("👥 Support roles (who can see these tickets)", b.get("roles", []), 0, self.roles_callback))
        self.add_item(make_channel_select("📁 Category where tickets are created", [discord.ChannelType.category],
                                          b.get("category_id"), 1, self.category_callback, discord.CategoryChannel))

        style_options = [
            discord.SelectOption(label=f"{name} button", value=k, emoji=emoji, default=(b.get("style", "primary") == k))
            for k, (_, name, emoji) in STYLE_INFO.items()
        ]
        style_select = discord.ui.Select(placeholder="🎨 Button color", options=style_options, row=2)
        style_select.callback = self.style_callback
        self.add_item(style_select)

        form_on = b.get("form_enabled") and b.get("questions")
        self.toggle_form.label = "Form: ON" if form_on else "Form: OFF"
        self.toggle_form.style = discord.ButtonStyle.success if form_on else discord.ButtonStyle.secondary

    @property
    def btn(self) -> dict:
        return get_button(self.guild_config["panels"][self.panel_id], self.key)

    async def _save_and_refresh(self, interaction: discord.Interaction):
        await save_guild_config(interaction.guild.id, self.guild_config)
        await show(interaction, build_button_embed(self.guild_config, self.panel_id, self.key),
                   ButtonConfigView(self.guild_config, self.panel_id, self.key))

    async def roles_callback(self, interaction: discord.Interaction):
        self.btn["roles"] = [int(v) for v in interaction.data["values"]]
        await self._save_and_refresh(interaction)

    async def category_callback(self, interaction: discord.Interaction):
        self.btn["category_id"] = int(interaction.data["values"][0])
        await self._save_and_refresh(interaction)

    async def style_callback(self, interaction: discord.Interaction):
        self.btn["style"] = interaction.data["values"][0]
        await self._save_and_refresh(interaction)

    @discord.ui.button(label="Label / Emoji / Welcome", style=discord.ButtonStyle.primary, emoji="✏️", row=3)
    async def edit_txt(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ButtonTextModal(self.guild_config, self.panel_id, self.key))

    @discord.ui.button(label="Form Questions", style=discord.ButtonStyle.primary, emoji="📋", row=3)
    async def edit_questions(self, interaction: discord.Interaction, button: discord.ui.Button):
        await show(interaction, build_questions_embed(self.guild_config, self.panel_id, self.key, 0),
                   QuestionsView(self.guild_config, self.panel_id, self.key, 0))

    @discord.ui.button(label="Form", style=discord.ButtonStyle.secondary, row=3)
    async def toggle_form(self, interaction: discord.Interaction, button: discord.ui.Button):
        b = self.btn
        if b.get("form_enabled") and b.get("questions"):
            b["form_enabled"] = False
        else:
            b["form_enabled"] = True
            if not b.get("questions"):
                b["questions"] = [make_question(DEFAULT_QUESTION)]
        await self._save_and_refresh(interaction)

    @discord.ui.button(label="Preview Ticket", style=discord.ButtonStyle.secondary, emoji="👁️", row=4)
    async def preview_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.guild_config["panels"][self.panel_id]
        b = self.btn
        embeds = build_ticket_preview_embeds(panel, b, interaction.user)
        header = f"This is what a member sees after clicking **{button_display(b)}**:"
        if b.get("form_enabled") and b.get("questions"):
            header += "\n(The form questions are asked first, in a pop-up, then the ticket is created.)"
        await send_preview(interaction, header, embeds)

    @discord.ui.button(label="Remove Button", style=discord.ButtonStyle.danger, emoji="🗑️", row=4)
    async def remove_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.guild_config["panels"][self.panel_id]
        if len(panel["buttons"]) <= 1:
            return await interaction.response.send_message("A panel needs at least one button. Delete the panel instead.", ephemeral=True)
        panel["buttons"] = [b for b in panel["buttons"] if b["key"] != self.key]
        await save_guild_config(interaction.guild.id, self.guild_config)
        await show(interaction, build_panel_embed(self.guild_config, self.panel_id), PanelView(self.guild_config, self.panel_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, emoji="⬅️", row=4)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await show(interaction, build_panel_embed(self.guild_config, self.panel_id), PanelView(self.guild_config, self.panel_id))


# ------------------ QUESTIONS EDITOR ------------------ #
class QuestionsView(ConfigView):
    """Pick a question, then edit it / flip required-optional / reorder / remove."""

    def __init__(self, guild_config: dict, panel_id: str, key: str, selected: int = 0):
        super().__init__(guild_config)
        self.panel_id = panel_id
        self.key = key
        qs = self.btn.get("questions", [])
        self.selected = min(max(selected, 0), max(len(qs) - 1, 0))

        if qs:
            options = [
                discord.SelectOption(
                    label=f"{i + 1}. {q['text']}"[:100], value=str(i), default=(i == self.selected),
                    emoji="🔴" if q.get("required", True) else "⚪",
                    description="Required" if q.get("required", True) else "Optional"
                ) for i, q in enumerate(qs)
            ]
            sel = discord.ui.Select(placeholder="Select a question to edit...", options=options, row=0)
            sel.callback = self.select_callback
            self.add_item(sel)

        has = bool(qs)
        self.add_q.disabled = len(qs) >= MAX_QUESTIONS
        self.edit_q.disabled = not has
        self.toggle_req.disabled = not has
        self.remove_q.disabled = not has
        self.up.disabled = not has or self.selected == 0
        self.down.disabled = not has or self.selected >= len(qs) - 1
        self.preview.disabled = not has
        if has:
            req = qs[self.selected].get("required", True)
            self.toggle_req.label = "Make Optional" if req else "Make Required"
            self.toggle_req.style = discord.ButtonStyle.secondary if req else discord.ButtonStyle.success

    @property
    def btn(self) -> dict:
        return get_button(self.guild_config["panels"][self.panel_id], self.key)

    async def _save_and_show(self, interaction: discord.Interaction, selected: int):
        await save_guild_config(interaction.guild.id, self.guild_config)
        await show(interaction, build_questions_embed(self.guild_config, self.panel_id, self.key, selected),
                   QuestionsView(self.guild_config, self.panel_id, self.key, selected))

    async def select_callback(self, interaction: discord.Interaction):
        idx = int(interaction.data["values"][0])
        await show(interaction, build_questions_embed(self.guild_config, self.panel_id, self.key, idx),
                   QuestionsView(self.guild_config, self.panel_id, self.key, idx))

    @discord.ui.button(label="Add", style=discord.ButtonStyle.success, emoji="➕", row=1)
    async def add_q(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(QuestionModal(self.guild_config, self.panel_id, self.key))

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.primary, emoji="✏️", row=1)
    async def edit_q(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(QuestionModal(self.guild_config, self.panel_id, self.key, self.selected))

    @discord.ui.button(label="Required", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_req(self, interaction: discord.Interaction, button: discord.ui.Button):
        q = self.btn["questions"][self.selected]
        q["required"] = not q.get("required", True)
        await self._save_and_show(interaction, self.selected)

    @discord.ui.button(label="Remove", style=discord.ButtonStyle.danger, emoji="🗑️", row=1)
    async def remove_q(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.btn["questions"].pop(self.selected)
        await self._save_and_show(interaction, self.selected)

    @discord.ui.button(label="Move Up", style=discord.ButtonStyle.secondary, emoji="⬆️", row=2)
    async def up(self, interaction: discord.Interaction, button: discord.ui.Button):
        qs = self.btn["questions"]
        qs[self.selected - 1], qs[self.selected] = qs[self.selected], qs[self.selected - 1]
        await self._save_and_show(interaction, self.selected - 1)

    @discord.ui.button(label="Move Down", style=discord.ButtonStyle.secondary, emoji="⬇️", row=2)
    async def down(self, interaction: discord.Interaction, button: discord.ui.Button):
        qs = self.btn["questions"]
        qs[self.selected + 1], qs[self.selected] = qs[self.selected], qs[self.selected + 1]
        await self._save_and_show(interaction, self.selected + 1)

    @discord.ui.button(label="Preview Form", style=discord.ButtonStyle.secondary, emoji="👁️", row=2)
    async def preview(self, interaction: discord.Interaction, button: discord.ui.Button):
        b = self.btn
        lines = []
        for q in b["questions"]:
            lines.append(f"**{q['text']}{'' if q.get('required', True) else ' (optional)'}**\n`Type your answer here...`")
        await send_preview(interaction, "The pop-up members see after clicking the button:",
                           [info_embed("\n\n".join(lines), DARK_BLUE, f"📝 {button_display(b)}")])

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, emoji="⬅️", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await show(interaction, build_button_embed(self.guild_config, self.panel_id, self.key),
                   ButtonConfigView(self.guild_config, self.panel_id, self.key))


# ------------------ REORDER OPTIONS ------------------ #
def build_reorder_embed(guild_config: dict, panel_id: str, selected: int) -> discord.Embed:
    panel = guild_config["panels"][panel_id]
    rows = [f"{'👉 ' if i == selected else ''}**{i + 1}.** {button_display(b)}" for i, b in enumerate(panel["buttons"])]
    live = " Hit **Update Live Panel** afterwards to apply the new order to the posted panel." if panel.get("message_id") else ""
    return ui.embed(f"↕️ Reorder Options — {panel.get('name', 'Panel')}",
                    ui.section("Current order", *rows),
                    f"*Pick an option, then move it up or down. Saves instantly.{live}*",
                    color=parse_color(panel.get("embed_color")), author="Dashboard › Panel › Reorder",
                    footer="Buttons / dropdown options appear in this order")


class ReorderView(ConfigView):
    """Pick an option, then move it up / down (or to the very top / bottom)."""

    def __init__(self, guild_config: dict, panel_id: str, selected: int = 0):
        super().__init__(guild_config)
        self.panel_id = panel_id
        buttons = guild_config["panels"][panel_id]["buttons"]
        self.selected = min(max(selected, 0), max(len(buttons) - 1, 0))

        options = [discord.SelectOption(label=f"{i + 1}. {b.get('label') or 'Option'}"[:100], value=str(i),
                                        emoji=b.get("emoji") or None, default=(i == self.selected))
                   for i, b in enumerate(buttons[:25])]
        try:
            sel = discord.ui.Select(placeholder="Select an option to move...", options=options, row=0)
        except (TypeError, ValueError):     # an unusable emoji: fall back to plain labels
            for o in options:
                o.emoji = None
            sel = discord.ui.Select(placeholder="Select an option to move...", options=options, row=0)
        sel.callback = self.select_callback
        self.add_item(sel)

        last = len(buttons) - 1
        self.top.disabled = self.up.disabled = self.selected <= 0
        self.bottom.disabled = self.down.disabled = self.selected >= last

    @property
    def buttons(self) -> list:
        return self.guild_config["panels"][self.panel_id]["buttons"]

    async def _move(self, interaction: discord.Interaction, new_index: int):
        b = self.buttons
        b.insert(new_index, b.pop(self.selected))
        await save_guild_config(interaction.guild.id, self.guild_config)
        await show(interaction, build_reorder_embed(self.guild_config, self.panel_id, new_index),
                   ReorderView(self.guild_config, self.panel_id, new_index))

    async def select_callback(self, interaction: discord.Interaction):
        idx = int(interaction.data["values"][0])
        await show(interaction, build_reorder_embed(self.guild_config, self.panel_id, idx),
                   ReorderView(self.guild_config, self.panel_id, idx))

    @discord.ui.button(label="Top", style=discord.ButtonStyle.secondary, emoji="⏫", row=1)
    async def top(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._move(interaction, 0)

    @discord.ui.button(label="Move Up", style=discord.ButtonStyle.secondary, emoji="⬆️", row=1)
    async def up(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._move(interaction, self.selected - 1)

    @discord.ui.button(label="Move Down", style=discord.ButtonStyle.secondary, emoji="⬇️", row=1)
    async def down(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._move(interaction, self.selected + 1)

    @discord.ui.button(label="Bottom", style=discord.ButtonStyle.secondary, emoji="⏬", row=1)
    async def bottom(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._move(interaction, len(self.buttons) - 1)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.primary, emoji="⬅️", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await show(interaction, build_panel_embed(self.guild_config, self.panel_id), PanelView(self.guild_config, self.panel_id))


# ------------------ CONFIRMATION VIEWS ------------------ #
class ConfirmDeletePanelView(ConfigView):
    def __init__(self, guild_config: dict, panel_id: str):
        super().__init__(guild_config, timeout=600)
        self.panel_id = panel_id
        self.message = None

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Confirm Delete", style=discord.ButtonStyle.danger)
    async def confirm_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.guild_config.get("panels", {}).pop(self.panel_id, None)
        if panel:
            await save_guild_config(interaction.guild.id, self.guild_config)
            # also remove the live panel message so it doesn't keep dead buttons
            if panel.get("message_id") and (ch := interaction.guild.get_channel(panel.get("deployed_channel_id") or 0)):
                try:
                    await ch.get_partial_message(panel["message_id"]).delete()
                except discord.HTTPException:
                    pass
        await show(interaction, build_dashboard_embed(self.guild_config), TicketDashboardView(self.guild_config))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        await show(interaction, build_panel_embed(self.guild_config, self.panel_id), PanelView(self.guild_config, self.panel_id))


class ConfirmResetSettingsView(ConfigView):
    def __init__(self, guild_config: dict):
        super().__init__(guild_config, timeout=600)
        self.message = None

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Confirm Reset", style=discord.ButtonStyle.danger)
    async def confirm_reset(self, interaction: discord.Interaction, button: discord.ui.Button):
        reset_config = await reset_guild_config(interaction.guild.id)
        await show(interaction, build_dashboard_embed(reset_config), TicketDashboardView(reset_config))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_reset(self, interaction: discord.Interaction, button: discord.ui.Button):
        await show(interaction, build_dashboard_embed(self.guild_config), GlobalSettingsView(self.guild_config))


class GlobalSettingsView(ConfigView):
    def __init__(self, guild_config: dict):
        super().__init__(guild_config)
        self.add_item(make_channel_select("📄 Transcript channel", [discord.ChannelType.text],
                                          guild_config.get("transcript_channel_id"), 0, self.trans_callback, discord.TextChannel))

    async def trans_callback(self, interaction: discord.Interaction):
        self.guild_config["transcript_channel_id"] = int(interaction.data["values"][0])
        await save_guild_config(interaction.guild.id, self.guild_config)
        await show(interaction, build_dashboard_embed(self.guild_config), GlobalSettingsView(self.guild_config))

    @discord.ui.button(label="Reset All Settings", style=discord.ButtonStyle.danger, emoji="⚠️", row=1)
    async def reset_settings(self, interaction: discord.Interaction, button: discord.ui.Button):
        warning_embed = discord.Embed(
            title="⚠️ Warning: Reset All Settings",
            description="Are you sure you want to reset all server ticket configurations?\n\n**This will clear all panels, categories, roles, forms and the transcript channel!**\n(The ticket number counter is kept so numbers never repeat.)",
            color=discord.Color.red()
        )
        confirm_view = ConfirmResetSettingsView(self.guild_config)
        await show(interaction, warning_embed, confirm_view)
        confirm_view.message = interaction.message

    @discord.ui.button(label="Preview", style=discord.ButtonStyle.secondary, emoji="👁️", row=1)
    async def preview_global(self, interaction: discord.Interaction, button: discord.ui.Button):
        chan = self.guild_config.get("transcript_channel_id")
        where = f"<#{chan}>" if chan else "*(no transcript channel set yet)*"
        closed = info_embed(f"Ticket closed by {interaction.user.mention}.", DANGER, "🔒 Ticket Closed")
        admin = info_embed("Select an admin control action below.", DARK_BLUE, "🛠️ Admin Controls")
        saved = info_embed(f"**Ticket Channel:** `ticket-0001`\n**Saved By:** {interaction.user.mention}\n\n"
                           "Download the attached **.html** file and open it in your browser to read it.",
                           DARK_BLUE, "Ticket Transcript Saved")
        done = info_embed(f"Transcript saved in {where} by {interaction.user.mention}.", SUCCESS, "✅ Transcript Saved")
        await send_preview(interaction, "Messages members and staff see when a ticket is closed and its transcript is saved:",
                           [closed, admin, done, saved])

    @discord.ui.button(label="Dashboard", style=discord.ButtonStyle.primary, emoji="⬅️", row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await show(interaction, build_dashboard_embed(self.guild_config), TicketDashboardView(self.guild_config))


# ------------------ COG DEFINITION ------------------ #
class TicketCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.active_config_messages = {}
        self.bot.add_view(CloseTicketView())
        self.bot.add_view(AdminTicketControlView())
        self.bot.add_view(TranscriptLinkView())
        self.bot.add_view(ConfirmCloseView())
        self.bot.add_view(ConfirmDeleteView())

    async def _handle_active_config(self, guild_id: str):
        if guild_id in self.active_config_messages:
            old_msg = self.active_config_messages[guild_id]
            try:
                disabled_view = discord.ui.View.from_message(old_msg)
                for item in disabled_view.children:
                    item.disabled = True
                notice = info_embed("This config menu is no longer active because a new dashboard was opened.", WARNING, "⚠️ Menu Deactivated")
                await old_msg.edit(embeds=[notice, *old_msg.embeds][:10], view=disabled_view)
            except (discord.NotFound, discord.HTTPException):
                pass

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type == discord.InteractionType.component and interaction.guild:
            custom_id = interaction.data.get("custom_id", "")
            if custom_id.startswith("tkt_create:"):
                _, panel_id, button_key = custom_id.split(":")
                await handle_ticket_button(interaction, panel_id, button_key)
            elif custom_id.startswith("tkt_select:"):
                panel_id = custom_id.split(":", 1)[1]
                values = interaction.data.get("values") or []
                if values:
                    await handle_ticket_button(interaction, panel_id, values[0], from_select=True)

    @commands.hybrid_command(name="close", description="Close this ticket (only works inside a ticket channel).")
    @commands.guild_only()
    async def close_cmd(self, ctx: commands.Context):
        if not is_ticket_channel(ctx.channel):
            return await ctx.send(embed=info_embed("❌ This command can only be used inside a ticket channel.", DANGER), ephemeral=True)
        await ctx.send(embed=confirm_close_embed(), view=ConfirmCloseView())

    @app_commands.command(name="ticketconfig", description="Opens the Ticket System Dashboard.")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def ticketconfig_slash(self, interaction: discord.Interaction):
        guild_id = str(interaction.guild.id)
        await self._handle_active_config(guild_id)

        guild_config = await load_guild_config(guild_id)
        view = TicketDashboardView(guild_config)
        await interaction.response.send_message(embed=build_dashboard_embed(guild_config), view=view)

        msg = await interaction.original_response()
        self.active_config_messages[guild_id] = msg

    @commands.command(name="ticketconfig", aliases=["tconfig"], description="Opens the Ticket System Dashboard.")
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def ticketconfig_prefix(self, ctx: commands.Context):
        guild_id = str(ctx.guild.id)
        await self._handle_active_config(guild_id)

        guild_config = await load_guild_config(guild_id)
        view = TicketDashboardView(guild_config)
        msg = await ctx.send(embed=build_dashboard_embed(guild_config), view=view)

        self.active_config_messages[guild_id] = msg

async def setup(bot):
    await bot.add_cog(TicketCog(bot))
