"""Mass incense  (?mass ..., guided setup: ?mass setup, full dashboard: ?massconfig)

FLOW
  1. The organizer posts the SLOT BOARD wherever they want:  ?mass post #channel [title]
     (no channel given = the default board channel from setup, or the channel the command is used in).
     The board lists every tier. A tier = one price + one (or more) Discord CATEGORY + the reserves it comes with.
  2. A member presses a tier's button (it only shows the tier name: Rare, Regional, ...). They claim THE WHOLE CATEGORY:
     they have to buy an incense in EVERY channel of that category. The button greys out while the tier is taken and
     comes back if the buyer leaves the slot. The buyer gets the CURRENT BUYERS role (talk in the reserves channel).
  3. In the reserves channel they reserve with   ?res add pikachu, eevee   /   ?res remove pikachu
     (limited by the "extra reserves" of the tiers they bought). A tier can also come with automatic reserves
     (rare / regional / gmax / paradox / eevos / specific Pokémon).
     A buyer can hand a reserve to another buyer with   ?res give {user} {pokemon}
  4. When every PAID slot is taken the bot pings the buyers role: buy with  @Pokétwo inc buy -y  (confirms by itself)
     in each channel of your category.
     Every time an incense is detected in a channel, that channel is paused automatically (Pokétwo's "View Channel"
     is removed). Buyers who are not done after a few minutes are pinged again.   (both can be switched off)
  5. When every claimed channel is bought + paused, the reserves are announced in the announcement channel and the
     MASS INCENSE ROLE is pinged. The organizer resumes with ?mass resume (or switch on "Auto Resume").
  6. When the incense is over (default 60 min after resuming) the round closes. What happens then is up to you:
     the buyer roles are removed (default) and the reserves are cleared (off by default) - both are switches in
     ?mass setup -> Automation.

?mass setup  -> GUIDED setup, one step at a time: channels, roles, rules & timers, automation, tiers, review.
?massconfig  -> the whole setup on one dashboard (readiness check + every setting, jump straight to what you need).
?mass        -> live status of the round, with staff buttons (Start buying / Announce / Pause / Resume / End ...).
"""
import asyncio
import os
import re
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

from view import layout as ui
from view.theme import DARK_BLUE

load_dotenv()

# Slot board dots. Put the full emoji codes in .env (same as COIN_EMOJI), e.g. GREEN_DOT=<a:greendot:ID>  RED_DOT=<a:reddot:ID>
GREEN_DOT = (os.getenv("GREEN_DOT") or "").strip() or "🟢"    # slot taken
RED_DOT = (os.getenv("RED_DOT") or "").strip() or "🔴"        # slot not taken yet

# ------------------ MONGODB INITIALIZATION ------------------ #
mongo_client = AsyncIOMotorClient(os.getenv("MONGO_URI"))
db = mongo_client["discord_bot"]
config_col = db["mass_config"]       # one document per server: settings + tiers
session_col = db["mass_sessions"]    # one document per round

POKETWO_ID = 716390085896962058
# Pokétwo's confirmation after "inc buy":  "You purchased an Incense for xx shards!  -# Incense ID: `...`"
BOUGHT_RE = re.compile(r"you\s+purchased\s+an\s+incense\s+for\s+[\d,.]+\s+shards", re.I)

CATEGORIES = {"rare": "Rare", "regional": "Regional", "gmax": "Gmax", "paradox": "Paradox", "eevos": "Eevos"}
CATEGORY_LABELS = {"rare": "Rares", "regional": "Regionals", "gmax": "Gmax", "paradox": "Paradox", "eevos": "Eevos"}
CATEGORY_ALIASES = {"gigantamax": "gmax", "gigamax": "gmax", "eevo": "eevos", "eeveelutions": "eevos", "eeveelution": "eevos"}

RES_PREFIX = "?res"
RES_USAGE = "?res add/remove {poke}"      # what buyers are told to type in the reserves channel

MAX_TIERS = 20          # the board has one button per tier (a message holds 25 buttons)
MAX_SLOTS = 100         # the board has to fit in one embed
TICK_SECONDS = 20
MIN_KEEP_HOURS = 3      # minimum hours an ended session is kept in MongoDB before automatic deletion
MAX_KEEP_HOURS = 48     # maximum hours an ended session is kept in MongoDB (2 days)

DEFAULT_BOARD_TITLE = "Mass Incense"
DEFAULT_ANNOUNCE_TITLE = "{title}"
LEGACY_ANNOUNCE_TITLES = ("{incenses} ready!",)     # old default saved in some configs: treated as the default
DEFAULT_ANNOUNCE_TEXT = (
    "*{title}*\n\n"
    "{nffa}\n\n"
    "{reserved}\n\n"
    "Anything that isn't listed here is **FFA** — please don't steal!\n"
    "Questions? Ping {org}\n"
    "{resume}")
DEFAULT_ANNOUNCE_SLOT = "**{slot}** — {reserver}: {res_pokes}"
GUIDE_WARNING = "**PLEASE DO NOT BUY YOUR CHANNEL UNTIL THE ORG/BOT TOLD YOU TO DO SO**"
DEFAULT_GUIDE_TEXT = (
    "**Reserver:** {reserver}\n"
    "**Slot:** {slot}\n"
    "**Reserves:** {reserves}\n"
    "**Add/remove reserve:**\n"
    "```\n?res add/remove pokemon\n```\n"
    "**Give reserve:**\n"
    "```\n?res give {user} {pokemon1}, {pokemon2}\n```\n"
    "📱 **Phone / iPad:** tap a button under this message, then long-press the reply and choose **Copy Text**.\n\n"
    + GUIDE_WARNING)
DEFAULT_GUIDE_NO_RES = (          # used instead of the default when the slot comes with no extra reserves
    "**Reserver:** {reserver}\n"
    "**Slot:** {slot}\n"
    "**Reserves:** {reserves}\n"
    "*Your slot doesn't come with extra reserves.*\n\n"
    + GUIDE_WARNING)

DEFAULT_CFG = {
    "board_channel_id": None,          # optional default for ?mass post (otherwise: ?mass post #channel, or the current channel)
    "reserves_channel_id": None,       # where buyers use ?res / ?reserve add / remove
    "announce_channel_id": None,       # the incense announcement channel
    "guide_channel_id": None,          # optional: buyers are pinged here after claiming a slot (how to reserve)
    "live_channel_id": None,           # optional: live list of the current buyers' reserves (edited on every change)
    "auto_resume": False,              # resume the incenses by themselves after the announcement (off = ?mass resume)
    "incense_buyers_role_id": None,    # "Incense buyers": people who usually buy incenses, pinged when a round starts / buyers are needed
    "buyers_role_id": None,            # "Current buyer": given on claiming a slot (lets members talk in the reserves channel)
    "ping_role_id": None,              # MASS INCENSE ROLE: pinged ONLY when the reserves are announced
    "pause_whitelist": [],             # extra channels whose Pokétwo permission is ALSO changed on pause / resume
    "pause_blacklist": [],             # channels of a round that are never paused
    "free_grace_minutes": 5,           # free slots stay open this long after every PAID slot is taken (0 = no extra time)
    "organizer_reserves": 1,           # free reserves for the organizer
    "max_slots_per_user": 1,           # the maximum number of slots one member can take
    "reminder_minutes": 5,             # buyers who are not done are pinged this long after the buy phase started (then repeatedly)
    "resume_delay_seconds": 60,        # delay between the announcement and the resume (only used with auto_resume)
    "duration_minutes": 60,            # a Pokétwo incense lasts 1 hour
    "keep_hours": MAX_KEEP_HOURS,      # ended round document is deleted from MongoDB after this many hours (3-48)
    "board_title": DEFAULT_BOARD_TITLE,          # default title of the slot board (?mass post title overrides it)
    "announce_title": DEFAULT_ANNOUNCE_TITLE,    # the reserve announcement: title / message / one line per slot
    "announce_text": DEFAULT_ANNOUNCE_TEXT,
    "announce_slot": DEFAULT_ANNOUNCE_SLOT,
    "guide_text": DEFAULT_GUIDE_TEXT,            # sent to a buyer in the guide channel after they claim a slot
    "auto_pause": True,                # pause a channel (Pokétwo loses View Channel) as soon as its incense is bought
    "buy_reminders": True,             # re-ping buyers who are not done buying
    "ping_start": True,                # ping the mass incense role when a round is posted
    "ping_announce": True,             # ping the mass incense role with the reserve announcement
    "remove_role_on_end": True,        # take the current buyers role away when the round ends
    "clear_reserves_on_end": False,    # delete the reserves of this round's buyers when the round ends
    "tiers": [],
}


# ------------------ HELPERS ------------------ #
async def get_cfg(guild_id: int) -> dict:
    doc = await config_col.find_one({"_id": guild_id}) or {}
    cfg = dict(DEFAULT_CFG)
    cfg.update({k: v for k, v in doc.items() if k != "_id"})
    cfg["tiers"] = list(cfg["tiers"])
    cfg["pause_whitelist"] = list(cfg.get("pause_whitelist") or [])
    cfg["pause_blacklist"] = list(cfg.get("pause_blacklist") or [])
    try:
        cfg["keep_hours"] = min(max(int(cfg.get("keep_hours", MAX_KEEP_HOURS)), MIN_KEEP_HOURS), MAX_KEEP_HOURS)
    except (TypeError, ValueError):
        cfg["keep_hours"] = MAX_KEEP_HOURS
    return cfg


async def save_cfg(guild_id: int, updates: dict):
    sets = {k: v for k, v in updates.items() if v is not None}
    unsets = {k: "" for k, v in updates.items() if v is None}
    ops = {}
    if sets:
        ops["$set"] = sets
    if unsets:
        ops["$unset"] = unsets
    if ops:
        await config_col.update_one({"_id": guild_id}, ops, upsert=True)


async def get_session(guild_id: int, message_id: Optional[int] = None) -> Optional[dict]:
    if message_id:
        return await session_col.find_one({"guild_id": guild_id, "board_message_id": message_id})
    return await session_col.find_one({"guild_id": guild_id, "state": {"$ne": "ended"}})


def short_price(n: int) -> str:
    """Fallback for tiers saved before prices were kept as typed: 260000 -> 260k, 1500000 -> 1.5m."""
    if not n:
        return "Free"
    if n >= 1_000_000 and n % 100_000 == 0:
        return f"{n / 1_000_000:g}m"
    if n >= 1_000 and n % 1_000 == 0:
        return f"{n // 1_000}k"
    return str(n)


def tier_price(tier: dict) -> str:
    """The price exactly as the organizer typed it (260k stays 260k), never 260,000."""
    if not tier.get("price"):
        return "Free"
    return (tier.get("price_text") or "").strip() or short_price(tier["price"])


def parse_price(text: str) -> int | None:
    t = text.strip().lower().replace(",", "").replace(" ", "")
    if t in ("", "0", "free", "none"):
        return 0
    mult = 1
    if t[-1] in "km":
        mult = 1_000 if t[-1] == "k" else 1_000_000
        t = t[:-1]
    try:
        value = float(t) * mult
    except ValueError:
        return None
    return int(value) if 0 <= value <= 10 ** 12 else None


def norm_token(tok: str) -> str:
    t = tok.strip().lower()
    return CATEGORY_ALIASES.get(t, t)


def role_text(tier: dict) -> str:
    return f"<@&{tier['role_id']}>" if tier.get("role_id") else "everyone"


_VARIABLE = re.compile(r"\{([^{}]+)\}")


def render(template: str, values: dict) -> str:
    """Replaces {variables} (case and spaces don't matter: {res pokes} = {RES_POKES}). Unknown {things} stay as typed."""
    def sub(m: re.Match) -> str:
        key = re.sub(r"[\s\-]+", "_", m.group(1).strip().lower())
        return str(values[key]) if key in values else m.group(0)
    return _VARIABLE.sub(sub, template)


