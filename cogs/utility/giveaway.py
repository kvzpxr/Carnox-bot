import asyncio
import io
from datetime import datetime, timedelta, timezone
import re
import random
import os
from dotenv import load_dotenv
import discord
from view.theme import DARK_BLUE
from view import layout as ui
from discord.ext import commands
from discord import app_commands
from motor.motor_asyncio import AsyncIOMotorClient

# Load environment variables
load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI) 
db = mongo_client["discord_bot"] 

giveaways_col = db["giveaways"] 
giveaway_configs_col = db["giveaway_configs"] 
# NOTE: the old "giveaway_daily_messages" collection (one document per member / channel / day) is no longer used.
# Message requirements are now counted inside the giveaway document itself (field "msg_counts") and are
# deleted together with it.
GIVEAWAY_KEEP_DAYS = 3   # an ended giveaway is removed from MongoDB this many days after it ends
MAX_GIVEAWAY_SECONDS = 30 * 86400   # maximum giveaway duration: 30 days

# ------------------ UTILS ------------------ #
TIME_REGEX = re.compile(r"^(\d+)([smhd])$") 

def parse_duration(duration_str: str) -> int | None:
    match = TIME_REGEX.match(duration_str.lower()) 
    if not match: 
        return None 
    amount, unit = int(match.group(1)), match.group(2) 
    multipliers = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400} 
    return amount * multipliers[unit] 

async def get_settings_embed(guild_id: str) -> discord.Embed:
    """Helper function to generate the latest settings embed for a guild."""
    config = await giveaway_configs_col.find_one({"_id": guild_id}) or {}

    c_color = config.get("default_color")
    req_r = config.get("default_required_role")
    bl_roles = config.get("blacklisted_roles", [])
    ent_roles = config.get("entry_roles", {})
    dm_msg = config.get("default_dm_message")

    look = ui.section(
        "🎨 Defaults",
        ui.line("Embed color", f"`{c_color}`" if c_color else "None"),
        ui.line("Required role", f"<@&{req_r}>" if req_r else "None"),
    )
    restrictions = ui.section(
        "🚫 Blacklisted Roles",
        ", ".join(f"<@&{r}>" for r in bl_roles) if bl_roles else "None",
    )
    entries = ui.section(
        "🎟️ Bonus Entry Roles",
        "\n".join(f"<@&{r}>: +{v} entries" for r, v in sorted(ent_roles.items(), key=lambda kv: kv[1], reverse=True)) if ent_roles else "None",
    )
    dm = ui.section(
        "✉️ Default Win DM Message",
        f"```\n{ui.clip(dm_msg, 900)}\n```" if dm_msg else "*(Using Default Bot Message)*",
    )
    tr_id = config.get("transcript_channel")
    transcript = ui.section(
        "📜 Transcript Channel",
        f"<#{tr_id}>" if tr_id else "Not set (no transcript is posted)",
    )
    return ui.embed("⚙️ Server Giveaway Settings", look, restrictions, entries, transcript, dm,
                    color=DARK_BLUE, footer="Everything saves instantly")

def build_giveaway_embed(*, prize, winners, ends_ts, host_mention, color, required_role_id=None,
                         message_requirement=None, message_requirement_channel_mention=None,
                         guild_entries=None, image_url=None, thumbnail_url=None) -> discord.Embed:
    """The giveaway message. Used by real giveaways and by the config preview, so they always match."""
    embed_color = DARK_BLUE
    if color:
        try:
            embed_color = discord.Color.from_str(color)
        except ValueError:
            pass
    desc = f"**Winners:** {winners}\n**Ends:** <t:{int(ends_ts)}:R>\n**Hosted by:** {host_mention}"
    if required_role_id:
        desc += f"\n**Required Role:** <@&{required_role_id}>"
    if message_requirement:
        desc += f"\n**Message Requirement:** {message_requirement} messages in {message_requirement_channel_mention or 'the server'} after this giveaway started"
    if guild_entries:
        roles_str = "\n".join(f"<@&{r_id}>: +{m} entries" for r_id, m in sorted(guild_entries.items(), key=lambda kv: kv[1], reverse=True))  # most entries first
        desc += f"\n\n**Bonus Entries:**\n{roles_str}"
    embed = discord.Embed(title=prize, description=desc, color=embed_color)
    if image_url: embed.set_image(url=image_url)
    if thumbnail_url: embed.set_thumbnail(url=thumbnail_url)
    return embed


# ------------------ UI COMPONENTS ------------------ #
LEAVE_PREFIX = "gw_leave:"


def LeaveGiveawayView(message_id: int) -> discord.ui.View:
    """'Leave Giveaway' button. The giveaway message id is stored in the button's custom_id and the
    click is handled by Giveaway.on_interaction, so it keeps working after a restart."""
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Leave Giveaway", style=discord.ButtonStyle.danger,
                                    custom_id=f"{LEAVE_PREFIX}{message_id}"))
    return view


JOIN_LABEL = "Join"


async def refresh_join_count(message, bot: commands.Bot, count: int):
    """Shows the number of members who entered on the Join button (extra role entries are NOT counted)."""
    try:
        await message.edit(view=GiveawayView(bot, count))
    except (discord.HTTPException, AttributeError):
        pass


async def handle_leave(interaction: discord.Interaction, message_id: int):
    gw_doc = await giveaways_col.find_one({"message_id": message_id})
    if not gw_doc or gw_doc.get("status") != "active":
        return await interaction.response.send_message(
            embed=discord.Embed(description="❌ This giveaway has ended or doesn't exist!", color=discord.Color.red()),
            ephemeral=True)

    participants = set(gw_doc.get("participants", []))
    if interaction.user.id in participants:
        participants.remove(interaction.user.id)
        await giveaways_col.update_one({"message_id": message_id}, {"$set": {"participants": list(participants)}})
        await interaction.response.edit_message(
            embed=discord.Embed(description="✅ You have successfully left the giveaway.", color=discord.Color.green()),
            view=None)
        if interaction.channel is not None:
            await refresh_join_count(interaction.channel.get_partial_message(message_id), interaction.client, len(participants))
    else:
        await interaction.response.send_message(
            embed=discord.Embed(description="⚠️ You are not currently in this giveaway.", color=discord.Color.gold()),
            ephemeral=True)


