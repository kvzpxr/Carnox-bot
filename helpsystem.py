"""Dynamic, two-level help system.

    ?help                  -> home: pick a CATEGORY from the drop-down
    (pick a category)      -> its sections (e.g. Moderation -> Channels / Categories / Members ...)
    (pick a section)       -> the commands of that section, neatly listed
    ?help <category>       -> opens a category directly   (e.g. `?help poketwo`, `?help economy`)
    ?help <section>        -> opens a section directly    (e.g. `?help giveaway`, `?help pings`)
    ?help <command>        -> detailed help for one command (aliases and sub-commands work too)

Nothing here hard-codes individual commands. Commands are placed by the folder / file they live in
(or by a simple rule such as "staff-only" or "name ends with config"), so renaming, adding or removing a
command shows up automatically. Anything that matches no section lands in an "Other" section.
"""
from __future__ import annotations

import difflib
import re
from typing import Callable, Iterable, NamedTuple

import discord
from discord.ext import commands

from view.theme import DARK_BLUE
from view import layout as ui

VIEW_TIMEOUT = 600   # menus stop working after 10 minutes
ADMIN_MARK = "🛡️"
PAGE_CHARS = 3300    # characters of command lines per page (embed descriptions hold 4096)
DESC_CLIP = 90       # characters of a command description shown in a list


# --------------------------------------------------------------------------- #
#  Introspection helpers
# --------------------------------------------------------------------------- #
def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9é]", "", text.lower())


def _keys(text: str) -> set[str]:
    n = _norm(text)
    if not n:
        return set()
    out = {n, n + "s"}
    if n.endswith("s") and len(n) > 3:
        out.add(n[:-1])
    return out


def _root(cmd: commands.Command) -> commands.Command:
    while cmd.parent is not None:
        cmd = cmd.parent
    return cmd


def _module_last(cmd: commands.Command) -> str:
    module = getattr(_root(cmd).callback, "__module__", "") or ""
    return module.split(".")[-1]


def _module_parts(cmd: commands.Command) -> list[str]:
    return (getattr(_root(cmd).callback, "__module__", "") or "").split(".")


def is_owner_command(cmd: commands.Command) -> bool:
    """Bot-owner commands: `extras={"owner": True}`, `owner` module, or an `is_owner` check."""
    if getattr(cmd, "extras", None) and cmd.extras.get("owner"):
        return True
    if _module_last(cmd) == "owner":
        return True
    return any("is_owner" in getattr(chk, "__qualname__", "") for chk in cmd.checks)


_ADMIN_CHECK_MARKERS = ("has_permissions", "has_guild_permissions", "has_role", "has_any_role")


def is_admin_command(cmd: commands.Command) -> bool:
    """True for staff-only commands (from checks / slash default_permissions, or `extras={"admin": ...}`)."""
    flag = cmd.extras.get("admin") if getattr(cmd, "extras", None) else None
    if flag is not None:
        return bool(flag)
    for chk in cmd.checks:
        if any(m in getattr(chk, "__qualname__", "") for m in _ADMIN_CHECK_MARKERS):
            return True
    app_cmd = getattr(cmd, "app_command", None)
    if app_cmd is not None and getattr(app_cmd, "default_permissions", None) is not None:
        return True
    if cmd.parent is not None:
        return is_admin_command(cmd.parent)
    return False


def required_permissions(cmd: commands.Command) -> list[str]:
    perms: list[str] = []
    for chk in cmd.checks:
        qual = getattr(chk, "__qualname__", "")
        if "has_permissions" in qual or "has_guild_permissions" in qual:
            for cell in getattr(chk, "__closure__", None) or ():
                try:
                    value = cell.cell_contents
                except ValueError:
                    continue
                if isinstance(value, dict) and value and all(isinstance(v, bool) for v in value.values()):
                    perms += [k.replace("_", " ").title() for k, v in value.items() if v]
    return list(dict.fromkeys(perms))


