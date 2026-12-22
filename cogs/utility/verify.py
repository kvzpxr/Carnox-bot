import io
import os
import random
from dotenv import load_dotenv
import discord
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorClient
from PIL import Image, ImageDraw, ImageFont

from view.theme import DARK_BLUE, SUCCESS, DANGER
from view import layout as ui

load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
mongo_client = AsyncIOMotorClient(os.getenv("MONGO_URI"))
db = mongo_client["discord_bot"]
verify_col = db["verify_config"]

# ------------------ CONSTANTS ------------------ #
DEFAULT_TITLE = "Verification"
DEFAULT_MESSAGE = "Click the button below to verify yourself and gain access to the server."
CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I/L to avoid confusion
DEFAULT_CODE_LENGTH = 5
MIN_CODE_LENGTH = 3
MAX_CODE_LENGTH = 10

# key -> (display name, description)
VERIFY_TYPES = {
    "button": ("Button", "One click on the button and you are verified."),
    "code":   ("Code",   "Members must type the code shown in an image."),
    "math":   ("Math",   "Members must solve a small math question."),
}


# ------------------ DATABASE HELPERS ------------------ #
async def load_config(guild_id) -> dict:
    doc = await verify_col.find_one({"_id": str(guild_id)}) or {"_id": str(guild_id)}
    doc.setdefault("type", "button")
    doc.setdefault("title", DEFAULT_TITLE)
    doc.setdefault("message", DEFAULT_MESSAGE)
    doc.setdefault("code_length", DEFAULT_CODE_LENGTH)
    doc.setdefault("remove_role_id", None)
    return doc


async def save_config(guild_id, config: dict):
    data = {k: v for k, v in config.items() if k != "_id"}
    await verify_col.update_one({"_id": str(guild_id)}, {"$set": data}, upsert=True)


# ------------------ HELPERS ------------------ #
def build_panel_embed(config: dict) -> discord.Embed:
    """The embed members see on the verification panel (also used for the preview)."""
    return discord.Embed(
        title=config.get("title") or DEFAULT_TITLE,
        description=config.get("message") or DEFAULT_MESSAGE,
        color=DARK_BLUE
    )


def build_dashboard_embed(config: dict) -> discord.Embed:
    type_name, type_desc = VERIFY_TYPES.get(config.get("type"), VERIFY_TYPES["button"])
    role_id = config.get("role_id")
    remove_id = config.get("remove_role_id")
    chan_id = config.get("channel_id")
    code_len = config.get("code_length") or DEFAULT_CODE_LENGTH

    method = ui.section("🔐 Verify Type", f"**{type_name}**", type_desc)
    setup = ui.section(
        "⚙️ Setup",
        ui.line("Verified role", f"<@&{role_id}>" if role_id else "Not set"),
        ui.line("Role removed on verify", f"<@&{remove_id}>" if remove_id else "None"),
        ui.line("Code length", f"**{code_len}** characters" + ("" if config.get("type") == "code" else " *(code type only)*")),
        ui.line("Panel channel", f"<#{chan_id}>" if chan_id else "Not set"),
    )
    panel = ui.section(
        "📝 Panel",
        ui.line("Title", f"**{config.get('title') or DEFAULT_TITLE}**"),
        ui.line("Message", ui.clip(config.get("message") or DEFAULT_MESSAGE, 600)),
    )
    parts = [method, setup, panel]
    if config.get("panel_message_id") and config.get("panel_channel_id"):
        parts.append(ui.section(
            "📡 Live Panel",
            f"https://discord.com/channels/{config['_id']}/{config['panel_channel_id']}/{config['panel_message_id']}"))
    return ui.embed("🛡️ Verification Settings", *parts, color=DARK_BLUE, footer="Everything saves instantly")