class GiveawayView(discord.ui.View):
    def __init__(self, bot: commands.Bot, count: int | None = None):
        super().__init__(timeout=None)
        self.bot = bot
        if count is not None:
            self.join_btn.label = f"{JOIN_LABEL} ({count})"

    @discord.ui.button(label=JOIN_LABEL, style=discord.ButtonStyle.success, emoji="🎉", custom_id="gw_join_btn")
    async def join_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        gw_doc = await giveaways_col.find_one({"message_id": interaction.message.id})
        if not gw_doc or gw_doc.get("status") != "active":
            return await interaction.response.send_message("This giveaway has ended or doesn't exist!", ephemeral=True)
        
        required_role_id = gw_doc.get("required_role")
        if required_role_id:
            role = interaction.guild.get_role(required_role_id)
            if role and role not in interaction.user.roles:
                return await interaction.response.send_message(f"You must have the {role.mention} role to join!", ephemeral=True)

        user_id = interaction.user.id

        # --- MESSAGE REQUIREMENT CHECK --- #
        msg_req = gw_doc.get("message_requirement")
        if msg_req:
            req_chan_id = gw_doc.get("message_requirement_channel_id")
            # counted by Giveaway.on_message from the moment the giveaway started
            user_msg_count = int((gw_doc.get("msg_counts") or {}).get(str(user_id), 0))
            if user_msg_count < msg_req:
                chan_str = f"<#{req_chan_id}>" if req_chan_id else "this server"
                return await interaction.response.send_message(
                    f"❌ You need at least **{msg_req}** messages sent in {chan_str} **after this giveaway started** to join!\n"
                    f"📊 **Your progress:** `{user_msg_count}/{msg_req}` messages.",
                    ephemeral=True
                )

        participants = set(gw_doc.get("participants", []))
        prize = gw_doc.get("prize", "the prize")
        
        if user_id in participants:
            leave_view = LeaveGiveawayView(interaction.message.id)
            await interaction.response.send_message(
                embed=discord.Embed(
                    description="You've already entered this giveaway! If you would like to leave, click the **Leave Giveaway** button!",
                    color=DARK_BLUE),
                view=leave_view,
                ephemeral=True
            )
        else:
            participants.add(user_id)
            await giveaways_col.update_one({"message_id": interaction.message.id}, {"$set": {"participants": list(participants)}})
            
            embed = discord.Embed(
                description=f"Your entry for the giveaway of **{prize}** is confirmed!",
                color=discord.Color.green()
            )
            bot_avatar = self.bot.user.avatar.url if self.bot.user.avatar else None
            embed.set_author(name="Entry Confirmed!", icon_url=bot_avatar)
            
            await interaction.response.send_message(embed=embed, ephemeral=True)
            await refresh_join_count(interaction.message, self.bot, len(participants))

    @discord.ui.button(label="View Participants", style=discord.ButtonStyle.secondary, emoji="👥", custom_id="gw_view_btn")
    async def view_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        gw_doc = await giveaways_col.find_one({"message_id": interaction.message.id})
        if not gw_doc:
            return await interaction.response.send_message("Giveaway data not found.", ephemeral=True)
            
        participants = gw_doc.get("participants", [])
        if not participants:
            return await interaction.response.send_message("No one has joined yet.", ephemeral=True)

        cog = self.bot.get_cog("Giveaway")
        ranked = cog._ranked_entries(interaction.guild, participants)   # most entries first, whenever they joined
        if not ranked:
            return await interaction.response.send_message("Could not calculate participants.", ephemeral=True)

        lines, size = [], 0
        for i, (member, entries) in enumerate(ranked, 1):
            line = f"`{i}.` {member.mention} — **{entries}** {'entry' if entries == 1 else 'entries'}"
            if size + len(line) > 3800:
                lines.append(f"*…and {len(ranked) - i + 1} more*")
                break
            lines.append(line)
            size += len(line) + 1

        embed = discord.Embed(title="Giveaway Participants", description="\n".join(lines), color=DARK_BLUE)
        embed.set_footer(text=f"{len(ranked)} participants • {sum(e for _, e in ranked)} total entries • most entries first")
        await interaction.response.send_message(embed=embed, ephemeral=True)

# --- SETTINGS MODALS AND VIEWS --- #

class ConfigModal(discord.ui.Modal):
    def __init__(self, title: str, field_id: str, label: str, guild_id: str, bot: commands.Bot, is_color: bool = False, original_message: discord.Message = None):
        super().__init__(title=title)
        self.field_id = field_id
        self.guild_id = guild_id
        self.bot = bot
        self.is_color = is_color
        self.original_message = original_message
        
        self.text_input = discord.ui.TextInput(
            label=label,
            style=discord.TextStyle.paragraph if not is_color else discord.TextStyle.short,
            required=False,
            placeholder="Leave blank to reset/remove..."
        )
        self.add_item(self.text_input)

    async def on_submit(self, interaction: discord.Interaction):
        val = self.text_input.value.strip()
        update_val = val if val else None
        
        await giveaway_configs_col.update_one(
            {"_id": self.guild_id},
            {"$set": {self.field_id: update_val}},
            upsert=True
        )
        await interaction.response.send_message(f"✅ Successfully updated configuration!", ephemeral=True)
        
        if self.original_message:
            try:
                await self.original_message.edit(embed=await get_settings_embed(self.guild_id))
            except discord.NotFound:
                pass

class EntryMultiplierModal(discord.ui.Modal):
    def __init__(self, role_id: int, guild_id: str, bot: commands.Bot, original_message: discord.Message = None):
        super().__init__(title="Set Role Entries")
        self.role_id = role_id
        self.guild_id = guild_id
        self.bot = bot
        self.original_message = original_message
        
        self.multiplier = discord.ui.TextInput(
            label="Number of Entries",
            style=discord.TextStyle.short,
            placeholder="e.g. 2, 3, 5...",
            required=True
        )
        self.add_item(self.multiplier)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            entries = int(self.multiplier.value)
            if entries <= 0:
                return await interaction.response.send_message("Entries must be greater than 0.", ephemeral=True)
                
            await giveaway_configs_col.update_one(
                {"_id": self.guild_id},
                {"$set": {f"entry_roles.{self.role_id}": entries}},
                upsert=True
            )
            
            cog = self.bot.get_cog("Giveaway")
            if self.guild_id not in cog.entry_roles:
                cog.entry_roles[self.guild_id] = {}
            cog.entry_roles[self.guild_id][self.role_id] = entries
            
            await interaction.response.send_message(f"✅ Role <@&{self.role_id}> now gives {entries} entries!", ephemeral=True)
            
            if self.original_message:
                try:
                    await self.original_message.edit(embed=await get_settings_embed(self.guild_id))
                except discord.NotFound:
                    pass
        except ValueError:
            await interaction.response.send_message("❌ Please enter a valid number.", ephemeral=True)


