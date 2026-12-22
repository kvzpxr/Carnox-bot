# Apply Cog - staff applications, collected over DM and reviewed with Approve / Deny / Open Ticket buttons.
#
#   ?applyconfig  (admin)  -> dashboard: create applications, set name / questions / review channel / role
#   ?apply [name]          -> members start an application (the bot DMs them the questions)
#   Apply panel            -> one message listing every open application as BUTTONS or a DROPDOWN menu,
#                             deployed to the channel picked in the config dashboard
import asyncio
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReturnDocument

from view.theme import DARK_BLUE, SUCCESS, DANGER, WARNING
from view import layout as ui

load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]

apply_config_col = db["apply_config"]
apply_subs_col = db["apply_submissions"]
REVIEWED_KEEP_HOURS = 12   # an approved / denied submission is removed from MongoDB this many hours later
PENDING_KEEP_DAYS = 14     # a submission nobody reviewed is removed after this many days

# ------------------ CONSTANTS ------------------ #
MAX_APPS = 15
MAX_QUESTIONS = 15
MAX_QUESTION_LEN = 200
MAX_ANSWER_LEN = 1000
ANSWER_TIMEOUT = 600          # seconds the applicant has for each question
DEFAULT_QUESTION = "Why do you want to join the team?"
EMBED_PAGE_LIMIT = 5000       # Discord allows 6000 characters per message; keep a safety margin
MAX_PANEL_ITEMS = 25          # buttons (5 rows x 5) or dropdown options a panel can hold
DISPLAY_MODES = {"buttons": ("🔘", "Buttons"), "select": ("📋", "Dropdown menu")}
SELECT_PLACEHOLDER = "📝 Select an application to start it..."
DEFAULT_PANEL_TITLE = "📝 Applications"
DEFAULT_PANEL_TEXT = "Choose an application below. I will send you the questions in your DMs.\n*Make sure your DMs are open!*"


# ------------------ DATABASE HELPERS ------------------ #
async def load_config(guild_id) -> dict:
    doc = await apply_config_col.find_one({"_id": str(guild_id)}) or {}
    doc.setdefault("apps", {})
    doc.setdefault("panel", {})
    return doc


async def save_config(guild_id, config: dict):
    await apply_config_col.update_one(
        {"_id": str(guild_id)}, {"$set": {"apps": config["apps"], "panel": config.get("panel", {})}}, upsert=True)


def display_mode(config: dict) -> str:
    mode = (config.get("panel") or {}).get("display")
    return mode if mode in DISPLAY_MODES else "buttons"


def panel_apps(config: dict, guild: discord.Guild = None) -> list:
    """Applications shown on the panel: open and fully set up. [(app_id, app), ...]"""
    return [(k, a) for k, a in config.get("apps", {}).items()
            if a.get("enabled", True) and not app_issues(a, guild)][:MAX_PANEL_ITEMS]


def panel_closed(config: dict) -> bool:
    return bool((config.get("panel") or {}).get("closed"))


def panel_entries(config: dict, guild: discord.Guild = None) -> list:
    """Everything the live panel lists: fully set-up applications, open OR closed. [(app_id, app, is_open), ...]
    A closed application stays on the panel, greyed out, instead of silently disappearing."""
    closed_all = panel_closed(config)
    return [(k, a, a.get("enabled", True) and not closed_all) for k, a in config.get("apps", {}).items()
            if not app_issues(a, guild)][:MAX_PANEL_ITEMS]


def app_issues(app: dict, guild: discord.Guild = None) -> list:
    issues = []
    ch = app.get("channel_id")
    if not ch or (guild and guild.get_channel(ch) is None):
        issues.append("Pick the **channel** where submissions are sent.")
    if not app.get("questions"):
        issues.append("Add at least one **question**.")
    return issues


def can_review(member: discord.Member) -> bool:
    perms = member.guild_permissions
    return perms.administrator or perms.manage_guild


# ------------------ EMBED BUILDERS ------------------ #
def build_dashboard_embed(config: dict, guild: discord.Guild = None) -> discord.Embed:
    apps = config.get("apps", {})
    panel = config.get("panel") or {}

    howto = ui.section(
        "📖 How it works",
        "Members apply through the bot's DMs. Their answers land in a channel of your choice with **Approve / Deny** buttons (and **Open Ticket** if you set a ticket category).",
        "`1` ➕ Create an application from the menu below",
        "`2` ✏️ Set its name, questions, channel (and optional reward role / ticket category)",
        "`3` 🚀 Pick a **channel** and a **style**, then **Deploy Panel** (members can also use `?apply`)",
    )

    icon, mode_name = DISPLAY_MODES[display_mode(config)]
    chan = f"<#{panel['channel_id']}>" if panel.get("channel_id") else "❌ Not set"
    status = f"🟢 Live in <#{panel.get('deployed_channel_id')}>" if panel.get("message_id") else "⚪ Not deployed yet"
    entries = panel_entries(config, guild)
    open_n = sum(1 for _, _, o in entries if o)
    state = "🔒 **Closed** — buttons/dropdown are disabled once you press **Update Live Panel**" if panel_closed(config) else "🟢 **Open**"
    panel_section = ui.section(
        "🚀 Apply Panel",
        ui.line("Title", f"**{ui.clip(panel.get('title') or DEFAULT_PANEL_TITLE, 100)}**"),
        ui.line("Description", ui.clip(panel.get("description") or DEFAULT_PANEL_TEXT, 200)),
        ui.line("Deploy in", chan),
        ui.line("Style", f"{icon} **{mode_name}**"),
        ui.line("Shows", f"{len(entries)} application(s) — {open_n} open, {len(entries) - open_n} closed"),
        ui.line("Panel", state),
        ui.line("Status", status),
    )

    if apps:
        blocks = []
        for a in list(apps.values())[:15]:
            state = "🟢 open" if a.get("enabled", True) else "🔴 closed"
            warn = " · ⚠️ needs setup" if app_issues(a) else ""
            blocks.append("\n".join([
                f"**📝 {a['name']}**",
                ui.line("Questions", len(a.get("questions", []))),
                ui.line("Status", f"{state}{warn}"),
            ]))
        if len(apps) > 15:
            blocks.append(f"*…and {len(apps) - 15} more*")
        app_list = ui.section(f"📋 Applications ({len(apps)}/{MAX_APPS})", ui.items(blocks))
    else:
        app_list = ui.section("📋 Applications", "*None yet. Use the menu below to create one!*")

    return ui.embed("📝 Application System", howto, panel_section, app_list,
                    color=DARK_BLUE, footer="Only administrators can use this menu • Everything saves instantly")