def tidy(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def add_aliases(values: dict, table: dict) -> dict:
    for main, others in table.items():
        for other in others:
            values.setdefault(other, values[main])
    return values


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def extra_text(tier: dict) -> str:
    return plural(tier["extra"], "extra reserve") if tier.get("extra") else "No extra reserves"


def tier_reserve_text(tier: dict) -> str:
    bits = [CATEGORIES.get(t, t.title()) for t in tier.get("auto", [])]
    parts = []
    if bits:
        parts.append("NFFA " + ", ".join(bits))
    if tier.get("extra"):
        parts.append(plural(tier["extra"], "extra reserve"))
    return " + ".join(parts) or "no reserves"


def tier_of(session: dict, tier_id: str) -> dict | None:
    return next((t for t in session["tiers"] if t["id"] == tier_id), None)


def tier_seats(tier: dict) -> int:
    """> 0 = a reserve-only tier: that many seats, no channels to buy, no incense."""
    return int(tier.get("seats") or 0)


def human_join(items) -> str:
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def message_text(m) -> str:
    parts = [m.content or ""]
    for e in m.embeds:
        parts += [e.title or "", e.description or "", (e.footer.text if e.footer else "") or ""]
        parts += [f"{f.name} {f.value}" for f in e.fields]
    return " ".join(parts)


def pretty(name: str) -> str:
    return name.replace("-", " ").title()


def embed_size(e: discord.Embed) -> int:
    return (len(e.title or "") + len(e.description or "") + sum(len(f.name) + len(f.value) for f in e.fields)
            + (len(e.footer.text or "") if e.footer else 0))


def chunk(lines: list[str], limit: int = 1000) -> list[str]:
    out, cur = [], ""
    for line in lines:
        if cur and len(cur) + len(line) + 1 > limit:
            out.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + line[:limit]
    if cur:
        out.append(cur)
    return out


def _mention_split(user_ids, limit: int) -> list[str]:
    out, cur = [], ""
    for u in dict.fromkeys(user_ids):
        m = f"<@{u}> "
        if len(cur) + len(m) > limit:
            out.append(cur.strip())
            cur = ""
        cur += m
    if cur.strip():
        out.append(cur.strip())
    return out


# ------------------ SLOTS = CATEGORIES ------------------ #
# One slot = one Discord category. Whoever claims it has to buy an incense in EVERY channel of the category.
#   slot = {"sid", "tier_id", "user_id", "category_id", "name",
#           "channels": [{"id", "bought", "paused", "prev_view"}, ...]}
# A reserve-only seat has "channels": [] (nothing to buy).
def build_groups(guild: discord.Guild, ids: list[int]) -> list[dict]:
    """Categories (or single text channels) picked in a tier -> [{"key", "name", "channels": [text channel ids]}]."""
    groups, seen = [], set()
    for cid in ids:
        ch = guild.get_channel(cid)
        if isinstance(ch, discord.CategoryChannel):
            chans = [c.id for c in sorted(ch.text_channels, key=lambda c: c.position)]
        elif isinstance(ch, discord.TextChannel):
            chans = [ch.id]
        else:
            continue
        if ch.id in seen:
            continue
        seen.add(ch.id)
        groups.append({"key": ch.id, "name": ch.name, "channels": chans})
    return groups


def tier_channel_ids(guild: discord.Guild, tier: dict) -> set[int]:
    return {c for g in build_groups(guild, tier.get("channels", [])) for c in g["channels"]}


def new_slot(tier_id: str, group: dict | None = None) -> dict:
    return {"tier_id": tier_id, "user_id": None,
            "category_id": group["key"] if group else None, "name": group["name"] if group else None,
            "channels": [{"id": c, "bought": False, "paused": False, "prev_view": "N"} for c in (group["channels"] if group else [])]}


def upgrade_slot(slot: dict) -> dict:
    """Rounds saved by the old version had ONE channel per slot: turn them into the new shape."""
    if "channels" not in slot:
        cid = slot.get("channel_id")
        slot["channels"] = ([{"id": cid, "bought": bool(slot.get("bought")), "paused": bool(slot.get("paused")),
                              "prev_view": slot.get("prev_view", "N")}] if cid else [])
        slot.setdefault("category_id", None)
        slot.setdefault("name", None)
    return slot


def slot_total(slot: dict) -> int:
    return len(slot["channels"])


def slot_done(slot: dict) -> int:
    return sum(1 for c in slot["channels"] if c.get("bought"))


def slot_complete(slot: dict) -> bool:
    return slot_done(slot) >= slot_total(slot)


def slot_unbought(slot: dict) -> list[int]:
    return [c["id"] for c in slot["channels"] if not c.get("bought")]


def slot_mark(slot: dict) -> str:
    """🟢 = every channel bought, 🟡 = some bought, 🔴 = nothing bought yet."""
    done = slot_done(slot)
    return "🟢" if done >= slot_total(slot) else ("🟡" if done else "🔴")


def slot_cat(session: dict, slot: dict) -> str:
    """The category the buyer has to buy (its name only, never the channel list)."""
    return slot.get("name") or (tier_of(session, slot["tier_id"]) or {}).get("name") or "your category"


def pending_lines(session: dict) -> list[str]:
    """`@buyer → **Category** 3/15` for every claimed slot that still has channels to buy."""
    return [f"<@{x['user_id']}> → **{slot_cat(session, x)}** {slot_done(x)}/{slot_total(x)}"
            for x in session["slots"] if x.get("user_id") and slot_unbought(x)]


def slot_label(session: dict, slot: dict) -> str:
    tier = tier_of(session, slot["tier_id"]) or {}
    name = tier.get("name", "?")
    return f"{name} · {slot['name']}" if slot.get("name") and slot["name"].lower() != name.lower() else name


def user_slots(session: dict, user_id: int) -> list[dict]:
    return [s for s in session["slots"] if s.get("user_id") == user_id]


def participants(session: dict) -> set[int]:
    return {s["user_id"] for s in session["slots"] if s.get("user_id")} | {session["organizer_id"]}


def allowance(session: dict, user_id: int) -> int:
    total = sum((tier_of(session, s["tier_id"]) or {}).get("extra", 0) for s in user_slots(session, user_id))
    if user_id == session["organizer_id"]:
        total += session.get("organizer_reserves", 0)
    return total


def unbought_by_user(session: dict) -> dict[int, list[int]]:
    out: dict[int, list[int]] = {}
    for x in session["slots"]:
        if x.get("user_id") and slot_unbought(x):
            out.setdefault(x["user_id"], []).extend(slot_unbought(x))
    return out


def build_live_chunks(session: dict, disp) -> list[str]:
    """The "current buyers' reserves" list:  `Rare: @buyer Pikachu, Eevee` per tier, then the organizer."""
    picked = session.get("picked") or {}
    by_tier: dict[str, list] = {}
    for slot in session["slots"]:
        by_tier.setdefault(slot["tier_id"], []).append(slot)
    shown: set[int] = set()
    lines: list[str] = []
    for t in session["tiers"]:
        entries = by_tier.get(t["id"], [])
        if not entries:
            continue
        parts, seen = [], set()
        for x in entries:
            uid = x.get("user_id")
            if not uid or uid in seen:
                continue
            seen.add(uid)
            names = picked.get(str(uid), []) if uid not in shown else []
            shown.add(uid)
            parts.append(f"<@{uid}>" + (" " + ", ".join(disp(v) for v in names) if names else ""))
        lines.append(f"**{t['name']}:**" + (" " + " / ".join(parts) if parts else " —"))
    org = session["organizer_id"]
    names = picked.get(str(org), []) if org not in shown else []
    lines += ["", f"**Organizer:** <@{org}>" + (" " + ", ".join(disp(v) for v in names) if names else "")]
    out, cur = [], ""
    for line in lines:
        if cur and len(cur) + len(line) + 1 > 1900:
            out.append(cur)
            cur = line
        else:
            cur += ("\n" if cur else "") + line
    if cur:
        out.append(cur)
    return out or ["No slots yet."]


async def report_error(interaction: discord.Interaction, error: Exception):
    """Prints the traceback and tells the user what failed (instead of Discord's silent "interaction failed")."""
    print(f"[mass] error in a button / menu: {error!r}")
    traceback.print_exception(type(error), error, error.__traceback__)
    text = f"❌ Something broke: `{type(error).__name__}: {error}`"[:1800]
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except discord.HTTPException:
        pass


def with_warning(body: str) -> str:
    """Every guide carries the "do not buy yet" warning, even a customized one."""
    return body if "DO NOT BUY YOUR CHANNEL" in body.upper() else f"{body}\n\n{GUIDE_WARNING}"


class GuideCopyView(discord.ui.View):
    """Under the guide message. A bot can't write to your clipboard, so each button replies (only to you) with JUST the
    command: on phone / iPad long-press that reply -> Copy Text, on desktop select it or use Copy."""

    def __init__(self):
        super().__init__(timeout=None)

    async def _copy(self, interaction: discord.Interaction, text: str):
        await interaction.response.send_message(text, ephemeral=True)

    @discord.ui.button(label="Add reserve", emoji="📋", style=discord.ButtonStyle.secondary, custom_id="mass:copy:add")
    async def add(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._copy(interaction, f"{RES_PREFIX} add pokemon")

    @discord.ui.button(label="Remove reserve", emoji="📋", style=discord.ButtonStyle.secondary, custom_id="mass:copy:remove")
    async def remove(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._copy(interaction, f"{RES_PREFIX} remove pokemon")

    @discord.ui.button(label="Give reserve", emoji="📋", style=discord.ButtonStyle.secondary, custom_id="mass:copy:give")
    async def give(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._copy(interaction, f"{RES_PREFIX} give @user pokemon1, pokemon2")


class ProgressMsg:
    """One message that is edited while channels are paused / resumed:  Pausing 3/12  ->  Paused 12 channels."""

    def __init__(self, channel):
        self.channel, self.msg, self.last = channel, None, 0.0

    async def start(self, text: str):
        if self.channel is None:
            return
        try:
            self.msg = await self.channel.send(text)
        except discord.HTTPException:
            pass

    async def update(self, text: str):
        now = time.monotonic()
        if self.msg is None or now - self.last < 1.2:          # stay well inside Discord's edit rate limit
            return
        self.last = now
        try:
            await self.msg.edit(content=text)
        except discord.HTTPException:
            pass

    async def finish(self, text: str):
        try:
            if self.msg is not None:
                await self.msg.edit(content=text)
            elif self.channel is not None:
                await self.channel.send(text)
        except discord.HTTPException:
            pass


# ------------------ SLOT BOARD ------------------ #
STATE_TEXT = {
    "open": "📝 **Slots open** — members are claiming categories",
    "grace": "🆓 **Free slots still open** — every paid slot is taken",
    "buying": "🛒 **Buy phase** — buyers are buying their incenses",
    "announced": "📣 **Reserves announced** — waiting for the incenses to resume",
    "running": "▶️ **Incenses are running**",
    "ended": "✅ **Round ended**",
}


def build_board_embed(session: dict) -> discord.Embed:
    """Board layout:

        title
        Org: @organizer
        Org reserve: Pikachu | Eevee
        <blank line>
        Rare 200k
        Reserver: @buyer
        Reserve: Pikachu | Eevee
        Channels bought: 0/15
        ...
        Remaining Slots: ...   (or  Status: All spots claimed)
    """
    picked = session.get("picked") or {}
    org = session["organizer_id"]
    org_res = picked.get(str(org), [])
    head = (f"**Org:** <@{org}>\n"
            f"**Org reserve:** {' | '.join(pretty(v) for v in org_res) if org_res else '—'}\n"
            "\u200b")                      # the extra blank line that separates the free (organizer) reserves from the slots
    embed = discord.Embed(title=session.get('title') or DEFAULT_BOARD_TITLE, description=head,
                          color=DARK_BLUE)

    by_tier: dict[str, list] = {}
    for slot in session["slots"]:
        by_tier.setdefault(slot["tier_id"], []).append(slot)

    def fill(level: int):
        """2 = full, 1 = no Reserve lines, 0 = one compact line per slot (only when the board would be too long)."""
        embed.clear_fields()
        open_tiers, shown = [], set()
        for t in session["tiers"]:
            slots = by_tier.get(t["id"], [])
            free = [x for x in slots if not x.get("user_id")]
            if free:
                open_tiers.append(f"{t['name']} ({len(free)})" if len(slots) > 1 else t["name"])
            seats = tier_seats(t)
            blocks = []
            for x in slots:
                uid = x.get("user_id")
                dot = GREEN_DOT if uid else RED_DOT          # green = taken, red = not taken
                if level == 0:
                    row = f"{dot} {f'<@{uid}>' if uid else '—'}" + ("" if seats else f" · {slot_done(x)}/{slot_total(x)}")
                    blocks.append(row)
                    continue
                lines = [f"{dot} **Reserver:** {f'<@{uid}>' if uid else '—'}"]
                if level >= 2:
                    if uid and uid in shown:
                        lines.append("**Reserve:** same as above")
                    else:
                        names = picked.get(str(uid), []) if uid else []
                        lines.append(f"**Reserve:** {' | '.join(pretty(v) for v in names) if names else '—'}")
                if uid:
                    shown.add(uid)
                if not seats:                # reserve-only seats have no channels to buy
                    lines.append(f"**Channels bought:** {slot_done(x)}/{slot_total(x)}")
                blocks.append("\n".join(lines))
            sep = "\n" if level == 0 else "\n\u200b\n\u200b\n"          # two empty lines between slots
            parts, cur = [], ""
            for b in blocks:
                if cur and len(cur) + len(sep) + len(b) > 1000:
                    parts.append(cur)
                    cur = ""
                cur += (sep if cur else "") + b
            if cur:
                parts.append(cur)
            parts = parts or ["—"]
            if level >= 1:
                parts[-1] += "\n\u200b"             # one blank line between this tier and the next one
            for i, part in enumerate(parts):
                embed.add_field(name=f"{t['name']} {tier_price(t)}" if i == 0 else "\u200b", value=part, inline=False)
        if open_tiers:
            embed.add_field(name="Remaining Slots", value=", ".join(open_tiers)[:1024], inline=False)
        else:
            embed.add_field(name="Status", value="All spots claimed", inline=False)

    for level in (2, 1, 0):          # a message holds 6000 characters / 25 fields
        fill(level)
        if embed_size(embed) <= 5500 and len(embed.fields) <= 25:
            break
    return embed


class ClaimButton(discord.ui.Button):
    """One per tier, labelled with the tier name only. Greys out while every slot of the tier is taken."""

    def __init__(self, tier: dict, row: int, full: bool = False):
        super().__init__(label=tier["name"][:80], style=discord.ButtonStyle.secondary if full else discord.ButtonStyle.success,
                         emoji="🎟️", custom_id=f"mass:claim:{tier['id']}", row=row, disabled=full)
        self.tier_id = tier["id"]

    async def callback(self, interaction: discord.Interaction):
        await interaction.client.get_cog("MassIncense").claim(interaction, self.tier_id)


class ReleaseButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Leave Slot", style=discord.ButtonStyle.danger, emoji="🚪", custom_id="mass:release", row=4)

    async def callback(self, interaction: discord.Interaction):
        await interaction.client.get_cog("MassIncense").release_prompt(interaction)


class BoardView(discord.ui.View):
    """Persistent: rebuilt from the round's saved tiers after a restart (see MassIncense.cog_load)."""

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        await report_error(interaction, error)

    def __init__(self, session: dict):
        super().__init__(timeout=None)
        for i, tier in enumerate(session["tiers"][:MAX_TIERS]):
            has_free = any(x["tier_id"] == tier["id"] and not x.get("user_id") for x in session["slots"])
            self.add_item(ClaimButton(tier, i // 5, full=not has_free))
        self.add_item(ReleaseButton())
        for item in self.children:      # free slots stay claimable during the grace time; leaving closes once every paid slot is taken
            if isinstance(item, ClaimButton):
                item.disabled = item.disabled or session["state"] not in ("open", "grace")
            else:
                item.disabled = session["state"] != "open"


class ReleaseView(discord.ui.View):
    """Ephemeral "which slot do you want to leave?" (a confirm button when there is only one)."""

    def __init__(self, cog: "MassIncense", session: dict, user: discord.Member):
        super().__init__(timeout=120.0)
        self.cog = cog
        leavable = [y for y in user_slots(session, user.id) if not slot_done(y)][:25]
        self.single = leavable[0] if len(leavable) == 1 else None
        if self.single is not None:
            btn = discord.ui.Button(label=f"Yes, leave {slot_label(session, self.single)}"[:80], style=discord.ButtonStyle.danger, emoji="🚪")
            btn.callback = self.confirm
            self.add_item(btn)
            return
        options = [discord.SelectOption(label=slot_label(session, x)[:100], value=x["sid"],
                                        description=(f"{plural(slot_total(x), 'channel')}" if x.get("channels") else "Reserve-only seat"))
                   for x in leavable]
        sel = discord.ui.Select(placeholder="Slot to leave...", options=options)
        sel.callback = self.picked
        self.add_item(sel)

    async def _leave(self, interaction: discord.Interaction, sid: str):
        await interaction.response.defer()
        text = await self.cog.release(interaction.guild, interaction.user, sid)
        await interaction.edit_original_response(content=text, embed=None, view=None)

    async def confirm(self, interaction: discord.Interaction):
        await self._leave(interaction, self.single["sid"])

    async def picked(self, interaction: discord.Interaction):
        await self._leave(interaction, interaction.data["values"][0])


# ------------------ ?mass setup DASHBOARD ------------------ #
PRESETS = {"rare": "Rare", "regional": "Regional", "gmax": "Gmax", "paradox": "Paradox", "eevos": "Eevos"}
CHANNEL_KEYS = (("reserves_channel_id", "Reserves channel"), ("announce_channel_id", "Announcements"))


def config_problems(guild: discord.Guild, cfg: dict) -> list[str]:
    """Everything that stops `?mass post` from working (empty list = ready)."""
    out = []
    for key, label in CHANNEL_KEYS:
        if guild.get_channel(cfg.get(key) or 0) is None:
            out.append(f"Set the **{label}** channel → 📺 Channels")
    if guild.get_role(cfg.get("buyers_role_id") or 0) is None:
        out.append("Set the **Current buyers** role → 🏷️ Roles")
    if not cfg["tiers"]:
        out.append("Add a **tier** → pick one in ⚡ *Add a tier*")
    for t in cfg["tiers"]:
        if tier_seats(t):
            continue
        groups = build_groups(guild, t.get("channels", []))
        if not groups:
            out.append(f"**{t['name']}** has no category yet → open it and pick the category")
        elif any(not g["channels"] for g in groups):
            out.append(f"**{t['name']}**: a chosen category has no text channels")
    return out


def tier_summary(guild: discord.Guild, t: dict, n: int) -> str:
    seats = tier_seats(t)
    if seats:
        where = f"🎟️ {plural(seats, 'reserve-only seat')}"
    else:
        groups = build_groups(guild, t.get("channels", []))
        if not groups:
            where = "📁 ⚠️ no category yet"
        else:
            where = "📁 " + ", ".join(f"{g['name']} ({plural(len(g['channels']), 'channel')})" for g in groups[:4]) + ("…" if len(groups) > 4 else "")
    return (f"`{n}.` **{t['name']}** — {tier_price(t)}\n　{where}\n　📌 {tier_reserve_text(t)}"
            + (f" · 🔒 {role_text(t)}" if t.get("role_id") else "")
            + (f" · 📣 <@&{t['buyer_role_id']}>" if t.get("buyer_role_id") else ""))


TOGGLES = (            # (config key, button label, emoji, default, what it does)
    ("auto_pause", "Auto Pause", "⏸️", True, "pauses a channel the moment its incense is bought"),
    ("buy_reminders", "Buy Reminders", "🔔", True, "re-pings buyers who aren't done buying"),
    ("ping_start", "Ping at Start", "📣", True, "pings the incense buyers role (and each tier's buyer role) when a round is posted"),
    ("ping_announce", "Ping at Announcement", "📢", True, "pings the mass incense role with the reserve announcement"),
    ("auto_resume", "Auto Resume", "▶️", False, "resumes the incenses by themselves after the announcement (off = `?mass resume`)"),
    ("remove_role_on_end", "Remove Buyer Role", "🏷️", True, "takes the current buyers role away when the round ends"),
    ("clear_reserves_on_end", "Clear Reserves", "🧹", False, "deletes the buyers' reserves when the round ends (off = staff clear them by hand)"),
)


def toggle_on(cfg: dict, key: str) -> bool:
    return bool(cfg.get(key, DEFAULT_CFG[key]))


def fmt_channel(guild: discord.Guild, cfg: dict, key: str, optional: bool = False, none_text: str | None = None) -> str:
    cid = cfg.get(key)
    if cid and guild.get_channel(cid):
        return f"<#{cid}>"
    if optional:
        return none_text or "`None` *(optional)*"
    return "`None` ⚠️"


def fmt_role(guild: discord.Guild, cfg: dict, key: str, optional: bool = False) -> str:
    rid = cfg.get(key)
    if rid and guild.get_role(rid):
        return f"<@&{rid}>"
    return "`None` *(optional)*" if optional else "`None` ⚠️"


def rules_lines(cfg: dict) -> list[str]:
    return [ui.line("Max slots per member", f"`{cfg['max_slots_per_user']}`"),
            ui.line("Organizer reserves", f"`{cfg['organizer_reserves']}`"),
            ui.line("Free slots extra time", f"`{cfg['free_grace_minutes']} min`"),
            ui.line("Buy reminder", f"`{cfg['reminder_minutes']} min`"),
            ui.line("Auto-resume delay", f"`{cfg['resume_delay_seconds']}s`"),
            ui.line("Incense length", f"`{cfg['duration_minutes']} min`"),
            ui.line("Delete ended data after", f"`{cfg['keep_hours']}h`")]


def automation_rows(cfg: dict) -> list[str]:
    """One block per switch, with what it does (used by the Automation page and the wizard)."""
    rows = []
    for key, label, emoji, _, desc in TOGGLES:
        on = toggle_on(cfg, key)
        rows.append(f"{emoji} **{label}** — {'`ON`' if on else '`OFF`'}\n　*{desc[0].upper() + desc[1:]}.*")
    return rows


def build_automation_embed(cfg: dict) -> discord.Embed:
    return ui.embed("🤖 Mass Incense Automation", ui.section("Switches", *automation_rows(cfg)), ui.section("⏸️ Pause / Resume channels", *pause_lists_lines(cfg)),
                    footer="Click a button to switch it · saves instantly · delays are set under ⏱️ Timers")


def build_config_embed(guild: discord.Guild, cfg: dict) -> discord.Embed:
    problems = config_problems(guild, cfg)
    if problems:
        status = "⚠️ **Not ready yet** — still to do (`?mass setup` walks you through it):\n" + "\n".join(f"　• {p}" for p in problems)
    else:
        status = "✅ **Ready!** Start a round with `?mass post #channel [title]`"
    tips = []
    if not guild.get_role(cfg.get("incense_buyers_role_id") or 0):
        tips.append("💡 No **Incense buyers** role set: nobody is pinged when a round starts or when buyers are needed.")
    if not guild.get_role(cfg.get("ping_role_id") or 0):
        tips.append("💡 No **Mass incense** role set: nobody is pinged when the reserves are announced.")

    channels = ui.section("📺 Channels",
                          ui.line("Reserves", fmt_channel(guild, cfg, "reserves_channel_id")),
                          ui.line("Announcements", fmt_channel(guild, cfg, "announce_channel_id")),
                          ui.line("Default slot board", fmt_channel(guild, cfg, "board_channel_id", True,
                                                                    "`None` *(optional — `?mass post #channel` picks it each time)*")),
                          ui.line("Guide", fmt_channel(guild, cfg, "guide_channel_id", True)),
                          ui.line("Buyers' reserves list", fmt_channel(guild, cfg, "live_channel_id", True)))
    roles = ui.section("🏷️ Roles",
                       ui.line("Incense buyers", fmt_role(guild, cfg, "incense_buyers_role_id", True) + " *(people who buy incenses: pinged at round start / when buyers are needed)*"),
                       ui.line("Current buyer", fmt_role(guild, cfg, "buyers_role_id") + " *(given on claiming a slot: can add reserves)*"),
                       ui.line("Mass incense", fmt_role(guild, cfg, "ping_role_id", True) + " *(pinged when the reserves are announced)*"))
    rules = ui.section("⚙️ Rules & Timers", *rules_lines(cfg))
    custom = lambda key: "`custom`" if cfg.get(key) != DEFAULT_CFG[key] else "`default`"
    msgs = ui.section("✉️ Messages", ui.line("Board title", f"`{cfg['board_title']}`"), ui.line("Announcement", custom("announce_text")),
                      ui.line("Guide message", custom("guide_text")))
    auto = ui.section("🤖 Automation", *(ui.line(label, "`ON`" if toggle_on(cfg, key) else "`OFF`") for key, label, *_ in TOGGLES))
    pauses = ui.section("⏸️ Pause / Resume channels", *pause_lists_lines(cfg))
    rows = [tier_summary(guild, t, i) for i, t in enumerate(cfg["tiers"], 1)]
    tiers = ui.section(f"🎟️ Tiers ({len(cfg['tiers'])}/{MAX_TIERS})",
                       *(rows or ["*None yet. A tier = a price + the category members buy + the reserves it gives.*"]))
    return ui.embed("🌸 Mass Incense Setup", status + ("\n" + "\n".join(tips) if tips else ""), channels, roles, rules, msgs, auto, pauses, tiers,
                    footer="Everything saves instantly · ?mass setup = guided setup · ?mass shows the live round")


def guess_category(guild: discord.Guild, name: str, taken: set[int]) -> int | None:
    """A category whose name contains the tier name (e.g. tier "Rare" -> category "Rare Incense"), if exactly one fits."""
    n = re.sub(r"[^a-z0-9]", "", name.lower())
    if not n:
        return None
    hits = [c for c in guild.categories if c.text_channels and c.id not in taken and n in re.sub(r"[^a-z0-9]", "", c.name.lower())]
    return hits[0].id if len(hits) == 1 else None


def _defaults(ids, guild, kind):
    out = []
    for i in ids[:25]:
        ch = guild.get_channel(i)
        if isinstance(ch, kind):
            out.append(discord.Object(id=i, type=kind))
    return out


class OwnerView(discord.ui.View):
    """Shared base: only the person who opened the menu can use it, and it greys out on timeout."""
    message: discord.Message | None = None

    def __init__(self, author_id: int):
        super().__init__(timeout=600.0)
        self.author_id = author_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ This menu is not for you!", ephemeral=True)
            return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        await report_error(interaction, error)

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


async def go_main(interaction: discord.Interaction, author_id: int, cfg: dict, cog: "MassIncense", message, home: str = "main"):
    """Back to where the sub-menu was opened from: the dashboard ("main") or a step of the wizard ("wizard:3")."""
    if home.startswith("wizard:"):
        step = int(home.split(":")[1])
        view = WizardView(author_id, cfg, cog, message, interaction.guild, step)
        view.message = message
        return await interaction.response.edit_message(embed=build_wizard_embed(interaction.guild, cfg, step), view=view)
    view = ConfigView(author_id, cfg, cog, message, interaction.guild)
    view.message = message
    await interaction.response.edit_message(embed=build_config_embed(interaction.guild, cfg), view=view)


class RulesModal(discord.ui.Modal, title="Mass Incense Rules"):
    def __init__(self, view: "ConfigView"):
        super().__init__(timeout=600.0)
        self.v = view
        c = view.cfg
        self.slots = discord.ui.TextInput(label="Max number of slots a member can take (1-10)", default=str(c["max_slots_per_user"]), max_length=2)
        self.org = discord.ui.TextInput(label="Organizer free reserves (0-20)", default=str(c["organizer_reserves"]), max_length=2)
        self.grace = discord.ui.TextInput(label="Free slots extra time, minutes (0-120)", default=str(c["free_grace_minutes"]), max_length=3,
                                          placeholder="0 = close as soon as every paid slot is taken")
        for item in (self.slots, self.org, self.grace):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            vals = [int(x.value) for x in (self.slots, self.org, self.grace)]
            if not (1 <= vals[0] <= 10 and 0 <= vals[1] <= 20 and 0 <= vals[2] <= 120):
                raise ValueError
        except ValueError:
            return await interaction.response.send_message("❌ Check the numbers and their allowed ranges.", ephemeral=True)
        updates = dict(zip(("max_slots_per_user", "organizer_reserves", "free_grace_minutes"), vals))
        await save_cfg(interaction.guild_id, updates)
        self.v.cfg.update(updates)
        await go_main(interaction, self.v.author_id, self.v.cfg, self.v.cog, self.v.message, self.v.home)


class TimersModal(discord.ui.Modal, title="Mass Incense Timers"):
    def __init__(self, view: "ConfigView"):
        super().__init__(timeout=600.0)
        self.v = view
        c = view.cfg
        self.remind = discord.ui.TextInput(label="Buy reminder, minutes (1-60)", default=str(c["reminder_minutes"]), max_length=2)
        self.delay = discord.ui.TextInput(label="Auto-resume delay, seconds (0-600)", default=str(c["resume_delay_seconds"]), max_length=3)
        self.duration = discord.ui.TextInput(label="Incense length, minutes (1-240)", default=str(c["duration_minutes"]), max_length=3)
        self.keep = discord.ui.TextInput(
            label=f"Delete ended data after, hours ({MIN_KEEP_HOURS}-{MAX_KEEP_HOURS})",
            default=str(c["keep_hours"]),
            max_length=2,
        )
        for item in (self.remind, self.delay, self.duration, self.keep):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            vals = [int(x.value) for x in (self.remind, self.delay, self.duration, self.keep)]
            if not (1 <= vals[0] <= 60 and 0 <= vals[1] <= 600 and 1 <= vals[2] <= 240 and MIN_KEEP_HOURS <= vals[3] <= MAX_KEEP_HOURS):
                raise ValueError
        except ValueError:
            return await interaction.response.send_message("❌ Check the numbers and their allowed ranges.", ephemeral=True)
        updates = dict(zip(("reminder_minutes", "resume_delay_seconds", "duration_minutes", "keep_hours"), vals))
        await save_cfg(interaction.guild_id, updates)
        self.v.cfg.update(updates)
        await go_main(interaction, self.v.author_id, self.v.cfg, self.v.cog, self.v.message, self.v.home)


class TierModal(discord.ui.Modal, title="Tier"):
    def __init__(self, view: "ConfigView", tier: dict | None, preset: str | None = None):
        super().__init__(timeout=600.0)
        self.v, self.tier = view, tier
        name = tier["name"] if tier else (PRESETS.get(preset) if preset else None)
        auto = ", ".join(tier["auto"]) if tier and tier["auto"] else (preset or "none")
        self.name = discord.ui.TextInput(label="Name (this is the button text)", default=name, max_length=40, placeholder="Rare")
        self.price = discord.ui.TextInput(label="Price (free, 150000, 150k, 1.5m)", default=(tier.get("price_text") or short_price(tier["price"])) if tier else "0", max_length=14)
        self.extra = discord.ui.TextInput(label="Extra reserves the buyer gets (0-20)", default=str(tier["extra"]) if tier else "0", max_length=2)
        self.auto = discord.ui.TextInput(
            label="Automatic reserves", style=discord.TextStyle.paragraph, required=False, max_length=400, default=auto,
            placeholder="none / rare / regional / gmax / paradox / eevos / pokémon names, comma separated")
        self.seats = discord.ui.TextInput(label="Reserve-only seats (0 = buys a category)", default=str(tier.get("seats", 0)) if tier else "0",
                                          max_length=3, required=False, placeholder="only for a tier that gives reserves but no channels")
        for item in (self.name, self.price, self.extra, self.auto, self.seats):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        price = parse_price(self.price.value)
        try:
            extra = int(self.extra.value)
        except ValueError:
            extra = -1
        try:
            seats = int((self.seats.value or "0").strip())
        except ValueError:
            seats = -1
        if price is None or not 0 <= extra <= 20 or not 0 <= seats <= MAX_SLOTS:
            return await interaction.response.send_message(
                f"❌ Price must be a number (or `free`), extra reserves 0-20 and reserve-only seats 0-{MAX_SLOTS}.", ephemeral=True)

        tokens = [norm_token(x) for x in re.split(r"[,\n]", self.auto.value) if x.strip()]
        tokens = [t for t in dict.fromkeys(tokens) if t not in ("none", "no", "-")]
        cog = interaction.client.get_cog("MassIncense")
        bad = [t for t in tokens if t not in CATEGORIES and not cog.resolve_names([t])[0]] if interaction.client.get_cog("Pings") else []
        if bad:
            return await interaction.response.send_message(
                f"❌ I don't know: {', '.join(f'`{b}`' for b in bad)}\nUse `none`, `rare`, `regional`, `gmax`, `paradox`, `eevos` or a Pokémon name.", ephemeral=True)

        data = {"name": self.name.value.strip(), "price": price, "price_text": self.price.value.strip(), "extra": extra, "auto": tokens, "seats": seats}
        cfg, guild = self.v.cfg, interaction.guild
        if self.tier:
            self.tier.update(data)
            tier = self.tier
        else:
            if len(cfg["tiers"]) >= MAX_TIERS:
                return await interaction.response.send_message(f"❌ A board holds at most {MAX_TIERS} tiers.", ephemeral=True)
            tier = {"id": uuid.uuid4().hex[:8], "channels": [], "role_id": None, "buyer_role_id": None, **data}
            if not seats:        # try to pick the category by its name ("Rare" -> "Rare Incense")
                taken = {c for t in cfg["tiers"] for g in build_groups(guild, t["channels"]) for c in (g["key"],)}
                guess = guess_category(guild, tier["name"], taken)
                if guess:
                    tier["channels"] = [guess]
            cfg["tiers"].append(tier)
        await save_cfg(interaction.guild_id, {"tiers": cfg["tiers"]})
        view = TierView(self.v.author_id, cfg, tier, self.v.cog, self.v.message, guild, home=self.v.home)
        view.message = self.v.message
        await interaction.response.edit_message(embed=build_tier_embed(guild, tier), view=view)


def build_tier_embed(guild: discord.Guild, tier: dict) -> discord.Embed:
    groups = build_groups(guild, tier.get("channels", []))
    details = ui.section("Details", ui.line("Price", tier_price(tier)), ui.line("Extra reserves", f"`{tier['extra']}` per slot"),
                         ui.line("Automatic reserves", ", ".join(CATEGORIES.get(t, t.title()) for t in tier["auto"]) or "`none`"),
                         ui.line("Required role", role_text(tier) + (" *(only they can claim it)*" if tier.get("role_id") else "")),
                         ui.line("Buyer role", f"<@&{tier['buyer_role_id']}> *(pinged while this tier is unbought)*" if tier.get("buyer_role_id") else "`none` *(set one, e.g. Rare Buyer, to ping the people who usually buy this tier)*"))
    if tier_seats(tier):
        slots = ui.section("Slots", ui.line("Reserve-only seats", f"**{tier_seats(tier)}**"),
                           "*No channels to buy and no incense: members only get the reserves. The category picker is ignored.*")
    else:
        rows = [f"📁 **{g['name']}** — {plural(len(g['channels']), 'channel')}\n　" + (" ".join(f"<#{c}>" for c in g["channels"][:15]) or "⚠️ no text channels")
                + ("…" if len(g["channels"]) > 15 else "") for g in groups]
        slots = ui.section("Category bought with this tier",
                           *(rows or ["`None` ⚠️ — pick a category below"]),
                           "*Whoever presses this tier's button has to buy an incense in **every** channel of its category. "
                           "Pick more than one category to offer several slots.*")
    return ui.embed(f"🎟️ Tier — {tier['name']}", details, slots, footer="Changes save instantly")


def make_tier_role_select(view, key: str, placeholder: str, row: int, pingable: bool = False) -> discord.ui.RoleSelect:
    """A role dropdown for one field of a tier (`role_id` = needed to claim, `buyer_role_id` = pinged while unbought)."""
    kwargs = dict(placeholder=placeholder, min_values=0, max_values=1, row=row)
    rid = view.tier.get(key)
    try:
        sel = discord.ui.RoleSelect(default_values=[discord.Object(id=rid, type=discord.Role)], **kwargs) if rid else discord.ui.RoleSelect(**kwargs)
    except (TypeError, ValueError):
        sel = discord.ui.RoleSelect(**kwargs)

    async def cb(interaction: discord.Interaction):
        values = interaction.data.get("values") or []
        role = interaction.guild.get_role(int(values[0])) if values else None
        if values and (role is None or role.is_default()):
            return await interaction.response.send_message("❌ Pick a real role (not @everyone).", ephemeral=True)
        view.tier[key] = role.id if role else None
        await save_cfg(interaction.guild_id, {"tiers": view.cfg["tiers"]})
        await view._redraw(interaction)
        if pingable and role and not role.mentionable and not interaction.guild.me.guild_permissions.mention_everyone:
            await interaction.followup.send(f"⚠️ {role.mention} isn't mentionable and I don't have **Mention Everyone**, so it won't ping. "
                                            "Make the role mentionable (or give me that permission).",
                                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    sel.callback = cb
    return sel


class TierView(OwnerView):
    def __init__(self, author_id: int, cfg: dict, tier: dict, cog: "MassIncense", message, guild: discord.Guild, home: str = "main"):
        super().__init__(author_id)
        self.cfg, self.tier, self.cog, self.message, self.home = cfg, tier, cog, message, home
        self._confirm = False
        kwargs = dict(channel_types=[discord.ChannelType.category], min_values=0, max_values=25, row=0,
                      placeholder="📁 Category members buy with this tier...")
        defaults = _defaults(tier.get("channels", []), guild, discord.CategoryChannel)
        try:
            sel = discord.ui.ChannelSelect(default_values=defaults, **kwargs) if defaults else discord.ui.ChannelSelect(**kwargs)
        except (TypeError, ValueError):
            sel = discord.ui.ChannelSelect(**kwargs)
        sel.callback = self.channels_cb
        self.add_item(sel)

        self.add_item(make_tier_role_select(self, "role_id", "🔒 Role needed to claim this tier (clear = everyone)", 1))
        self.add_item(make_tier_role_select(self, "buyer_role_id", "📣 Buyer role: pinged while this tier is unbought (clear = none)", 2, True))

    async def _redraw(self, interaction: discord.Interaction):
        view = TierView(self.author_id, self.cfg, self.tier, self.cog, self.message, interaction.guild, home=self.home)
        view.message = self.message
        await interaction.response.edit_message(embed=build_tier_embed(interaction.guild, self.tier), view=view)

    async def channels_cb(self, interaction: discord.Interaction):
        ids = [int(v) for v in interaction.data.get("values", [])]
        mine = {c for g in build_groups(interaction.guild, ids) for c in g["channels"]}
        for other in self.cfg["tiers"]:
            if other["id"] != self.tier["id"]:
                clash = mine & tier_channel_ids(interaction.guild, other)
                if clash:
                    return await interaction.response.send_message(
                        f"❌ {', '.join(f'<#{c}>' for c in list(clash)[:5])} already belong to the tier **{other['name']}**.", ephemeral=True)
        self.tier["channels"] = ids
        await save_cfg(interaction.guild_id, {"tiers": self.cfg["tiers"]})
        await self._redraw(interaction)

    @discord.ui.button(label="Edit Details", style=discord.ButtonStyle.primary, emoji="✏️", row=3)
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TierModal(self, self.tier))

    @discord.ui.button(label="Delete Tier", style=discord.ButtonStyle.danger, emoji="🗑️", row=3)
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._confirm:          # first press arms it, second press deletes
            self._confirm = True
            button.label = "Press again to delete"
            return await interaction.response.edit_message(view=self)
        self.cfg["tiers"] = [t for t in self.cfg["tiers"] if t["id"] != self.tier["id"]]
        await save_cfg(interaction.guild_id, {"tiers": self.cfg["tiers"]})
        await go_main(interaction, self.author_id, self.cfg, self.cog, self.message, self.home)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, emoji="⬅️", row=3)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await go_main(interaction, self.author_id, self.cfg, self.cog, self.message, self.home)


def make_channel_select(view, key: str, text: str, row: int) -> discord.ui.ChannelSelect:
    """A one-channel dropdown that saves into the config. `view` needs .cfg and an async .redraw(interaction)."""
    kwargs = dict(channel_types=[discord.ChannelType.text, discord.ChannelType.news], min_values=0, max_values=1, row=row,
                  placeholder=f"{text} — clear to unset")
    cid = view.cfg.get(key)
    try:
        sel = discord.ui.ChannelSelect(default_values=[discord.Object(id=cid, type=discord.TextChannel)], **kwargs) if cid else discord.ui.ChannelSelect(**kwargs)
    except (TypeError, ValueError):
        sel = discord.ui.ChannelSelect(**kwargs)

    async def cb(interaction: discord.Interaction):
        values = interaction.data.get("values") or []
        value = int(values[0]) if values else None
        if value:
            ch = interaction.guild.get_channel(value)
            perms = ch.permissions_for(interaction.guild.me) if ch else None
            if perms is None or not (perms.send_messages and perms.embed_links):
                return await interaction.response.send_message("❌ I need **Send Messages** and **Embed Links** in that channel.", ephemeral=True)
        await save_cfg(interaction.guild_id, {key: value})
        view.cfg[key] = value
        await view.redraw(interaction)

    sel.callback = cb
    return sel


def make_role_select(view, key: str, text: str, row: int, buyers: bool) -> discord.ui.RoleSelect:
    """A one-role dropdown that saves into the config. `buyers` = the current buyers role (has to be one I can hand out)."""
    kwargs = dict(placeholder=f"{text} — clear to unset", min_values=0, max_values=1, row=row)
    rid = view.cfg.get(key)
    try:
        sel = discord.ui.RoleSelect(default_values=[discord.Object(id=rid, type=discord.Role)], **kwargs) if rid else discord.ui.RoleSelect(**kwargs)
    except (TypeError, ValueError):
        sel = discord.ui.RoleSelect(**kwargs)

    async def cb(interaction: discord.Interaction):
        values = interaction.data.get("values") or []
        warn = None
        if values:
            role = interaction.guild.get_role(int(values[0]))
            if role is None or role.is_default():
                return await interaction.response.send_message("❌ Pick a real role (not @everyone).", ephemeral=True)
            if buyers and (role.managed or role >= interaction.guild.me.top_role):
                return await interaction.response.send_message("❌ Pick a normal role that is **below my top role**, so I can give it to buyers.", ephemeral=True)
            if not buyers and not role.mentionable and not interaction.guild.me.guild_permissions.mention_everyone:
                warn = f"⚠️ {role.mention} isn't mentionable and I don't have **Mention Everyone**, so it won't ping. Make the role mentionable (or give me that permission)."
            value = role.id
        else:
            value = None
        await save_cfg(interaction.guild_id, {key: value})
        view.cfg[key] = value
        await view.redraw(interaction)
        if warn:
            await interaction.followup.send(warn, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    sel.callback = cb
    return sel


def add_toggle_buttons(view, row: int = 0):
    """One ON/OFF button per switch (3 per row). `view` needs .cfg and an async .redraw(interaction)."""
    for i, (key, label, emoji, default, _) in enumerate(TOGGLES):
        on = toggle_on(view.cfg, key)
        btn = discord.ui.Button(label=f"{label}: {'ON' if on else 'OFF'}", emoji=emoji, row=row + i // 3,
                                style=discord.ButtonStyle.success if on else discord.ButtonStyle.secondary)

        async def cb(interaction: discord.Interaction, key=key):
            value = not toggle_on(view.cfg, key)
            await save_cfg(interaction.guild_id, {key: value})
            view.cfg[key] = value
            await view.redraw(interaction)

        btn.callback = cb
        view.add_item(btn)


def fmt_id_list(ids: list[int]) -> str:
    return " ".join(f"<#{i}>" for i in ids[:25]) if ids else "`none`"


def pause_lists_lines(cfg: dict) -> list[str]:
    return [ui.line("Whitelist", fmt_id_list(cfg["pause_whitelist"])),
            "　*Extra channels whose Pokétwo permission is changed too when you pause / resume.*",
            ui.line("Blacklist", fmt_id_list(cfg["pause_blacklist"])),
            "　*Round channels that are never paused (Pokétwo keeps its access there).*"]


def build_pause_lists_embed(cfg: dict) -> discord.Embed:
    return ui.embed("⏸️ Pause / Resume channels", ui.section("Channel lists", *pause_lists_lines(cfg)),
                    footer="Pick channels with the dropdowns · clear a dropdown to empty its list · saves instantly")


def make_channel_list_select(view, key: str, text: str, row: int) -> discord.ui.ChannelSelect:
    kwargs = dict(channel_types=[discord.ChannelType.text, discord.ChannelType.news], min_values=0, max_values=25, row=row, placeholder=text)
    ids = view.cfg.get(key) or []
    try:
        sel = discord.ui.ChannelSelect(default_values=[discord.Object(id=i, type=discord.TextChannel) for i in ids[:25]], **kwargs) if ids else discord.ui.ChannelSelect(**kwargs)
    except (TypeError, ValueError):
        sel = discord.ui.ChannelSelect(**kwargs)

    async def cb(interaction: discord.Interaction):
        values = [int(v) for v in (interaction.data.get("values") or [])]
        await save_cfg(interaction.guild_id, {key: values})
        view.cfg[key] = values
        await view.redraw(interaction)

    sel.callback = cb
    return sel


class PauseListsView(OwnerView):
    """Whitelist / blacklist of the channels whose Pokétwo permission changes on pause / resume."""

    def __init__(self, author_id: int, cfg: dict, cog: "MassIncense", message, home: str = "main"):
        super().__init__(author_id)
        self.cfg, self.cog, self.message, self.home = cfg, cog, message, home
        self.add_item(make_channel_list_select(self, "pause_whitelist", "✅ Whitelist: extra channels to pause / resume", 0))
        self.add_item(make_channel_list_select(self, "pause_blacklist", "⛔ Blacklist: never pause these channels", 1))

    async def redraw(self, interaction: discord.Interaction):
        view = PauseListsView(self.author_id, self.cfg, self.cog, self.message, self.home)
        view.message = self.message
        await interaction.response.edit_message(embed=build_pause_lists_embed(self.cfg), view=view)

    @discord.ui.button(label="Done", style=discord.ButtonStyle.primary, emoji="✅", row=4)
    async def done(self, interaction: discord.Interaction, button: discord.ui.Button):
        await go_main(interaction, self.author_id, self.cfg, self.cog, self.message, self.home)


def add_lists_button(view, row: int = 3):
    b = discord.ui.Button(label="Pause/Resume Channels", emoji="⏸️", style=discord.ButtonStyle.primary, row=row)

    async def cb(interaction: discord.Interaction):
        v = PauseListsView(view.author_id, view.cfg, view.cog, view.message, getattr(view, "home", "main"))
        v.message = view.message
        await interaction.response.edit_message(embed=build_pause_lists_embed(view.cfg), view=v)

    b.callback = cb
    view.add_item(b)


def add_tier_selects(view):
    """Row 0: edit a tier, row 1: add a tier. `view` needs .cfg .author_id .cog .message .home."""
    cfg = view.cfg
    if cfg["tiers"]:
        options = [discord.SelectOption(label=f"{i}. {t['name']}"[:100], value=t["id"],
                                        description=f"{tier_price(t)} · {tier_reserve_text(t)}"[:100])
                   for i, t in enumerate(cfg["tiers"][:25], 1)]
        sel = discord.ui.Select(placeholder="✏️ Edit a tier (category, price, reserves, role)...", options=options, row=0)

        async def pick(interaction: discord.Interaction):
            tier = next((t for t in view.cfg["tiers"] if t["id"] == interaction.data["values"][0]), None)
            if tier is None:
                return await interaction.response.send_message("That tier no longer exists.", ephemeral=True)
            tv = TierView(view.author_id, view.cfg, tier, view.cog, view.message, interaction.guild, home=view.home)
            tv.message = view.message
            await interaction.response.edit_message(embed=build_tier_embed(interaction.guild, tier), view=tv)

        sel.callback = pick
        view.add_item(sel)
    have = {t["name"].lower() for t in cfg["tiers"]}
    presets = [discord.SelectOption(label=name, value=key, emoji="⚡", description=f"New tier with NFFA {CATEGORY_LABELS[key]}")
               for key, name in PRESETS.items() if name.lower() not in have]
    presets.append(discord.SelectOption(label="Custom tier", value="custom", emoji="➕", description="Any name / reserves you like"))
    add = discord.ui.Select(placeholder="⚡ Add a tier...", options=presets, row=1)

    async def add_cb(interaction: discord.Interaction):
        key = interaction.data["values"][0]
        await interaction.response.send_modal(TierModal(view, None, None if key == "custom" else key))

    add.callback = add_cb
    view.add_item(add)


class SetupView(OwnerView):
    """Channels. page "main" = reserves / announcements, page "extra" = default slot board, guide channel, buyers' reserves list."""
    PAGES = {
        "main": (("reserves_channel_id", "📌 Reserves channel"),
                 ("announce_channel_id", "📣 Announcement channel")),
        "extra": (("board_channel_id", "📋 Default slot board channel (optional)"),
                  ("guide_channel_id", "🧭 Guide channel (optional)"),
                  ("live_channel_id", "📜 Buyers' reserves list channel (optional)")),
    }

    def __init__(self, author_id: int, cfg: dict, guild: discord.Guild, cog: "MassIncense", message, page: str = "main"):
        super().__init__(author_id)
        self.cfg, self.cog, self.message, self.page = cfg, cog, message, page
        for row, (key, text) in enumerate(self.PAGES[page]):
            self.add_item(self._channel_select(key, text, row))
        if page == "main":
            more = discord.ui.Button(label="Optional channels", emoji="➡️", style=discord.ButtonStyle.secondary, row=3)
            more.callback = self.to_extra
            self.add_item(more)

    def _channel_select(self, key: str, text: str, row: int) -> discord.ui.ChannelSelect:
        return make_channel_select(self, key, text, row)

    async def redraw(self, interaction: discord.Interaction):
        await self._redraw(interaction)

    async def _redraw(self, interaction: discord.Interaction, page: str | None = None):
        view = SetupView(self.author_id, self.cfg, interaction.guild, self.cog, self.message, page or self.page)
        view.message = self.message
        await interaction.response.edit_message(embed=build_config_embed(interaction.guild, self.cfg), view=view)

    async def to_extra(self, interaction: discord.Interaction):
        await self._redraw(interaction, "extra")

    @discord.ui.button(label="Done", style=discord.ButtonStyle.primary, emoji="✅", row=4)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await go_main(interaction, self.author_id, self.cfg, self.cog, self.message)


class RolesView(OwnerView):
    """The current buyers role and the mass incense (ping) role."""

    def __init__(self, author_id: int, cfg: dict, cog: "MassIncense", message):
        super().__init__(author_id)
        self.cfg, self.cog, self.message = cfg, cog, message
        self.add_item(self._role_select("incense_buyers_role_id", "🛒 Incense buyers (pinged at start / when buyers are needed)", 0, False))
        self.add_item(self._role_select("buyers_role_id", "🏷️ Current buyer (given on claiming a slot)", 1, True))
        self.add_item(self._role_select("ping_role_id", "📣 Mass incense role (pinged at the announcement)", 2, False))

    def _role_select(self, key: str, text: str, row: int, buyers: bool) -> discord.ui.RoleSelect:
        return make_role_select(self, key, text, row, buyers)

    async def redraw(self, interaction: discord.Interaction):
        view = RolesView(self.author_id, self.cfg, self.cog, self.message)
        view.message = self.message
        await interaction.response.edit_message(embed=build_config_embed(interaction.guild, self.cfg), view=view)

    @discord.ui.button(label="Done", style=discord.ButtonStyle.primary, emoji="✅", row=4)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await go_main(interaction, self.author_id, self.cfg, self.cog, self.message)


def _box(text: str, limit: int = 300) -> str:
    text = (text or "").replace("```", "``\u200b`")
    return "```\n" + (text if len(text) <= limit else text[:limit] + "…") + "\n```"


def messages_sections(cfg: dict) -> list:
    return [
        ui.section("📋 Board title", ui.line("Default", f"`{cfg['board_title']}`"),
                   "*Used when `?mass post` has no title. Any text or emoji you like.*"),
        ui.section("📣 Reserve announcement", ui.line("Title", f"`{cfg['announce_title']}`"),
                   "**Message**", _box(cfg["announce_text"]),
                   "**Slot line** *(what `{slots}` repeats per buyer)*", _box(cfg["announce_slot"], 200)),
        ui.section("🧭 Guide message", "*Sent to a buyer in the guide channel when they claim a slot.*", _box(cfg["guide_text"])),
        ui.section("🔤 Variables  *(`{res pokes}` = the reserved Pokémon, `{res category}` = the reserved categories)*",
                   "**Announcement:** `{title}` `{org}` `{count}` `{incenses}` `{res category}` `{res pokes}` `{nffa}` `{reserved}` `{resume}` `{slots}`",
                   "**Slot line:** `{reserver}` `{slot}` `{category}` `{price}` `{res category}` `{res pokes}`",
                   "**Guide:** `{reserver}` `{slot}` `{category}` `{reserves}` `{limit}` `{reserves channel}`",
                   "*Anything else in braces stays exactly as typed. Leave a box empty to go back to its default.*"),
    ]


def build_messages_embed(cfg: dict) -> discord.Embed:
    return ui.embed("✉️ Mass Incense Messages", *messages_sections(cfg), footer="Changes save instantly")


async def _save_texts(view, interaction: discord.Interaction, values: dict):
    """Empty = back to the default. `view` needs .cfg and an async .redraw(interaction)."""
    updates = {}
    for key, text in values.items():
        text = (text or "").strip()
        updates[key] = text or None
        view.cfg[key] = text or DEFAULT_CFG[key]
    await save_cfg(interaction.guild_id, updates)
    await view.redraw(interaction)


class BoardTitleModal(discord.ui.Modal, title="Default board title"):
    def __init__(self, view):
        super().__init__(timeout=600.0)
        self.v = view
        self.value = discord.ui.TextInput(label="Title (empty = default)", default=view.cfg["board_title"], max_length=80, required=False)
        self.add_item(self.value)

    async def on_submit(self, interaction: discord.Interaction):
        await _save_texts(self.v, interaction, {"board_title": self.value.value})


class AnnounceModal(discord.ui.Modal, title="Reserve announcement"):
    def __init__(self, view):
        super().__init__(timeout=600.0)
        self.v = view
        c = view.cfg
        self.t = discord.ui.TextInput(label="Title", default=c["announce_title"], max_length=100, required=False)
        self.text = discord.ui.TextInput(label="Message", default=c["announce_text"], max_length=3000, required=False,
                                         style=discord.TextStyle.paragraph, placeholder="{title} {org} {res category} {res pokes} {nffa} {reserved} {slots} ...")
        self.slot = discord.ui.TextInput(label="Slot line (repeated for {slots})", default=c["announce_slot"], max_length=300, required=False,
                                         placeholder="{slot} {reserver} {category} {price} {res category} {res pokes}")
        for item in (self.t, self.text, self.slot):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        await _save_texts(self.v, interaction, {"announce_title": self.t.value, "announce_text": self.text.value, "announce_slot": self.slot.value})


class GuideModal(discord.ui.Modal, title="Guide message"):
    def __init__(self, view):
        super().__init__(timeout=600.0)
        self.v = view
        self.text = discord.ui.TextInput(label="Message", default=view.cfg["guide_text"], max_length=1800, required=False,
                                         style=discord.TextStyle.paragraph, placeholder="{reserver} {slot} {category} {reserves} {limit} {reserves channel}")
        self.add_item(self.text)

    async def on_submit(self, interaction: discord.Interaction):
        await _save_texts(self.v, interaction, {"guide_text": self.text.value})


async def send_preview(interaction: discord.Interaction, cfg: dict):
    """Shows (only to the person who pressed it) how the guide, claim, announcement, pause and resume messages look, with sample data."""
    guild, me = interaction.guild, interaction.user
    rid, gid = cfg.get("reserves_channel_id"), cfg.get("guide_channel_id")
    chan = lambda i, fallback: f"<#{i}>" if i and guild.get_channel(i) else fallback
    title = cfg["board_title"]
    slot_vals = add_aliases({"reserver": me.mention, "slot": "Rare", "category": "Rare Incense", "price": "160k",
                             "res_category": "Rares", "res_pokes": "Pikachu, Eevee"},
                            {"slot": ("tier",), "res_category": ("res_categories", "categories"), "res_pokes": ("pokes", "res_pokemon", "reserves")})
    guide_vals = {**slot_vals, "reserves": "Rares | Pikachu | Eevee", "limit": "2", "reserves_channel": chan(rid, "#reserves")}
    guide = with_warning(tidy(render(cfg["guide_text"], guide_vals)))[:4000]

    claim = "\n".join([f"✅ You have claimed **Rare**.", f"🧭 Head to {chan(gid, '#guide')} for the guide.",
                        f"📌 Go to {chan(rid, '#reserves')} to reserve your Pokémon."])

    n = 12
    values = {"title": title, "org": me.mention, "count": str(n), "incenses": plural(n, "incense"), "res_category": "Rares, Regionals",
              "res_pokes": "Pikachu, Eevee, Mew",
              "nffa": "## NFFA\n• **Rares**\n• **Regionals**", "reserved": "## Reserved\n🌸 Pikachu\n🔹 Eevee\n🌸 Mew",
              "resume": "⏳ The incenses resume when the organizer starts them.",
              "slots": render(cfg["announce_slot"], slot_vals)}
    add_aliases(values, {"res_category": ("res_categories", "categories"), "res_pokes": ("pokes", "res_pokemon", "reserves")})
    a_title = title if cfg["announce_title"] in (DEFAULT_ANNOUNCE_TITLE, *LEGACY_ANNOUNCE_TITLES) else render(cfg["announce_title"], values)
    announce = tidy(render(cfg["announce_text"], values))[:4000]

    pause = "⏸️ Pausing **4/12**  →  ⏸️ Paused **12 channels**. The paused time doesn't count — the incenses continue when the organizer resumes."
    resume = "▶️ Incense resuming **4/12**  →  ▶️ Resumed **12 incense channels**. Happy hunting! They end in 1 hour."

    previews = [("🧭 Guide message (guide channel)", guide, GuideCopyView()), ("✅ After claiming a slot (only the buyer sees it)", claim, None),
                (f"📣 Reserve announcement · title: {a_title}", announce, None), ("⏸️ Pause / ▶️ resume messages (edited live)", f"{pause}\n\n{resume}", None)]
    for i, (name, text, view) in enumerate(previews):
        embed = discord.Embed(title=f"👁️ Preview — {name}"[:256], description=text or "\u200b", color=DARK_BLUE)
        embed.set_footer(text="Sample data · nothing was sent to your channels")
        kwargs = {"embed": embed, "ephemeral": True, "allowed_mentions": discord.AllowedMentions.none()}
        if view is not None:
            kwargs["view"] = view
        if i == 0:
            await interaction.response.send_message(**kwargs)
        else:
            await interaction.followup.send(**kwargs)


def add_message_buttons(view, row: int = 0):
    """Board title / announcement / guide message / reset. `view` needs .cfg and an async .redraw(interaction)."""
    def button(label, emoji, style, callback):
        b = discord.ui.Button(label=label, emoji=emoji, style=style, row=row)
        b.callback = callback
        view.add_item(b)

    async def board(i): await i.response.send_modal(BoardTitleModal(view))
    async def announce(i): await i.response.send_modal(AnnounceModal(view))
    async def guide(i): await i.response.send_modal(GuideModal(view))

    async def reset(i):
        await _save_texts(view, i, {k: "" for k in ("board_title", "announce_title", "announce_text", "announce_slot", "guide_text")})

    button("Board title", "📋", discord.ButtonStyle.primary, board)
    button("Announcement", "📣", discord.ButtonStyle.primary, announce)
    button("Guide message", "🧭", discord.ButtonStyle.primary, guide)
    async def preview(i): await send_preview(i, view.cfg)

    button("Preview", "👁️", discord.ButtonStyle.success, preview)
    button("Reset all", "🔄", discord.ButtonStyle.secondary, reset)


class ConfigView(OwnerView):
    """Dashboard. Row 0: edit a tier · row 1: add a tier (presets) · row 2: channels / roles / rules / timers / automation."""
    home = "main"

    def __init__(self, author_id: int, cfg: dict, cog: "MassIncense", message=None, guild: discord.Guild | None = None):
        super().__init__(author_id)
        self.cfg, self.cog, self.message = cfg, cog, message
        add_tier_selects(self)
        add_lists_button(self, 3)

    @discord.ui.button(label="Channels", style=discord.ButtonStyle.primary, emoji="📺", row=2)
    async def setup(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = SetupView(self.author_id, self.cfg, interaction.guild, self.cog, self.message)
        view.message = self.message
        await interaction.response.edit_message(embed=build_config_embed(interaction.guild, self.cfg), view=view)

    @discord.ui.button(label="Roles", style=discord.ButtonStyle.primary, emoji="🏷️", row=2)
    async def roles(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = RolesView(self.author_id, self.cfg, self.cog, self.message)
        view.message = self.message
        await interaction.response.edit_message(embed=build_config_embed(interaction.guild, self.cfg), view=view)

    @discord.ui.button(label="Rules", style=discord.ButtonStyle.primary, emoji="⚙️", row=2)
    async def rules(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(RulesModal(self))

    @discord.ui.button(label="Timers", style=discord.ButtonStyle.primary, emoji="⏱️", row=2)
    async def timers(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TimersModal(self))

    @discord.ui.button(label="Automation", style=discord.ButtonStyle.primary, emoji="🤖", row=2)
    async def automation(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = AutomationView(self.author_id, self.cfg, self.cog, self.message)
        view.message = self.message
        await interaction.response.edit_message(embed=build_automation_embed(self.cfg), view=view)

    @discord.ui.button(label="Messages", style=discord.ButtonStyle.primary, emoji="✉️", row=3)
    async def messages(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = MessagesView(self.author_id, self.cfg, self.cog, self.message)
        view.message = self.message
        await interaction.response.edit_message(embed=build_messages_embed(self.cfg), view=view)


class AutomationView(OwnerView):
    """The ON/OFF switches (auto pause, reminders, pings, auto resume, role removal, clearing reserves)."""

    def __init__(self, author_id: int, cfg: dict, cog: "MassIncense", message):
        super().__init__(author_id)
        self.cfg, self.cog, self.message = cfg, cog, message
        add_toggle_buttons(self, 0)
        add_lists_button(self, 3)

    async def redraw(self, interaction: discord.Interaction):
        view = AutomationView(self.author_id, self.cfg, self.cog, self.message)
        view.message = self.message
        await interaction.response.edit_message(embed=build_automation_embed(self.cfg), view=view)

    @discord.ui.button(label="Done", style=discord.ButtonStyle.primary, emoji="✅", row=4)
    async def done(self, interaction: discord.Interaction, button: discord.ui.Button):
        await go_main(interaction, self.author_id, self.cfg, self.cog, self.message)


class MessagesView(OwnerView):
    """Board title, reserve announcement and guide message: every text can be customized."""

    def __init__(self, author_id: int, cfg: dict, cog: "MassIncense", message):
        super().__init__(author_id)
        self.cfg, self.cog, self.message = cfg, cog, message
        add_message_buttons(self, 0)

    async def redraw(self, interaction: discord.Interaction):
        view = MessagesView(self.author_id, self.cfg, self.cog, self.message)
        view.message = self.message
        await interaction.response.edit_message(embed=build_messages_embed(self.cfg), view=view)

    @discord.ui.button(label="Done", style=discord.ButtonStyle.primary, emoji="✅", row=4)
    async def done(self, interaction: discord.Interaction, button: discord.ui.Button):
        await go_main(interaction, self.author_id, self.cfg, self.cog, self.message)


# ------------------ ?mass setup: GUIDED SETUP (one step at a time) ------------------ #
WIZARD_STEPS = (          # (key, emoji, name)
    ("channels", "📺", "Channels"),
    ("optional", "🧭", "Optional channels"),
    ("roles", "🏷️", "Roles"),
    ("rules", "⚙️", "Rules & timers"),
    ("messages", "✉️", "Messages"),
    ("automation", "🤖", "Automation"),
    ("tiers", "🎟️", "Tiers"),
    ("review", "✅", "Review"),
)


def wizard_blockers(guild: discord.Guild, cfg: dict, step: int) -> list[str]:
    """What has to be done before the wizard lets you go to the next step."""
    key, out = WIZARD_STEPS[step][0], []
    if key == "channels":
        if guild.get_channel(cfg.get("reserves_channel_id") or 0) is None:
            out.append("pick the **reserves channel**")
        if guild.get_channel(cfg.get("announce_channel_id") or 0) is None:
            out.append("pick the **announcement channel**")
    elif key == "roles":
        if guild.get_role(cfg.get("buyers_role_id") or 0) is None:
            out.append("pick the **current buyers role**")
    elif key == "tiers":
        if not cfg["tiers"]:
            out.append("add at least one **tier**")
    return out


def build_wizard_embed(guild: discord.Guild, cfg: dict, step: int) -> discord.Embed:
    total = len(WIZARD_STEPS)
    key, emoji, name = WIZARD_STEPS[step]
    head = f"`{'▰' * (step + 1)}{'▱' * (total - step - 1)}`　**Step {step + 1} of {total}** · {emoji} {name}"
    blockers = wizard_blockers(guild, cfg, step)
    warn = ("\n⚠️ To continue: " + ", ".join(blockers) + ".") if blockers else ""

    if key == "review":          # the whole dashboard
        e = build_config_embed(guild, cfg)
        e.description = head + "\n\n" + (e.description or "")
        e.set_footer(text="Press Finish to close the setup · change anything later with ?massconfig")
        return e

    if key == "channels":
        body = [ui.section("📺 Where does the bot post?",
                           "*Pick both channels with the dropdowns below.*",
                           ui.line("Reserves channel", fmt_channel(guild, cfg, "reserves_channel_id")),
                           f"　*Buyers reserve here with `{RES_USAGE}`.*",
                           ui.line("Announcement channel", fmt_channel(guild, cfg, "announce_channel_id")),
                           "　*The \"incenses are ready\" announcement is posted here.*")]
    elif key == "optional":
        body = [ui.section("🧭 Optional channels",
                           "*You can skip this step.*",
                           ui.line("Default slot board", fmt_channel(guild, cfg, "board_channel_id", True,
                                                                     "`None` *(then `?mass post #channel` picks it each time)*")),
                           "　*Used when you don't name a channel in `?mass post`.*",
                           ui.line("Guide channel", fmt_channel(guild, cfg, "guide_channel_id", True)),
                           "　*Buyers are pinged here after claiming a slot (how to reserve).*",
                           ui.line("Buyers' reserves list", fmt_channel(guild, cfg, "live_channel_id", True)),
                           "　*A live list of the buyers' reserves, edited on every change.*")]
    elif key == "roles":
        body = [ui.section("🏷️ Roles",
                           ui.line("Incense buyers", fmt_role(guild, cfg, "incense_buyers_role_id", True)),
                           "　*Optional. The people who buy incenses: pinged when a round starts and when buyers are still needed.*",
                           ui.line("Current buyer", fmt_role(guild, cfg, "buyers_role_id")),
                           "　*Given to whoever claims a slot. **Only members with this role can add reserves** (it also unlocks the reserves channel). "
                           "Must be below my top role.*",
                           ui.line("Mass incense", fmt_role(guild, cfg, "ping_role_id", True)),
                           "　*Optional. Pinged only when the reserves are announced.*",
                           "*Each tier can also have its own **buyer role** (e.g. Rare Buyer): it's pinged while that tier is unbought. "
                           "You set it per tier in the Tiers step.*")]
    elif key == "rules":
        body = [ui.section("⚙️ Rules & Timers", "*Press a button below to change them (the defaults are fine to start with).*",
                           *rules_lines(cfg))]
    elif key == "messages":
        body = [ui.section("✉️ Messages", "*Everything members read can be customized. The defaults are fine, so you can skip this.*"),
                *messages_sections(cfg)]
    elif key == "automation":
        body = [ui.section("🤖 Automation", "*Switch what the bot does by itself with the buttons below.*", *automation_rows(cfg)),
                ui.section("⏸️ Pause / Resume channels", *pause_lists_lines(cfg))]
    else:
        rows = [tier_summary(guild, t, i) for i, t in enumerate(cfg["tiers"], 1)]
        body = [ui.section(f"🎟️ Tiers ({len(cfg['tiers'])}/{MAX_TIERS})",
                           "*A tier = a price + the category members buy + the reserves it gives. Add one per category you sell, "
                           "then open it to pick its category, an optional required role and its **buyer role** (pinged while it's unbought).*",
                           *(rows or ["`None yet.`"]))]
    return ui.embed("🌸 Mass Incense Setup", *body, intro=head + warn,
                    footer="Everything saves instantly · Back / Next to move · Exit any time (resume with ?mass setup)")


class WizardView(OwnerView):
    """?mass setup: one step per screen, Back / Next at the bottom (Next waits until the required things are set)."""

    def __init__(self, author_id: int, cfg: dict, cog: "MassIncense", message, guild: discord.Guild, step: int = 0):
        super().__init__(author_id)
        self.cfg, self.cog, self.message, self.guild, self.step = cfg, cog, message, guild, step
        last = len(WIZARD_STEPS) - 1
        key = WIZARD_STEPS[step][0]
        if key == "channels":
            self.add_item(make_channel_select(self, "reserves_channel_id", "📌 Reserves channel", 0))
            self.add_item(make_channel_select(self, "announce_channel_id", "📣 Announcement channel", 1))
        elif key == "optional":
            self.add_item(make_channel_select(self, "board_channel_id", "📋 Default slot board channel (optional)", 0))
            self.add_item(make_channel_select(self, "guide_channel_id", "🧭 Guide channel (optional)", 1))
            self.add_item(make_channel_select(self, "live_channel_id", "📜 Buyers' reserves list channel (optional)", 2))
        elif key == "roles":
            self.add_item(make_role_select(self, "incense_buyers_role_id", "🛒 Incense buyers (optional)", 0, False))
            self.add_item(make_role_select(self, "buyers_role_id", "🏷️ Current buyer (given on claiming a slot)", 1, True))
            self.add_item(make_role_select(self, "ping_role_id", "📣 Mass incense role (optional)", 2, False))
        elif key == "rules":
            rules = discord.ui.Button(label="Edit rules", emoji="⚙️", style=discord.ButtonStyle.primary, row=0)
            timers = discord.ui.Button(label="Edit timers", emoji="⏱️", style=discord.ButtonStyle.primary, row=0)
            rules.callback = self._rules
            timers.callback = self._timers
            self.add_item(rules)
            self.add_item(timers)
        elif key == "messages":
            add_message_buttons(self, 0)
        elif key == "automation":
            add_toggle_buttons(self, 0)
            add_lists_button(self, 3)
        elif key == "tiers":
            add_tier_selects(self)

        back = discord.ui.Button(label="Back", emoji="⬅️", style=discord.ButtonStyle.secondary, row=4, disabled=step == 0)
        nxt = discord.ui.Button(label="Finish" if step == last else "Next", emoji="✅" if step == last else "➡️", row=4,
                                style=discord.ButtonStyle.success if step == last else discord.ButtonStyle.primary,
                                disabled=bool(wizard_blockers(guild, cfg, step)))
        exit_ = discord.ui.Button(label="Exit", emoji="✖️", style=discord.ButtonStyle.secondary, row=4)
        back.callback, nxt.callback, exit_.callback = self._back, self._next, self._exit
        for item in (back, nxt, exit_):
            self.add_item(item)

    @property
    def home(self) -> str:
        return f"wizard:{self.step}"

    async def show(self, interaction: discord.Interaction, step: int | None = None):
        step = self.step if step is None else step
        view = WizardView(self.author_id, self.cfg, self.cog, self.message, interaction.guild, step)
        view.message = self.message
        await interaction.response.edit_message(embed=build_wizard_embed(interaction.guild, self.cfg, step), view=view)

    async def redraw(self, interaction: discord.Interaction):
        await self.show(interaction)

    async def _rules(self, interaction: discord.Interaction):
        await interaction.response.send_modal(RulesModal(self))

    async def _timers(self, interaction: discord.Interaction):
        await interaction.response.send_modal(TimersModal(self))

    async def _back(self, interaction: discord.Interaction):
        await self.show(interaction, max(0, self.step - 1))

    async def _next(self, interaction: discord.Interaction):
        blockers = wizard_blockers(interaction.guild, self.cfg, self.step)
        if blockers:
            return await interaction.response.send_message("⚠️ First " + ", ".join(blockers) + ".", ephemeral=True)
        if self.step == len(WIZARD_STEPS) - 1:
            embed = build_wizard_embed(interaction.guild, self.cfg, self.step)
            embed.set_footer(text="Setup finished · change anything later with ?massconfig")
            await interaction.response.edit_message(embed=embed, view=None)
            return self.stop()
        await self.show(interaction, self.step + 1)

    async def _exit(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=None)
        self.stop()


# ------------------ ?mass STATUS PANEL ------------------ #
def build_status_embed(guild: discord.Guild, session: dict | None, cfg: dict, user: discord.abc.User) -> discord.Embed:
    if session is None:
        problems = config_problems(guild, cfg)
        body = ("⚠️ **Setup isn't finished** (staff: `?mass setup`):\n" + "\n".join(f"　• {p}" for p in problems)) if problems \
            else "✅ Everything is set up. Staff can press **Post Round** (or use `?mass post [title]`)."
        return ui.embed("🌸 Mass Incense", "💤 **No round is running.**", body, color=DARK_BLUE)

    state = session["state"]
    link = f"https://discord.com/channels/{guild.id}/{session['board_channel_id']}/{session['board_message_id']}"
    head = [STATE_TEXT[state], ui.line("Organizer", f"<@{session['organizer_id']}>"), ui.line("Slot board", f"[jump to it]({link})")]
    if session.get("reserves_channel_id"):
        head.append(ui.line("Reserves", f"<#{session['reserves_channel_id']}>"))
    if state == "grace" and session.get("grace_until"):
        head.append(ui.line("Free slots close", f"<t:{int(session['grace_until'])}:R>"))
    if state == "announced":
        head.append(ui.line("Resume", f"<t:{int(session['resume_at'])}:R>" if session.get("resume_at") else "when the organizer uses `?mass resume`"))
    if state == "running":
        if session.get("paused_at"):
            head[0] = "⏸️ **Incenses paused** — the organizer resumes them"
        elif session.get("ends_at"):
            head.append(ui.line("Incense ends", f"<t:{int(session['ends_at'])}:R>"))

    slots = session["slots"]
    claimed = [s for s in slots if s.get("user_id")]
    chans = [c for s in claimed for c in s["channels"]]
    paid_open = [t["name"] for t in session["tiers"] if t.get("price", 0) > 0
                 and any(x["tier_id"] == t["id"] and not x.get("user_id") for x in slots)]
    progress = ui.section("📊 Progress",
                          ui.line("Slots claimed", f"**{len(claimed)}/{len(slots)}**"),
                          ui.line("Incenses bought", f"**{sum(1 for c in chans if c.get('bought'))}/{len(chans)}**"),
                          ui.line("Paid slots still open", human_join(paid_open) if paid_open else "none"))

    mine = user_slots(session, user.id)
    you = None
    if mine or user.id in participants(session):
        rows = [f"{slot_mark(s)} **{slot_label(session, s)}** — " + (f"**{slot_cat(session, s)}** {slot_done(s)}/{slot_total(s)}" if s["channels"] else "reserve-only") for s in mine]
        used = len((session.get("picked") or {}).get(str(user.id), []))
        you = ui.section("👤 You", *rows, ui.line("Extra reserves", f"**{used}/{allowance(session, user.id)}**"))

    rows = []
    for s in slots:
        who = f"<@{s['user_id']}> {slot_mark(s)} {slot_done(s)}/{slot_total(s)}" if s.get("user_id") else "⚪ open"
        rows.append(f"**{slot_label(session, s)}** — {who}")
    listing = ui.section("🎟️ Slots", *rows)
    return ui.embed(session.get('title') or DEFAULT_BOARD_TITLE, "\n".join(head), progress, you, listing,
                    footer="Staff buttons appear for members with Manage Server")


class PostModal(discord.ui.Modal, title="Post a mass incense round"):
    def __init__(self, view: "StatusView"):
        super().__init__(timeout=300.0)
        self.v = view
        self.title_in = discord.ui.TextInput(label="Round title (optional)", required=False, max_length=80, placeholder="Mass Incense")
        self.add_item(self.title_in)

    async def on_submit(self, interaction: discord.Interaction):
        await self.v.run(interaction, lambda: self.v.cog.act_post(interaction.guild, interaction.user, self.title_in.value or None, None, interaction.channel))


class StatusView(OwnerView):
    """Buttons depend on the state of the round. Everything here is also available as a ?mass sub-command."""

    def __init__(self, cog: "MassIncense", author_id: int, session: dict | None, staff: bool):
        super().__init__(author_id)
        self.cog, self.session, self._confirm_end = cog, session, False
        refresh = discord.ui.Button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=1)
        refresh.callback = self.refresh_cb
        if staff:
            state = session["state"] if session else None
            if state is None:
                self._add("Post Round", "🌸", discord.ButtonStyle.success, self.post_cb)
            if state in ("open", "grace"):
                self._add("Start Buying", "🛒", discord.ButtonStyle.primary, lambda i: self.run(i, lambda: cog.act_buy(i.guild)))
                self._add("Ping: need buyers", "📢", discord.ButtonStyle.secondary, lambda i: self.run(i, lambda: cog.act_need(i.guild)))
            if state == "buying":
                self._add("Announce Now", "📣", discord.ButtonStyle.primary, lambda i: self.run(i, lambda: cog.act_announce(i.guild)))
            if state == "announced":
                self._add("Resume Now", "▶️", discord.ButtonStyle.success, lambda i: self.run(i, lambda: cog.act_resume(i.guild)))
            if state == "running":
                if session.get("paused_at"):
                    self._add("Resume", "▶️", discord.ButtonStyle.success, lambda i: self.run(i, lambda: cog.act_resume(i.guild)))
                else:
                    self._add("Pause", "⏸️", discord.ButtonStyle.primary, lambda i: self.run(i, lambda: cog.act_pause(i.guild)))
            if state is not None:
                self.end_btn = self._add("End Round", "🛑", discord.ButtonStyle.danger, self.end_cb)
        self.add_item(refresh)

    def _add(self, label, emoji, style, cb):
        btn = discord.ui.Button(label=label, emoji=emoji, style=style, row=0)
        btn.callback = cb
        self.add_item(btn)
        return btn

    def _is_staff(self, interaction: discord.Interaction) -> bool:
        return interaction.user.guild_permissions.manage_guild

    async def render(self, interaction: discord.Interaction):
        session = await get_session(interaction.guild_id)
        cfg = await get_cfg(interaction.guild_id)
        view = StatusView(self.cog, self.author_id, session, self._is_staff(interaction))
        view.message = self.message
        return build_status_embed(interaction.guild, session, cfg, interaction.user), view

    async def run(self, interaction: discord.Interaction, action):
        if not self._is_staff(interaction):
            return await interaction.response.send_message("❌ You need **Manage Server** for that.", ephemeral=True)
        await interaction.response.defer()
        ok, text = await action()
        embed, view = await self.render(interaction)
        await interaction.edit_original_response(embed=embed, view=view)
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def refresh_cb(self, interaction: discord.Interaction):
        await interaction.response.defer()
        embed, view = await self.render(interaction)
        await interaction.edit_original_response(embed=embed, view=view)

    async def post_cb(self, interaction: discord.Interaction):
        if not self._is_staff(interaction):
            return await interaction.response.send_message("❌ You need **Manage Server** for that.", ephemeral=True)
        await interaction.response.send_modal(PostModal(self))

    async def end_cb(self, interaction: discord.Interaction):
        if not self._is_staff(interaction):
            return await interaction.response.send_message("❌ You need **Manage Server** for that.", ephemeral=True)
        if not self._confirm_end:          # first press arms it, second press ends the round
            self._confirm_end = True
            self.end_btn.label = "Press again to end"
            return await interaction.response.edit_message(view=self)
        await self.run(interaction, lambda: self.cog.act_end(interaction.guild))


async def set_channel(session: dict, sid: str, cid: int, fields: dict, require: dict | None = None) -> bool:
    """Updates one channel of one slot by index (slots are never reordered). `require` = values the channel must still have."""
    fresh = await session_col.find_one({"_id": session["_id"]}) or session
    i = next((n for n, x in enumerate(fresh["slots"]) if x["sid"] == sid), None)
    if i is None:
        return False
    j = next((n for n, c in enumerate(fresh["slots"][i]["channels"]) if c["id"] == cid), None)
    if j is None:
        return False
    base = f"slots.{i}.channels.{j}"
    flt = {"_id": session["_id"], f"slots.{i}.sid": sid, f"{base}.id": cid, **{f"{base}.{k}": v for k, v in (require or {}).items()}}
    res = await session_col.update_one(flt, {"$set": {f"{base}.{k}": v for k, v in fields.items()}})
    return bool(res.modified_count)


# ------------------ COG ------------------ #
class MassIncense(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.cache: dict[int, dict] = {}          # guild_id -> running round (spawn / message handlers need no database call)
        self._locks: dict[int, asyncio.Lock] = {}
        self._tok_cache: dict[str, list[str]] = {}
        self._live_locks: dict[int, asyncio.Lock] = {}
        self.ticker.start()

    async def cog_load(self):
        try:
            await session_col.create_index("expire_at", expireAfterSeconds=0)
        except Exception as e:
            print(f"[mass] couldn't create the sessions TTL index: {e!r}")
        try:
            await session_col.update_many(
                {"state": "ended", "expire_at": {"$exists": False}},
                {"$set": {"expire_at": datetime.now(timezone.utc) + timedelta(hours=MAX_KEEP_HOURS)}},
            )
        except Exception as e:
            print(f"[mass] couldn't add an expiry to old ended sessions: {e!r}")
        async for s in session_col.find({"state": {"$ne": "ended"}}):
            if any("channels" not in x for x in s["slots"]):      # a round saved by the old one-channel-per-slot version
                for i, x in enumerate(s["slots"], 1):
                    upgrade_slot(x)
                    x.setdefault("sid", f"s{i}")
                await session_col.update_one({"_id": s["_id"]}, {"$set": {"slots": s["slots"]}})
            self.cache[s["guild_id"]] = s
            self.bot.add_view(BoardView(s), message_id=s["board_message_id"])
        self.bot.add_view(GuideCopyView())

    def cog_unload(self):
        self.ticker.cancel()

    def lock(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    async def reload(self, guild_id: int) -> dict | None:
        s = await get_session(guild_id)
        if s:
            self.cache[guild_id] = s
        else:
            self.cache.pop(guild_id, None)
        return s

    # ---------- Pokémon name resolution (same rules as ?reserve) ----------
    def _norm(self, pings, name: str) -> str:
        cleaned = pings._clean_pokemon_name(name)
        return pings.alt_names_clean_map.get(cleaned, cleaned)

    def resolve_names(self, tokens: list[str]) -> tuple[list[str], list[str]]:
        """tokens (categories or Pokémon) -> (valid reserve names, tokens nobody knows)."""
        pings = self.bot.get_cog("Pings")
        names, invalid = [], []
        for raw in tokens:
            key = norm_token(raw)
            if key not in self._tok_cache:
                found = []
                if pings is not None:
                    for item in pings._expand_groups([key]):
                        target, _ = pings._find_pokemon_and_forms(item)
                        if not target:
                            cleaned = pings._clean_pokemon_name(item)
                            if cleaned in pings.alt_names_clean_map:
                                target = pings.alt_names_clean_map[cleaned]
                            elif cleaned in pings.rare_pokemon or cleaned in pings.regional_pokemon:
                                target = cleaned
                        if target:
                            found.append(self._norm(pings, target))
                self._tok_cache[key] = list(dict.fromkeys(found))
            if self._tok_cache[key]:
                names.extend(self._tok_cache[key])
            else:
                invalid.append(raw)
        return list(dict.fromkeys(names)), invalid

    # ---------- small helpers ----------
    async def refresh_board(self, guild: discord.Guild, session: dict):
        channel = guild.get_channel(session["board_channel_id"])
        if channel is not None:
            try:
                await channel.get_partial_message(session["board_message_id"]).edit(embed=build_board_embed(session), view=BoardView(session))
            except discord.HTTPException as e:
                print(f"[mass] board update failed in {guild.id}: {e!r}")
        await self.refresh_live(guild, session)

    async def refresh_live(self, guild: discord.Guild, session: dict):
        """Edits (or posts) the "current buyers' reserves" list in the live channel."""
        async with self._live_locks.setdefault(guild.id, asyncio.Lock()):
            fresh = await session_col.find_one({"_id": session["_id"]}) or session
            channel = guild.get_channel(fresh.get("live_channel_id") or 0)
            if channel is None:
                return
            pings = self.bot.get_cog("Pings")
            disp = (lambda n: pings._get_display_name(n)) if pings else pretty
            texts = build_live_chunks(fresh, disp)
            old_ids = list(fresh.get("live_message_ids") or [])
            new_ids = []
            none = discord.AllowedMentions.none()
            for i, content in enumerate(texts):
                mid = old_ids[i] if i < len(old_ids) else None
                if mid:
                    try:
                        await channel.get_partial_message(mid).edit(content=content, allowed_mentions=none)
                        new_ids.append(mid)
                        continue
                    except discord.NotFound:
                        pass
                    except discord.HTTPException as e:
                        print(f"[mass] live list edit failed in {guild.id}: {e!r}")
                        new_ids.append(mid)
                        continue
                try:
                    new_ids.append((await channel.send(content, allowed_mentions=none)).id)
                except discord.HTTPException as e:
                    print(f"[mass] live list send failed in {guild.id}: {e!r}")
            for mid in old_ids[len(texts):]:
                try:
                    await channel.get_partial_message(mid).delete()
                except discord.HTTPException:
                    pass
            if new_ids != old_ids:
                await session_col.update_one({"_id": session["_id"]}, {"$set": {"live_message_ids": new_ids}})

    def _slot_reserves(self, session: dict, x: dict) -> tuple[list[str], list[str]]:
        """(reserved category labels, reserved Pokémon) of a slot's buyer: what the tier gives plus what they picked."""
        toks = (tier_of(session, x["tier_id"]) or {}).get("auto", [])
        cats = [CATEGORY_LABELS[k] for k in toks if k in CATEGORIES]
        names = [n for tok in toks if tok not in CATEGORIES for n in (self.resolve_names([tok])[0] or [tok])]
        names += (session.get("picked") or {}).get(str(x.get("user_id")), [])
        return cats, list(dict.fromkeys(names))

    def _slot_values(self, session: dict, x: dict, disp) -> dict:
        tier = tier_of(session, x["tier_id"]) or {}
        cats, names = self._slot_reserves(session, x)
        values = {"reserver": f"<@{x['user_id']}>" if x.get("user_id") else "—", "slot": tier.get("name", "?"),
                  "category": slot_cat(session, x) if x.get("channels") else "—", "price": tier_price(tier) if tier else "—",
                  "res_category": ", ".join(cats) or "None", "res_pokes": ", ".join(disp(n) for n in names) or "None"}
        return add_aliases(values, {"slot": ("tier",), "res_category": ("res_categories", "categories"),
                                    "res_pokes": ("pokes", "res_pokemon", "reserves")})

    async def send_guide(self, guild: discord.Guild, session: dict, member: discord.abc.User, slot: dict):
        """After a slot was claimed: ping the buyer in the guide channel (if one is set) with how to reserve (customizable)."""
        channel = guild.get_channel(session.get("guide_channel_id") or 0)
        if channel is None:
            return
        cfg = await get_cfg(guild.id)
        pings = self.bot.get_cog("Pings")
        disp = (lambda n: pings._get_display_name(n)) if pings else pretty
        x = {**slot, "user_id": member.id}
        limit, reserves = allowance(session, member.id), session.get("reserves_channel_id")
        cats, names = self._slot_reserves(session, x)
        values = self._slot_values(session, x, disp)
        values.update({"reserver": member.mention, "reserves": " | ".join([*cats, *(disp(n) for n in names)]) or "—", "limit": str(limit),
                       "reserves_channel": f"<#{reserves}>" if reserves else "the reserves channel"})
        template = cfg["guide_text"]
        if limit <= 0 and template == DEFAULT_GUIDE_TEXT:
            template = DEFAULT_GUIDE_NO_RES
        body = with_warning(tidy(render(template, values)))
        try:
            await channel.send(body[:2000], view=GuideCopyView() if limit > 0 else None,
                               allowed_mentions=discord.AllowedMentions(users=[member]))
        except discord.HTTPException as e:
            print(f"[mass] guide message failed in {guild.id}: {e!r}")

    def board_channel(self, guild: discord.Guild, session: dict):
        return guild.get_channel(session["board_channel_id"])

    def announce_channel(self, guild: discord.Guild, session: dict):
        return guild.get_channel(session["announce_channel_id"]) or self.board_channel(guild, session)

    async def poketwo(self, guild: discord.Guild) -> discord.Member | None:
        member = guild.get_member(POKETWO_ID)
        if member:
            return member
        try:
            return await guild.fetch_member(POKETWO_ID)
        except discord.HTTPException:
            return None

    # ---------- roles ----------
    async def give_role(self, member: discord.Member, session: dict) -> bool:
        role = member.guild.get_role(session.get("buyers_role_id") or 0)
        if role is None or role in member.roles:
            return True
        try:
            await member.add_roles(role, reason="Mass incense: current buyer")
        except discord.HTTPException:
            return False
        await session_col.update_one({"_id": session["_id"]}, {"$addToSet": {"granted": member.id}})
        return True

    async def take_role(self, guild: discord.Guild, session_id: str, user_id: int):
        doc = await session_col.find_one({"_id": session_id}) or {}
        if user_id not in (doc.get("granted") or []):
            return
        member, role = guild.get_member(user_id), guild.get_role(doc.get("buyers_role_id") or 0)
        if member and role and role in member.roles:
            try:
                await member.remove_roles(role, reason="Mass incense: round over / slot released")
            except discord.HTTPException:
                pass
        await session_col.update_one({"_id": session_id}, {"$pull": {"granted": user_id}})

    # ---------- reserves bookkeeping ----------
    async def recalc_user(self, guild: discord.Guild, session: dict, uid: int):
        """Makes the user's reserves match the slots they hold: automatic ones from the tiers, picked ones within the allowance."""
        pings = self.bot.get_cog("Pings")
        if pings is None:
            return
        tokens = []
        for s in user_slots(session, uid):
            tokens.extend((tier_of(session, s["tier_id"]) or {}).get("auto", []))
        want, _ = self.resolve_names(list(dict.fromkeys(tokens)))
        had = set(await pings.get_user_reserves(guild.id, uid))
        added = list((session.get("auto") or {}).get(str(uid), []))

        new = [n for n in want if n not in had]
        if want:
            await pings.add_user_reserves(guild.id, uid, want)
        added = list(dict.fromkeys(added + new))
        drop = [n for n in added if n not in want]
        if drop:
            await pings.remove_user_reserves(guild.id, uid, drop)
            added = [n for n in added if n in want]

        picked = list((session.get("picked") or {}).get(str(uid), []))
        limit = allowance(session, uid)
        if len(picked) > limit:
            extra, picked = picked[limit:], picked[:limit]
            await pings.remove_user_reserves(guild.id, uid, extra)
        await session_col.update_one({"_id": session["_id"]}, {"$set": {f"auto.{uid}": added, f"picked.{uid}": picked}})

    # ---------- claiming ----------
    async def _claim_core(self, guild: discord.Guild, member: discord.Member, tier_id: str, ignore_limit: bool = False) -> tuple[dict | None, str]:
        """Gives `member` the next free slot (= category) of a tier. Returns (slot, "") or (None, reason). Call with the lock held."""
        session = await get_session(guild.id)
        if session is None or session["state"] not in ("open", "grace", "buying"):
            return None, "Sign-ups are closed."
        if not ignore_limit and len(user_slots(session, member.id)) >= session["max_slots_per_user"]:
            return None, f"You already hold the maximum of **{plural(session['max_slots_per_user'], 'slot')}**."
        tier = tier_of(session, tier_id)
        if tier is None:
            return None, "That tier doesn't exist."
        free = next((x for x in session["slots"] if x["tier_id"] == tier_id and not x.get("user_id")), None)
        if free is None:
            return None, f"**{tier['name']}** is already taken."
        res = await session_col.update_one(
            {"_id": session["_id"], "slots": {"$elemMatch": {"sid": free["sid"], "user_id": None}}},
            {"$set": {"slots.$.user_id": member.id}})
        if not res.modified_count:
            return None, "That slot was just taken — try again."
        session = await self.reload(guild.id)
        await self.give_role(member, session)
        await self.recalc_user(guild, session, member.id)
        session = await self.reload(guild.id)
        return next(x for x in session["slots"] if x["sid"] == free["sid"]), ""

    async def claim(self, interaction: discord.Interaction, tier_id: str):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        async with self.lock(guild.id):
            session = await get_session(guild.id, interaction.message.id)
            if session is None or session["state"] not in ("open", "grace"):
                return await interaction.followup.send("Sign-ups are closed.", ephemeral=True)
            wanted = tier_of(session, tier_id) or {}
            if session["state"] == "grace" and wanted.get("price", 0) > 0:
                return await interaction.followup.send("❌ Paid slots are closed — only the free slots can still be claimed.", ephemeral=True)
            if wanted.get("role_id") and not any(r.id == wanted["role_id"] for r in interaction.user.roles):
                return await interaction.followup.send(f"❌ **{wanted['name']}** is only for members with <@&{wanted['role_id']}>.", ephemeral=True)
            slot, error = await self._claim_core(guild, interaction.user, tier_id)
            if slot is None:
                return await interaction.followup.send(f"❌ {error}", ephemeral=True)
            session = await self.reload(guild.id)
            await self.refresh_board(guild, session)
            await self._check_all_taken(guild, session)
        tier = tier_of(session, tier_id)
        guide_id, reserves_id = session.get("guide_channel_id"), session.get("reserves_channel_id")
        text = "\n".join([
            f'✅ You have claimed **{tier["name"]}**.',
            f"🧭 Head to {f'<#{guide_id}>' if guide_id else '#guide'} for the guide.",
            f"📌 Go to {f'<#{reserves_id}>' if reserves_id else '#reserves'} to reserve your Pokémon.",
        ])
        await interaction.followup.send(text, ephemeral=True)
        await self.send_guide(guild, session, interaction.user, slot)

    async def release_prompt(self, interaction: discord.Interaction):
        session = await get_session(interaction.guild_id, interaction.message.id)
        if session is None or session["state"] != "open":
            return await interaction.response.send_message("🔒 You can't leave anymore — every paid slot is taken.", ephemeral=True)
        mine = user_slots(session, interaction.user.id)
        if not mine:
            return await interaction.response.send_message("You don't hold a slot.", ephemeral=True)
        if not any(not slot_done(x) for x in mine):
            return await interaction.response.send_message("❌ You already bought an incense in your category, so you can't leave this slot.", ephemeral=True)
        view = ReleaseView(self, session, interaction.user)
        text = "Leave this slot?" if view.single is not None else "Which slot do you want to leave?"
        await interaction.response.send_message(text, view=view, ephemeral=True)

    async def release(self, guild: discord.Guild, user: discord.abc.User, sid: str) -> str:
        async with self.lock(guild.id):
            session = await get_session(guild.id)
            if session is None or session["state"] != "open":
                return "🔒 You can't leave anymore — every paid slot is taken."
            slot = next((x for x in session["slots"] if x["sid"] == sid and x.get("user_id") == user.id), None)
            if slot is None:
                return "That slot isn't yours."
            if slot_done(slot):
                return "❌ You already bought an incense there, so you can't leave this slot."
            res = await session_col.update_one(
                {"_id": session["_id"], "slots": {"$elemMatch": {"sid": sid, "user_id": user.id}}},
                {"$set": {"slots.$.user_id": None}})
            if not res.modified_count:
                return "That slot isn't yours."
            session = await self.reload(guild.id)
            await self.recalc_user(guild, session, user.id)
            session = await self.reload(guild.id)
            if not user_slots(session, user.id) and user.id != session["organizer_id"]:
                await self.take_role(guild, session["_id"], user.id)
            await self.refresh_board(guild, session)
        return f"🚪 You left **{slot_label(session, slot)}**. The slot is free again."

    # ---------- phases ----------
    async def _check_all_taken(self, guild: discord.Guild, session: dict):
        """Every PAID slot taken (free slots are ignored) -> free-slot grace time, then the buy phase."""
        state = session["state"]
        if state not in ("open", "grace"):
            return
        paid = [x for x in session["slots"] if (tier_of(session, x["tier_id"]) or {}).get("price", 0) > 0]
        free_open = any(not x.get("user_id") for x in session["slots"] if (tier_of(session, x["tier_id"]) or {}).get("price", 0) <= 0)
        if state == "open" and paid and all(x.get("user_id") for x in paid):
            await self._paid_taken(guild, session, free_open)
        elif state == "grace" and not free_open:
            await self._begin_buying(guild, session)          # nothing free left: no reason to wait

    async def _paid_taken(self, guild: discord.Guild, session: dict, free_open: bool):
        minutes = session.get("free_grace_minutes", 0)
        if minutes > 0 and free_open:
            res = await session_col.update_one({"_id": session["_id"], "state": "open"},
                                               {"$set": {"state": "grace", "grace_until": time.time() + minutes * 60}})
            if not res.modified_count:
                return
            session = await self.reload(guild.id)
            await self.refresh_board(guild, session)
            await self._ping_buyers_role(guild, session, "grace")
        else:
            await self._begin_buying(guild, session)

    async def _ping_buyers_role(self, guild: discord.Guild, session: dict, kind: str):
        """Pings the CURRENT BUYERS ROLE (not every buyer) in the slot board channel."""
        channel = self.board_channel(guild, session)
        if channel is None:
            return
        role = guild.get_role(session.get("buyers_role_id") or 0)
        org = f"<@{session['organizer_id']}>"
        per_user = unbought_by_user(session)
        pause_txt = toggle_on(await get_cfg(guild.id), "auto_pause")
        if kind == "closed" and not per_user:
            return
        if kind == "grace":
            text = f"All paid spots claimed — **please buy your channels now!** The free slots stay open until <t:{int(session['grace_until'])}:R>."
        elif kind == "closed":
            text = "Free slots are closed — **please finish buying your channels!**"
        else:
            text = "All spots claimed — **please buy your channels now!**"
        text += f" Ping org {org} if you have any questions."
        embed = None
        if per_user:
            embed = discord.Embed(title="🛒 Buy an incense in EVERY channel of your category", color=DARK_BLUE,
                                  description=("Use `@Pokétwo inc buy -y` in each channel: it **confirms automatically** (recommended).\n"
                                               "Plain `@Pokétwo inc buy` works too, but you have to click **Confirm** yourself." + (" I pause every channel for you as soon as it is bought." if pause_txt else "") + "\n\n"
                                               + "\n".join(pending_lines(session)))[:3900])
        try:
            await channel.send(content=f"{role.mention} {text}" if role else text, embed=embed,
                               allowed_mentions=discord.AllowedMentions(roles=[role] if role else [], users=False))
        except discord.HTTPException as e:
            print(f"[mass] buyers ping failed in {guild.id}: {e!r}")

    async def _begin_buying(self, guild: discord.Guild, session: dict) -> str | None:
        """Lock must be held. Returns an error text or None."""
        claimed = [x for x in session["slots"] if x.get("user_id")]
        if not claimed:
            return "Nobody holds a slot yet."
        prev = session["state"]
        res = await session_col.update_one({"_id": session["_id"], "state": {"$in": ["open", "grace"]}},
                                           {"$set": {"state": "buying", "buying_at": time.time(), "last_nag": time.time()}})
        if not res.modified_count:
            return "The buy phase already started."
        session = await self.reload(guild.id)
        await self.refresh_board(guild, session)
        await self._ping_buyers_role(guild, session, "all" if prev == "open" else "closed")
        await self._maybe_announce(guild)
        return None

    async def _maybe_announce(self, guild: discord.Guild):
        session = await get_session(guild.id)
        if session and session["state"] == "buying":
            claimed = [s for s in session["slots"] if s.get("user_id")]
            if claimed and all(slot_complete(s) for s in claimed):
                await self._announce(guild, session)

    async def mark_bought(self, guild: discord.Guild, channel: discord.abc.GuildChannel, source: str) -> bool:
        """An incense in a claimed channel was bought: pause that channel, tell everyone, maybe move on."""
        async with self.lock(guild.id):
            session = await get_session(guild.id)
            if session is None or session["state"] not in ("open", "grace", "buying"):
                return False
            slot = next((s for s in session["slots"] if s.get("user_id")
                         and any(c["id"] == channel.id and not c.get("bought") for c in s["channels"])), None)
            if slot is None:
                return False
            if not await set_channel(session, slot["sid"], channel.id, {"bought": True, "bought_at": time.time()}, require={"bought": False}):
                return False
            done, total = slot_done(slot) + 1, slot_total(slot)
            cfg_now = await get_cfg(guild.id)
            pausing = toggle_on(cfg_now, "auto_pause") and channel.id not in cfg_now["pause_blacklist"]
            note = (f"⏸️ **Channel paused automatically.** ({done}/{total} channels of your category bought)" if pausing
                    else f"✅ **Incense bought.** ({done}/{total} channels of your category bought)")
            if done >= total:
                note += " ✅ You're done — thank you!"
            if pausing:
                error = await self._pause(guild, channel, session, slot["sid"], note)
            else:
                error = None
                try:
                    await channel.send(note)
                except discord.HTTPException:
                    pass
            session = await self.reload(guild.id)
            await self.refresh_board(guild, session)
            if error:
                board = self.board_channel(guild, session)
                if board:
                    await board.send(f"⚠️ I couldn't pause <#{channel.id}>: {error}")
            await self._maybe_announce(guild)
        return True

    async def _pause(self, guild: discord.Guild, channel: discord.TextChannel, session: dict, sid: str,
                     note: str = "⏸️ **Channel paused automatically.** The incense resumes together with everyone else.") -> str | None:
        me = await self.poketwo(guild)
        if me is None:
            return "Pokétwo is not in this server."
        ow = channel.overwrites_for(me)
        prev = {True: "T", False: "F", None: "N"}[ow.view_channel]
        if note:
            try:
                await channel.send(note)
            except discord.HTTPException:
                pass
        ow.view_channel = False
        try:
            await channel.set_permissions(me, overwrite=ow, reason="Mass incense: incense bought, channel paused")
        except discord.HTTPException as e:
            return f"missing permission ({e.text})"
        await set_channel(session, sid, channel.id, {"paused": True, "prev_view": prev})
        return None

    async def _pause_all(self, guild: discord.Guild, session: dict, progress: "ProgressMsg | None" = None) -> tuple[int, int]:
        """Pauses every channel whose incense is bought (never a channel that still has to buy) + the whitelisted extra
        channels. Blacklisted channels are skipped. Returns (paused, failed)."""
        cfg = await get_cfg(guild.id)
        black = set(cfg["pause_blacklist"])
        fresh = await session_col.find_one({"_id": session["_id"]}) or session
        round_ids = {c["id"] for x in fresh["slots"] for c in x["channels"]}
        already = set((fresh.get("extra_paused") or {}).keys())
        targets = [(x, c) for x in fresh["slots"] if x.get("user_id") for c in x["channels"]
                   if c.get("bought") and not c.get("paused") and c["id"] not in black]
        extras = [cid for cid in cfg["pause_whitelist"] if cid not in black and cid not in round_ids and str(cid) not in already]
        total = len(targets) + len(extras)
        if progress and total:
            await progress.start(f"⏸️ Pausing **0/{total}**")
        sem, failed, done = asyncio.Semaphore(5), 0, 0

        async def finished(bad: bool):
            nonlocal failed, done
            done += 1
            failed += 1 if bad else 0
            if progress:
                await progress.update(f"⏸️ Pausing **{done}/{total}**")

        async def one(slot, c):
            ch = guild.get_channel(c["id"])
            if ch is None:
                return await finished(True)
            async with sem:
                await finished(bool(await self._pause(guild, ch, session, slot["sid"], None)))

        async def extra(cid):
            ch, me = guild.get_channel(cid), await self.poketwo(guild)
            if ch is None or me is None:
                return await finished(True)
            async with sem:
                try:
                    ow = ch.overwrites_for(me)
                    prev = {True: "T", False: "F", None: "N"}[ow.view_channel]
                    ow.view_channel = False
                    await ch.set_permissions(me, overwrite=ow, reason="Mass incense: pause (whitelisted channel)")
                    await session_col.update_one({"_id": session["_id"]}, {"$set": {f"extra_paused.{cid}": prev}})
                    await finished(False)
                except discord.HTTPException:
                    await finished(True)

        await asyncio.gather(*(one(x, c) for x, c in targets), *(extra(cid) for cid in extras))
        return total - failed, failed

    async def _resume_channels(self, guild: discord.Guild, session: dict, progress: "ProgressMsg | None" = None) -> tuple[int, int]:
        """Gives Pokétwo its View Channel back everywhere it was removed (round channels + whitelisted extras).
        Returns (resumed, failed)."""
        me = await self.poketwo(guild)
        fresh = await session_col.find_one({"_id": session["_id"]}) or session
        paused = [(s, c) for s in fresh["slots"] for c in s["channels"] if c.get("paused")]
        extras = list((fresh.get("extra_paused") or {}).items())
        total = len(paused) + len(extras)
        if me is None or not total:
            return 0, 0
        if progress:
            await progress.start(f"▶️ Incense resuming **0/{total}**")
        sem, failed, done = asyncio.Semaphore(5), 0, 0

        async def finished(bad: bool):
            nonlocal failed, done
            done += 1
            failed += 1 if bad else 0
            if progress:
                await progress.update(f"▶️ Incense resuming **{done}/{total}**")

        async def restore(channel, prev):
            ow = channel.overwrites_for(me)
            ow.view_channel = {"T": True, "F": False, "N": None}.get(prev or "N")
            await channel.set_permissions(me, overwrite=None if ow.is_empty() else ow, reason="Mass incense: resume")

        async def one(slot, c):
            channel = guild.get_channel(c["id"])
            if channel is None:
                return await finished(True)
            async with sem:
                try:
                    await restore(channel, c.get("prev_view", "N"))
                    await set_channel(session, slot["sid"], c["id"], {"paused": False})
                    await finished(False)
                except discord.HTTPException:
                    await finished(True)

        async def extra(cid, prev):
            channel = guild.get_channel(int(cid))
            async with sem:
                try:
                    if channel is not None:
                        await restore(channel, prev)
                    await session_col.update_one({"_id": session["_id"]}, {"$unset": {f"extra_paused.{cid}": ""}})
                    await finished(channel is None)
                except discord.HTTPException:
                    await finished(True)

        await asyncio.gather(*(one(s, c) for s, c in paused), *(extra(cid, prev) for cid, prev in extras))
        if progress:
            await progress.update(f"▶️ Incense resuming **{total}/{total}**")
        return total - failed, failed

    async def _announce(self, guild: discord.Guild, session: dict):
        """Everybody bought + paused: announce the reserves (pinging the MASS INCENSE ROLE), schedule the resume. Lock must be held."""
        cfg = await get_cfg(guild.id)
        auto = bool(cfg.get("auto_resume"))
        resume_at = time.time() + cfg["resume_delay_seconds"] if auto else None
        fields = {"state": "announced", "announced_at": time.time()}
        if auto:
            fields["resume_at"] = resume_at
        res = await session_col.update_one({"_id": session["_id"], "state": "buying"}, {"$set": fields})
        if not res.modified_count:
            return
        session = await self.reload(guild.id)
        if toggle_on(cfg, "auto_pause"):
            await self._pause_all(guild, session)            # whitelisted extra channels go on pause together with the round
        await self.refresh_board(guild, session)
        channel = self.announce_channel(guild, session)
        if channel is None:
            return

        pings = self.bot.get_cog("Pings")
        disp = (lambda n: pings._get_display_name(n)) if pings else pretty
        bought = [x for x in session["slots"] if x.get("user_id")]
        cats = [k for k in CATEGORIES if any(k in (tier_of(session, x["tier_id"]) or {}).get("auto", []) for x in bought)]
        names: set[str] = set()                  # tier reserves + the ones buyers picked (only the Pokémon, never the people)
        for x in bought:
            for tok in (tier_of(session, x["tier_id"]) or {}).get("auto", []):
                if tok not in CATEGORIES:
                    names.update(self.resolve_names([tok])[0] or [tok])
        for picked in (session.get("picked") or {}).values():
            names.update(picked)
        reserved = sorted(names, key=lambda n: disp(n).lower())

        n_chan = sum(slot_total(x) for x in bought)
        round_title = session.get("title") or DEFAULT_BOARD_TITLE
        resume_line = (f"⏳ The incenses resume <t:{int(resume_at)}:R>" if auto else "⏳ The incenses resume when the organizer starts them.")
        nffa = ("## NFFA\n" + "\n".join(f"• **{CATEGORY_LABELS[k]}**" for k in cats)) if cats else "## Everything is FFA\nNo category is reserved this round."
        icons = ("🌸", "🔹")
        reserved_block = "\n".join(["## Reserved", *(f"{icons[i % 2]} {disp(n)}" for i, n in enumerate(reserved))]) if reserved else ""
        values = {"title": round_title, "org": f"<@{session['organizer_id']}>", "count": str(n_chan), "incenses": plural(n_chan, "incense"),
                  "res_category": ", ".join(CATEGORY_LABELS[k] for k in cats) or "None",
                  "res_pokes": ", ".join(disp(n) for n in reserved) or "None",
                  "nffa": nffa, "reserved": reserved_block, "resume": resume_line}
        add_aliases(values, {"res_category": ("res_categories", "categories"), "res_pokes": ("pokes", "res_pokemon", "reserves")})
        values["slots"] = "\n".join(render(cfg["announce_slot"], self._slot_values(session, x, disp)) for x in bought) or "None"
        title = round_title if cfg["announce_title"] in (DEFAULT_ANNOUNCE_TITLE, *LEGACY_ANNOUNCE_TITLES) else render(cfg["announce_title"], values)
        text = tidy(render(cfg["announce_text"], values))
        parts = chunk(text.split("\n"), 3800) or [""]
        embeds = [discord.Embed(title=title[:256] or None, description=parts[0] or "\u200b", color=DARK_BLUE)]
        embeds += [discord.Embed(description=p, color=DARK_BLUE) for p in parts[1:]]
        # the MASS INCENSE ROLE (?mass setup → Roles) is pinged above the first embed, unless "Ping at Announcement" is off
        role = guild.get_role(cfg.get("ping_role_id") or session.get("ping_role_id") or 0) if toggle_on(cfg, "ping_announce") else None
        try:
            for i, e in enumerate(embeds):
                if i == 0 and role is not None:
                    await channel.send(content=role.mention, embed=e, allowed_mentions=discord.AllowedMentions(roles=[role]))
                else:
                    await channel.send(embed=e)
        except discord.HTTPException as e:
            print(f"[mass] announcement failed in {guild.id}: {e!r}")

    async def _resume(self, guild: discord.Guild, session: dict):
        cfg = await get_cfg(guild.id)
        now = time.time()
        res = await session_col.update_one({"_id": session["_id"], "state": "announced"},
                                           {"$set": {"state": "running", "started_at": now, "ends_at": now + cfg["duration_minutes"] * 60}})
        if not res.modified_count:
            return
        progress = ProgressMsg(self.announce_channel(guild, session))
        resumed, failed = await self._resume_channels(guild, session, progress)
        session = await self.reload(guild.id)
        await self.refresh_board(guild, session)
        text = f"▶️ Resumed **{plural(resumed, 'incense channel')}**. Happy hunting! They end <t:{int(session['ends_at'])}:R>."
        if failed:
            text += f"\n⚠️ I couldn't restore Pokétwo's access in **{failed}** channel(s) — fix their permissions."
        await progress.finish(text)

    async def _clear_round_reserves(self, guild: discord.Guild, session: dict):
        """Deletes the reserves this round handed out: tier reserves, the ones buyers picked, the ones they received."""
        pings = self.bot.get_cog("Pings")
        if pings is None:
            return
        users = {int(u) for key in ("auto", "picked", "given") for u in (session.get(key) or {})}
        for uid in users:
            names = {n for key in ("auto", "picked", "given") for n in (session.get(key) or {}).get(str(uid), [])}
            if names:
                await pings.remove_user_reserves(guild.id, uid, list(names))

    async def _finish(self, guild: discord.Guild, session: dict, reason: str):
        """Closes the round: Pokétwo's access back, then (as set in ?mass setup → Automation) buyer roles removed / reserves cleared. Lock must be held."""
        cfg = await get_cfg(guild.id)
        expire_at = datetime.now(timezone.utc) + timedelta(hours=cfg["keep_hours"])
        await session_col.update_one(
            {"_id": session["_id"]},
            {"$set": {"state": "ended", "ended_at": time.time(), "expire_at": expire_at}},
        )
        await self._resume_channels(guild, session)
        fresh = await session_col.find_one({"_id": session["_id"]}) or session
        self.cache.pop(guild.id, None)
        drop_roles, drop_reserves = toggle_on(cfg, "remove_role_on_end"), toggle_on(cfg, "clear_reserves_on_end")
        if drop_roles:
            for uid in list(fresh.get("granted") or []):
                await self.take_role(guild, fresh["_id"], uid)
        if drop_reserves:
            await self._clear_round_reserves(guild, fresh)
        fresh = await session_col.find_one({"_id": session["_id"]}) or fresh
        await self.refresh_board(guild, fresh)
        channel = self.announce_channel(guild, fresh)
        if channel is not None:
            try:
                await channel.send(embed=discord.Embed(
                    title=f"✅ {fresh.get('title') or 'Mass Incense'} is over", color=DARK_BLUE,
                    description=(f"The round {reason}. "
                                 + ("The buyer roles were removed" if drop_roles else "The buyer roles were kept")
                                 + (" and the reserves were cleared" if drop_reserves else " (reserves stay until staff clear them)")
                                 + ". Thanks everybody!")))
            except discord.HTTPException:
                pass

    # ---------- background loop ----------
    @tasks.loop(seconds=TICK_SECONDS)
    async def ticker(self):
        for guild_id in list(self.cache):
            try:
                guild = self.bot.get_guild(guild_id)
                session = await get_session(guild_id)
                if guild is None or session is None:
                    self.cache.pop(guild_id, None)
                    continue
                self.cache[guild_id] = session
                await self._tick(guild, session)
            except Exception as e:
                print(f"[mass] tick error in {guild_id}: {e!r}")

    @ticker.before_loop
    async def _before_ticker(self):
        await self.bot.wait_until_ready()

    async def _tick(self, guild: discord.Guild, session: dict):
        now, state = time.time(), session["state"]
        if state == "buying":
            cfg = await get_cfg(guild.id)
            pending = unbought_by_user(session)
            if not pending:
                async with self.lock(guild.id):
                    await self._maybe_announce(guild)
            elif toggle_on(cfg, "buy_reminders") and now - session.get("last_nag", now) >= cfg["reminder_minutes"] * 60:
                await session_col.update_one({"_id": session["_id"]}, {"$set": {"last_nag": now}})
                channel = self.board_channel(guild, session)
                if channel is not None:
                    mentions = _mention_split(list(pending), 1700)       # the users who are not done yet (not the role)
                    desc = "\n".join(pending_lines(session))[:3900]
                    for i, text in enumerate(mentions):
                        last = i == len(mentions) - 1
                        try:
                            await channel.send(content=f"{text} We are just waiting on you to finish buying!" if last else text,
                                               embed=discord.Embed(color=DARK_BLUE, description=desc) if last else None,
                                               allowed_mentions=discord.AllowedMentions(users=True))
                        except discord.HTTPException as e:
                            print(f"[mass] reminder failed in {guild.id}: {e!r}")
        elif state == "grace" and now >= session.get("grace_until", now + 1):
            async with self.lock(guild.id):
                fresh = await get_session(guild.id)
                if fresh and fresh["state"] == "grace":
                    await self._begin_buying(guild, fresh)
        elif state == "announced":
            resume_at = session.get("resume_at")
            if not resume_at:                       # auto resume was switched on after the announcement
                cfg = await get_cfg(guild.id)
                if cfg.get("auto_resume"):
                    await session_col.update_one({"_id": session["_id"], "state": "announced"},
                                                 {"$set": {"resume_at": now + cfg["resume_delay_seconds"]}})
            elif now >= resume_at:
                async with self.lock(guild.id):
                    fresh = await get_session(guild.id)
                    if fresh and fresh["state"] == "announced":
                        await self._resume(guild, fresh)
        elif state == "running" and not session.get("paused_at") and now >= session.get("ends_at", now + 1):
            async with self.lock(guild.id):
                fresh = await get_session(guild.id)
                if fresh and fresh["state"] == "running":
                    await self._finish(guild, fresh, "ended — the incense ran out")

    # ---------- watching Pokétwo ----------
    async def _watch(self, message: discord.Message):
        if message.author.id != POKETWO_ID or not message.guild:
            return
        session = self.cache.get(message.guild.id)
        if session is None or session["state"] not in ("open", "grace", "buying"):
            return
        if not any(s.get("user_id") and any(c["id"] == message.channel.id and not c.get("bought") for c in s["channels"]) for s in session["slots"]):
            return
        if BOUGHT_RE.search(message_text(message)):
            await self.mark_bought(message.guild, message.channel, "message")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        await self._watch(message)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        await self._watch(after)        # Pokétwo often edits its confirmation message into the result

    # ---------- ?res add / remove {poke} (called from pings.py) ----------
    async def handles_reserve(self, ctx: commands.Context, member) -> bool:
        if member is not None:
            return False        # ?res add {user} {poke}: the normal staff command, never a self-reserve
        session = self.cache.get(ctx.guild.id)
        if session is None or ctx.channel.id != session.get("reserves_channel_id"):
            return False
        return True

    def _reserve_precheck(self, ctx: commands.Context) -> tuple[dict | None, str]:
        session = self.cache.get(ctx.guild.id)
        if session is None:
            return None, "There is no mass incense round."
        if ctx.author.id not in participants(session):
            return None, "❌ Only current buyers (and the organizer) can reserve here. Claim a slot on the slot board first."
        if session["state"] not in ("open", "grace", "buying"):
            return None, "❌ Reserves are closed — they were already announced."
        return session, ""

    async def reserve_add(self, ctx: commands.Context, text: str):
        session, error = self._reserve_precheck(ctx)
        if session is None:
            return await ctx.reply(error, mention_author=False)
        pings = self.bot.get_cog("Pings")
        uid = ctx.author.id
        limit = allowance(session, uid)
        if limit <= 0:
            return await ctx.reply("❌ Your slot doesn't come with extra reserves.", mention_author=False)

        tokens = [t.strip() for t in text.split(",") if t.strip()]
        groups = [t for t in tokens if norm_token(t) in CATEGORIES]
        tokens = [t for t in tokens if norm_token(t) not in CATEGORIES]
        names, invalid = self.resolve_names(tokens)
        async with self.lock(ctx.guild.id):             # first come, first served: check + add happen together
            session = await get_session(ctx.guild.id) or session
            picked = list((session.get("picked") or {}).get(str(uid), []))
            had = set(await pings.get_user_reserves(ctx.guild.id, uid))
            dupes = [n for n in names if n in had or n in picked]
            names = [n for n in names if n not in dupes]
            owners: dict[str, int] = {}
            for pkm, owner in await pings.get_guild_reserves(ctx.guild.id):
                if owner != uid:
                    owners.setdefault(pkm, owner)
            taken = [(n, owners[n]) for n in names if n in owners]
            names = [n for n in names if n not in owners]
            room = max(0, limit - len(picked))
            take, skipped = names[:room], names[room:]
            if take:
                await pings.add_user_reserves(ctx.guild.id, uid, take)
                picked += take
                await session_col.update_one({"_id": session["_id"]}, {"$set": {f"picked.{uid}": picked}})
                session = await self.reload(ctx.guild.id) or session
        if take:
            await self.refresh_board(ctx.guild, session)

        shown = lambda ns: ", ".join(f"**{pings._get_display_name(n)}**" for n in ns)
        lines = []
        if take:
            lines.append(f"📌 Reserved {shown(take)} to {ctx.author.mention} (**{len(picked)}/{limit}** reserves)")
        if dupes:
            lines.append(f"ℹ️ Already reserved by you: {shown(dupes)}")
        if taken:
            lines.append("❌ Already reserved by someone else: " + ", ".join(f"**{pings._get_display_name(n)}** (<@{o}>)" for n, o in taken))
        if skipped:
            lines.append(f"❌ No reserves left for: {shown(skipped)} (**{len(picked)}/{limit}**)")
        if invalid:
            lines.append(f"⚠️ Couldn't find: {', '.join(f'`{i}`' for i in invalid)}")
        if groups:
            lines.append("ℹ️ Categories (rare / regional / …) come with the tier you bought, you can't pick them here.")
        await ctx.reply("\n".join(lines) or "❌ Nothing to reserve.", mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    async def reserve_remove(self, ctx: commands.Context, text: str):
        session, error = self._reserve_precheck(ctx)
        if session is None:
            return await ctx.reply(error, mention_author=False)
        pings = self.bot.get_cog("Pings")
        uid = ctx.author.id
        limit = allowance(session, uid)
        picked = list((session.get("picked") or {}).get(str(uid), []))
        names, invalid = self.resolve_names([t.strip() for t in text.split(",") if t.strip()])
        gave = (session.get("gave") or {}).get(str(uid), [])           # given away with ?res give: can't be taken back
        gone = [n for n in names if n in picked and n not in gave]
        locked = [n for n in names if n not in gone]
        if gone:
            await pings.remove_user_reserves(ctx.guild.id, uid, gone)
            picked = [n for n in picked if n not in gone]
            await session_col.update_one({"_id": session["_id"]}, {"$set": {f"picked.{uid}": picked}})
            session = await self.reload(ctx.guild.id) or session
            await self.refresh_board(ctx.guild, session)
        shown = lambda ns: ", ".join(f"**{pings._get_display_name(n)}**" for n in ns)
        lines = []
        if gone:
            lines.append(f"🗑️ Removed {shown(gone)} from {ctx.author.mention} (**{len(picked)}/{limit}** reserves)")
        if locked:
            lines.append(f"ℹ️ Can't remove (tier reserves and reserves you gave away stay): {shown(locked[:15])}")
        if invalid:
            lines.append(f"⚠️ Couldn't find: {', '.join(f'`{i}`' for i in invalid)}")
        await ctx.reply("\n".join(lines) or "❌ Nothing to remove.", mention_author=False)

    # ---------- actions (shared by the ?mass sub-commands and the ?mass buttons) -> (ok, text) ----------
    async def act_post(self, guild: discord.Guild, organizer: discord.Member, title: Optional[str],
                       channel: discord.abc.GuildChannel | None = None, fallback: discord.abc.GuildChannel | None = None) -> tuple[bool, str]:
        """channel = the one named in ?mass post #channel. Without it: the default board channel from setup, else `fallback` (where the command was used)."""
        try:
            return await self._post_round(guild, organizer, title, channel, fallback)
        except Exception as e:
            print(f"[mass] post failed in {guild.id}: {e!r}")
            traceback.print_exc()
            return False, f"❌ Couldn't post the board: `{type(e).__name__}: {e}`"[:1800]

    async def _post_round(self, guild: discord.Guild, organizer: discord.Member, title: Optional[str],
                          channel=None, fallback=None) -> tuple[bool, str]:
        cfg = await get_cfg(guild.id)
        problems = config_problems(guild, cfg)
        board = channel or guild.get_channel(cfg.get("board_channel_id") or 0) or fallback
        reserves = guild.get_channel(cfg.get("reserves_channel_id") or 0)
        announce = guild.get_channel(cfg.get("announce_channel_id") or 0)
        role = guild.get_role(cfg.get("buyers_role_id") or 0)
        guide = guild.get_channel(cfg.get("guide_channel_id") or 0)
        live = guild.get_channel(cfg.get("live_channel_id") or 0)
        for obj, what in ((guide, "guide channel"), (live, "buyers' reserves list channel")):
            if obj is not None and not obj.permissions_for(guild.me).send_messages:
                problems.append(f"give me **Send Messages** in the {what}")
        if problems:
            return False, "❌ Not ready — run `?mass setup`:\n" + "\n".join(f"• {p}" for p in problems)
        if not isinstance(board, discord.TextChannel):
            return False, "❌ Tell me where to post the board: `?mass post #channel [title]`"
        bperms = board.permissions_for(guild.me)
        if not (bperms.view_channel and bperms.send_messages and bperms.embed_links):
            return False, f"❌ I need **View Channel, Send Messages** and **Embed Links** in {board.mention}."
        if await get_session(guild.id):
            return False, "❌ A round is already running. Close it with `?mass end` first."
        if await self.poketwo(guild) is None:
            return False, "❌ Pokétwo isn't in this server."

        slots, seen = [], set()
        for t in cfg["tiers"]:
            if tier_seats(t):         # reserve-only tier: seats without channels, nothing to buy
                slots += [new_slot(t["id"]) for _ in range(tier_seats(t))]
                continue
            for g in build_groups(guild, t["channels"]):        # ONE slot per category: the buyer buys all its channels
                dup = [c for c in g["channels"] if c in seen]
                if dup:
                    return False, f"❌ <#{dup[0]}> belongs to two tiers. Fix it in `?massconfig`."
                seen.update(g["channels"])
                slots.append(new_slot(t["id"], g))
        for i, x in enumerate(slots, 1):
            x["sid"] = f"s{i}"
        if len(slots) > MAX_SLOTS:
            return False, f"❌ {len(slots)} slots is too many — a board holds at most {MAX_SLOTS}."

        me = guild.me
        no_perm = [f"<#{c['id']}>" for s in slots for c in s["channels"] if not guild.get_channel(c["id"]).permissions_for(me).manage_roles]
        if no_perm:
            return False, "❌ I need **Manage Permissions** in these channels (to pause them): " + ", ".join(no_perm[:15])
        if not reserves.permissions_for(me).manage_roles:
            return False, f"❌ I need **Manage Permissions** in {reserves.mention} so the buyers role can talk there."
        try:
            await reserves.set_permissions(role, view_channel=True, send_messages=True, reason="Mass incense: current buyers may reserve")
        except discord.HTTPException as e:
            return False, f"❌ Couldn't give the buyers role access to {reserves.mention}: {e.text}"

        session = {
            "_id": uuid.uuid4().hex, "guild_id": guild.id, "organizer_id": organizer.id, "title": (title or cfg.get("board_title") or DEFAULT_BOARD_TITLE)[:80],
            "state": "open", "created_at": time.time(), "slots": slots,
            "tiers": [{**{k: t[k] for k in ("id", "name", "price", "extra", "auto")}, "price_text": t.get("price_text", ""), "role_id": t.get("role_id"), "buyer_role_id": t.get("buyer_role_id"), "seats": t.get("seats", 0)} for t in cfg["tiers"]],
            "board_channel_id": board.id, "board_message_id": 0, "reserves_channel_id": reserves.id, "announce_channel_id": announce.id,
            "guide_channel_id": guide.id if guide else None, "live_channel_id": live.id if live else None, "live_message_ids": [],
            "buyers_role_id": role.id, "max_slots_per_user": cfg["max_slots_per_user"], "organizer_reserves": cfg["organizer_reserves"],
            "free_grace_minutes": cfg["free_grace_minutes"], "ping_role_id": cfg.get("ping_role_id"),
            "incense_buyers_role_id": cfg.get("incense_buyers_role_id"),
            "auto": {}, "picked": {}, "gave": {}, "given": {}, "granted": [],
        }
        try:
            msg = await board.send(embed=build_board_embed(session), view=BoardView(session))
        except discord.HTTPException as e:
            return False, f"❌ I couldn't post the board in {board.mention}: {e.text}"
        session["board_message_id"] = msg.id
        await session_col.insert_one(session)
        await self.reload(guild.id)
        self.bot.add_view(BoardView(session), message_id=msg.id)

        # the INCENSE BUYERS role + the buyer role of every paid tier (all of them are unbought right now)
        ping_roles = {r.id: r for r in ([guild.get_role(cfg.get("incense_buyers_role_id") or 0)]
                                        + [guild.get_role(t.get("buyer_role_id") or 0) for t in cfg["tiers"] if t.get("price", 0) > 0]) if r}
        if ping_roles and toggle_on(cfg, "ping_start"):
            try:
                await board.send("Started org — come sign up now! " + " ".join(r.mention for r in ping_roles.values()),
                                 allowed_mentions=discord.AllowedMentions(roles=list(ping_roles.values())))
            except discord.HTTPException:
                pass
        ok = await self.give_role(organizer, session)
        await self.recalc_user(guild, session, organizer.id)
        await self.refresh_live(guild, session)
        text = f"✅ Slot board posted in {board.mention} ({plural(len(slots), 'slot')}). You (the organizer) got **{cfg['organizer_reserves']}** free reserve(s)."
        if not ok:
            text += f"\n⚠️ I couldn't give you {role.mention}. Give it to yourself so you can talk in {reserves.mention}."
        return True, text

    async def act_buy(self, guild: discord.Guild) -> tuple[bool, str]:
        async with self.lock(guild.id):
            session = await get_session(guild.id)
            if session is None:
                return False, "❌ There is no round."
            error = await self._begin_buying(guild, session)
        return (False, f"❌ {error}") if error else (True, "✅ Buy phase started.")

    async def act_announce(self, guild: discord.Guild) -> tuple[bool, str]:
        async with self.lock(guild.id):
            session = await get_session(guild.id)
            if session is None or session["state"] != "buying":
                return False, "❌ The buy phase isn't running."
            await self._announce(guild, session)
        return True, "✅ Reserves announced."

    async def act_pause(self, guild: discord.Guild) -> tuple[bool, str]:
        async with self.lock(guild.id):
            session = await get_session(guild.id)
            if session is None:
                return False, "❌ There is no round."
            if session["state"] != "running":
                return False, "❌ Incenses can only be paused while they are running."
            if session.get("paused_at"):
                return False, "⏸️ They are already paused. Use `?mass resume`."
            progress = ProgressMsg(self.announce_channel(guild, session))
            paused, failed = await self._pause_all(guild, session, progress)
            await session_col.update_one({"_id": session["_id"]}, {"$set": {"paused_at": time.time()}})
            session = await self.reload(guild.id)
            await self.refresh_board(guild, session)
            text = f"⏸️ Paused **{plural(paused, 'channel')}**. The paused time doesn't count — the incenses continue when the organizer resumes."
            if failed:
                text += f"\n⚠️ {failed} failed (check my permissions)."
            await progress.finish(text)
        return True, f"⏸️ Paused **{plural(paused, 'channel')}**." + (f" ⚠️ {failed} failed (check my permissions)." if failed else "")

    async def act_resume(self, guild: discord.Guild) -> tuple[bool, str]:
        async with self.lock(guild.id):
            session = await get_session(guild.id)
            if session is None:
                return False, "❌ There is no round."
            if session["state"] == "announced":
                await self._resume(guild, session)
                return True, "✅ Resumed."
            if session["state"] == "running" and session.get("paused_at"):
                paused_for = time.time() - session["paused_at"]
                await session_col.update_one({"_id": session["_id"]}, {"$set": {"ends_at": session["ends_at"] + paused_for}, "$unset": {"paused_at": ""}})
                session = await self.reload(guild.id)
                progress = ProgressMsg(self.announce_channel(guild, session))
                resumed, failed = await self._resume_channels(guild, session, progress)
                await self.refresh_board(guild, session)
                text = f"▶️ Resumed **{plural(resumed, 'incense channel')}**. They end <t:{int(session['ends_at'])}:R>."
                if failed:
                    text += f"\n⚠️ I couldn't restore Pokétwo's access in **{failed}** channel(s)."
                await progress.finish(text)
                return True, "✅ Resumed."
        return False, "❌ Nothing to resume (no announcement is waiting and nothing is paused)."

    async def act_need(self, guild: discord.Guild) -> tuple[bool, str]:
        """Pings, for every paid tier that is still unbought, THAT tier's buyer role (Rare Buyer, Regional Buyer, ...).
        A tier without a buyer role falls back to the general mass incense role."""
        session = await get_session(guild.id)
        if session is None or session["state"] != "open":
            return False, "❌ Sign-ups aren't open."
        open_paid = [t for t in session["tiers"] if t.get("price", 0) > 0
                     and any(x["tier_id"] == t["id"] and not x.get("user_id") for x in session["slots"])]
        if not open_paid:
            return False, "Every paid slot is already taken."
        board = self.board_channel(guild, session)
        if board is None:
            return False, "❌ I can't find the slot board channel."
        general = guild.get_role(session.get("incense_buyers_role_id") or (await get_cfg(guild.id)).get("incense_buyers_role_id") or 0)
        link = f"https://discord.com/channels/{guild.id}/{session['board_channel_id']}/{session['board_message_id']}"
        lines, roles, fallback = [], {}, False
        for t in open_paid:
            free = sum(1 for x in session["slots"] if x["tier_id"] == t["id"] and not x.get("user_id"))
            label = f"**{t['name']}**" + (f" ×{free}" if free > 1 else "")
            role = guild.get_role(t.get("buyer_role_id") or 0)
            if role:
                lines.append(f"{label} — {role.mention}")
                roles[role.id] = role
            else:
                lines.append(label)
                fallback = True
        if fallback and general:
            roles[general.id] = general
        text = (f"{general.mention} " if fallback and general else "") + f"We still need buyers to finish org! [Claim a slot]({link})\n" + "\n".join(lines)
        await board.send(text, allowed_mentions=discord.AllowedMentions(roles=list(roles.values())))
        return True, f"📢 Pinged in {board.mention}."

    async def act_end(self, guild: discord.Guild) -> tuple[bool, str]:
        async with self.lock(guild.id):
            session = await get_session(guild.id)
            if session is None:
                return False, "❌ There is no round."
            await self._finish(guild, session, "was closed by the organizer")
        return True, "🛑 Round closed."

    # ---------- commands ----------
    async def _send_status(self, ctx: commands.Context):
        session, cfg = await get_session(ctx.guild.id), await get_cfg(ctx.guild.id)
        staff = ctx.author.guild_permissions.manage_guild
        view = StatusView(self, ctx.author.id, session, staff)
        view.message = await ctx.reply(embed=build_status_embed(ctx.guild, session, cfg, ctx.author), view=view, mention_author=False)

    @commands.command(name="massconfig", aliases=["mconfig", "masssetup"],
                      description="Mass incense dashboard: readiness check and every setting on one screen (?mass setup = guided).")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def massconfig(self, ctx: commands.Context):
        cfg = await get_cfg(ctx.guild.id)
        view = ConfigView(ctx.author.id, cfg, self, None, ctx.guild)
        view.message = await ctx.reply(embed=build_config_embed(ctx.guild, cfg), view=view, mention_author=False)

    @commands.group(name="mass", aliases=["massinc"], invoke_without_command=True,
                    description="Mass incense: live status of the round (staff get control buttons). Sub-commands: setup (guided), post, buy, announce, pause, resume, need, assign, end. Dashboard: ?massconfig. Reserves: ?res add / remove / give.")
    @commands.guild_only()
    async def mass(self, ctx: commands.Context):
        await self._send_status(ctx)

    @mass.command(name="setup", aliases=["wizard"],
                  description="Guided, step-by-step setup: channels, roles, rules & timers, automation and tiers.")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def mass_setup(self, ctx: commands.Context):
        cfg = await get_cfg(ctx.guild.id)
        view = WizardView(ctx.author.id, cfg, self, None, ctx.guild, 0)
        view.message = await ctx.reply(embed=build_wizard_embed(ctx.guild, cfg, 0), view=view, mention_author=False)

    @mass.command(name="status", description="Show the round: progress, your channels, your reserves.")
    @commands.guild_only()
    async def mass_status(self, ctx: commands.Context):
        await self._send_status(ctx)

    @mass.command(name="post", aliases=["start"], description="Post the slot board and start a round: ?mass post #channel [title]")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def mass_post(self, ctx: commands.Context, *, text: Optional[str] = None):
        """?mass post #channel My title  — the channel is optional (default board channel from setup, else this channel)."""
        title, channel = (text or "").strip(), None
        m = re.match(r"<#(\d+)>\s*", title)               # only a real #channel mention counts, so a title like "general" stays a title
        if m:
            channel, title = ctx.guild.get_channel(int(m.group(1))), title[m.end():].strip()
            if not isinstance(channel, discord.TextChannel):
                return await ctx.reply("❌ Pick a text channel: `?mass post #channel [title]`", mention_author=False)
        _, reply = await self.act_post(ctx.guild, ctx.author, title or None, channel, ctx.channel)
        await ctx.reply(reply, mention_author=False)

    @mass.command(name="buy", description="Start the buy phase now, even if not every paid slot is taken.")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def mass_buy(self, ctx: commands.Context):
        await ctx.reply((await self.act_buy(ctx.guild))[1], mention_author=False)

    @mass.command(name="announce", description="Announce the reserves now, even if some channels are not bought yet.")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def mass_announce(self, ctx: commands.Context):
        await ctx.reply((await self.act_announce(ctx.guild))[1], mention_author=False)

    @mass.command(name="pause", description="Pause every running incense (Pokétwo loses View Channel there).")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def mass_pause(self, ctx: commands.Context):
        await ctx.reply((await self.act_pause(ctx.guild))[1], mention_author=False)

    @mass.command(name="resume", description="Resume the incenses now (skips the wait, or ends a ?mass pause).")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def mass_resume(self, ctx: commands.Context):
        await ctx.reply((await self.act_resume(ctx.guild))[1], mention_author=False)

    @mass.command(name="need", description="Ping the mass incense role: which paid tiers still need buyers.")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def mass_need(self, ctx: commands.Context):
        await ctx.reply((await self.act_need(ctx.guild))[1], mention_author=False)

    @mass.command(name="end", description="Close the round: restore Pokétwo's access and clean up (buyer roles / reserves as set in ?mass setup → Automation).")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def mass_end(self, ctx: commands.Context):
        await ctx.reply((await self.act_end(ctx.guild))[1], mention_author=False)

    async def reserve_give(self, ctx: commands.Context, member: discord.Member, *, pokemon: str):
        """?res give {user} {poke1}, {poke2}  (the command itself lives in pings.py)"""
        session = self.cache.get(ctx.guild.id)
        if session is None:
            return await ctx.reply("❌ There is no mass incense round.", mention_author=False)
        uid = ctx.author.id
        if uid not in participants(session):
            return await ctx.reply("❌ Only current buyers (and the organizer) can give reserves.", mention_author=False)
        if session["state"] not in ("open", "grace", "buying"):
            return await ctx.reply("❌ Reserves are closed — they were already announced.", mention_author=False)
        if member.bot or member.id == uid:
            return await ctx.reply("❌ Pick another member.", mention_author=False)
        pings = self.bot.get_cog("Pings")
        if pings is None:
            return await ctx.reply("❌ The reserve system isn't loaded.", mention_author=False)

        tokens = [re.sub(r"^all\s+", "", t.strip(), flags=re.I) for t in pokemon.split(",") if t.strip()]
        names, invalid = self.resolve_names(tokens)
        picked = list((session.get("picked") or {}).get(str(uid), []))
        gave = list((session.get("gave") or {}).get(str(uid), []))
        movable = [n for n in names if n in picked and n not in gave]
        refused = [n for n in names if n not in movable]
        shown = lambda n: f"**{pings._get_display_name(n)}**"
        lines = []
        if movable:
            had = set(await pings.get_user_reserves(ctx.guild.id, member.id))
            new = [n for n in movable if n not in had]
            await pings.remove_user_reserves(ctx.guild.id, uid, movable)
            await pings.add_user_reserves(ctx.guild.id, member.id, movable)
            prev_given = list((session.get("given") or {}).get(str(member.id), []))
            await session_col.update_one({"_id": session["_id"]}, {"$set": {
                f"gave.{uid}": list(dict.fromkeys(gave + movable)),               # it stays spent: giving doesn't refund the reserve
                f"given.{member.id}": list(dict.fromkeys(prev_given + new))}})    # what the receiver loses again when the round ends
            session = await self.reload(ctx.guild.id) or session
            await self.refresh_board(ctx.guild, session)
            lines += [f"Given {shown(n)} → {member.mention}" for n in movable]
        lines += [f"Could not give {shown(n)}: it isn't one of your picked reserves (or you already gave it)." for n in refused]
        lines += [f"Could not recognize `{i}`." for i in invalid]
        await ctx.reply("\n".join(lines) or "❌ Nothing to give.", mention_author=False)

    @mass.command(name="assign", description="Give a member a slot of a tier (sponsors, free slots, ...).")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def mass_assign(self, ctx: commands.Context, member: discord.Member, *, tier: str):
        async with self.lock(ctx.guild.id):
            session = await get_session(ctx.guild.id)
            if session is None:
                return await ctx.reply("❌ There is no round.", mention_author=False)
            wanted = tier.strip().lower()
            match = next((t for i, t in enumerate(session["tiers"], 1) if t["name"].lower() == wanted or str(i) == wanted), None) \
                or next((t for t in session["tiers"] if wanted in t["name"].lower()), None)
            if match is None:
                return await ctx.reply("❌ Unknown tier. Names: " + ", ".join(f"`{t['name']}`" for t in session["tiers"]), mention_author=False)
            slot, error = await self._claim_core(ctx.guild, member, match["id"], ignore_limit=True)
            if slot is None:
                return await ctx.reply(f"❌ {error}", mention_author=False)
            session = await self.reload(ctx.guild.id)
            await self.refresh_board(ctx.guild, session)
            await self._check_all_taken(ctx.guild, session)
        await self.send_guide(ctx.guild, session, member, slot)
        where = f"→ **{slot_cat(session, slot)}** {slot_done(slot)}/{slot_total(slot)}" if slot["channels"] else "(reserve-only seat)"
        await ctx.reply(f"✅ {member.mention} got **{match['name']}** {where}.", mention_author=False)


async def setup(bot: commands.Bot):
    await bot.add_cog(MassIncense(bot))