def role_problem(guild: discord.Guild, role: discord.Role | None) -> str | None:
    """Returns why the bot can't hand out / take away this role, or None when it's fine."""
    if role is None:
        return "The verified role no longer exists. Pick it again in `?verifyconfig`."
    if role.is_default() or role.managed:
        return f"{role.mention} can't be managed by the bot (it is @everyone or an integration role)."
    me = guild.me
    if not me.guild_permissions.manage_roles:
        return "I need the **Manage Roles** permission to manage the verification roles."
    if role >= me.top_role:
        return f"{role.mention} is higher than (or equal to) my top role. Move my role above it."
    return None


def make_code_image(code: str) -> io.BytesIO:
    """Draws a noisy image of the code. Works with any Pillow version (default bitmap font, scaled up)."""
    width, height = 36 + 44 * len(code), 100
    img = Image.new("RGB", (width, height), (32, 36, 48))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()

    for _ in range(5):  # noise lines
        draw.line([(random.randint(0, width), random.randint(0, height)),
                   (random.randint(0, width), random.randint(0, height))],
                  fill=tuple(random.randint(55, 100) for _ in range(3)), width=1)

    x = 18
    for ch in code:
        tile = Image.new("RGBA", (14, 14), (0, 0, 0, 0))
        ImageDraw.Draw(tile).text((2, 0), ch, font=font,
                                  fill=(random.randint(170, 255), random.randint(170, 255), random.randint(170, 255), 255))
        tile = tile.resize((44, 44), Image.NEAREST).rotate(random.randint(-25, 25), expand=True, resample=Image.BICUBIC)
        img.paste(tile, (x, random.randint(8, 28)), tile)
        x += 44

    for _ in range(120):  # noise dots
        draw.point((random.randint(0, width - 1), random.randint(0, height - 1)),
                   fill=tuple(random.randint(90, 200) for _ in range(3)))

    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf


async def give_verified_role(interaction: discord.Interaction, config: dict) -> bool:
    """Gives the verified role. Answers the user itself when something is wrong. Returns True on success."""
    role = interaction.guild.get_role(config.get("role_id") or 0)
    problem = role_problem(interaction.guild, role)
    if problem:
        msg = "Verification isn't set up correctly. Please tell a staff member."
        if interaction.user.guild_permissions.administrator:
            msg = f"{msg}\n\n**Admin info:** {problem}"
        await _reply(interaction, msg)
        return False
    try:
        await interaction.user.add_roles(role, reason="Passed verification")
    except discord.HTTPException:
        await _reply(interaction, "I couldn't give you the verified role. Please tell a staff member.")
        return False

    # Optional: take away the "unverified" role once the member passed. Never blocks the verification itself.
    remove_role = interaction.guild.get_role(config.get("remove_role_id") or 0)
    if remove_role and remove_role in interaction.user.roles and not role_problem(interaction.guild, remove_role):
        try:
            await interaction.user.remove_roles(remove_role, reason="Passed verification")
        except discord.HTTPException:
            pass
    return True


async def _reply(interaction: discord.Interaction, content: str, **kwargs):
    if interaction.response.is_done():
        await interaction.followup.send(content, ephemeral=True, **kwargs)
    else:
        await interaction.response.send_message(content, ephemeral=True, **kwargs)


# ------------------ MEMBER-FACING VERIFICATION ------------------ #
class AnswerModal(discord.ui.Modal):
    def __init__(self, answer: str, config: dict, label: str):
        super().__init__(title="Verification")
        self.answer = answer.lower()
        self.config = config
        self.input = discord.ui.TextInput(label=label[:45], max_length=20, required=True)
        self.add_item(self.input)

    async def on_submit(self, interaction: discord.Interaction):
        if self.input.value.strip().lower() != self.answer:
            return await interaction.response.send_message(
                "That's not correct. Press the **Verify** button on the panel to try again.", ephemeral=True)
        if await give_verified_role(interaction, self.config):
            done = discord.Embed(title="Verified!", description="You now have access to the server.", color=SUCCESS)
            if interaction.message is not None:
                # Turn the code/question message itself into the "Verified!" message (no second message).
                await interaction.response.edit_message(embed=done, view=None, attachments=[])
            else:
                await interaction.response.send_message(embed=done, ephemeral=True)