def short_description(cmd: commands.Command, limit: int = DESC_CLIP) -> str:
    text = ((cmd.description or cmd.help or "").strip().split("\n")[0]).strip()
    if not text or text == "…":
        return "No description yet."
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def usage_of(cmd: commands.Command, prefix: str) -> str:
    if cmd.usage:
        return cmd.usage
    sig = re.sub(r"=[^\]>]*(?=[\]>])", "", cmd.signature)  # hide default values
    return f"{prefix}{cmd.qualified_name} {sig}".strip()


def walk_subcommands(group: commands.Group) -> Iterable[commands.Command]:
    for sub in sorted(group.commands, key=lambda c: c.name):
        if sub.hidden or is_owner_command(sub):
            continue
        yield sub
        if isinstance(sub, commands.Group):
            yield from walk_subcommands(sub)


# --------------------------------------------------------------------------- #
#  Categories and their sections
# --------------------------------------------------------------------------- #
# key (= folder name) -> (label, emoji, description, names people may type)
CATEGORIES: dict[str, tuple[str, str, str, set[str]]] = {
    "moderation": ("Moderation", "🛡️", "Manage members, roles, channels, categories and messages",
                   {"moderation", "mod", "moderator", "staff"}),
    "utility":    ("Utility", "🧰", "Giveaways, tickets, verification, invites, applications and tools",
                   {"utility", "utilities", "utils", "util", "tools"}),
    "users":      ("Economy", "💰", "Your profile, money, shop and gambling & mini-games",
                   {"economy", "users", "user", "eco", "games", "game", "member", "members", "fun"}),
    "poketwo":    ("Poketwo", "🔴", "Spawns, locks, pings, hints, dex, starboards and every Pokétwo setting",
                   {"poketwo", "pokemon", "poke", "p2", "pokétwo"}),
    "core":       ("General", "📌", "Everything else", {"general", "core", "misc", "other"}),
}
CATEGORY_ORDER = ["moderation", "utility", "users", "poketwo", "core"]


class SubSpec(NamedTuple):
    key: str
    label: str
    emoji: str
    description: str
    match: Callable[[commands.Command], bool]
    prio: int = 50          # lower = checked first (display order is the order of the list)
    expand: bool = False    # list the sub-commands of each command one by one


def _in_file(*names: str) -> Callable[[commands.Command], bool]:
    return lambda c: _module_last(c) in names


def _is_config(c: commands.Command) -> bool:
    cog = c.cog.qualified_name if c.cog else ""
    return c.name.endswith("config") or cog.endswith("Config")


SECTIONS: dict[str, list[SubSpec]] = {
    "moderation": [
        SubSpec("channels", "Channels", "📺", "Create, rename, hide, lock and sync channels", _in_file("channels")),
        SubSpec("categories", "Categories", "🗂️", "Create, rename, hide and lock categories", _in_file("category")),
        SubSpec("members", "Members", "👥", "Bans, mutes, warnings, nicknames and member info", _in_file("members")),
        SubSpec("roles", "Roles", "🏷️", "Create, give, remove and delete roles", _in_file("role")),
        SubSpec("messages", "Messages", "💬", "Purge, pin, say, snipe, stickies and reminders", _in_file("message")),
    ],
    "utility": [
        SubSpec("giveaway", "Giveaway", "🎉", "Create, end and reroll giveaways", _in_file("giveaway")),
        SubSpec("tickets", "Tickets", "🎫", "Ticket panels and support tickets", _in_file("ticket")),
        SubSpec("verification", "Verification", "✅", "Verification panel, roles and code settings", _in_file("verify")),
        SubSpec("invites", "Invites", "📨", "Invite tracking and leaderboards", _in_file("invite")),
        SubSpec("applications", "Applications", "📝", "Staff / member applications", _in_file("apply")),
        SubSpec("roll", "Roll", "🎲", "Roll events", _in_file("roll")),
        SubSpec("guessthenumber", "Guess The Number", "🔢", "Guess-the-number events", _in_file("guessthenumber")),
        SubSpec("tools", "Tools", "🧰", "Small helpers and the all-config overview", _in_file("util")),
    ],
    "users": [
        SubSpec("economy", "Economy", "💰", "Profile, balance, shop, daily and banking", _in_file("economy")),
        SubSpec("gambling", "Gambling", "🎰", "Slots, blackjack, coinflip and more", _in_file("gamble")),
        SubSpec("games", "Games", "🎮", "Hunt, fish, beg and dig", _in_file("game")),
    ],
    "poketwo": [
        SubSpec("admin", "Admin Commands", "🛡️", "Staff-only Pokétwo commands (starboards, locks ...)",
                lambda c: is_admin_command(c), prio=20),
        SubSpec("normal", "Normal Commands", "👤", "Commands anyone can use",
                lambda c: True, prio=90),
        SubSpec("configs", "Configs", "⚙️", "Settings dashboards and toggles",
                _is_config, prio=10),
        SubSpec("set", "?set", "🔧", "The `set` hub and everything you can set with it",
                lambda c: c.name == "set", prio=0, expand=True),
        SubSpec("pings", "Pings", "🔔", "Shiny hunt, collection, type & region pings, AFK and reserves",
                _in_file("pings"), prio=5),
    ],
}