class RoleSelectView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild_id: str, mode: str, original_message: discord.Message = None):
        super().__init__(timeout=600)  # 10 minutes
        self.bot = bot
        self.guild_id = guild_id
        self.mode = mode
        self.original_message = original_message
        
        max_vals = 10 if mode == "blacklist" else 1
        placeholder = (
            "Select role to set entries for..." if mode == "entries" 
            else "Select role(s) to blacklist..." if mode == "blacklist" 
            else "Select default required role..."
        )
        
        self.select = discord.ui.RoleSelect(placeholder=placeholder, max_values=max_vals)
        self.select.callback = self.role_selected
        self.add_item(self.select)

    async def role_selected(self, interaction: discord.Interaction):
        if self.mode == "entries":
            role = self.select.values[0]
            await interaction.response.send_modal(EntryMultiplierModal(role.id, self.guild_id, self.bot, self.original_message))
            
        elif self.mode == "blacklist":
            role_ids = [r.id for r in self.select.values]
            await giveaway_configs_col.update_one(
                {"_id": self.guild_id},
                {"$set": {"blacklisted_roles": role_ids}},
                upsert=True
            )
            cog = self.bot.get_cog("Giveaway")
            cog.blacklisted_roles[self.guild_id] = set(role_ids)
            await interaction.response.send_message("✅ Blacklisted roles updated!", ephemeral=True)
            
            if self.original_message:
                await self.original_message.edit(embed=await get_settings_embed(self.guild_id))
            
        elif self.mode == "required":
            role = self.select.values[0]
            await giveaway_configs_col.update_one(
                {"_id": self.guild_id},
                {"$set": {"default_required_role": role.id}},
                upsert=True
            )
            await interaction.response.send_message(f"✅ Default required role set to {role.mention}!", ephemeral=True)
            
            if self.original_message:
                await self.original_message.edit(embed=await get_settings_embed(self.guild_id))


class ResetConfirmView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild_id: str, original_message: discord.Message = None):
        super().__init__(timeout=600)  # 10 minutes
        self.bot = bot
        self.guild_id = guild_id
        self.original_message = original_message

    @discord.ui.button(label="Confirm Reset", style=discord.ButtonStyle.danger, emoji="⚠️")
    async def confirm_reset(self, interaction: discord.Interaction, button: discord.ui.Button):
        await giveaway_configs_col.delete_one({"_id": self.guild_id})
        cog = self.bot.get_cog("Giveaway")
        if cog:
            cog.entry_roles[self.guild_id] = {}
            cog.blacklisted_roles[self.guild_id] = set()
        
        await interaction.response.edit_message(
            content=f"✅ All giveaway settings for this server have been reset to default by {interaction.user.mention}.",
            view=None
        )
        
        if self.original_message:
            try:
                await self.original_message.edit(embed=await get_settings_embed(self.guild_id))
            except discord.NotFound:
                pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_reset(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="❌ Settings reset cancelled.", view=None)


class TranscriptChannelView(discord.ui.View):
    """Ephemeral picker for the channel where a transcript is posted when a giveaway ends."""
    def __init__(self, bot: commands.Bot, guild_id: str, original_message: discord.Message = None):
        super().__init__(timeout=600)
        self.bot = bot
        self.guild_id = guild_id
        self.original_message = original_message
        self.select = discord.ui.ChannelSelect(
            placeholder="Choose the transcript channel…",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=1, max_values=1)
        self.select.callback = self.channel_selected
        self.add_item(self.select)

    async def _refresh(self):
        if self.original_message:
            try:
                await self.original_message.edit(embed=await get_settings_embed(self.guild_id))
            except discord.HTTPException:
                pass

    async def channel_selected(self, interaction: discord.Interaction):
        channel = self.select.values[0].resolve() or interaction.guild.get_channel(self.select.values[0].id)
        me = interaction.guild.me
        perms = channel.permissions_for(me) if channel else None
        if channel is None or not (perms.view_channel and perms.send_messages and perms.embed_links):
            return await interaction.response.send_message(
                "❌ I need **View Channel**, **Send Messages** and **Embed Links** in that channel.", ephemeral=True)
        await giveaway_configs_col.update_one({"_id": self.guild_id}, {"$set": {"transcript_channel": channel.id}}, upsert=True)
        await interaction.response.edit_message(content=f"✅ Giveaway transcripts will be posted in {channel.mention}.", view=None)
        await self._refresh()

    @discord.ui.button(label="Clear Transcript Channel", style=discord.ButtonStyle.danger, row=1)
    async def clear(self, interaction: discord.Interaction, button: discord.ui.Button):
        await giveaway_configs_col.update_one({"_id": self.guild_id}, {"$unset": {"transcript_channel": ""}}, upsert=True)
        await interaction.response.edit_message(content="✅ Transcript channel cleared. No transcript will be posted.", view=None)
        await self._refresh()