def build_editor_embed(config: dict, app_id: str, guild: discord.Guild = None) -> discord.Embed:
    app = config["apps"][app_id]
    on = app.get("enabled", True)
    ch = f"<#{app['channel_id']}>" if app.get("channel_id") else "❌ Not set"
    role = f"<@&{app['role_id']}>" if app.get("role_id") else "*None*"
    tcat = f"<#{app['ticket_category_id']}>" if app.get("ticket_category_id") else "*None — no Open Ticket button*"

    status = ui.section("📌 Status", "🟢 **Open** — members can apply." if on else "🔴 **Closed** — nobody can apply right now.")
    settings = ui.section("⚙️ Settings",
                          ui.line("Name", f"**{app['name']}**"),
                          ui.line("Submissions go to", ch),
                          ui.line("Role given on approval", role),
                          ui.line("Open Ticket category", tcat))
    qs = app.get("questions", [])
    questions = ui.section(f"❓ Questions ({len(qs)}/{MAX_QUESTIONS})",
                           "\n".join(f"`{i}.` {q}" for i, q in enumerate(qs, 1)) or "*No questions yet*")
    issues = app_issues(app, guild)
    checklist = ui.section("📝 Checklist",
                           "\n".join(f"❌ {i}" for i in issues) if issues
                           else "✅ Ready! It appears on the panel — use **Deploy Panel** on the dashboard.")
    return ui.embed(f"📝 {app['name']}", status, settings, questions, checklist,
                    color=DARK_BLUE if on else DANGER, author="Applications › Edit", footer="Everything saves instantly")


def panel_embed(config: dict, guild: discord.Guild = None) -> discord.Embed:
    """What members see on the deployed panel."""
    panel = config.get("panel") or {}
    entries = [f"📝 **{a['name']}** — {len(a.get('questions', []))} question(s)" if is_open
               else f"🔒 **{a['name']}** — *closed*"
               for _, a, is_open in panel_entries(config, guild)]
    desc = (panel.get("description") or DEFAULT_PANEL_TEXT)
    if panel_closed(config):
        desc = "🔒 **Applications are currently closed.**"
    if entries:
        desc += "\n\n" + "\n".join(entries)
    return discord.Embed(title=panel.get("title") or DEFAULT_PANEL_TITLE, description=desc[:4000],
                         color=DARK_BLUE)


def panel_view(config: dict, guild: discord.Guild = None, disabled: bool = False) -> discord.ui.View:
    """The live panel: one button per application, or ONE dropdown menu, depending on the style.
    Closed applications are shown but unavailable (greyed-out button / dropdown that cannot be opened)."""
    view = discord.ui.View(timeout=None)
    entries = panel_entries(config, guild)
    if display_mode(config) == "select":
        options = [discord.SelectOption(label=a["name"][:100], value=app_id, emoji="📝" if is_open else "🔒",
                                        description=f"{len(a.get('questions', []))} question(s)" if is_open else "Closed")
                   for app_id, a, is_open in entries]
        if options:
            # Discord can't grey out a single dropdown option, so the whole menu is disabled once nothing is open;
            # while some are open, a closed option is marked 🔒 and refused with a message.
            nothing_open = not any(o for _, _, o in entries)
            view.add_item(discord.ui.Select(placeholder="🔒 Applications are closed" if nothing_open else SELECT_PLACEHOLDER,
                                            options=options, min_values=1, max_values=1,
                                            custom_id="apply_select", disabled=disabled or nothing_open))
        return view
    for app_id, a, is_open in entries:
        view.add_item(discord.ui.Button(label=a["name"][:80],
                                        style=discord.ButtonStyle.primary if is_open else discord.ButtonStyle.secondary,
                                        emoji="📝" if is_open else "🔒",
                                        custom_id=f"apply_start:{app_id}", disabled=disabled or not is_open))
    return view


def build_submission_pages(app_name: str, member, answers: list, status: str = "pending",
                           reviewer=None, reason: str = None, ticket_channel_id: int = None) -> list:
    """Returns a list of embeds, each sent as its own message (Discord caps one message at 6000 characters)."""
    color = {"pending": DARK_BLUE, "approved": SUCCESS, "denied": DANGER}[status]
    status_line = {
        "pending": "⏳ **Pending review**",
        "approved": f"✅ **Approved** by {reviewer.mention if reviewer else 'staff'}",
        "denied": f"❌ **Denied** by {reviewer.mention if reviewer else 'staff'}" + (f"\n**Reason:** {reason}" if reason else ""),
    }[status]
    created = int(member.created_at.timestamp())
    if ticket_channel_id:
        status_line += f"\n🎫 **Ticket:** <#{ticket_channel_id}>"
    head = discord.Embed(
        title=f"📨 Application — {app_name}",
        description=f"**Applicant:** {member.mention} (`{member.id}`)\n**Account created:** <t:{created}:R>\n{status_line}",
        color=color,
        timestamp=datetime.now(timezone.utc)
    )
    head.set_thumbnail(url=member.display_avatar.url)

    pages, cur = [head], head
    size = len(head.title) + len(head.description)
    for i, (q, a) in enumerate(answers, 1):
        name = f"{i}. {q}"[:256]
        value = (a or "*No answer*")[:1024]
        if size + len(name) + len(value) > EMBED_PAGE_LIMIT or len(cur.fields) >= 25:
            cur = discord.Embed(color=color)
            pages.append(cur)
            size = 0
        cur.add_field(name=name, value=value, inline=False)
        size += len(name) + len(value)
    return pages


def review_view(sub_id: str, with_ticket: bool = False, ticket_url: str = None) -> discord.ui.View:
    """Approve / Deny, plus (when the application has a ticket category) Open Ticket.
    Once a ticket exists, Open Ticket becomes a link button to that channel."""
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Approve", style=discord.ButtonStyle.success, emoji="✅", custom_id=f"apply_ok:{sub_id}"))
    view.add_item(discord.ui.Button(label="Deny", style=discord.ButtonStyle.danger, emoji="❌", custom_id=f"apply_no:{sub_id}"))
    if ticket_url:
        view.add_item(discord.ui.Button(label="Go to Ticket", style=discord.ButtonStyle.link, emoji="🎫", url=ticket_url))
    elif with_ticket:
        view.add_item(discord.ui.Button(label="Open Ticket", style=discord.ButtonStyle.primary, emoji="🎫", custom_id=f"apply_tk:{sub_id}"))
    return view