class Section:
    def __init__(self, spec: SubSpec):
        self.spec = spec
        self.commands: list[commands.Command] = []

    key = property(lambda self: self.spec.key)
    label = property(lambda self: self.spec.label)
    emoji = property(lambda self: self.spec.emoji)
    description = property(lambda self: self.spec.description)


class Category:
    def __init__(self, key: str):
        self.key = key
        self.label, self.emoji, self.description, self.names = CATEGORIES[key]
        self.sections: list[Section] = []
        self.commands: list[commands.Command] = []

    def section(self, key: str) -> Section | None:
        return next((s for s in self.sections if s.key == key), None)

    @property
    def staff_count(self) -> int:
        return sum(1 for c in self.commands if is_admin_command(c) and not is_owner_command(c))


def _category_key(cmd: commands.Command) -> str:
    root = _root(cmd)
    parts = _module_parts(root)
    if len(parts) >= 3 and parts[0] == "cogs" and parts[1] in CATEGORIES:
        return parts[1]
    return "core"


class Catalog:
    """Built fresh on every help call, so it is always in sync with the live bot."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.categories: dict[str, Category] = {}
        self._where: dict[int, tuple[Category, Section]] = {}
        buckets: dict[str, Category] = {}

        for cmd in bot.commands:
            if cmd.hidden or cmd.name == "help" or is_owner_command(cmd):
                continue
            buckets.setdefault(_category_key(cmd), Category(_category_key(cmd))).commands.append(cmd)

        for key in CATEGORY_ORDER:
            cat = buckets.get(key)
            if cat is None:
                continue
            cat.commands.sort(key=lambda c: c.name)
            specs = SECTIONS.get(key, [])
            sections = {s.key: Section(s) for s in specs}
            other = Section(SubSpec("other", "Other", "📦", "Everything else", lambda c: True))
            for cmd in cat.commands:
                chosen = next((sp for sp in sorted(specs, key=lambda s: s.prio) if sp.match(cmd)), None)
                target = sections[chosen.key] if chosen else other
                target.commands.append(cmd)
            cat.sections = [s for s in (*sections.values(), other) if s.commands]
            for sec in cat.sections:
                for cmd in sec.commands:
                    self._where[id(cmd)] = (cat, sec)
            self.categories[key] = cat

    def locate(self, cmd: commands.Command) -> tuple[Category, Section] | None:
        return self._where.get(id(_root(cmd)))

    def find_command(self, query: str) -> commands.Command | None:
        cmd = self.bot.get_command(query)
        if cmd is None or cmd.hidden or is_owner_command(cmd) or is_owner_command(_root(cmd)):
            return None
        return cmd

    def find_category(self, query: str) -> Category | None:
        wanted = _keys(query)
        for cat in self.categories.values():
            if wanted & {k for n in cat.names for k in _keys(n)} or wanted & _keys(cat.label):
                return cat
        return None

    def find_section(self, query: str) -> tuple[Category, Section] | None:
        wanted = _keys(query)
        for cat in self.categories.values():
            for sec in cat.sections:
                if wanted & (_keys(sec.label) | _keys(sec.key)):
                    return cat, sec
        return None

    def suggestions(self, query: str, limit: int = 4) -> list[str]:
        pool = {c.name for c in self.bot.commands if not c.hidden and not is_owner_command(c)}
        pool |= {a for c in self.bot.commands if not c.hidden and not is_owner_command(c) for a in c.aliases}
        pool |= {c.label.lower() for c in self.categories.values()}
        pool |= {s.label.lower() for c in self.categories.values() for s in c.sections}
        return difflib.get_close_matches(query.lower(), sorted(pool), n=limit, cutoff=0.55)


# --------------------------------------------------------------------------- #
#  Embed builders
# --------------------------------------------------------------------------- #
def _names(cmds: list[commands.Command], limit: int = 7) -> str:
    shown = " ".join(f"`{c.name}`" for c in cmds[:limit])
    return shown + (f" +{len(cmds) - limit} more" if len(cmds) > limit else "")


def home_embed(catalog: Catalog, prefix: str) -> discord.Embed:
    total = sum(len(c.commands) for c in catalog.categories.values())
    embed = discord.Embed(
        title="📚 Help Menu",
        description=(f"**{total}** commands · prefix `{prefix}` · slash commands (`/`) work for most too.\n"
                     f"Choose a category from the menu below."),
        color=DARK_BLUE,
    )
    for cat in catalog.categories.values():
        embed.add_field(name=f"{cat.emoji} {cat.label}", value=f"{cat.description}\n*{len(cat.commands)} commands*",
                        inline=True)
    embed.set_footer(text=f"{prefix}help <command> for details on one command")
    return embed


def category_embed(cat: Category, prefix: str) -> discord.Embed:
    embed = discord.Embed(
        title=f"{cat.emoji} {cat.label}",
        description=f"{cat.description}\n\nChoose a section from the second menu below.",
        color=DARK_BLUE,
    )
    for sec in cat.sections:
        embed.add_field(name=f"{sec.emoji} {sec.label} · {len(sec.commands)}",
                        value=f"{sec.description}\n{_names(sec.commands)}", inline=False)
    embed.set_footer(text=f"{len(cat.commands)} commands · {ADMIN_MARK} = staff command")
    return embed


# Related commands are listed together, under a small heading, with a divider line between the groups.
# A group is (heading, [command names in display order]) or (heading, predicate).
# Commands that fit no group (e.g. brand-new ones) land in a "📦 Other" group, so nothing is ever hidden.
# A section without an entry here is split automatically into "Commands" and "Configs".
GROUPS: dict[tuple[str, str], list[tuple[str, list[str] | Callable[[commands.Command], bool]]]] = {
    ("moderation", "channels"): [
        ("🛠️ Create & Manage", ["createchannel", "renamechannel", "deletechannel"]),
        ("👁️ Visibility", ["hidechannel", "unhidechannel"]),
        ("🔒 Locking", ["lockchannel", "unlockchannel"]),
        ("🔄 Permissions", ["syncallcategory", "syncthiscategory"]),
    ],
    ("moderation", "categories"): [
        ("🛠️ Create & Manage", ["createcategory", "renamecategory", "deletecategory"]),
        ("👁️ Visibility", ["hidecategory", "unhidecategory"]),
        ("🔒 Locking", ["lockcategory", "unlockcategory"]),
    ],
    ("moderation", "members"): [
        ("🔨 Bans & Kicks", ["ban", "kick"]),
        ("🔇 Mutes & Timeouts", ["mute", "unmute", "timeout"]),
        ("⚠️ Warnings", ["warn", "warnings"]),
        ("✏️ Nicknames", ["nickname", "nicknamereset"]),
        ("🔎 Info", ["whois", "membercount"]),
        ("⚙️ Configs", ["serverconfig", "joinsconfig", "automodconfig"]),
    ],
    ("moderation", "roles"): [
        ("🛠️ Create & Delete", ["createrole", "deleterole"]),
        ("➕ Give & Remove", ["giverole", "removerole"]),
        ("⚙️ Configs", ["reactroleconfig"]),
    ],
    ("moderation", "messages"): [
        ("🧹 Manage Messages", ["purge", "pin", "unpin", "snipe", "messageinfo"]),
        ("💬 Send & React", ["say", "react", "message"]),
        ("📌 Sticky", ["stickmessage", "unstick", "stickreaction", "unstickreaction", "sticks"]),
        ("⏰ Reminders", ["remind", "reminders", "deletereminder"]),
    ],
    ("utility", "giveaway"): [
        ("🎁 Run a Giveaway", ["giveawaycreate", "giveawayend", "giveawayreroll", "giveawaydelete"]),
        ("⚙️ Configs", ["giveawayconfig"]),
    ],
    ("utility", "invites"): [
        ("📊 Check", ["invites", "invitelb", "invitelogs"]),
        ("🛠️ Manage", ["invitetoggle", "addinvites", "removeinvites", "resetinvite"]),
    ],
    ("utility", "tools"): [
        ("🧰 Tools", ["ping", "color", "timedifference"]),
        ("⚙️ Configs", ["viewallconfig"]),
    ],
    ("users", "economy"): [
        ("👤 Account", ["start", "profile", "balance", "level"]),
        ("💵 Money", ["daily", "transfer", "deposit", "withdraw", "interest", "timedeposit"]),
        ("🛒 Shop & Zoo", ["shop", "buy", "sell", "zoo"]),
    ],
    ("poketwo", "pings"): [
        ("✨ Shiny Hunt, Collection & Reserve", ["shinyhunt", "collection", "reserve"]),
        ("🌍 Type & Region Pings", ["typeping", "regionping"]),
        ("😴 AFK", ["afk"]),
    ],
    ("poketwo", "normal"): [
        ("🔒 Locking", ["lock", "unlock"]),
        ("🎯 Catches", ["catches", "catchleaderboard"]),
        ("🧰 Pokémon Tools", ["dex", "recognize", "extract"]),
    ],
    ("poketwo", "set"): [
        ("🏷️ Ping Roles", lambda c: c.name.endswith("role")),
        ("⭐ Starboards", lambda c: c.name.endswith("board")),
    ],
}


def _group_entries(cat: Category, sec: Section, entries: list[commands.Command]) -> list[tuple[str | None, list[commands.Command]]]:
    specs = GROUPS.get((cat.key, sec.key))
    if specs is None:
        configs = [c for c in entries if _is_config(c)]
        rest = [c for c in entries if not _is_config(c)]
        if configs and rest:
            return [("📋 Commands", rest), ("⚙️ Configs", configs)]
        return [(None, entries)]

    used: set[int] = set()
    result: list[tuple[str | None, list[commands.Command]]] = []
    for title, matcher in specs:
        if callable(matcher):
            group = [c for c in entries if id(c) not in used and matcher(c)]
        else:
            group = [c for c in entries if id(c) not in used and c.name in matcher]
            group.sort(key=lambda c: matcher.index(c.name))
        used.update(id(c) for c in group)
        if group:
            result.append((title, group))
    leftovers = [c for c in entries if id(c) not in used]
    if leftovers:
        result.append(("📦 Other", leftovers))
    return result


def _command_item(cmd: commands.Command, prefix: str, show_subs: bool = True) -> str:
    mark = f" {ADMIN_MARK}" if is_admin_command(cmd) and not is_owner_command(cmd) else ""
    text = f"▸ **{prefix}{cmd.qualified_name}**{mark}\n　{short_description(cmd)}"
    if show_subs and isinstance(cmd, commands.Group):
        top = [s for s in cmd.commands if not s.hidden]
        if top:
            top.sort(key=lambda c: c.name)
            text += "\n　↳ " + " ".join(f"`{s.name}`" for s in top[:8]) + (" …" if len(top) > 8 else "")
    return text


def section_pages(cat: Category, sec: Section, prefix: str) -> list[discord.Embed]:
    """The commands of one section: grouped by type, groups separated by a divider line."""
    if sec.spec.expand:   # e.g. `?set`: list what you can do WITH the command, not the command itself
        entries = [s for c in sec.commands if isinstance(c, commands.Group) for s in walk_subcommands(c)]
        entries = entries or list(sec.commands)
    else:
        entries = list(sec.commands)
    show_subs = not sec.spec.expand

    # 1) turn every group into one or more text blocks that fit a page
    blocks: list[str] = []
    for title, group in _group_entries(cat, sec, entries):
        items = [_command_item(c, prefix, show_subs) for c in group]
        chunk, size, part = [], 0, 1
        for item in items:
            if chunk and size + len(item) > PAGE_CHARS - 200:
                blocks.append(ui.section(title + ("" if part == 1 else " (cont.)"), "\n".join(chunk)) if title else "\n".join(chunk))
                chunk, size, part = [], 0, part + 1
            chunk.append(item)
            size += len(item) + 1
        blocks.append(ui.section(title + ("" if part == 1 else " (cont.)"), "\n".join(chunk)) if title else "\n".join(chunk))

    # 2) pack the blocks into pages
    pages, current, size = [], [], 0
    for block in blocks:
        if current and size + len(block) + len(ui.DIV) > PAGE_CHARS:
            pages.append(current)
            current, size = [], 0
        current.append(block)
        size += len(block) + len(ui.DIV) + 2
    pages.append(current or ["No commands here."])

    multi_section = len(cat.sections) > 1
    title = f"{cat.emoji} {cat.label}" + (f" › {sec.emoji} {sec.label}" if multi_section else "")
    intro = f"*{sec.description}*"
    if sec.spec.expand:
        intro += f"\nUse them as `{prefix}set <option>`."
    embeds = []
    for i, page in enumerate(pages, 1):
        embed = discord.Embed(
            title=title + (f"  ({i}/{len(pages)})" if len(pages) > 1 else ""),
            description=(intro + "\n\n" if i == 1 else "") + f"\n{ui.DIV}\n".join(page),
            color=DARK_BLUE,
        )
        embed.set_footer(text=f"{len(entries)} commands · {ADMIN_MARK} = staff · {prefix}help <command> for details")
        embeds.append(embed)
    return embeds


def command_embed(cmd: commands.Command, prefix: str, where: str | None = None) -> discord.Embed:
    owner = is_owner_command(cmd)
    admin = is_admin_command(cmd) and not owner
    embed = discord.Embed(
        title=f"📖 {prefix}{cmd.qualified_name}" + (f"  {ADMIN_MARK}" if admin else "") + ("  👑" if owner else ""),
        description=(cmd.description or cmd.help or "No description yet.").strip() or "No description yet.",
        color=DARK_BLUE,
    )
    embed.add_field(name="Usage", value=f"`{usage_of(cmd, prefix)}`", inline=False)
    if cmd.aliases:
        embed.add_field(name="Aliases", value=", ".join(f"`{a}`" for a in cmd.aliases), inline=False)
    perms = required_permissions(cmd)
    if perms:
        embed.add_field(name="Required permissions", value=", ".join(f"`{p}`" for p in perms), inline=False)
    elif owner:
        embed.add_field(name="Access", value="Bot owner only.", inline=False)
    elif admin:
        embed.add_field(name="Access", value="Staff only.", inline=False)
    if isinstance(cmd, commands.Group):
        lines = [f"`{prefix}{s.qualified_name}` — {short_description(s)}" for s in walk_subcommands(cmd)]
        if lines:
            embed.add_field(name="Sub-commands", value="\n".join(lines)[:1024], inline=False)
    if where:
        embed.set_footer(text=f"Category: {where}")
    return embed


# --------------------------------------------------------------------------- #
#  The menu
# --------------------------------------------------------------------------- #
class _OwnedView(discord.ui.View):
    def __init__(self, author: discord.abc.User):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.author = author
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            await interaction.response.send_message(
                "❌ This help menu belongs to someone else — run the help command yourself.", ephemeral=True)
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


class HelpMenuView(_OwnedView):
    """Home -> category -> section. A drop-down for each level, plus ◀ ▶ Back Home buttons."""

    def __init__(self, author, catalog: Catalog, prefix: str, cat_key: str | None = None, sec_key: str | None = None):
        super().__init__(author)
        self.catalog = catalog
        self.prefix = prefix
        self.cat_key = cat_key
        self.sec_key = sec_key
        self.page = 0
        self.pages: list[discord.Embed] = []
        self._render()

    # -- state -------------------------------------------------------------
    @property
    def cat(self) -> Category | None:
        return self.catalog.categories.get(self.cat_key) if self.cat_key else None

    @property
    def sec(self) -> Section | None:
        return self.cat.section(self.sec_key) if self.cat and self.sec_key else None

    def current_embed(self) -> discord.Embed:
        return self.pages[self.page]

    def _render(self):
        cat = self.cat
        if cat is not None and self.sec_key is None and len(cat.sections) == 1:
            self.sec_key = cat.sections[0].key            # nothing to choose from: show the commands directly
        if cat is None:
            self.cat_key = self.sec_key = None
            self.pages = [home_embed(self.catalog, self.prefix)]
        elif self.sec is None:
            self.sec_key = None
            self.pages = [category_embed(cat, self.prefix)]
        else:
            self.pages = section_pages(cat, self.sec, self.prefix)
        self.page = max(0, min(self.page, len(self.pages) - 1))
        self._rebuild_items()

    def _rebuild_items(self):
        self.clear_items()
        cat = self.cat

        cat_select = discord.ui.Select(
            placeholder="📂 Choose a category…", row=0,
            options=[discord.SelectOption(label=c.label, value=c.key, emoji=c.emoji,
                                          description=f"{len(c.commands)} commands", default=c.key == self.cat_key)
                     for c in self.catalog.categories.values()])
        cat_select.callback = self._on_category
        self.add_item(cat_select)

        if cat is not None and len(cat.sections) > 1:
            sec_select = discord.ui.Select(
                placeholder=f"📁 Choose a {cat.label} section…", row=1,
                options=[discord.SelectOption(label=s.label, value=s.key, emoji=s.emoji,
                                              description=f"{len(s.commands)} commands", default=s.key == self.sec_key)
                         for s in cat.sections])
            sec_select.callback = self._on_section
            self.add_item(sec_select)

        if len(self.pages) > 1:
            prev_btn = discord.ui.Button(emoji="◀️", style=discord.ButtonStyle.secondary, row=2,
                                         disabled=self.page == 0)
            prev_btn.callback = self._on_prev
            next_btn = discord.ui.Button(emoji="▶️", style=discord.ButtonStyle.secondary, row=2,
                                         disabled=self.page >= len(self.pages) - 1)
            next_btn.callback = self._on_next
            self.add_item(prev_btn)
            self.add_item(next_btn)
        if self.sec_key is not None and cat is not None and len(cat.sections) > 1:
            back = discord.ui.Button(label="Back", emoji="↩️", style=discord.ButtonStyle.secondary, row=2)
            back.callback = self._on_back
            self.add_item(back)
        if cat is not None:
            home = discord.ui.Button(label="Home", emoji="🏠", style=discord.ButtonStyle.primary, row=2)
            home.callback = self._on_home
            self.add_item(home)

    async def _show(self, interaction: discord.Interaction):
        self.catalog = Catalog(interaction.client)      # picks up renamed / added commands while the menu is open
        self._render()
        await interaction.response.edit_message(embed=self.current_embed(), view=self)

    # -- callbacks ---------------------------------------------------------
    async def _on_category(self, interaction: discord.Interaction):
        self.cat_key, self.sec_key, self.page = interaction.data["values"][0], None, 0
        await self._show(interaction)

    async def _on_section(self, interaction: discord.Interaction):
        self.sec_key, self.page = interaction.data["values"][0], 0
        await self._show(interaction)

    async def _on_prev(self, interaction: discord.Interaction):
        self.page -= 1
        await self._show(interaction)

    async def _on_next(self, interaction: discord.Interaction):
        self.page += 1
        await self._show(interaction)

    async def _on_back(self, interaction: discord.Interaction):
        self.sec_key, self.page = None, 0
        await self._show(interaction)

    async def _on_home(self, interaction: discord.Interaction):
        self.cat_key = self.sec_key = None
        self.page = 0
        await self._show(interaction)


class CommandMenuLink(_OwnedView):
    """Shown under a command's help: opens the section that command belongs to."""

    def __init__(self, author, catalog: Catalog, prefix: str, cat: Category, sec: Section):
        super().__init__(author)
        self.catalog, self.prefix, self.cat, self.sec = catalog, prefix, cat, sec
        self.open_btn.label = f"More in {cat.label}" + (f" › {sec.label}" if len(cat.sections) > 1 else "")
        self.open_btn.emoji = sec.emoji if len(cat.sections) > 1 else cat.emoji

    @discord.ui.button(label="More", style=discord.ButtonStyle.secondary)
    async def open_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        menu = HelpMenuView(self.author, self.catalog, self.prefix, self.cat.key, self.sec.key)
        menu.message = self.message
        await interaction.response.edit_message(embed=menu.current_embed(), view=menu)
        self.stop()