class ChallengeView(discord.ui.View):
    """Ephemeral view holding the answer of one code/math challenge."""
    def __init__(self, answer: str, config: dict, label: str):
        super().__init__(timeout=300)
        self.answer = answer
        self.config = config
        self.label = label

    @discord.ui.button(label="Enter Answer", style=discord.ButtonStyle.primary)
    async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AnswerModal(self.answer, self.config, self.label))


class VerifyPanelView(discord.ui.View):
    """The persistent panel members click. Settings are read live, so config changes apply at once."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Verify", style=discord.ButtonStyle.success, custom_id="persistent_verify_btn")
    async def verify(self, interaction: discord.Interaction, button: discord.ui.Button):
        config = await load_config(interaction.guild.id)
        role = interaction.guild.get_role(config.get("role_id") or 0)

        if role and role in interaction.user.roles:
            return await interaction.response.send_message("You are already verified.", ephemeral=True)

        vtype = config.get("type", "button")

        if vtype == "button":
            if await give_verified_role(interaction, config):
                await interaction.response.send_message(
                    embed=discord.Embed(title="Verified", description="You now have access to the server.", color=SUCCESS),
                    ephemeral=True)
            return

        # Fail early (before showing a challenge) if the role can't be given.
        problem = role_problem(interaction.guild, role)
        if problem:
            return await give_verified_role(interaction, config)

        if vtype == "code":
            length = int(config.get("code_length") or DEFAULT_CODE_LENGTH)
            code = "".join(random.choices(CODE_CHARS, k=length))
            file = discord.File(make_code_image(code), filename="code.png")
            embed = discord.Embed(title="Type the code", description="Read the code in the image, then press **Enter Answer**.", color=DARK_BLUE)
            embed.set_image(url="attachment://code.png")
            await interaction.response.send_message(embed=embed, file=file, view=ChallengeView(code, config, "Code from the image"), ephemeral=True)
        else:  # math
            a, b = random.randint(2, 20), random.randint(2, 20)
            op = random.choice(["+", "-", "x"])
            result = a + b if op == "+" else a - b if op == "-" else a * b
            embed = discord.Embed(title="Solve this", description=f"**What is {a} {op} {b}?**\nThen press **Enter Answer**.", color=DARK_BLUE)
            await interaction.response.send_message(embed=embed, view=ChallengeView(str(result), config, f"{a} {op} {b} = ?"), ephemeral=True)


# ------------------ CONFIG DASHBOARD ------------------ #
class PanelTextModal(discord.ui.Modal):
    def __init__(self, view: "VerifyConfigView"):
        super().__init__(title="Panel Title & Message")
        self.parent = view
        self.title_input = discord.ui.TextInput(
            label="Title", max_length=100, required=True,
            default=view.config.get("title") or DEFAULT_TITLE)
        self.message_input = discord.ui.TextInput(
            label="Panel message", style=discord.TextStyle.paragraph, max_length=1500, required=True,
            default=view.config.get("message") or DEFAULT_MESSAGE)
        self.add_item(self.title_input)
        self.add_item(self.message_input)

    async def on_submit(self, interaction: discord.Interaction):
        self.parent.config["title"] = self.title_input.value.strip()
        self.parent.config["message"] = self.message_input.value.strip()
        await save_config(interaction.guild.id, self.parent.config)
        await interaction.response.edit_message(embed=build_dashboard_embed(self.parent.config), view=self.parent)


class CodeLengthModal(discord.ui.Modal):
    def __init__(self, view: "VerifyConfigView"):
        super().__init__(title="Verification Code Length")
        self.parent = view
        self.length_input = discord.ui.TextInput(
            label=f"Characters ({MIN_CODE_LENGTH}-{MAX_CODE_LENGTH})", max_length=2, required=True,
            default=str(view.config.get("code_length") or DEFAULT_CODE_LENGTH))
        self.add_item(self.length_input)

    async def on_submit(self, interaction: discord.Interaction):
        raw = self.length_input.value.strip()
        if not raw.isdigit() or not MIN_CODE_LENGTH <= int(raw) <= MAX_CODE_LENGTH:
            return await interaction.response.send_message(
                f"❌ Enter a whole number between **{MIN_CODE_LENGTH}** and **{MAX_CODE_LENGTH}**.", ephemeral=True)
        self.parent.config["code_length"] = int(raw)
        await save_config(interaction.guild.id, self.parent.config)
        await interaction.response.edit_message(embed=build_dashboard_embed(self.parent.config), view=self.parent)


class VerifyConfigView(discord.ui.View):
    def __init__(self, author: discord.abc.User, config: dict):
        super().__init__(timeout=600)  # 10 minutes
        self.author = author
        self.config = config
        self.message = None
        self._sync_send_button()

    def _sync_send_button(self):
        live = bool(self.config.get("panel_message_id") and self.config.get("panel_channel_id"))
        self.send_panel.label = "Update Panel" if live else "Send Panel"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            await interaction.response.send_message("Only the person who opened this menu can use it.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def _save_and_show(self, interaction: discord.Interaction):
        await save_config(interaction.guild.id, self.config)
        self._sync_send_button()
        await interaction.response.edit_message(embed=build_dashboard_embed(self.config), view=self)

    @discord.ui.select(
        placeholder="Verify type",
        row=0,
        options=[discord.SelectOption(label=name, value=key, description=desc) for key, (name, desc) in VERIFY_TYPES.items()]
    )
    async def type_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.config["type"] = select.values[0]
        await self._save_and_show(interaction)

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Verified role", min_values=1, max_values=1, row=1)
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        role = select.values[0]
        problem = role_problem(interaction.guild, role)
        if problem:
            return await interaction.response.send_message(problem, ephemeral=True)
        self.config["role_id"] = role.id
        await self._save_and_show(interaction)

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Role to remove when verified (e.g. Unverified)",
                       min_values=1, max_values=1, row=2)
    async def remove_role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        role = select.values[0]
        if role.id == self.config.get("role_id"):
            return await interaction.response.send_message(
                "❌ That is the verified role itself. Pick a different role to remove.", ephemeral=True)
        problem = role_problem(interaction.guild, role)
        if problem:
            return await interaction.response.send_message(problem, ephemeral=True)
        self.config["remove_role_id"] = role.id
        await self._save_and_show(interaction)

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text],
                       placeholder="Channel to post the panel in", min_values=1, max_values=1, row=3)
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.config["channel_id"] = select.values[0].id
        await self._save_and_show(interaction)

    @discord.ui.button(label="Edit Title & Message", style=discord.ButtonStyle.primary, row=4)
    async def edit_text(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(PanelTextModal(self))

    @discord.ui.button(label="Code Length", style=discord.ButtonStyle.primary, row=4)
    async def code_length(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(CodeLengthModal(self))

    @discord.ui.button(label="Clear Removal Role", style=discord.ButtonStyle.secondary, row=4)
    async def clear_remove_role(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.config["remove_role_id"] = None
        await self._save_and_show(interaction)

    @discord.ui.button(label="Preview Panel", style=discord.ButtonStyle.secondary, row=4)
    async def preview(self, interaction: discord.Interaction, button: discord.ui.Button):
        preview_view = discord.ui.View(timeout=300)
        preview_view.add_item(discord.ui.Button(label="Verify", style=discord.ButtonStyle.success, disabled=True))
        vtype = self.config.get("type", "button")
        banner = discord.Embed(title="👁️ Panel Preview", description="This is how members will see the panel.\n*Preview only — nothing was posted.*", color=DARK_BLUE)
        step = {
            "button": "Members press **Verify** and instantly get the verified role.",
            "code": f"Members press **Verify**, read a {self.config.get('code_length') or DEFAULT_CODE_LENGTH}-character code from an image, and type it in to get the role.",
            "math": "Members press **Verify**, solve a small maths question, and type the answer in to get the role.",
        }.get(vtype, "Members press **Verify** to get the verified role.")
        role = interaction.guild.get_role(self.config.get("role_id") or 0)
        remove_role = interaction.guild.get_role(self.config.get("remove_role_id") or 0)
        extra = f"\n**Role removed on verify:** {remove_role.mention}" if remove_role else ""
        flow = discord.Embed(title="What happens next", color=DARK_BLUE,
                             description=f"{step}\n**Verified role:** {role.mention if role else '⚠️ not set yet'}{extra}")
        await interaction.response.send_message(embeds=[banner, build_panel_embed(self.config), flow], view=preview_view, ephemeral=True)

    @discord.ui.button(label="Send Panel", style=discord.ButtonStyle.success, row=4)
    async def send_panel(self, interaction: discord.Interaction, button: discord.ui.Button):
        role = interaction.guild.get_role(self.config.get("role_id") or 0)
        channel = interaction.guild.get_channel(self.config.get("channel_id") or 0)

        if not role:
            return await interaction.response.send_message("Pick the **verified role** first.", ephemeral=True)
        if not channel:
            return await interaction.response.send_message("Pick the **channel** to post the panel in first.", ephemeral=True)
        if problem := role_problem(interaction.guild, role):
            return await interaction.response.send_message(problem, ephemeral=True)

        # Edit the live panel in place when it still exists in the chosen channel; otherwise post a new one.
        existing = None
        old_channel_id, old_message_id = self.config.get("panel_channel_id"), self.config.get("panel_message_id")
        if old_message_id and old_channel_id == channel.id:
            try:
                existing = await channel.fetch_message(old_message_id)
            except discord.NotFound:
                existing = None
            except discord.HTTPException:
                existing = None

        try:
            if existing:
                await existing.edit(embed=build_panel_embed(self.config), view=VerifyPanelView())
                msg, verb = existing, "updated"
            else:
                msg, verb = await channel.send(embed=build_panel_embed(self.config), view=VerifyPanelView()), "sent"
                # the panel moved to another channel: remove the old one so there are no duplicates
                if old_message_id and old_channel_id and old_channel_id != channel.id:
                    old_channel = interaction.guild.get_channel(old_channel_id)
                    if old_channel:
                        try:
                            await old_channel.get_partial_message(old_message_id).delete()
                        except discord.HTTPException:
                            pass
        except discord.Forbidden:
            return await interaction.response.send_message(f"I can't send messages in {channel.mention}.", ephemeral=True)
        except discord.HTTPException as e:
            return await interaction.response.send_message(f"Couldn't send the panel: {e.text}", ephemeral=True)

        self.config["panel_channel_id"] = channel.id
        self.config["panel_message_id"] = msg.id
        await save_config(interaction.guild.id, self.config)
        self._sync_send_button()
        await interaction.response.send_message(f"Verification panel {verb} in {channel.mention} — [jump to it]({msg.jump_url})", ephemeral=True)
        try:
            await interaction.message.edit(embed=build_dashboard_embed(self.config), view=self)
        except discord.HTTPException:
            pass


# ------------------ COG DEFINITION ------------------ #
class Verify(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_view(VerifyPanelView())   # keeps old panels working after a restart

    @commands.hybrid_command(name="verifyconfig", aliases=["vconfig"], description="Set up the verification panel.")
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def verifyconfig(self, ctx: commands.Context):
        """Opens the verification dashboard: verify type, verified role, role removed on verify, code length, title and panel message."""
        config = await load_config(ctx.guild.id)
        view = VerifyConfigView(ctx.author, config)
        view.message = await ctx.send(embed=build_dashboard_embed(config), view=view)


async def setup(bot):
    await bot.add_cog(Verify(bot))
