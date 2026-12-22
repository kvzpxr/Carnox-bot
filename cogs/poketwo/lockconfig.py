import time
import discord
from view.theme import DARK_BLUE
from view import layout as ui
from discord.ext import commands
import os
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient
from cogs.poketwo.lock import describe_unlockers, ROLE_LOCK_NAMES, MIN_UNLOCK_SECONDS, MAX_UNLOCK_SECONDS

# Load environment variables
load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]
toggles_col = db["p2_config"]

# Section Key Mappings and Display Names
SECTION_MAP = {
    "shinyhunt": "shinyhunt", "sh": "shinyhunt",
    "collection": "collection", "col": "collection",
    "reserve": "reserve", "res": "reserve",
    "rare": "rare",
    "regional": "regional", "reg": "regional",
    "eevos": "eevos", "eevo": "eevos",
    "gmax": "gmax", "gigantamax": "gmax",
    "paradox": "paradox", "px": "paradox"
}

SECTION_NAMES = {
    "shinyhunt": "✨ Shinyhunt Lock",
    "collection": "📦 Collection Lock",
    "reserve": "📌 Reserve Lock",
    "rare": "💎 Rare Lock",
    "regional": "🗺️ Regional Lock",
    "eevos": "🦊 Eevos Lock",
    "gmax": "💥 GMax Lock",
    "paradox": "⏳ Paradox Lock"
}


# Mongo field names for each list. "channels" is kept as the whitelist-channel key
# so existing saved configs keep working.
FILTER_KEYS = {
    "whitelist": {"channels": "channels", "categories": "whitelist_categories"},
    "blacklist": {"channels": "blacklist_channels", "categories": "blacklist_categories"},
}

DEFAULT_LOCK = {
    "channels": [], "whitelist_categories": [],
    "blacklist_channels": [], "blacklist_categories": [],
    "delay": 0, "restricted": False, "enabled": True,
}


# Settings that apply to every lock section ("overall"), stored under `overall` in the p2_config document.
DEFAULT_OVERALL = {"auto_lock": False, "lock_delay": 0, "unlock_timer": 0}

# Old flat keys (still honoured so nothing breaks): section -> (on/off flag, timer key)
LEGACY_FLAGS = {
    "shinyhunt": ("shinylock", "sh_timer"), "collection": ("collection_lock", "cl_timer"),
    "reserve": ("reserve_lock", None), "rare": ("rarelock", None), "regional": ("regionallock", None),
    "gmax": ("gmaxlock", None), "eevos": ("eevoslock", None), "paradox": ("paradoxlock", None),
}


def valid_unlock_seconds(value):
    """The auto-unlock time in seconds, forced into 1 to 24 hours. None = not set (0 / missing / garbage)."""
    try:
        value = int(value or 0)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return min(max(value, MIN_UNLOCK_SECONDS), MAX_UNLOCK_SECONDS)