# --------------------------------------------------------------------------- #
#  The HelpCommand itself
# --------------------------------------------------------------------------- #
class CustomHelpCommand(commands.HelpCommand):
    def __init__(self):
        super().__init__(command_attrs={
            "help": "Browse every command. Use `help <command>`, `help <category>` or `help <section>`.",
            "usage": "?help [command | category | section]",
            "aliases": ["h", "commands"],
        })

    async def command_callback(self, ctx: commands.Context, *, command: str | None = None):
        await self.prepare_help_command(ctx, command)
        prefix = ctx.clean_prefix
        catalog = Catalog(ctx.bot)

        async def open_menu(cat_key=None, sec_key=None):
            view = HelpMenuView(ctx.author, catalog, prefix, cat_key, sec_key)
            view.message = await ctx.send(embed=view.current_embed(), view=view)

        if not command or not command.strip():
            return await open_menu()

        query = command.strip().lstrip(prefix).strip()
        forced = False                                   # `?help cat poketwo` skips the command lookup
        m = re.match(r"^(cat|category|section)\s+(.+)$", query, re.IGNORECASE)
        if m:
            query, forced = m.group(2).strip(), True

        cmd = None if forced else catalog.find_command(query)
        cat = catalog.find_category(query)

        if cmd is not None and not (cat is not None and cmd.parent is None and _norm(query) == _norm(cat.label)):
            where = catalog.locate(cmd)
            label = None
            if where:
                label = where[0].label + (f" › {where[1].label}" if len(where[0].sections) > 1 else "")
            embed = command_embed(cmd, prefix, label)
            if where and cmd.parent is None:
                view = CommandMenuLink(ctx.author, catalog, prefix, *where)
                view.message = await ctx.send(embed=embed, view=view)
            else:
                await ctx.send(embed=embed)
            return

        if cat is not None:
            return await open_menu(cat.key)

        found = catalog.find_section(query)
        if found:
            return await open_menu(found[0].key, found[1].key)

        await self._not_found(ctx, catalog, query, prefix)

    async def _not_found(self, ctx, catalog: Catalog, query: str, prefix: str):
        guesses = catalog.suggestions(query)
        desc = f"There is no command, category or section called `{query}`."
        if guesses:
            desc += "\n\nDid you mean: " + ", ".join(f"`{g}`" for g in guesses) + "?"
        desc += f"\n\nUse `{prefix}help` to browse everything."
        await ctx.send(embed=discord.Embed(title="❌ Nothing found", description=desc, color=discord.Color.red()))

    async def send_error_message(self, error: str):
        await self.get_destination().send(
            embed=discord.Embed(title="❌ Error", description=error, color=discord.Color.red()))