class SettingsView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild_id: str):
        super().__init__(timeout=600)  # 10 minutes
        self.bot = bot
        self.guild_id = guild_id
        self.message = None

    async def on_timeout(self):
        if self.message:
            for child in self.children:
                child.disabled = True
            try:
                await self.message.edit(view=self)
            except discord.NotFound:
                pass

    @discord.ui.button(label="Role Entries", style=discord.ButtonStyle.primary, emoji="🎟")
    async def btn_entries(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("Select a role to configure bonus entries:", view=RoleSelectView(self.bot, self.guild_id, "entries", interaction.message), ephemeral=True)

    @discord.ui.button(label="Blacklist Roles", style=discord.ButtonStyle.secondary, emoji="🚫")
    async def btn_blacklist(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("Select roles to blacklist from winning:", view=RoleSelectView(self.bot, self.guild_id, "blacklist", interaction.message), ephemeral=True)

    @discord.ui.button(label="Required Role (Default)", style=discord.ButtonStyle.secondary, emoji="🔒")
    async def btn_req_role(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("Select the default role required to join giveaways:", view=RoleSelectView(self.bot, self.guild_id, "required", interaction.message), ephemeral=True)

    @discord.ui.button(label="Win DM (Default)", style=discord.ButtonStyle.success, emoji="✉️")
    async def btn_dm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ConfigModal("Default Win DM Message", "default_dm_message", "Supports: {prize}, {server}, {link}", self.guild_id, self.bot, original_message=interaction.message))

    @discord.ui.button(label="Giveaway Color", style=discord.ButtonStyle.success, emoji="🎨")
    async def btn_color(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ConfigModal("Default Embed Color", "default_color", "Hex code (e.g. #FF0000)", self.guild_id, self.bot, is_color=True, original_message=interaction.message))

    @discord.ui.button(label="Preview Win Message", style=discord.ButtonStyle.secondary, emoji="👁️", row=1)
    async def btn_preview(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Shows (only to the clicker) what winners will see, using the saved default Win DM message."""
        config = await giveaway_configs_col.find_one({"_id": self.guild_id}) or {}
        default_dm = "Congratulations! You've won the giveaway of **{prize}** in the server:\n**{server}**"
        template = config.get("default_dm_message") or default_dm

        sample_prize = "Sample Prize"
        sample_link = interaction.message.jump_url if interaction.message else ""
        formatted_dm = (template.replace("{prize}", sample_prize)
                                .replace("{server}", interaction.guild.name)
                                .replace("{link}", sample_link))

        bot_avatar = self.bot.user.display_avatar.url if self.bot.user else None
        dm_embed = discord.Embed(description=formatted_dm, color=discord.Color.green(), timestamp=datetime.now(timezone.utc))
        dm_embed.set_author(name="Congratulations!", icon_url=bot_avatar)
        dm_embed.set_footer(text=self.bot.user.name, icon_url=bot_avatar)

        announce_embed = discord.Embed(
            description=f"{interaction.user.mention} 👑 won the giveaway of **{sample_prize}**!\n\n• Reroll Command: `?greroll <message_id>`",
            color=DARK_BLUE
        )

        await interaction.response.send_message(
            content="**Win message preview** (sample values, nothing was sent to anyone)\n"
                    "**1. Private DM the winner receives:**",
            embeds=[dm_embed],
            ephemeral=True
        )
        await interaction.followup.send(
            content="**2. Announcement posted in the giveaway channel:**",
            embed=announce_embed,
            ephemeral=True
        )

    @discord.ui.button(label="Preview Giveaway", style=discord.ButtonStyle.secondary, emoji="🎉", row=1)
    async def btn_preview_giveaway(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Shows (only to the clicker) a giveaway built from the saved defaults."""
        config = await giveaway_configs_col.find_one({"_id": self.guild_id}) or {}
        cog = self.bot.get_cog("Giveaway")
        entries = (cog.entry_roles.get(self.guild_id, {}) if cog else {}) or {
            int(k): v for k, v in config.get("entry_roles", {}).items()}
        embed = build_giveaway_embed(
            prize="Sample Prize", winners=1, ends_ts=(datetime.now(timezone.utc) + timedelta(hours=1)).timestamp(),
            host_mention=interaction.user.mention, color=config.get("default_color"),
            required_role_id=config.get("default_required_role"), guild_entries=entries)
        preview_view = discord.ui.View(timeout=300)
        preview_view.add_item(discord.ui.Button(label="Join (0)", style=discord.ButtonStyle.success, emoji="🎉", disabled=True))
        preview_view.add_item(discord.ui.Button(label="View Participants", style=discord.ButtonStyle.secondary, emoji="👥", disabled=True))
        banner = discord.Embed(title="👁️ Preview",
                               description="This is how a giveaway looks with your saved defaults.\n*Preview only — nothing was posted.*",
                               color=DARK_BLUE)
        await interaction.response.send_message(embeds=[banner, embed], view=preview_view, ephemeral=True)

    @discord.ui.button(label="Transcript Channel", style=discord.ButtonStyle.primary, emoji="📜", row=1)
    async def btn_transcript(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "Pick the channel where the transcript (winners + all entries, most entries first) is posted when a giveaway ends:",
            view=TranscriptChannelView(self.bot, self.guild_id, interaction.message), ephemeral=True)

    @discord.ui.button(label="Reset All Settings", style=discord.ButtonStyle.danger, emoji="⚠️", row=2)
    async def btn_reset(self, interaction: discord.Interaction, button: discord.ui.Button):
        confirm_view = ResetConfirmView(self.bot, self.guild_id, original_message=interaction.message)
        await interaction.response.send_message(
            "⚠️ **Are you sure you want to reset all giveaway settings to default?** This action cannot be undone.",
            view=confirm_view,
            ephemeral=True
        )

# ------------------ MAIN COG ------------------ #
class Giveaway(commands.Cog): 
    def __init__(self, bot: commands.Bot): 
        self.bot = bot 
        self.entry_roles = {} 
        self.blacklisted_roles = {} 
        self.active_giveaways = {} 
        self.active_config_messages = {}
        self.msg_trackers = {}   # giveaway message_id -> (guild_id, channel_id or None) for active giveaways with a message requirement

    async def cog_load(self): 
        self.bot.add_view(GiveawayView(self.bot))
        
        # Creates a TTL index targeting our expire_at document property for automatic deletion (3 days after a giveaway ends)
        await giveaways_col.create_index("expire_at", expireAfterSeconds=0)
        # one-off cleanup of the old per-day message counters (safe to run every start; does nothing once gone)
        try:
            await db["giveaway_daily_messages"].drop()
        except Exception as e:
            print(f"[giveaway] couldn't drop giveaway_daily_messages: {e!r}")
        
        cursor = giveaway_configs_col.find({}) 
        async for doc in cursor: 
            g_id = str(doc["_id"]) 
            self.entry_roles[g_id] = {int(k): v for k, v in doc.get("entry_roles", {}).items()} 
            self.blacklisted_roles[g_id] = set(doc.get("blacklisted_roles", [])) 

        active_gw_docs = await giveaways_col.find({"status": "active"}).to_list(length=None)
        now = datetime.now(timezone.utc) 

        for gw in active_gw_docs: 
            if gw.get("message_requirement"):
                self.msg_trackers[gw["message_id"]] = (gw["guild_id"], gw.get("message_requirement_channel_id"))
            end_dt = datetime.fromisoformat(gw["end_time"]) 
            remaining_seconds = max(1, int((end_dt - now).total_seconds())) 
            
            task = self.bot.loop.create_task(self._restore_giveaway_task(gw, remaining_seconds)) 
            self.active_giveaways[gw["message_id"]] = task 

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        custom_id = (interaction.data or {}).get("custom_id", "")
        if custom_id.startswith(LEAVE_PREFIX):
            try:
                await handle_leave(interaction, int(custom_id[len(LEAVE_PREFIX):]))
            except ValueError:
                pass

    # --- MESSAGE REQUIREMENT COUNTER --- #
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Counts a member's messages ONLY for active giveaways that have a message requirement, starting
        from the moment the giveaway was created. Nothing is stored for any other message."""
        if message.author.bot or not message.guild or not self.msg_trackers:
            return
        guild_id = str(message.guild.id)
        ids = [mid for mid, (gid, chan_id) in self.msg_trackers.items()
               if gid == guild_id and (chan_id is None or chan_id == message.channel.id)]
        if not ids:
            return
        await giveaways_col.update_many(
            {"message_id": {"$in": ids}, "status": "active"},
            {"$inc": {f"msg_counts.{message.author.id}": 1}}
        )

    async def _restore_giveaway_task(self, gw: dict, seconds: int): 
        await self.bot.wait_until_ready() 
        guild = self.bot.get_guild(int(gw["guild_id"])) 
        channel = guild.get_channel(gw["channel_id"]) if guild else None
        if not guild or not channel:
            # the server/channel is gone: close the giveaway so it doesn't stay "active" in MongoDB forever
            self.active_giveaways.pop(gw["message_id"], None)
            self.msg_trackers.pop(gw["message_id"], None)
            await giveaways_col.update_one(
                {"message_id": gw["message_id"]},
                {"$set": {"status": "ended", "expire_at": datetime.now(timezone.utc) + timedelta(days=GIVEAWAY_KEEP_DAYS)},
                 "$unset": {"msg_counts": ""}})
            return
        await self._run_giveaway(channel, gw["message_id"], seconds, gw["winners"], gw["prize"]) 

    def _calculate_entries(self, member: discord.Member, guild_id: str) -> int: 
        if member.bot: return 0 
        guild_blacklist = self.blacklisted_roles.get(guild_id, set()) 
        if any(role.id in guild_blacklist for role in member.roles): return 0 
        
        guild_entries = self.entry_roles.get(guild_id, {}) 
        max_entries = 1 
        for role in member.roles: 
            if role.id in guild_entries: 
                max_entries = max(max_entries, guild_entries[role.id]) 
        return max_entries 

    def _ranked_entries(self, guild: discord.Guild, participants: list[int]) -> list[tuple[discord.Member, int]]:
        """(member, entries) sorted from the MOST entries to the least. Ties keep the order they joined in."""
        guild_id = str(guild.id)
        ranked = []
        for user_id in participants:
            member = guild.get_member(user_id)
            if member:
                ranked.append((member, self._calculate_entries(member, guild_id)))
        ranked.sort(key=lambda pair: pair[1], reverse=True)   # sort is stable
        return ranked

    async def _send_transcript(self, guild: discord.Guild, channel: discord.TextChannel, message_id: int,
                               prize: str, winners: list, early: bool = False):
        """Posts the giveaway transcript (result + every entry, most entries first) in the configured channel."""
        cfg = await giveaway_configs_col.find_one({"_id": str(guild.id)}) or {}
        target = guild.get_channel(cfg.get("transcript_channel") or 0)
        if target is None:
            return
        gw_doc = await giveaways_col.find_one({"message_id": message_id}) or {}
        ranked = self._ranked_entries(guild, gw_doc.get("participants", []))
        total_entries = sum(e for _, e in ranked)
        jump = f"https://discord.com/channels/{guild.id}/{channel.id}/{message_id}"

        header = (
            f"**Prize:** {prize}\n"
            f"**Giveaway:** [Jump to message]({jump})\n"
            f"**Winner(s):** {', '.join(w.mention for w in winners) if winners else 'No eligible participants'}\n"
            f"**Participants:** {len(ranked)}\n"
            f"**Total entries:** {total_entries}"
        )
        lines = [f"`{i}.` {m.mention} — **{e}** {'entry' if e == 1 else 'entries'}" for i, (m, e) in enumerate(ranked, 1)]
        body, size, shown = [], len(header) + 40, 0
        for line in lines:
            if size + len(line) > 3900:
                break
            body.append(line)
            size += len(line) + 1
            shown += 1
        description = header + "\n\n**Entries (most to least)**\n" + ("\n".join(body) if body else "*Nobody entered.*")
        file = None
        if shown < len(lines):
            description += f"\n*…and {len(lines) - shown} more (full list attached)*"
            text = "\n".join(f"{i}. {m.display_name} ({m.id}) - {e} entries" for i, (m, e) in enumerate(ranked, 1))
            file = discord.File(io.BytesIO(text.encode("utf-8")), filename=f"giveaway-{message_id}-entries.txt")

        embed = discord.Embed(title="Giveaway Transcript", description=description, color=DARK_BLUE,
                              timestamp=datetime.now(timezone.utc))
        embed.set_footer(text="Ended early" if early else "Ended")
        try:
            await target.send(embed=embed, **({"file": file} if file else {}))
        except (discord.Forbidden, discord.HTTPException):
            pass

    async def _pick_winners(self, guild: discord.Guild, message_id: int, winner_count: int):
        gw_doc = await giveaways_col.find_one({"message_id": message_id})
        if not gw_doc: return []
        
        participants = gw_doc.get("participants", [])
        candidates = [] 
        weights = [] 
        guild_id = str(guild.id) 

        for user_id in participants:
            member = guild.get_member(user_id)
            if member:
                entries = self._calculate_entries(member, guild_id) 
                if entries > 0: 
                    candidates.append(member) 
                    weights.append(entries) 

        if not candidates: return [] 
        winners = [] 
        for _ in range(min(winner_count, len(candidates))): 
            chosen = random.choices(candidates, weights=weights, k=1)[0] 
            idx = candidates.index(chosen) 
            winners.append(chosen) 
            candidates.pop(idx) 
            weights.pop(idx) 
        return winners 

    async def _run_giveaway(self, channel: discord.TextChannel, message_id: int, seconds: int, winners_count: int, prize: str):
        await asyncio.sleep(seconds) 
        await self._end_giveaway(channel, message_id, winners_count, prize)

    async def _end_giveaway(self, channel: discord.TextChannel, message_id: int, winners_count: int, prize: str, early: bool = False):
        """Picks the winners and announces them. Used when the timer runs out and by ?giveawayend."""
        winners = await self._pick_winners(channel.guild, message_id, winners_count)
        
        self.active_giveaways.pop(message_id, None) 
        self.msg_trackers.pop(message_id, None)
        gw_doc = await giveaways_col.find_one({"message_id": message_id})
        
        # TTL index deletes the document GIVEAWAY_KEEP_DAYS (3) days after it ended
        expire_time = datetime.now(timezone.utc) + timedelta(days=GIVEAWAY_KEEP_DAYS)
        
        winner_ids = [w.id for w in winners] if winners else []
        await giveaways_col.update_one(
            {"message_id": message_id}, 
            {"$set": {"status": "ended", "expire_at": expire_time, "winner_ids": winner_ids},
             "$unset": {"msg_counts": ""}}   # the message counters are not needed once it ended
        )

        try:
            message = await channel.fetch_message(message_id)
            if winners: 
                winner_mentions = ", ".join([w.mention for w in winners]) 
                embed = message.embeds[0]
                embed.color = DARK_BLUE 
                if early:
                    embed.description = self._mark_ended_now(embed.description)
                embed.description += f"\n\n**Winner(s):** {winner_mentions}"
                await message.edit(embed=embed, view=None)
                
                win_embed = discord.Embed(
                    description=f"👑 Won the giveaway of **{prize}**!\n\n• Reroll Command: `?greroll {message_id}`",   # winners are pinged once, in the message text above
                    color=DARK_BLUE
                )
                
                class WinView(discord.ui.View):
                    def __init__(self):
                        super().__init__(timeout=None)
                        self.add_item(discord.ui.Button(label="Giveaway Message", url=message.jump_url))
                
                # The winners are mentioned ONCE, in the message text (an embed mention would not ping anyone).
                await channel.send(f"Congratulations {winner_mentions}! 🎉", embed=win_embed, view=WinView()) 

                default_dm = "Congratulations! You've won the giveaway of **{prize}** in the server:\n**{server}**"
                custom_dm = gw_doc.get("dm_message") if gw_doc else None
                win_dm_template = custom_dm if custom_dm else default_dm
                
                formatted_dm = win_dm_template.replace("{prize}", prize).replace("{server}", channel.guild.name).replace("{link}", message.jump_url)

                # Create styled DM Embed
                bot_avatar = self.bot.user.display_avatar.url if self.bot.user else None
                
                dm_embed = discord.Embed(
                    description=formatted_dm,
                    color=discord.Color.green(),
                    timestamp=datetime.now(timezone.utc)
                )
                dm_embed.set_author(name="Congratulations!", icon_url=bot_avatar)
                dm_embed.set_footer(text=self.bot.user.name, icon_url=bot_avatar)

                # Create View with Jump to message button
                dm_view = discord.ui.View()
                dm_view.add_item(discord.ui.Button(label="Jump to message", url=message.jump_url))

                for w in winners:
                    try:
                        await w.send(embed=dm_embed, view=dm_view)
                    except discord.Forbidden:
                        pass

            else:
                embed = message.embeds[0]
                embed.color = discord.Color.red() 
                if early:
                    embed.description = self._mark_ended_now(embed.description)
                embed.description += "\n\n**Winner(s):** No eligible participants."
                await message.edit(embed=embed, view=None)
                await channel.send(f"Giveaway for **{prize}** ended, but no eligible winners were found.") 
        except discord.NotFound:
            pass

        await self._send_transcript(channel.guild, channel, message_id, prize, winners, early)

    @staticmethod
    def _mark_ended_now(description: str) -> str:
        """Replaces the '**Ends:** <t:...:R>' line with the moment the giveaway was actually ended."""
        now_ts = int(datetime.now(timezone.utc).timestamp())
        return re.sub(r"\*\*Ends:\*\* <t:\d+:R>", f"**Ended:** <t:{now_ts}:R>", description)

    # ------------------ SHARED CREATION LOGIC ------------------ #
    async def _setup_giveaway(
        self, 
        ctx_or_interaction, 
        duration: str, 
        winners: int, 
        prize: str,
        color: str = None,
        image: discord.Attachment = None,
        thumbnail: discord.Attachment = None,
        channel: discord.TextChannel = None,
        host: discord.Member = None,
        required_role: discord.Role = None,
        dm_message: str = None,
        message_requirement: int = None,
        message_requirement_channel: discord.TextChannel = None
    ):
        seconds = parse_duration(duration) 
        
        is_slash = isinstance(ctx_or_interaction, discord.Interaction)
        guild = ctx_or_interaction.guild
        author = ctx_or_interaction.user if is_slash else ctx_or_interaction.author
        current_channel = ctx_or_interaction.channel

        if seconds is None or seconds <= 0: 
            msg = "❌ Invalid duration! Use formats like `10s`, `5m`, `2h`, `7d`."
            if is_slash: return await ctx_or_interaction.response.send_message(msg, ephemeral=True)
            else: return await ctx_or_interaction.send(msg)

        if seconds > MAX_GIVEAWAY_SECONDS:
            msg = "❌ Giveaway duration cannot exceed **30 days** (`30d`)."
            if is_slash: return await ctx_or_interaction.response.send_message(msg, ephemeral=True)
            else: return await ctx_or_interaction.send(msg)
            
        if winners <= 0: 
            msg = "❌ Number of winners must be at least 1."
            if is_slash: return await ctx_or_interaction.response.send_message(msg, ephemeral=True)
            else: return await ctx_or_interaction.send(msg)

        guild_id = str(guild.id)
        
        config = await giveaway_configs_col.find_one({"_id": guild_id}) or {}
        
        target_channel = channel or current_channel
        giveaway_host = host or author
        
        actual_color = color or config.get("default_color")
        actual_dm_message = dm_message or config.get("default_dm_message")
        actual_req_role_id = required_role.id if required_role else config.get("default_required_role")
        
        end_time_dt = datetime.now(timezone.utc) + timedelta(seconds=seconds) 
        timestamp = f"<t:{int(end_time_dt.timestamp())}:R>" 
        
        embed = build_giveaway_embed(
            prize=prize, winners=winners, ends_ts=end_time_dt.timestamp(), host_mention=giveaway_host.mention,
            color=actual_color, required_role_id=actual_req_role_id,
            message_requirement=message_requirement,
            message_requirement_channel_mention=message_requirement_channel.mention if message_requirement_channel else None,
            guild_entries=self.entry_roles.get(guild_id, {}),
            image_url=image.url if image else None, thumbnail_url=thumbnail.url if thumbnail else None,
        )

        if is_slash:
            await ctx_or_interaction.response.send_message("✅ Giveaway is being created!", ephemeral=True)
        else:
            try: await ctx_or_interaction.message.delete()
            except discord.Forbidden: pass

        msg = await target_channel.send(embed=embed, view=GiveawayView(self.bot, 0))

        gw_doc = {
            "guild_id": guild_id, 
            "channel_id": target_channel.id, 
            "message_id": msg.id, 
            "prize": prize, 
            "winners": winners, 
            "end_time": end_time_dt.isoformat(), 
            "status": "active", 
            "participants": [],
            "dm_message": actual_dm_message,
            "required_role": actual_req_role_id,
            "message_requirement": message_requirement,
            "message_requirement_channel_id": message_requirement_channel.id if message_requirement_channel else None,
        }
        await giveaways_col.insert_one(gw_doc)
        if message_requirement:
            self.msg_trackers[msg.id] = (guild_id, message_requirement_channel.id if message_requirement_channel else None)
        
        task = self.bot.loop.create_task(self._run_giveaway(target_channel, msg.id, seconds, winners, prize)) 
        self.active_giveaways[msg.id] = task 

    # ------------------ TEXT COMMAND (PREFIX) ------------------ #
    @commands.command(name="giveawaycreate", aliases=["gc"]) 
    @commands.has_permissions(manage_messages=True) 
    async def giveawaycreate_text(self, ctx: commands.Context, duration: str, winners: int, *, prize: str): 
        """Creates a giveaway. Usage: ?giveawaycreate <10m> <1> <Awesome Prize>"""
        await self._setup_giveaway(ctx, duration, winners, prize)

    # ------------------ SLASH COMMAND ------------------ #
    @app_commands.command(name="giveawaycreate", description="Create a new giveaway with advanced options")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.describe(duration="How long the giveaway runs, max 30d (e.g. 10m, 2h, 1d, 30d)", winners="Number of winners", prize="What is being given away", color="Embed hex colour, e.g. #1F3F8F (defaults to the server's giveaway colour)", image="Large image for the embed", thumbnail="Small thumbnail image for the embed", channel="Channel to post in (defaults to here)", host="Member shown as the host (defaults to you)", required_role="Role members need to enter", dm_message="Private message sent to the winners", message_requirement="Daily messages a member must have sent today to enter", message_requirement_channel="Channel the message requirement is counted in")
    async def giveawaycreate_slash(
        self, interaction: discord.Interaction, duration: str, winners: int, prize: str,
        color: str = None, image: discord.Attachment = None, thumbnail: discord.Attachment = None,
        channel: discord.TextChannel = None, host: discord.Member = None,
        required_role: discord.Role = None, dm_message: str = None,
        message_requirement: int = None, message_requirement_channel: discord.TextChannel = None
    ):
        await self._setup_giveaway(
            interaction, duration, winners, prize, color, image, thumbnail, 
            channel, host, required_role, dm_message,
            message_requirement, message_requirement_channel
        )

    # ------------------ CONFIG COMMAND ------------------ #
    @commands.hybrid_command(name="giveawayconfig", aliases=["gconfig"], description="Configure server giveaway settings")
    @commands.has_permissions(manage_guild=True)
    async def giveaway_config(self, ctx: commands.Context):
        guild_id = str(ctx.guild.id)

        # Automatically disable controls on previous settings message if one exists
        if guild_id in self.active_config_messages:
            old_msg = self.active_config_messages[guild_id]
            try:
                disabled_view = discord.ui.View.from_message(old_msg)
                for item in disabled_view.children:
                    item.disabled = True
                notice = discord.Embed(title="⚠️ Menu Deactivated", description="This settings menu has been deactivated because a new config menu was opened.", color=discord.Color.gold())
                await old_msg.edit(embeds=[notice, *old_msg.embeds][:10], view=disabled_view)
            except (discord.NotFound, discord.HTTPException):
                pass

        embed = await get_settings_embed(guild_id)
        view = SettingsView(self.bot, guild_id)
        
        if ctx.interaction:
            await ctx.interaction.response.send_message(embed=embed, view=view)
            view.message = await ctx.interaction.original_response()
        else:
            view.message = await ctx.send(embed=embed, view=view)

        self.active_config_messages[guild_id] = view.message

    # ------------------ MANAGEMENT COMMANDS ------------------ #
    @commands.hybrid_command(name="giveawayreroll", aliases=["greroll"], description="Reroll a giveaway winner") 
    @commands.has_permissions(manage_messages=True) 
    @app_commands.describe(message_id="ID of the giveaway message to reroll")
    async def giveawayreroll(self, ctx: commands.Context, message_id: str): 
        try:
            msg_id_int = int(message_id)
        except ValueError:
            return await ctx.send("❌ Invalid message ID provided.")

        gw_doc = await giveaways_col.find_one({"message_id": msg_id_int})
        if not gw_doc:
            return await ctx.send("❌ Giveaway data not found.")

        old_winner_ids = gw_doc.get("winner_ids", [])
        prize = gw_doc.get("prize", "the prize")

        # Pick new winner
        winners = await self._pick_winners(ctx.guild, msg_id_int, 1) 
        if not winners: 
            return await ctx.send("❌ Could not pick a new winner (no eligible entries).") 

        new_winner = winners[0]
        winner_mentions = new_winner.mention

        # Update database with new winner list
        await giveaways_col.update_one(
            {"message_id": msg_id_int},
            {"$set": {"winner_ids": [w.id for w in winners]}}
        )

        # Retrieve channel and message for jump URL
        channel_id = gw_doc.get("channel_id")
        channel = ctx.guild.get_channel(channel_id) if channel_id else ctx.channel
        jump_url = f"https://discord.com/channels/{ctx.guild.id}/{channel.id}/{msg_id_int}"
        
        try:
            message = await channel.fetch_message(msg_id_int)
            jump_url = message.jump_url
        except (discord.NotFound, discord.HTTPException):
            pass

        # 1. Display new winner in same format as original win announcement
        win_embed = discord.Embed(
            description=f"👑 Won the giveaway reroll for **{prize}**!\n\n• Reroll Command: `?greroll {msg_id_int}`",   # winners are pinged once, in the message text above
            color=DARK_BLUE
        )

        class WinView(discord.ui.View):
            def __init__(self, url: str):
                super().__init__(timeout=None)
                self.add_item(discord.ui.Button(label="Giveaway Message", url=url))

        await ctx.send(f"Congratulations {winner_mentions}! 🎉", embed=win_embed, view=WinView(jump_url))

        bot_avatar = self.bot.user.display_avatar.url if self.bot.user else None

        # 2. DM the new winner
        default_dm = "Congratulations! You've won the giveaway of **{prize}** in the server:\n**{server}**"
        custom_dm = gw_doc.get("dm_message")
        win_dm_template = custom_dm if custom_dm else default_dm
        
        formatted_dm = win_dm_template.replace("{prize}", prize).replace("{server}", ctx.guild.name).replace("{link}", jump_url)

        new_dm_embed = discord.Embed(
            description=formatted_dm,
            color=discord.Color.green(),
            timestamp=datetime.now(timezone.utc)
        )
        new_dm_embed.set_author(name="Congratulations!", icon_url=bot_avatar)
        new_dm_embed.set_footer(text=self.bot.user.name, icon_url=bot_avatar)

        dm_view = discord.ui.View()
        dm_view.add_item(discord.ui.Button(label="Jump to message", url=jump_url))

        try:
            await new_winner.send(embed=new_dm_embed, view=dm_view)
        except discord.Forbidden:
            pass

        # 3. DM the original winner(s) telling them the giveaway was rerolled
        for old_id in old_winner_ids:
            if old_id == new_winner.id:
                continue

            old_member = ctx.guild.get_member(old_id)
            if not old_member:
                try:
                    old_member = await ctx.guild.fetch_member(old_id)
                except (discord.NotFound, discord.HTTPException):
                    old_member = None

            if old_member:
                old_dm_embed = discord.Embed(
                    description=f"The giveaway for **{prize}** in **{ctx.guild.name}** was rerolled and a new winner has been selected.",
                    color=DARK_BLUE,
                    timestamp=datetime.now(timezone.utc)
                )
                old_dm_embed.set_author(name="Giveaway Rerolled", icon_url=bot_avatar)
                old_dm_embed.set_footer(text=self.bot.user.name, icon_url=bot_avatar)

                old_dm_view = discord.ui.View()
                old_dm_view.add_item(discord.ui.Button(label="Jump to message", url=jump_url))

                try:
                    await old_member.send(embed=old_dm_embed, view=old_dm_view)
                except discord.Forbidden:
                    pass

    @commands.hybrid_command(name="giveawaydelete", description="Delete an active giveaway") 
    @commands.has_permissions(manage_messages=True) 
    @app_commands.describe(message_id="ID of the giveaway message to delete")
    async def giveawaydelete(self, ctx: commands.Context, message_id: str): 
        msg_id_int = int(message_id)
        if msg_id_int in self.active_giveaways: 
            self.active_giveaways[msg_id_int].cancel() 
            del self.active_giveaways[msg_id_int] 
        self.msg_trackers.pop(msg_id_int, None)

        await giveaways_col.delete_one({"message_id": msg_id_int})
        
        try:
            msg = await ctx.channel.fetch_message(msg_id_int) 
            await msg.delete() 
            await ctx.send("✅ Giveaway message successfully deleted and cancelled.") 
        except discord.NotFound: 
            await ctx.send("❌ Giveaway message not found in this channel.") 

    @commands.hybrid_command(name="giveawayend", aliases=["gend"], description="End an active giveaway right now and pick the winners")
    @commands.has_permissions(manage_messages=True)
    @commands.guild_only()
    @app_commands.describe(channel="Channel the giveaway is in (defaults to this channel)", message_id="Only needed if the channel has more than one active giveaway")
    async def giveawayend(self, ctx: commands.Context, channel: discord.TextChannel = None, message_id: str = None):
        """Ends the active giveaway in a channel. Usage: ?giveawayend [#channel] [message_id]"""
        target_channel = channel or ctx.channel
        active = await giveaways_col.find({
            "guild_id": str(ctx.guild.id),
            "channel_id": target_channel.id,
            "status": "active",
        }).to_list(length=None)

        if message_id:
            try:
                wanted = int(message_id)
            except ValueError:
                return await ctx.send(embed=discord.Embed(description="❌ Invalid message ID provided.", color=discord.Color.red()))
            active = [gw for gw in active if gw["message_id"] == wanted]

        if not active:
            return await ctx.send(embed=discord.Embed(
                description=f"❌ There is no active giveaway in {target_channel.mention}.",
                color=discord.Color.red()))

        if len(active) > 1:
            lines = [
                f"• **{gw.get('prize', 'Giveaway')}** — [jump](https://discord.com/channels/{ctx.guild.id}/{target_channel.id}/{gw['message_id']}) — ID `{gw['message_id']}`"
                for gw in active
            ]
            return await ctx.send(embed=discord.Embed(
                title="⚠️ More than one active giveaway",
                description="\n".join(lines) + f"\n\nRun `?giveawayend {target_channel.mention} <message_id>` to end a specific one.",
                color=discord.Color.gold()))

        gw = active[0]
        task = self.active_giveaways.pop(gw["message_id"], None)
        if task:
            task.cancel()

        await self._end_giveaway(target_channel, gw["message_id"], gw["winners"], gw["prize"], early=True)

        # the winners are announced in the giveaway's channel; only confirm if the command was used from elsewhere
        if target_channel.id != ctx.channel.id or ctx.interaction:
            await ctx.send(embed=discord.Embed(
                description=f"✅ Ended the giveaway of **{gw['prize']}** in {target_channel.mention}.",
                color=discord.Color.green()))

async def setup(bot: commands.Bot): 
    await bot.add_cog(Giveaway(bot))