def fmt_unlock(value) -> str:
    secs = valid_unlock_seconds(value)
    if secs is None:
        return "`Not set` ⚠️"
    hours, minutes = divmod(secs // 60, 60)
    return f"`{hours}h {minutes}m`" if minutes else f"`{hours}h`"


def get_overall(doc: dict) -> dict:
    data = dict(DEFAULT_OVERALL)
    data.update((doc or {}).get("overall", {}) or {})
    return data


def resolve_lock_settings(doc: dict, lock_type: str, channel):
    """Decides whether a spawn of `lock_type` should auto-lock `channel`.

    Returns None (don't lock) or (lock_delay, unlock_delay) in seconds.
    An auto-unlock time of 1 to 24 hours is REQUIRED: without one nothing is locked.
      * New style: Overall "Auto-Lock" is ON, the section is enabled, and the channel passes the
        section's whitelist/blacklist. Delay = section delay, else the overall default delay.
        Auto-unlock = overall default unlock timer.
      * Old style flat keys (shinylock, sh_timer, lock_whitelist ...) keep working as before.
    """
    doc = doc or {}
    overall = get_overall(doc)
    section = (doc.get("locks", {}) or {}).get(lock_type) or {}
    flag, timer_key = LEGACY_FLAGS.get(lock_type, (None, None))
    legacy_on = bool(flag and doc.get(flag, False))

    new_on = bool(overall["auto_lock"] and section.get("enabled", True) and is_channel_allowed(section, channel))
    if legacy_on:
        whitelist = doc.get("lock_whitelist", [])
        if whitelist and channel.id not in whitelist and not new_on:
            return None
    elif not new_on:
        return None

    lock_delay = section.get("delay", 0) or doc.get("lock_delay", 0) or overall["lock_delay"]
    legacy_timer = doc.get(timer_key, 0) if timer_key else 0
    unlock_delay = valid_unlock_seconds(doc.get("unlock_delay") or legacy_timer or overall["unlock_timer"])
    if unlock_delay is None:
        return None   # no auto-unlock time set -> never lock a channel that nothing would unlock
    return int(lock_delay or 0), unlock_delay


def fmt_secs(value: int, zero: str = "Off") -> str:
    return f"`{value}s`" if value else f"`{zero}`"


def fmt_ids(ids: list, empty: str, limit: int = 900) -> str:
    """Format channel/category mentions, truncating so it fits in an embed field."""
    if not ids:
        return empty
    out, used = [], 0
    for i, cid in enumerate(ids):
        piece = f"<#{cid}>"
        if used + len(piece) + 2 > limit:
            out.append(f"`+{len(ids) - i} more`")
            break
        out.append(piece)
        used += len(piece) + 2
    return ", ".join(out)


def is_channel_allowed(config: dict, channel) -> bool:
    """
    Use this wherever the lock logic checks whether a lock applies in a channel.
      - Blacklist always wins (channel or its category).
      - If any whitelist entries exist, the channel (or its category) must be listed.
      - If no whitelist entries exist, everything not blacklisted is allowed.
    Threads are checked via their parent channel.
    """
    base = getattr(channel, "parent", None) or channel
    channel_ids = {channel.id, base.id}
    category_id = getattr(base, "category_id", None)

    if channel_ids & set(config.get("blacklist_channels", [])):
        return False
    if category_id and category_id in config.get("blacklist_categories", []):
        return False

    wl_channels = config.get("channels", [])
    wl_categories = config.get("whitelist_categories", [])
    if not wl_channels and not wl_categories:
        return True

    if channel_ids & set(wl_channels):
        return True
    return bool(category_id and category_id in wl_categories)


_UNLOCKER_NAMES = {
    "shinyhunt": "shiny hunters", "collection": "collectors", "reserve": "reservers",
    "rare": "rare ping role members", "regional": "regional ping role members",
    "gmax": "GMax ping role members", "eevos": "eevos ping role members",
    "paradox": "paradox ping role members",
}


def _unlockers_text(lock_type: str | None) -> str:
    who = _UNLOCKER_NAMES.get(lock_type)
    return f"{who}, admins & owner" if who else "admins & owner"


def build_lock_embed(title: str, config_data: dict, reserve_role_id: int | None = None, mode: str = "whitelist", lock_type: str | None = None) -> discord.Embed:
    delay = config_data.get("delay", 0)
    restricted = config_data.get("restricted", False)
    enabled = config_data.get("enabled", True)
    editing = lambda m: "👉 " if mode == m else ""

    status = ui.section("📌 Section Status", "✅ **ENABLED**" if enabled else "❌ **DISABLED**")
    whitelist = ui.section(
        f"{editing('whitelist')}✅ Whitelist",
        ui.line("Channels", fmt_ids(config_data.get("channels", []), "`All Channels` 🌍")),
        ui.line("Categories", fmt_ids(config_data.get("whitelist_categories", []), "`All Categories` 🌍")),
    )
    blacklist = ui.section(
        f"{editing('blacklist')}🚫 Blacklist",
        ui.line("Channels", fmt_ids(config_data.get("blacklist_channels", []), "`None`")),
        ui.line("Categories", fmt_ids(config_data.get("blacklist_categories", []), "`None`")),
    )
    behaviour = ui.section(
        "⏱️ Behaviour",
        ui.line("Lock delay", f"`{delay} seconds`"),
        ui.line("Restricted unlock",
                f"`ON` 🔒 (only {_unlockers_text(lock_type)} can unlock)" if restricted else "`OFF` 🔓 (everyone can unlock)"),
    )
    parts = [status, whitelist, blacklist, behaviour]
    if "Reserve" in title or reserve_role_id is not None:
        parts.append(ui.section("👑 Reserve Admin Role", f"<@&{reserve_role_id}>" if reserve_role_id else "`None`"))

    return ui.embed(
        f"⚙️ {title} Configuration", *parts,
        color=DARK_BLUE,
        footer=f"Now editing: {mode.upper()} • Pick channels/categories in the menu to replace that list • Blacklist overrides whitelist • Saves instantly")


class LockDelayModal(discord.ui.Modal, title="Set Lock Delay"):
    delay_input = discord.ui.TextInput(
        label="Lock Delay (Seconds)",
        placeholder="Enter delay in seconds (e.g., 5)",
        style=discord.TextStyle.short,
        required=True
    )

    def __init__(self, guild_id: int, lock_type: str, view_to_update: discord.ui.View):
        super().__init__()
        self.guild_id = guild_id
        self.lock_type = lock_type
        self.view_to_update = view_to_update

    async def on_submit(self, interaction: discord.Interaction):
        try:
            delay_val = int(self.delay_input.value.strip())
            if delay_val < 0:
                raise ValueError
        except ValueError:
            return await interaction.response.send_message(
                "❌ Please enter a valid positive number for the delay.", 
                ephemeral=True
            )

        await toggles_col.update_one(
            {"_id": self.guild_id},
            {"$set": {f"locks.{self.lock_type}.delay": delay_val}},
            upsert=True
        )
        self.view_to_update.config_data["delay"] = delay_val
        await self.view_to_update.refresh_ui(interaction)


class OverallSecondsModal(discord.ui.Modal):
    """Sets one overall number in seconds (default lock delay)."""
    value_input = discord.ui.TextInput(label="Seconds (0 = off)", placeholder="e.g. 30", required=True, max_length=6)

    def __init__(self, key: str, title: str, view_to_update: "OverallSettingsView"):
        super().__init__(title=title)
        self.key = key
        self.view_to_update = view_to_update

    async def on_submit(self, interaction: discord.Interaction):
        try:
            seconds = int(self.value_input.value.strip())
            if seconds < 0:
                raise ValueError
        except ValueError:
            return await interaction.response.send_message("❌ Please enter a whole number of seconds (0 or more).", ephemeral=True)
        await self.view_to_update.set_overall(interaction, self.key, seconds)


class UnlockTimerModal(discord.ui.Modal, title="Default Unlock Timer"):
    """Required auto-unlock time, entered in hours (1 to 24, decimals allowed: 1.5 = 90 minutes)."""
    hours_input = discord.ui.TextInput(label="Auto-unlock after (hours, 1 to 24)", placeholder="e.g. 2 or 1.5",
                                       required=True, max_length=5)

    def __init__(self, view_to_update: "OverallSettingsView"):
        super().__init__()
        self.view_to_update = view_to_update

    async def on_submit(self, interaction: discord.Interaction):
        try:
            hours = float(self.hours_input.value.strip().replace(",", "."))
        except ValueError:
            hours = None
        if hours is None or not (MIN_UNLOCK_SECONDS / 3600 <= hours <= MAX_UNLOCK_SECONDS / 3600):
            return await interaction.response.send_message(
                "❌ The unlock timer must be between **1 and 24 hours** (e.g. `2` or `1.5`).", ephemeral=True)
        await self.view_to_update.set_overall(interaction, "unlock_timer", int(round(hours * 3600)))


class OverallSettingsView(discord.ui.View):
    """Server-wide lock defaults: master auto-lock switch, default timers, restricted-for-all."""
    def __init__(self, author_id: int, guild_id: int, doc: dict, main_view):
        super().__init__(timeout=600.0)
        self.author_id = author_id
        self.guild_id = guild_id
        self.doc = doc
        self.main_view = main_view
        self._sync_buttons()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ This menu is not for you!", ephemeral=True)
            return False
        return True

    # --- helpers ---
    def _all_restricted(self) -> bool:
        locks = self.doc.get("locks", {})
        return all((locks.get(k) or {}).get("restricted", False) for k in SECTION_NAMES)

    def _sync_buttons(self):
        overall = get_overall(self.doc)
        on = overall["auto_lock"]
        self.btn_master.label = "Auto-Lock: ON" if on else "Auto-Lock: OFF"
        self.btn_master.style = discord.ButtonStyle.success if on else discord.ButtonStyle.danger
        restricted = self._all_restricted()
        self.btn_restricted.label = "Restricted Unlock (all): ON" if restricted else "Restricted Unlock (all): OFF"
        self.btn_restricted.style = discord.ButtonStyle.success if restricted else discord.ButtonStyle.secondary

    def build_embed(self) -> discord.Embed:
        overall = get_overall(self.doc)
        locks = self.doc.get("locks", {})
        enabled = [SECTION_NAMES[k] for k in SECTION_NAMES if (locks.get(k) or {}).get("enabled", True)]
        intro = ("Server-wide defaults for the Pokétwo auto-lock. Per-category settings (whitelist, blacklist, delay, "
                 "restricted) are edited from the main menu and override these defaults.")
        timer_ok = valid_unlock_seconds(overall["unlock_timer"]) is not None
        if not overall["auto_lock"]:
            auto_text = "`OFF` ❌ — spawns never lock the channel"
        elif timer_ok:
            auto_text = "`ON` ✅ — spawns lock the channel"
        else:
            auto_text = "`ON` ⚠️ — but nothing locks until you set the Default Unlock Timer"
        auto = ui.section("🔐 Auto-Lock", auto_text)
        timers = ui.section(
            "⏳ Timers",
            ui.line("Default lock delay", f"{fmt_secs(overall['lock_delay'], 'Instant')} *(used when a category has no delay of its own)*"),
            ui.line("Default unlock timer", f"{fmt_unlock(overall['unlock_timer'])} *(required, 1 to 24 hours — the channel unlocks itself after this)*"),
        )
        extras = ui.section(
            "🧰 Extras",
            ui.line("Restricted unlock", "`ON` for every category" if self._all_restricted() else "Set per category (or use the button below for all)"),
        )
        cats = ui.section("📋 Enabled Categories", ", ".join(enabled) if enabled else "`None`")
        return ui.embed("🌐 Overall Lock Settings", auto, timers, extras, cats, intro=intro,
                        color=DARK_BLUE, footer="Everything saves instantly")

    async def _redraw(self, interaction: discord.Interaction):
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def set_overall(self, interaction: discord.Interaction, key: str, value):
        await toggles_col.update_one({"_id": self.guild_id}, {"$set": {f"overall.{key}": value}}, upsert=True)
        self.doc.setdefault("overall", {})[key] = value
        await self._redraw(interaction)

    # --- controls ---
    @discord.ui.button(label="Auto-Lock", style=discord.ButtonStyle.danger, row=0)
    async def btn_master(self, interaction: discord.Interaction, button: discord.ui.Button):
        overall = get_overall(self.doc)
        if not overall["auto_lock"] and valid_unlock_seconds(overall["unlock_timer"]) is None:
            return await interaction.response.send_message(
                "❌ Set the **Default Unlock Timer** (1 to 24 hours) first — Auto-Lock needs it so every lock ends by itself.",
                ephemeral=True)
        await self.set_overall(interaction, "auto_lock", not overall["auto_lock"])

    @discord.ui.button(label="Default Lock Delay", style=discord.ButtonStyle.primary, emoji="⏳", row=1)
    async def btn_lock_delay(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(OverallSecondsModal("lock_delay", "Default Lock Delay", self))

    @discord.ui.button(label="Default Unlock Timer", style=discord.ButtonStyle.primary, emoji="⏱️", row=1)
    async def btn_unlock_timer(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(UnlockTimerModal(self))

    @discord.ui.button(label="Restricted Unlock (all)", style=discord.ButtonStyle.secondary, emoji="🔒", row=2)
    async def btn_restricted(self, interaction: discord.Interaction, button: discord.ui.Button):
        new_val = not self._all_restricted()
        await toggles_col.update_one(
            {"_id": self.guild_id},
            {"$set": {f"locks.{k}.restricted": new_val for k in SECTION_NAMES}}, upsert=True)
        locks = self.doc.setdefault("locks", {})
        for k in SECTION_NAMES:
            locks.setdefault(k, dict(DEFAULT_LOCK))["restricted"] = new_val
        await self._redraw(interaction)

    @discord.ui.button(label="Enable All", style=discord.ButtonStyle.success, emoji="✅", row=2)
    async def btn_enable_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_all_enabled(interaction, True)

    @discord.ui.button(label="Disable All", style=discord.ButtonStyle.danger, emoji="❌", row=2)
    async def btn_disable_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_all_enabled(interaction, False)

    async def _set_all_enabled(self, interaction: discord.Interaction, value: bool):
        await toggles_col.update_one(
            {"_id": self.guild_id},
            {"$set": {f"locks.{k}.enabled": value for k in SECTION_NAMES}}, upsert=True)
        locks = self.doc.setdefault("locks", {})
        for k in SECTION_NAMES:
            locks.setdefault(k, dict(DEFAULT_LOCK))["enabled"] = value
        await self._redraw(interaction)

    @discord.ui.button(label="Preview", style=discord.ButtonStyle.secondary, emoji="👁️", row=3)
    async def btn_preview(self, interaction: discord.Interaction, button: discord.ui.Button):
        await send_lock_preview(interaction, self.doc)

    @discord.ui.button(label="◀ Back to Main", style=discord.ButtonStyle.secondary, row=3)
    async def btn_back(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.main_view.doc = self.doc
        await interaction.response.edit_message(embed=self.main_view.build_embed(), view=self.main_view)


async def send_lock_preview(interaction: discord.Interaction, doc: dict, lock_type: str = None):
    """Ephemeral preview of what the auto-lock does on a spawn, using the saved settings."""
    overall = get_overall(doc)
    locks = doc.get("locks", {}) or {}
    ts = int(time.time())
    types = [lock_type] if lock_type else list(SECTION_NAMES)

    lines = []
    for key in types:
        sec = locks.get(key) or {}
        if not sec.get("enabled", True):
            lines.append(f"{SECTION_NAMES[key]}: ❌ disabled")
            continue
        delay = sec.get("delay", 0) or overall["lock_delay"]
        unlock = valid_unlock_seconds(overall["unlock_timer"])
        who = describe_unlockers(sec.get("restricted", False), key, doc.get(key) if key in ROLE_LOCK_NAMES else None)
        lines.append(f"{SECTION_NAMES[key]}: locks {'after `%ss`' % delay if delay else '**instantly**'}, "
                     f"{('auto-unlocks after ' + fmt_unlock(unlock)) if unlock else '⚠️ will NOT lock (no unlock timer set)'} • unlock: {who}")
    summary = discord.Embed(
        title="👁️ Lock Preview",
        description=(f"Auto-Lock is **{'ON' if overall['auto_lock'] else 'OFF'}**"
                     + ("" if overall["auto_lock"] else " — nothing locks on spawns until you turn it on.")
                     + "\n\n" + "\n".join(lines) + "\n\n*Preview only — no channel was locked.*"),
        color=DARK_BLUE)

    sample_type = lock_type or "shinyhunt"
    sample_sec = locks.get(sample_type) or {}
    sample_delay = sample_sec.get("delay", 0) or overall["lock_delay"]
    who_unlock = describe_unlockers(sample_sec.get("restricted", False), sample_type,
                                    doc.get(sample_type) if sample_type in ROLE_LOCK_NAMES else None)
    embeds = [summary]
    if sample_delay:
        embeds.append(discord.Embed(description=f"⏳ Locking in {sample_delay} seconds...", color=DARK_BLUE))
    embeds.append(discord.Embed(
        description=f"### 🔒 Channel Locked\n\n**Locked:** <t:{ts}:t> (<t:{ts}:R>)\n**Who can unlock:** {who_unlock}",
        color=DARK_BLUE))
    preview_unlock = valid_unlock_seconds(overall["unlock_timer"])
    if preview_unlock:
        embeds.append(discord.Embed(
            description=f"### 🔓 Channel Auto-Unlocked\n\n**Unlocked:** <t:{ts + preview_unlock}:t>\n**Reason:** Auto-unlock timer completed",
            color=DARK_BLUE))
    unlock_view = discord.ui.View(timeout=300)
    unlock_view.add_item(discord.ui.Button(label="Unlock", style=discord.ButtonStyle.success, disabled=True))
    await interaction.response.send_message(embeds=embeds[:10], view=unlock_view, ephemeral=True)


class LockConfigView(discord.ui.View):
    def __init__(self, author_id: int, guild_id: int, lock_type: str, title: str, config_data: dict, main_view: discord.ui.View, reserve_role_id: int | None = None):
        super().__init__(timeout=600.0)
        self.author_id = author_id
        self.guild_id = guild_id
        self.lock_type = lock_type
        self.display_title = title
        self.config_data = config_data
        self.main_view = main_view
        self.reserve_role_id = reserve_role_id
        self.mode = "whitelist"  # which list the select menu edits
        self._update_button_styles()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ This menu is not for you!", ephemeral=True)
            return False
        return True

    def _update_button_styles(self):
        restricted = self.config_data.get("restricted", False)
        enabled = self.config_data.get("enabled", True)

        self.btn_restrict.label = "Restricted Unlock: ON" if restricted else "Restricted Unlock: OFF"
        self.btn_restrict.style = discord.ButtonStyle.success if restricted else discord.ButtonStyle.danger

        is_wl = self.mode == "whitelist"
        self.btn_mode.label = "Editing: Whitelist" if is_wl else "Editing: Blacklist"
        self.btn_mode.style = discord.ButtonStyle.success if is_wl else discord.ButtonStyle.danger
        self.btn_clear_list.label = "Clear Whitelist" if is_wl else "Clear Blacklist"

        self.btn_toggle.label = "Section: ENABLED" if enabled else "Section: DISABLED"
        self.btn_toggle.style = discord.ButtonStyle.success if enabled else discord.ButtonStyle.danger

    async def refresh_ui(self, interaction: discord.Interaction):
        self._update_button_styles()
        embed = build_lock_embed(self.display_title, self.config_data, self.reserve_role_id, self.mode, lock_type=self.lock_type)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news, discord.ChannelType.category],
        placeholder="Select channels and/or categories (replaces the current list)...",
        min_values=1,
        max_values=25,
        row=0
    )
    async def select_targets(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        channel_ids = [c.id for c in select.values if c.type != discord.ChannelType.category]
        category_ids = [c.id for c in select.values if c.type == discord.ChannelType.category]
        keys = FILTER_KEYS[self.mode]
        await toggles_col.update_one(
            {"_id": self.guild_id},
            {"$set": {
                f"locks.{self.lock_type}.{keys['channels']}": channel_ids,
                f"locks.{self.lock_type}.{keys['categories']}": category_ids,
            }},
            upsert=True
        )
        self.config_data[keys["channels"]] = channel_ids
        self.config_data[keys["categories"]] = category_ids
        await self.refresh_ui(interaction)

    @discord.ui.button(label="Editing: Whitelist", style=discord.ButtonStyle.success, row=1)
    async def btn_mode(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.mode = "blacklist" if self.mode == "whitelist" else "whitelist"
        await self.refresh_ui(interaction)

    @discord.ui.button(label="Clear Whitelist", style=discord.ButtonStyle.primary, row=1)
    async def btn_clear_list(self, interaction: discord.Interaction, button: discord.ui.Button):
        keys = FILTER_KEYS[self.mode]
        await toggles_col.update_one(
            {"_id": self.guild_id},
            {"$set": {
                f"locks.{self.lock_type}.{keys['channels']}": [],
                f"locks.{self.lock_type}.{keys['categories']}": [],
            }},
            upsert=True
        )
        self.config_data[keys["channels"]] = []
        self.config_data[keys["categories"]] = []
        await self.refresh_ui(interaction)

    @discord.ui.button(label="Clear All Filters", style=discord.ButtonStyle.danger, row=1)
    async def btn_clear_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        reset = {
            "channels": [], "whitelist_categories": [],
            "blacklist_channels": [], "blacklist_categories": [],
        }
        await toggles_col.update_one(
            {"_id": self.guild_id},
            {"$set": {f"locks.{self.lock_type}.{k}": v for k, v in reset.items()}},
            upsert=True
        )
        self.config_data.update(reset)
        await self.refresh_ui(interaction)

    @discord.ui.button(label="Set Lock Delay", style=discord.ButtonStyle.secondary, row=2)
    async def btn_delay(self, interaction: discord.Interaction, button: discord.ui.Button):
        modal = LockDelayModal(self.guild_id, self.lock_type, self)
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="Toggle Section", style=discord.ButtonStyle.secondary, row=2)
    async def btn_toggle(self, interaction: discord.Interaction, button: discord.ui.Button):
        current = self.config_data.get("enabled", True)
        new_val = not current
        await toggles_col.update_one(
            {"_id": self.guild_id},
            {"$set": {f"locks.{self.lock_type}.enabled": new_val}},
            upsert=True
        )
        self.config_data["enabled"] = new_val
        await self.refresh_ui(interaction)

    @discord.ui.button(label="Toggle Restricted Unlock", style=discord.ButtonStyle.success, row=2)
    async def btn_restrict(self, interaction: discord.Interaction, button: discord.ui.Button):
        current = self.config_data.get("restricted", False)
        new_val = not current
        await toggles_col.update_one(
            {"_id": self.guild_id},
            {"$set": {f"locks.{self.lock_type}.restricted": new_val}},
            upsert=True
        )
        self.config_data["restricted"] = new_val
        await self.refresh_ui(interaction)

    @discord.ui.button(label="Preview", style=discord.ButtonStyle.secondary, emoji="👁️", row=3)
    async def btn_preview(self, interaction: discord.Interaction, button: discord.ui.Button):
        doc = await toggles_col.find_one({"_id": self.guild_id}) or {"_id": self.guild_id, "locks": {}}
        doc.setdefault("locks", {})[self.lock_type] = self.config_data
        if self.lock_type == "reserve" and self.reserve_role_id:
            doc["reserve_role"] = self.reserve_role_id
        await send_lock_preview(interaction, doc, self.lock_type)

    @discord.ui.button(label="◀ Back to Main", style=discord.ButtonStyle.secondary, row=3)
    async def btn_back(self, interaction: discord.Interaction, button: discord.ui.Button):
        doc = await toggles_col.find_one({"_id": self.guild_id}) or {"_id": self.guild_id, "locks": {}}
        self.main_view.doc = doc
        await interaction.response.edit_message(embed=self.main_view.build_embed(), view=self.main_view)


class LockConfigMainView(discord.ui.View):
    def __init__(self, author_id: int, guild_id: int, doc: dict):
        super().__init__(timeout=600.0)
        self.author_id = author_id
        self.guild_id = guild_id
        self.doc = doc

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ This menu is not for you!", ephemeral=True)
            return False
        return True

    def build_embed(self) -> discord.Embed:
        locks = self.doc.get("locks", {})
        res_role_id = self.doc.get("reserve_role")
        res_role_fmt = f"<@&{res_role_id}>" if res_role_id else "`None`"

        overall = get_overall(self.doc)
        overall_sec = ui.section(
            "🌐 Overall",
            ui.line("Auto-Lock", "✅ `ON`" if overall["auto_lock"] else "❌ `OFF`"),
            ui.line("Default lock delay", fmt_secs(overall["lock_delay"], "Instant")),
            ui.line("Default unlock timer", fmt_unlock(overall["unlock_timer"])),
        )

        blocks = []
        for key, name in SECTION_NAMES.items():
            sec_data = locks.get(key, {})
            enabled = sec_data.get("enabled", True)
            wl = sec_data.get("channels", []) + sec_data.get("whitelist_categories", [])
            bl = sec_data.get("blacklist_channels", []) + sec_data.get("blacklist_categories", [])
            rows = [
                f"**{name}**",
                ui.line("Status", "✅ `ENABLED`" if enabled else "❌ `DISABLED`"),
                ui.line("Whitelist", fmt_ids(wl, "`Everywhere`", limit=120)),
                ui.line("Blacklist", fmt_ids(bl, "`None`", limit=120)),
                ui.line("Delay", f"`{sec_data.get('delay', 0)}s`") + "  ·  " + ui.line("Restricted", "`ON` 🔒" if sec_data.get("restricted", False) else "`OFF` 🔓", bullet=""),
            ]
            if key == "reserve":
                rows.append(ui.line("Reserve Admin Role", res_role_fmt))
            blocks.append("\n".join(rows))
        categories = ui.section("🔒 Lock Categories", ui.items(blocks))

        return ui.embed("⚙️ Lock Configuration", overall_sec, categories,
                        intro="Overview of every lock category and its current configuration.\nPick a button below to edit one.\n✨ Shiny-hunt timer & shiny-steal settings are in `?spawnsconfig` (`?sconfig`).",
                        color=DARK_BLUE, footer="Use ?toggle <section> or click below to adjust settings • SH timer: ?spawnsconfig • Everything saves instantly")

    async def open_category(self, interaction: discord.Interaction, lock_type: str, title: str):
        locks = self.doc.get("locks", {})
        config_data = locks.get(lock_type) or dict(DEFAULT_LOCK)
        reserve_role_id = self.doc.get("reserve_role") if lock_type == "reserve" else None
        
        view = LockConfigView(self.author_id, self.guild_id, lock_type, title, config_data, self, reserve_role_id=reserve_role_id)
        embed = build_lock_embed(title, config_data, reserve_role_id=reserve_role_id, lock_type=lock_type)
        await interaction.response.edit_message(embed=embed, view=view)

    # Row 0
    @discord.ui.button(label="✨ Shinyhunt", style=discord.ButtonStyle.primary, row=0)
    async def btn_sh(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.open_category(interaction, "shinyhunt", "✨ Shinyhunt Lock")

    @discord.ui.button(label="📦 Collection", style=discord.ButtonStyle.primary, row=0)
    async def btn_col(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.open_category(interaction, "collection", "📦 Collection Lock")

    @discord.ui.button(label="📌 Reserve", style=discord.ButtonStyle.primary, row=0)
    async def btn_res(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.open_category(interaction, "reserve", "📌 Reserve Lock")

    # Row 1
    @discord.ui.button(label="💎 Rare", style=discord.ButtonStyle.secondary, row=1)
    async def btn_rare(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.open_category(interaction, "rare", "💎 Rare Lock")

    @discord.ui.button(label="🗺️ Regional", style=discord.ButtonStyle.secondary, row=1)
    async def btn_reg(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.open_category(interaction, "regional", "🗺️ Regional Lock")

    @discord.ui.button(label="🦊 Eevos", style=discord.ButtonStyle.secondary, row=1)
    async def btn_eevos(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.open_category(interaction, "eevos", "🦊 Eevos Lock")

    # Row 2
    @discord.ui.button(label="💥 GMax", style=discord.ButtonStyle.secondary, row=2)
    async def btn_gmax(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.open_category(interaction, "gmax", "💥 GMax Lock")

    @discord.ui.button(label="⏳ Paradox", style=discord.ButtonStyle.secondary, row=2)
    async def btn_paradox(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.open_category(interaction, "paradox", "⏳ Paradox Lock")

    # Row 3
    @discord.ui.button(label="Overall Settings", style=discord.ButtonStyle.success, emoji="🌐", row=3)
    async def btn_overall(self, interaction: discord.Interaction, button: discord.ui.Button):
        doc = await toggles_col.find_one({"_id": self.guild_id}) or {"_id": self.guild_id, "locks": {}}
        self.doc = doc
        view = OverallSettingsView(self.author_id, self.guild_id, doc, self)
        await interaction.response.edit_message(embed=view.build_embed(), view=view)

    @discord.ui.button(label="Preview", style=discord.ButtonStyle.secondary, emoji="👁️", row=3)
    async def btn_preview(self, interaction: discord.Interaction, button: discord.ui.Button):
        doc = await toggles_col.find_one({"_id": self.guild_id}) or {"_id": self.guild_id, "locks": {}}
        await send_lock_preview(interaction, doc)


class LockConfig(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.command(name="lockconfig", aliases=["p2config", "p2locks"], description="Configure lock channel/category whitelists & blacklists, delays, and restrictions.")
    @commands.has_permissions(manage_guild=True)
    async def lockconfig_cmd(self, ctx: commands.Context):
        if not ctx.guild:
            return await ctx.reply("❌ This command can only be used in a server.", mention_author=False)

        doc = await toggles_col.find_one({"_id": ctx.guild.id}) or {"_id": ctx.guild.id, "locks": {}}
        
        view = LockConfigMainView(ctx.author.id, ctx.guild.id, doc)
        await ctx.reply(embed=view.build_embed(), view=view, mention_author=False)

    @commands.command(name="toggle", aliases=["togglesection"], description="Toggle a specific lock section on or off.")
    @commands.has_permissions(manage_guild=True)
    async def toggle_cmd(self, ctx: commands.Context, section: str = None):
        if not ctx.guild:
            return await ctx.reply("❌ This command can only be used in a server.", mention_author=False)

        doc = await toggles_col.find_one({"_id": ctx.guild.id}) or {"_id": ctx.guild.id, "locks": {}}
        locks = doc.get("locks", {})

        if not section:
            embed = discord.Embed(
                title="⚙ Lock Section Toggle Statuses",
                description="Use `?toggle <section>` to toggle a specific section on or off.\n\n**Current Statuses:**",
                color=DARK_BLUE
            )
            for key, name in SECTION_NAMES.items():
                sec_data = locks.get(key, {})
                is_enabled = sec_data.get("enabled", True)
                status_str = "✅ Enabled" if is_enabled else "❌ Disabled"
                embed.add_field(name=name, value=f"Status: **{status_str}** | Alias: `{key}`", inline=False)
            
            return await ctx.reply(embed=embed, mention_author=False)

        sec_key = SECTION_MAP.get(section.lower())
        if not sec_key:
            valid_keys = ", ".join(f"`{k}`" for k in SECTION_NAMES.keys())
            return await ctx.reply(f"❌ Invalid section! Available sections: {valid_keys}", mention_author=False)

        sec_data = locks.get(sec_key) or dict(DEFAULT_LOCK)
        current_status = sec_data.get("enabled", True)
        new_status = not current_status

        await toggles_col.update_one(
            {"_id": ctx.guild.id},
            {"$set": {f"locks.{sec_key}.enabled": new_status}},
            upsert=True
        )

        status_text = "ENABLED ✅" if new_status else "DISABLED ❌"
        await ctx.reply(
            f"✅ **{SECTION_NAMES[sec_key]}** is now **{status_text}**.",
            mention_author=False
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(LockConfig(bot))