async def open_application_ticket(interaction: discord.Interaction, sub_id: str):
    """'Open Ticket' on a pending application: creates a private channel in the application's ticket category
    for the applicant + staff, posts the answers there and links it on the review message."""
    guild = interaction.guild
    sub = await apply_subs_col.find_one({"_id": sub_id})
    if not sub or sub.get("status") != "pending":
        return await interaction.response.send_message("This application was already reviewed (or no longer exists).", ephemeral=True)
    if sub.get("ticket_channel_id"):
        existing = guild.get_channel(sub["ticket_channel_id"]) if sub["ticket_channel_id"] != 0 else None
        if existing:
            return await interaction.response.send_message(f"🎫 A ticket is already open: {existing.mention}", ephemeral=True)
        if sub["ticket_channel_id"] == 0:
            return await interaction.response.send_message("⏳ A ticket is already being created.", ephemeral=True)

    config = await load_config(guild.id)
    app = config["apps"].get(sub["app_id"], {})
    category = guild.get_channel(app.get("ticket_category_id") or 0)
    if not isinstance(category, discord.CategoryChannel):
        return await interaction.response.send_message(
            "❌ This application has no ticket category (or it was deleted). Set one in `?applyconfig`.", ephemeral=True)
    applicant = guild.get_member(sub["user_id"])
    if applicant is None:
        return await interaction.response.send_message("❌ The applicant is no longer in this server.", ephemeral=True)

    # claim the slot so two staff members can't open two tickets at once
    claimed = await apply_subs_col.find_one_and_update(
        {"_id": sub_id, "status": "pending", "$or": [{"ticket_channel_id": {"$exists": False}}, {"ticket_channel_id": None}]},
        {"$set": {"ticket_channel_id": 0}})
    if not claimed:
        return await interaction.response.send_message("⏳ A ticket is already open or being created.", ephemeral=True)

    await interaction.response.defer()
    talk = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                       attach_files=True, embed_links=True)
    overwrites = dict(category.overwrites)       # keep the category's own staff permissions
    base = overwrites.get(guild.default_role, discord.PermissionOverwrite())
    base.view_channel = False
    overwrites[guild.default_role] = base
    overwrites[applicant] = talk
    overwrites[interaction.user] = talk
    overwrites[guild.me] = discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True,
                                                       read_message_history=True, embed_links=True)

    clean = re.sub(r"[^a-z0-9_-]", "", applicant.name.lower()) or str(applicant.id)
    try:
        channel = await guild.create_text_channel(
            name=f"application-{clean}"[:90], category=category, overwrites=overwrites,
            topic=f"Application ticket: {sub['app_name']} · applicant {applicant} ({applicant.id})",
            reason=f"Application ticket opened by {interaction.user}")
    except discord.HTTPException as e:
        await apply_subs_col.update_one({"_id": sub_id}, {"$unset": {"ticket_channel_id": ""}})
        return await interaction.followup.send(f"❌ I couldn't create the ticket channel: `{getattr(e, 'text', e)}`", ephemeral=True)

    await apply_subs_col.update_one({"_id": sub_id}, {"$set": {"ticket_channel_id": channel.id, "ticket_by": interaction.user.id}})

    intro = discord.Embed(
        title=f"🎫 Application ticket — {sub['app_name']}",
        description=(f"{applicant.mention}, a staff member ({interaction.user.mention}) opened this ticket about your "
                     f"application. Please reply here.\nStaff will approve or deny it from the review message."),
        color=DARK_BLUE)
    try:
        await channel.send(content=applicant.mention, embed=intro,
                           allowed_mentions=discord.AllowedMentions(users=[applicant]))
        for page in build_submission_pages(sub["app_name"], applicant, [tuple(x) for x in sub["answers"]]):
            await channel.send(embed=page)
    except discord.HTTPException:
        pass

    page = build_submission_pages(sub["app_name"], applicant, [tuple(x) for x in sub["answers"]],
                                  ticket_channel_id=channel.id)[0]
    await interaction.edit_original_response(embed=page, view=review_view(sub_id, ticket_url=channel.jump_url))


def start_view(app_id: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Apply", style=discord.ButtonStyle.primary, emoji="📝", custom_id=f"apply_start:{app_id}"))
    return view


# ------------------ REVIEW (Approve / Deny) ------------------ #
async def finalize_review(interaction: discord.Interaction, sub_id: str, status: str, reason: str = None):
    """Marks a pending submission approved/denied, updates the review message and DMs the applicant."""
    sub = await apply_subs_col.find_one_and_update(
        {"_id": sub_id, "status": "pending"},     # only the first click wins
        {"$set": {"status": status, "reviewer_id": interaction.user.id, "reason": reason,
                   "expire_at": datetime.now(timezone.utc) + timedelta(hours=REVIEWED_KEEP_HOURS)}},   # TTL index deletes it
        return_document=ReturnDocument.AFTER
    )
    if not sub:
        msg = "This application was already reviewed (or no longer exists)."
        if interaction.response.is_done():
            return await interaction.followup.send(msg, ephemeral=True)
        return await interaction.response.send_message(msg, ephemeral=True)

    guild = interaction.guild
    member = guild.get_member(sub["user_id"])
    user = member or await interaction.client.fetch_user(sub["user_id"])

    # update the review message (first page carries the header + buttons)
    page = build_submission_pages(sub["app_name"], user, [tuple(x) for x in sub["answers"]],
                                  status, interaction.user, reason, sub.get("ticket_channel_id") or None)[0]
    if interaction.response.is_done():
        await interaction.edit_original_response(embed=page, view=None)
    else:
        await interaction.response.edit_message(embed=page, view=None)

    notes = []
    if status == "approved":
        config = await load_config(guild.id)
        role_id = config["apps"].get(sub["app_id"], {}).get("role_id")
        if role_id and member and (role := guild.get_role(role_id)):
            try:
                await member.add_roles(role, reason=f"Application '{sub['app_name']}' approved by {interaction.user}")
            except discord.HTTPException:
                notes.append("⚠️ I couldn't give the applicant the reward role (check my permissions / role position).")

    dm = discord.Embed(
        title=f"{'✅ Application approved' if status == 'approved' else '❌ Application denied'}",
        description=f"Your application **{sub['app_name']}** in **{guild.name}** was {status}.",
        color=SUCCESS if status == "approved" else DANGER
    )
    if reason:
        dm.add_field(name="Reason", value=reason[:1024], inline=False)
    try:
        await user.send(embed=dm)
    except discord.HTTPException:
        notes.append("⚠️ I couldn't DM the applicant (their DMs are closed).")
    if notes:
        await interaction.followup.send("\n".join(notes), ephemeral=True)


class DenyReasonModal(discord.ui.Modal, title="Deny Application"):
    def __init__(self, sub_id: str):
        super().__init__()
        self.sub_id = sub_id
        self.reason = discord.ui.TextInput(label="Reason (optional, sent to the applicant)", style=discord.TextStyle.paragraph,
                                           required=False, max_length=500)
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction):
        await finalize_review(interaction, self.sub_id, "denied", self.reason.value.strip() or None)


# ------------------ APPLYING (DM FLOW) ------------------ #
class SubmitView(discord.ui.View):
    def __init__(self, user: discord.abc.User):
        super().__init__(timeout=300)
        self.user = user
        self.value = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user.id

    @discord.ui.button(label="Submit", style=discord.ButtonStyle.success, emoji="📨")
    async def submit(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.value = True
        await interaction.response.edit_message(view=None)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.value = False
        await interaction.response.edit_message(view=None)
        self.stop()


class StartConfirmView(discord.ui.View):
    """Shown (only to the applicant) after they press Apply: asks before the bot starts the DM application."""

    def __init__(self, cog: "Apply", guild: discord.Guild, user: discord.abc.User, app_id: str):
        super().__init__(timeout=120)
        self.cog, self.guild, self.user, self.app_id = cog, guild, user, app_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user.id:
            return True
        await interaction.response.send_message("This confirmation is not for you.", ephemeral=True)
        return False

    @discord.ui.button(label="Yes, start in DMs", style=discord.ButtonStyle.success, emoji="📬")
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        # Conditions may have changed while the prompt was open: check again.
        app, error = await self.cog.precheck(self.guild, self.user, self.app_id)
        if error:
            return await interaction.response.edit_message(embed=discord.Embed(description=error, color=WARNING), view=None)
        try:   # make sure DMs work before promising anything
            await self.user.send(embed=discord.Embed(description="📬 Starting your application...", color=DARK_BLUE))
        except discord.HTTPException:
            return await interaction.response.edit_message(embed=discord.Embed(
                description="❌ I can't DM you. Open your DMs for this server and press **Apply** again.", color=DANGER), view=None)
        await interaction.response.edit_message(embed=discord.Embed(
            description="📬 Check your DMs — I sent you the questions!", color=SUCCESS), view=None)
        self.cog.launch(self.guild, self.user, self.app_id, app)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(embed=discord.Embed(description="❌ Application not started.", color=DANGER), view=None)


def start_confirm_embed(app: dict, guild: discord.Guild) -> discord.Embed:
    return discord.Embed(
        title=f"📝 {app['name']}",
        description=(f"Do you want to start this application in your **DMs**?\n"
                     f"I will send you **{len(app['questions'])}** question(s) there. Make sure your DMs are open!"),
        color=DARK_BLUE)


class ApplyConfigView(discord.ui.View):
    """Base for config views: administrators only."""

    def __init__(self, config: dict):
        super().__init__(timeout=600)
        self.config = config

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.guild_permissions.administrator:
            return True
        await interaction.response.send_message("Only administrators can use this menu.", ephemeral=True)
        return False


async def show(interaction: discord.Interaction, embed: discord.Embed, view: discord.ui.View):
    await interaction.response.edit_message(content=None, embed=embed, view=view)


# ------------------ CONFIG MODALS ------------------ #
class NameModal(discord.ui.Modal):
    def __init__(self, config: dict, app_id: str = None):
        super().__init__(title="Create Application" if app_id is None else "Rename Application")
        self.config = config
        self.app_id = app_id
        current = config["apps"][app_id]["name"] if app_id else ""
        self.name_input = discord.ui.TextInput(label="Application name", default=current or None,
                                               placeholder="e.g. Staff Application", max_length=60)
        self.add_item(self.name_input)

    async def on_submit(self, interaction: discord.Interaction):
        name = self.name_input.value.strip()
        if self.app_id is None:
            if len(self.config.get("apps", {})) >= MAX_APPS:
                return await interaction.response.send_message(
                    f"❌ You can only create up to **{MAX_APPS}** applications.", ephemeral=True)
            self.app_id = f"app_{int(time.time())}"
            self.config["apps"][self.app_id] = {
                "name": name, "questions": [DEFAULT_QUESTION], "channel_id": None, "role_id": None, "enabled": True,
            }
        else:
            self.config["apps"][self.app_id]["name"] = name
        await save_config(interaction.guild.id, self.config)
        await show(interaction, build_editor_embed(self.config, self.app_id, interaction.guild),
                   EditorView(self.config, self.app_id))


class QuestionsModal(discord.ui.Modal, title="Application Questions"):
    def __init__(self, config: dict, app_id: str):
        super().__init__()
        self.config = config
        self.app_id = app_id
        self.questions = discord.ui.TextInput(
            label=f"One question per line (max {MAX_QUESTIONS})",
            style=discord.TextStyle.paragraph,
            default="\n".join(config["apps"][app_id].get("questions", [])) or None,
            placeholder="How old are you?\nWhy do you want to join?\nHow active are you?",
            max_length=3500
        )
        self.add_item(self.questions)

    async def on_submit(self, interaction: discord.Interaction):
        lines = [ln.strip()[:MAX_QUESTION_LEN] for ln in self.questions.value.splitlines() if ln.strip()]
        self.config["apps"][self.app_id]["questions"] = lines[:MAX_QUESTIONS]
        await save_config(interaction.guild.id, self.config)
        await show(interaction, build_editor_embed(self.config, self.app_id, interaction.guild),
                   EditorView(self.config, self.app_id))
        if len(lines) > MAX_QUESTIONS:
            await interaction.followup.send(f"⚠️ Only {MAX_QUESTIONS} questions are allowed, so the extra lines were dropped.", ephemeral=True)


class PanelTextModal(discord.ui.Modal, title="Edit Apply Panel"):
    def __init__(self, config: dict):
        super().__init__()
        self.config = config
        panel = config.get("panel") or {}
        self.title_input = discord.ui.TextInput(label="Panel title", default=panel.get("title") or DEFAULT_PANEL_TITLE, max_length=80)
        self.desc_input = discord.ui.TextInput(label="Panel description", style=discord.TextStyle.paragraph,
                                               default=panel.get("description") or DEFAULT_PANEL_TEXT, max_length=1000)
        self.add_item(self.title_input)
        self.add_item(self.desc_input)

    async def on_submit(self, interaction: discord.Interaction):
        panel = self.config.setdefault("panel", {})
        panel["title"] = self.title_input.value.strip() or DEFAULT_PANEL_TITLE
        panel["description"] = self.desc_input.value.strip() or DEFAULT_PANEL_TEXT
        await save_config(interaction.guild.id, self.config)
        await show(interaction, build_dashboard_embed(self.config, interaction.guild), DashboardView(self.config))


async def deploy_panel(interaction: discord.Interaction, config: dict):
    """Posts the apply panel in the chosen channel, or edits the live one in place (no duplicate panels)."""
    guild, panel = interaction.guild, config.setdefault("panel", {})
    channel = guild.get_channel(panel.get("channel_id") or 0)
    if not isinstance(channel, discord.TextChannel):
        return await interaction.response.send_message("❌ Pick the **channel** to deploy the panel in first.", ephemeral=True)
    if not panel_entries(config, guild):
        return await interaction.response.send_message(
            "❌ There is no fully set-up application to show. Create one (name, questions, submission channel) first.", ephemeral=True)

    await interaction.response.defer()
    embed, view = panel_embed(config, guild), panel_view(config, guild)
    try:
        existing = None
        if panel.get("message_id") and panel.get("deployed_channel_id") == channel.id:
            try:
                existing = await channel.fetch_message(panel["message_id"])
            except discord.NotFound:
                existing = None
        if existing:
            await existing.edit(embed=embed, view=view)
            msg, verb = existing, "updated"
        else:
            msg, verb = await channel.send(embed=embed, view=view), "deployed"
            old_ch_id, old_msg_id = panel.get("deployed_channel_id"), panel.get("message_id")
            if old_msg_id and old_ch_id and old_ch_id != channel.id:      # panel moved: remove the old one
                if old_ch := guild.get_channel(old_ch_id):
                    try:
                        await old_ch.get_partial_message(old_msg_id).delete()
                    except discord.HTTPException:
                        pass
    except discord.HTTPException as e:
        return await interaction.followup.send(f"❌ Discord rejected the panel: `{e.text}`\nCheck that I can post in {channel.mention}.", ephemeral=True)

    panel["message_id"], panel["deployed_channel_id"] = msg.id, channel.id
    await save_config(guild.id, config)
    await interaction.edit_original_response(embed=build_dashboard_embed(config, guild), view=DashboardView(config))
    await interaction.followup.send(f"✅ Panel {verb} in {channel.mention} — [jump to it]({msg.jump_url})", ephemeral=True)


# ------------------ CONFIG VIEWS ------------------ #
class DashboardView(ApplyConfigView):
    def __init__(self, config: dict):
        super().__init__(config)
        apps = config["apps"]
        options = []
        if len(apps) < MAX_APPS:
            options.append(discord.SelectOption(label="Create New Application", value="__new__", emoji="➕",
                                                description="Set up a new application form"))
        for app_id, a in apps.items():
            options.append(discord.SelectOption(
                label=a["name"][:100], value=app_id, emoji="📝",
                description=f"{len(a.get('questions', []))} question(s) • {'open' if a.get('enabled', True) else 'closed'}"))
        sel = discord.ui.Select(placeholder="Select an application to edit, or create a new one...", options=options[:25], row=0)
        sel.callback = self.select_cb
        self.add_item(sel)

        panel = config.get("panel") or {}
        ch_kwargs = dict(channel_types=[discord.ChannelType.text], placeholder="📢 Channel to deploy the apply panel in", row=1)
        try:
            ch = discord.ui.ChannelSelect(default_values=[discord.Object(id=panel["channel_id"], type=discord.TextChannel)], **ch_kwargs) \
                if panel.get("channel_id") else discord.ui.ChannelSelect(**ch_kwargs)
        except (TypeError, ValueError):
            ch = discord.ui.ChannelSelect(**ch_kwargs)
        ch.callback = self.channel_cb
        self.add_item(ch)

        icon, mode_name = DISPLAY_MODES[display_mode(config)]
        self.toggle_style.label = f"Style: {mode_name}"
        self.toggle_style.emoji = icon
        self.deploy.label = "Update Live Panel" if panel.get("message_id") else "Deploy Panel"
        closed = panel_closed(config)
        self.toggle_panel.label = "Panel: Closed" if closed else "Panel: Open"
        self.toggle_panel.style = discord.ButtonStyle.danger if closed else discord.ButtonStyle.success
        self.toggle_panel.emoji = "🔒" if closed else "🔓"
        self.delete_panel.disabled = not panel.get("message_id")

    async def select_cb(self, interaction: discord.Interaction):
        value = interaction.data["values"][0]
        if value == "__new__":
            return await interaction.response.send_modal(NameModal(self.config))
        await show(interaction, build_editor_embed(self.config, value, interaction.guild), EditorView(self.config, value))

    async def channel_cb(self, interaction: discord.Interaction):
        self.config.setdefault("panel", {})["channel_id"] = int(interaction.data["values"][0])
        await save_config(interaction.guild.id, self.config)
        await show(interaction, build_dashboard_embed(self.config, interaction.guild), DashboardView(self.config))

    @discord.ui.button(label="Style", style=discord.ButtonStyle.primary, row=2)
    async def toggle_style(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Buttons <-> dropdown. Saved instantly; Update Live Panel applies it to the posted panel."""
        panel = self.config.setdefault("panel", {})
        panel["display"] = "buttons" if display_mode(self.config) == "select" else "select"
        await save_config(interaction.guild.id, self.config)
        await show(interaction, build_dashboard_embed(self.config, interaction.guild), DashboardView(self.config))

    @discord.ui.button(label="Edit Panel Text", style=discord.ButtonStyle.secondary, emoji="📝", row=2)
    async def edit_text(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(PanelTextModal(self.config))

    @discord.ui.button(label="Deploy Panel", style=discord.ButtonStyle.success, emoji="🚀", row=2)
    async def deploy(self, interaction: discord.Interaction, button: discord.ui.Button):
        await deploy_panel(interaction, self.config)

    @discord.ui.button(label="Preview", style=discord.ButtonStyle.secondary, emoji="👁️", row=2)
    async def preview_panel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not panel_entries(self.config, interaction.guild):
            return await interaction.response.send_message("⚠️ No fully set-up application to show yet.", ephemeral=True)
        banner = discord.Embed(title="👁️ Preview", description="This is how the panel will look when deployed.\n*Preview only — nothing was posted.*", color=DARK_BLUE)
        await interaction.response.send_message(embeds=[banner, panel_embed(self.config, interaction.guild)],
                                                view=panel_view(self.config, interaction.guild, disabled=True), ephemeral=True)


    @discord.ui.button(label="Panel", style=discord.ButtonStyle.success, row=3)
    async def toggle_panel(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Closes / reopens the whole panel. Applying it to the posted message is done by Update Live Panel."""
        panel = self.config.setdefault("panel", {})
        panel["closed"] = not panel.get("closed", False)
        await save_config(interaction.guild.id, self.config)
        await show(interaction, build_dashboard_embed(self.config, interaction.guild), DashboardView(self.config))

    @discord.ui.button(label="Delete Panel Message", style=discord.ButtonStyle.danger, emoji="🗑️", row=3)
    async def delete_panel(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.config.setdefault("panel", {})
        msg_id, ch_id = panel.get("message_id"), panel.get("deployed_channel_id")
        if not msg_id:
            return await interaction.response.send_message("⚠️ There is no live panel to delete.", ephemeral=True)
        await interaction.response.defer()
        channel = interaction.guild.get_channel(ch_id or 0)
        if channel is not None:
            try:
                await channel.get_partial_message(msg_id).delete()
            except discord.NotFound:
                pass   # already deleted by hand — just forget it
            except discord.Forbidden:
                return await interaction.followup.send(f"❌ I'm not allowed to delete that message in {channel.mention}.", ephemeral=True)
            except discord.HTTPException as e:
                return await interaction.followup.send(f"❌ Couldn't delete the panel: `{e.text}`", ephemeral=True)
        panel.pop("message_id", None)
        panel.pop("deployed_channel_id", None)
        await save_config(interaction.guild.id, self.config)
        await interaction.edit_original_response(embed=build_dashboard_embed(self.config, interaction.guild), view=DashboardView(self.config))
        await interaction.followup.send("🗑️ Panel message deleted. Use **Deploy Panel** to post a new one.", ephemeral=True)


class ConfirmDeleteView(ApplyConfigView):
    def __init__(self, config: dict, app_id: str):
        super().__init__(config)
        self.app_id = app_id

    @discord.ui.button(label="Confirm Delete", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.config["apps"].pop(self.app_id, None)
        await save_config(interaction.guild.id, self.config)
        await show(interaction, build_dashboard_embed(self.config, interaction.guild), DashboardView(self.config))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await show(interaction, build_editor_embed(self.config, self.app_id, interaction.guild), EditorView(self.config, self.app_id))


class EditorView(ApplyConfigView):
    def __init__(self, config: dict, app_id: str):
        super().__init__(config)
        self.app_id = app_id
        app = config["apps"][app_id]

        ch_kwargs = dict(channel_types=[discord.ChannelType.text], placeholder="📢 Channel where submissions are sent", row=0)
        try:
            ch = discord.ui.ChannelSelect(default_values=[discord.Object(id=app["channel_id"], type=discord.TextChannel)], **ch_kwargs) \
                if app.get("channel_id") else discord.ui.ChannelSelect(**ch_kwargs)
        except (TypeError, ValueError):
            ch = discord.ui.ChannelSelect(**ch_kwargs)
        ch.callback = self.channel_cb
        self.add_item(ch)

        role_kwargs = dict(placeholder="🏷️ Role given when approved (optional)", min_values=0, max_values=1, row=1)
        try:
            rs = discord.ui.RoleSelect(default_values=[discord.Object(id=app["role_id"], type=discord.Role)], **role_kwargs) \
                if app.get("role_id") else discord.ui.RoleSelect(**role_kwargs)
        except (TypeError, ValueError):
            rs = discord.ui.RoleSelect(**role_kwargs)
        rs.callback = self.role_cb
        self.add_item(rs)

        cat_kwargs = dict(channel_types=[discord.ChannelType.category], min_values=0, max_values=1, row=2,
                          placeholder="🎫 Category for \"Open Ticket\" channels (optional)")
        try:
            cs = discord.ui.ChannelSelect(default_values=[discord.Object(id=app["ticket_category_id"], type=discord.CategoryChannel)], **cat_kwargs) \
                if app.get("ticket_category_id") else discord.ui.ChannelSelect(**cat_kwargs)
        except (TypeError, ValueError):
            cs = discord.ui.ChannelSelect(**cat_kwargs)
        cs.callback = self.ticket_category_cb
        self.add_item(cs)

        on = app.get("enabled", True)
        self.toggle.label = "Open" if on else "Closed"
        self.toggle.style = discord.ButtonStyle.success if on else discord.ButtonStyle.danger

    @property
    def app(self) -> dict:
        return self.config["apps"][self.app_id]

    async def _save_and_show(self, interaction: discord.Interaction):
        await save_config(interaction.guild.id, self.config)
        await show(interaction, build_editor_embed(self.config, self.app_id, interaction.guild), EditorView(self.config, self.app_id))

    async def channel_cb(self, interaction: discord.Interaction):
        self.app["channel_id"] = int(interaction.data["values"][0])
        await self._save_and_show(interaction)

    async def role_cb(self, interaction: discord.Interaction):
        values = interaction.data["values"]
        self.app["role_id"] = int(values[0]) if values else None
        await self._save_and_show(interaction)

    async def ticket_category_cb(self, interaction: discord.Interaction):
        values = interaction.data.get("values") or []
        self.app["ticket_category_id"] = int(values[0]) if values else None
        await self._save_and_show(interaction)

    @discord.ui.button(label="Name", style=discord.ButtonStyle.primary, emoji="✏️", row=3)
    async def edit_name(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(NameModal(self.config, self.app_id))

    @discord.ui.button(label="Questions", style=discord.ButtonStyle.primary, emoji="❓", row=3)
    async def edit_questions(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(QuestionsModal(self.config, self.app_id))

    @discord.ui.button(label="Open", row=3)
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.app["enabled"] = not self.app.get("enabled", True)
        await self._save_and_show(interaction)

    @discord.ui.button(label="Preview Questions", style=discord.ButtonStyle.secondary, emoji="👁️", row=3)
    async def preview(self, interaction: discord.Interaction, button: discord.ui.Button):
        qs = self.app.get("questions", [])
        body = "\n\n".join(f"**Question {i}/{len(qs)}**\n{q}" for i, q in enumerate(qs, 1)) or "*No questions yet*"
        await interaction.response.send_message(
            embeds=[discord.Embed(title="👁️ Preview", description="This is what applicants get in their DMs *(preview only)*", color=DARK_BLUE),
                    discord.Embed(title=f"📝 {self.app['name']}", description=body[:4000], color=DARK_BLUE)],
            ephemeral=True)

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger, emoji="🗑️", row=4)
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        warn = discord.Embed(title="⚠️ Delete Application",
                             description=f"Delete **{self.app['name']}**? Apply buttons already posted will stop working.\n"
                                         "Past submissions keep their Approve / Deny buttons.",
                             color=DANGER)
        await show(interaction, warn, ConfirmDeleteView(self.config, self.app_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, emoji="⬅️", row=4)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await show(interaction, build_dashboard_embed(self.config, interaction.guild), DashboardView(self.config))


# ------------------ COG ------------------ #
class Apply(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.active: set = set()      # (guild_id, user_id) currently answering questions in DMs
        self._tasks: set = set()

    async def cog_load(self):
        # MongoDB deletes a submission automatically once its expire_at has passed: 14 days after it was sent
        # (nobody reviewed it) or 12 hours after it was approved/denied. (MongoDB checks about once a minute.)
        try:
            await apply_subs_col.create_index("expire_at", expireAfterSeconds=0)
        except Exception as e:
            print(f"[apply] couldn't create the submissions TTL index: {e!r}")
        try:
            # pending submissions saved before this change get an expiry too (created + 14 days)
            await apply_subs_col.update_many(
                {"status": "pending", "expire_at": {"$exists": False}},
                [{"$set": {"expire_at": {"$add": [{"$toDate": {"$multiply": ["$created", 1000]}},
                                                  PENDING_KEEP_DAYS * 86400 * 1000]}}}])
        except Exception as e:
            print(f"[apply] couldn't add an expiry to old pending submissions: {e!r}")

    # ---- checks shared by the ?apply command and the Apply button ----
    async def precheck(self, guild: discord.Guild, user: discord.abc.User, app_id: str):
        """Returns (app, error_message)."""
        config = await load_config(guild.id)
        app = config["apps"].get(app_id)
        if not app:
            return None, "❌ This application no longer exists."
        if not app.get("enabled", True) or panel_closed(config):
            return None, "🔒 This application is currently closed."
        if app_issues(app, guild):
            return None, "⚠️ This application isn't fully set up yet. Ask an admin."
        if (guild.id, user.id) in self.active:
            return None, "⏳ You are already filling in an application. Check your DMs!"
        pending = await apply_subs_col.find_one({"guild_id": guild.id, "user_id": user.id, "status": "pending"})
        if pending:
            app_label = f" (**{pending['app_name']}**)" if pending.get("app_name") else ""
            return None, f"⏳ You already have a pending application{app_label}. Please wait until staff approve or deny it before submitting another."
        return app, None

    def launch(self, guild: discord.Guild, member: discord.Member, app_id: str, app: dict):
        task = asyncio.create_task(self._run_application(guild, member, app_id, app))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run_application(self, guild: discord.Guild, member: discord.Member, app_id: str, app: dict):
        key = (guild.id, member.id)
        self.active.add(key)
        try:
            await self._dm_flow(guild, member, app_id, app)
        except Exception as e:  # never leave the user stuck in "active"
            print(f"[apply] flow error: {e!r}")
        finally:
            self.active.discard(key)

    async def _dm_flow(self, guild: discord.Guild, member: discord.Member, app_id: str, app: dict):
        questions = app["questions"]
        intro = discord.Embed(
            title=f"📝 {app['name']}",
            description=(f"You are applying in **{guild.name}**.\n"
                         f"There are **{len(questions)}** question(s). Answer each one in this chat.\n"
                         f"You have {ANSWER_TIMEOUT // 60} minutes per question. Type `cancel` to stop at any time."),
            color=DARK_BLUE
        )
        await member.send(embed=intro)

        def check(m: discord.Message):
            return m.author.id == member.id and isinstance(m.channel, discord.DMChannel)

        answers = []
        for i, q in enumerate(questions, 1):
            await member.send(embed=discord.Embed(title=f"Question {i}/{len(questions)}", description=q, color=DARK_BLUE))
            try:
                msg = await self.bot.wait_for("message", check=check, timeout=ANSWER_TIMEOUT)
            except asyncio.TimeoutError:
                return await member.send(embed=discord.Embed(description="⏳ Application timed out. Start again with the Apply button or `?apply`.", color=WARNING))
            text = msg.content.strip()
            if text.lower() == "cancel":
                return await member.send(embed=discord.Embed(description="❌ Application cancelled.", color=DANGER))
            if msg.attachments:
                text = (text + "\n" if text else "") + "\n".join(a.url for a in msg.attachments)
            if len(text) > MAX_ANSWER_LEN:
                text = text[:MAX_ANSWER_LEN - 1] + "…"
                await member.send(embed=discord.Embed(description=f"ℹ️ Your answer was cut to {MAX_ANSWER_LEN} characters.", color=WARNING))
            answers.append((q, text))

        # review + confirm
        recap = discord.Embed(title="📋 Your answers", description="Press **Submit** to send your application to the staff.", color=DARK_BLUE)
        shown = 0
        for i, (q, a) in enumerate(answers, 1):
            field = (f"{i}. {q}"[:256], a[:300] + ("…" if len(a) > 300 else ""))
            if shown + len(field[0]) + len(field[1]) > 4500:
                recap.set_footer(text="…and more (all answers will be sent)")
                break
            recap.add_field(name=field[0], value=field[1] or "*No answer*", inline=False)
            shown += len(field[0]) + len(field[1])
        view = SubmitView(member)
        confirm_msg = await member.send(embed=recap, view=view)
        await view.wait()
        if view.value is None:
            await confirm_msg.edit(view=None)
            return await member.send(embed=discord.Embed(description="⏳ Application timed out before you submitted it.", color=WARNING))
        if not view.value:
            return await member.send(embed=discord.Embed(description="❌ Application cancelled.", color=DANGER))

        # post to the review channel
        existing_pending = await apply_subs_col.find_one({"guild_id": guild.id, "user_id": member.id, "status": "pending"})
        if existing_pending:
            return await member.send(embed=discord.Embed(
                description="⏳ You already have a pending application awaiting review. Please wait until staff approve or deny it before submitting another.",
                color=WARNING))
        channel = guild.get_channel(app.get("channel_id") or 0)
        if channel is None:
            return await member.send(embed=discord.Embed(description="❌ The submission channel no longer exists. Please tell an admin.", color=DANGER))

        sub_id = uuid.uuid4().hex[:12]
        pages = build_submission_pages(app["name"], member, answers)
        try:
            first = await channel.send(embed=pages[0], view=review_view(sub_id, with_ticket=bool(app.get("ticket_category_id"))))
            for extra in pages[1:]:
                await channel.send(embed=extra)
        except discord.HTTPException:
            return await member.send(embed=discord.Embed(description="❌ I couldn't post your application (missing permissions). Please tell an admin.", color=DANGER))

        await apply_subs_col.insert_one({
            "_id": sub_id, "guild_id": guild.id, "app_id": app_id, "app_name": app["name"],
            "user_id": member.id, "answers": [list(x) for x in answers], "status": "pending",
            "channel_id": channel.id, "message_id": first.id, "created": int(time.time()),
            "expire_at": datetime.now(timezone.utc) + timedelta(days=PENDING_KEEP_DAYS),   # replaced by the 12-hour expiry once reviewed
        })
        await member.send(embed=discord.Embed(
            title="✅ Application submitted",
            description=f"Your application for **{app['name']}** was sent to the staff of **{guild.name}**. You'll get a DM with the result.",
            color=SUCCESS))

    async def _reset_select(self, message: discord.Message, guild: discord.Guild):
        """A dropdown keeps showing the chosen option; restore the fresh panel so it can be picked again."""
        if message is None:
            return
        try:
            config = await load_config(guild.id)
            await message.edit(view=panel_view(config, guild))
        except discord.HTTPException:
            pass

    # ---- persistent buttons ----
    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component or not interaction.guild:
            return
        custom_id = interaction.data.get("custom_id", "")

        if custom_id.startswith("apply_start:") or custom_id == "apply_select":
            from_select = custom_id == "apply_select"
            if from_select:
                values = interaction.data.get("values") or []
                if not values:
                    return
                app_id = values[0]
                asyncio.create_task(self._reset_select(interaction.message, interaction.guild))
            else:
                app_id = custom_id.split(":", 1)[1]
            app, error = await self.precheck(interaction.guild, interaction.user, app_id)
            if error:
                return await interaction.response.send_message(error, ephemeral=True)
            # Ask first; the DM application only starts after the applicant confirms.
            await interaction.response.send_message(
                embed=start_confirm_embed(app, interaction.guild),
                view=StartConfirmView(self, interaction.guild, interaction.user, app_id), ephemeral=True)

        elif custom_id.startswith("apply_tk:"):
            if not can_review(interaction.user):
                return await interaction.response.send_message("❌ Only staff (Manage Server) can open application tickets.", ephemeral=True)
            await open_application_ticket(interaction, custom_id.split(":", 1)[1])

        elif custom_id.startswith(("apply_ok:", "apply_no:")):
            action, sub_id = custom_id.split(":", 1)
            if not can_review(interaction.user):
                return await interaction.response.send_message("❌ Only staff (Manage Server) can review applications.", ephemeral=True)
            if action == "apply_ok":
                await finalize_review(interaction, sub_id, "approved")
            else:
                await interaction.response.send_modal(DenyReasonModal(sub_id))

    # ---- commands ----
    @commands.hybrid_command(name="applyconfig", aliases=["appconfig"], description="Configure applications (name, questions, review channel).")
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def applyconfig(self, ctx: commands.Context):
        config = await load_config(ctx.guild.id)
        await ctx.send(embed=build_dashboard_embed(config, ctx.guild), view=DashboardView(config))

    @commands.hybrid_command(name="apply", description="Start an application. The bot will DM you the questions.",
                             usage="?apply [application name]")
    @app_commands.describe(name="Name of the application (optional if the server only has one)")
    @commands.guild_only()
    async def apply(self, ctx: commands.Context, *, name: str = None):
        config = await load_config(ctx.guild.id)
        open_apps = {k: a for k, a in config["apps"].items()
                     if a.get("enabled", True) and not panel_closed(config) and not app_issues(a, ctx.guild)}
        if not open_apps:
            return await ctx.send("🔒 There are no open applications right now.", ephemeral=True)

        if name:
            match = next((k for k, a in open_apps.items() if a["name"].lower() == name.lower()), None) \
                or next((k for k, a in open_apps.items() if name.lower() in a["name"].lower()), None)
            if not match:
                return await ctx.send(f"❌ No open application called **{name}**. Open: " + ", ".join(f"`{a['name']}`" for a in open_apps.values()), ephemeral=True)
        elif len(open_apps) == 1:
            match = next(iter(open_apps))
        else:
            return await ctx.send("📝 Which one? Use `?apply <name>`. Open applications: " + ", ".join(f"`{a['name']}`" for a in open_apps.values()), ephemeral=True)

        app, error = await self.precheck(ctx.guild, ctx.author, match)
        if error:
            return await ctx.send(error, ephemeral=True)
        await ctx.send(embed=start_confirm_embed(app, ctx.guild),
                       view=StartConfirmView(self, ctx.guild, ctx.author, match), ephemeral=True)


async def setup(bot):
    await bot.add_cog(Apply(bot))
