import asyncio
import json
import re
import typing
from pathlib import Path
import os
from dotenv import load_dotenv

import discord
from discord import app_commands
from view.theme import DARK_BLUE
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorClient

# Load environment variables
load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]

shinyhunt_col = db["shinyhunt_ping"]
collection_col = db["collection_ping"]
type_col = db["type_ping"]
region_col = db["region_ping"]
reserves_col = db["reserve_ping"]
toggles_col = db["p2_config"]
afk_col = db["afk_status"]

# ---------------------------------------------------------
# PATH CONFIGURATION & CONSTANTS
# ---------------------------------------------------------
COG_DIR = Path(__file__).parent
DATA_DIR = COG_DIR / "data"
RARE_PATH = DATA_DIR / "rare.json"
REGIONAL_PATH = DATA_DIR / "regional.json"
EEVOS_PATH = DATA_DIR / "eevos.json"
GMAX_PATH = DATA_DIR / "gigantamax.json"
VARIANTS_PATH = DATA_DIR / "pokemonvar.json"
POKEINFO_PATH = DATA_DIR / "pokeinfo.json"
PARADOX_PATH = DATA_DIR / "paradox.json"
ALT_NAME_PATH = DATA_DIR / "alt_name.json"
CONVERTS_PATH = DATA_DIR / "converts.json"

ALL_TYPES = [
    "Normal", "Fire", "Water", "Grass", "Electric", "Ice",
    "Fighting", "Poison", "Ground", "Flying", "Psychic", "Bug",
    "Rock", "Ghost", "Dragon", "Steel", "Fairy", "Dark"
]

ALL_REGIONS = [
    "Kanto", "Johto", "Hoenn", "Sinnoh", "Unova",
    "Kalos", "Alola", "Galar", "Hisui", "Paldea"
]


def get_or_create_set_group(bot: commands.Bot) -> commands.Group:
    cmd = bot.get_command("set")
    if cmd and isinstance(cmd, commands.Group):
        return cmd

    @commands.group(description="Configuration hub for ping roles and starboards. Use ?set <option>.", name="set", invoke_without_command=True)
    @commands.has_permissions(manage_guild=True)
    async def set_group(ctx: commands.Context):
        if ctx.invoked_subcommand is None:
            embed = discord.Embed(
                title="⚙️ Configuration Commands (?set)",
                description=(
                    "**Role Settings:**\n"
                    "• `?set rarole [@role|clear]` - Set Rare Ping Role\n"
                    "• `?set regrole [@role|clear]` - Set Regional Ping Role\n"
                    "• `?set gmaxrole [@role|clear]` - Set GMax Ping Role\n"
                    "• `?set eevosrole [@role|clear]` - Set Eevos Ping Role\n"
                    "• `?set paradoxrole [@role|clear]` - Set Paradox Ping Role\n"
                    "• `?set resrole [@role|clear]` - Set Reserve Admin Role\n\n"
                    "**Starboard Settings:**\n"
                    "• `?set starboard [#channel|clear]` - Unified Starboard (or view all)\n"
                    "• `?set rareboard [#channel|clear]` - Rare Starboard\n"
                    "• `?set regionalboard [#channel|clear]` - Regional Starboard\n"
                    "• `?set shinyboard [#channel|clear]` - Shiny Starboard\n"
                    "• `?set gmaxboard [#channel|clear]` - Gigantamax Starboard\n"
                    "• `?set highivboard [#channel|clear]` - High IV (>90%) Starboard\n"
                    "• `?set lowivboard [#channel|clear]` - Low IV (<10%) Starboard"
                ),
                color=DARK_BLUE
            )
            await ctx.send(embed=embed)

    bot.add_command(set_group)
    return set_group


# ---------------------------------------------------------
# INTERACTIVE VIEWS
# ---------------------------------------------------------

class AFKView(discord.ui.View):
    def __init__(self, user_id: int, doc: dict):
        super().__init__(timeout=600.0)
        self.user_id = user_id
        self.doc = doc

        self.btn_afk_item = self.children[0]
        self.btn_sh_item = self.children[1]
        self.btn_cl_item = self.children[2]
        self.btn_tp_item = self.children[3]
        self.btn_rp_item = self.children[4]

        self._update_button_styles()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("❌ This AFK menu is for another user!", ephemeral=True)
            return False
        return True

    def build_embed(self) -> discord.Embed:
        afk_status = self.doc.get("afk", False)
        settings = self.doc.get("settings", {"sh": False, "col": False, "type": False, "region": False})

        embed = discord.Embed(
            title="💤 AFK & Ping Settings",
            color=DARK_BLUE
        )

        if afk_status:
            embed.description = (
                f"**AFK Status:** `AFK` 💤\n\n"
                f"**Ping Preferences While AFK:**\n"
                f"• **Shiny Hunt (SH):** {'`ENABLED` ✅' if settings.get('sh') else '`DISABLED` ❌'}\n"
                f"• **Collection (CL):** {'`ENABLED` ✅' if settings.get('col') else '`DISABLED` ❌'}\n"
                f"• **Type (TP):** {'`ENABLED` ✅' if settings.get('type') else '`DISABLED` ❌'}\n"
                f"• **Region (RP):** {'`ENABLED` ✅' if settings.get('region') else '`DISABLED` ❌'}\n\n"
                f"*Click the buttons below or use `?afk <sh|cl|tp|rp>` to toggle settings.*"
            )
        else:
            embed.description = (
                f"**AFK Status:** `ACTIVE` 🟢\n\n"
                f"*Turn on AFK mode to view and manage ping preferences while away.*"
            )
        return embed

    def _update_button_styles(self):
        afk_status = self.doc.get("afk", False)
        settings = self.doc.get("settings", {"sh": False, "col": False, "type": False, "region": False})

        self.clear_items()

        self.btn_afk_item.label = f"AFK: {'ON' if afk_status else 'OFF'}"
        self.btn_afk_item.style = discord.ButtonStyle.danger if afk_status else discord.ButtonStyle.secondary
        self.add_item(self.btn_afk_item)

        if afk_status:
            self.btn_sh_item.label = f"SH: {'ON' if settings.get('sh') else 'OFF'}"
            self.btn_sh_item.style = discord.ButtonStyle.success if settings.get('sh') else discord.ButtonStyle.secondary
            self.add_item(self.btn_sh_item)

            self.btn_cl_item.label = f"CL: {'ON' if settings.get('col') else 'OFF'}"
            self.btn_cl_item.style = discord.ButtonStyle.success if settings.get('col') else discord.ButtonStyle.secondary
            self.add_item(self.btn_cl_item)

            self.btn_tp_item.label = f"TP: {'ON' if settings.get('type') else 'OFF'}"
            self.btn_tp_item.style = discord.ButtonStyle.success if settings.get('type') else discord.ButtonStyle.secondary
            self.add_item(self.btn_tp_item)

            self.btn_rp_item.label = f"RP: {'ON' if settings.get('region') else 'OFF'}"
            self.btn_rp_item.style = discord.ButtonStyle.success if settings.get('region') else discord.ButtonStyle.secondary
            self.add_item(self.btn_rp_item)

    async def _toggle_setting(self, interaction: discord.Interaction, field: str):
        if field == "afk":
            new_val = not self.doc.get("afk", False)
            if new_val:
                await afk_col.update_one({"user_id": self.user_id}, {"$set": {"afk": True}}, upsert=True)
            else:
                # AFK turned off -> nothing to remember, so the document is deleted (its ping preferences go with it)
                await afk_col.delete_one({"user_id": self.user_id})
                self.doc.pop("settings", None)
            self.doc["afk"] = new_val
        else:
            curr_settings = self.doc.get("settings", {"sh": False, "col": False, "type": False, "region": False})
            new_val = not curr_settings.get(field, False)
            await afk_col.update_one({"user_id": self.user_id}, {"$set": {f"settings.{field}": new_val}}, upsert=True)
            if "settings" not in self.doc:
                self.doc["settings"] = {}
            self.doc["settings"][field] = new_val

        self._update_button_styles()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="AFK", row=0)
    async def btn_afk(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle_setting(interaction, "afk")

    @discord.ui.button(label="SH", row=1)
    async def btn_sh(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle_setting(interaction, "sh")

    @discord.ui.button(label="CL", row=1)
    async def btn_cl(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle_setting(interaction, "col")

    @discord.ui.button(label="TP", row=1)
    async def btn_tp(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle_setting(interaction, "type")

    @discord.ui.button(label="RP", row=1)
    async def btn_rp(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle_setting(interaction, "region")


class CollectionPaginatorView(discord.ui.View):
    def __init__(self, author_id: int, title: str, items: list[str], get_display_name_fn, per_page: int = 30):
        super().__init__(timeout=600.0)
        self.author_id = author_id
        self.title = title
        self.items = items
        self.get_display_name = get_display_name_fn
        self.per_page = per_page
        self.current_page = 0
        self.max_pages = max(1, (len(items) + per_page - 1) // per_page)
        self._update_buttons()

    def _update_buttons(self):
        self.prev_button.disabled = (self.current_page == 0)
        self.next_button.disabled = (self.current_page >= self.max_pages - 1)

    def get_embed(self) -> discord.Embed:
        start_idx = self.current_page * self.per_page
        end_idx = start_idx + self.per_page
        page_items = self.items[start_idx:end_idx]

        formatted = "\n".join(f"• **{self.get_display_name(p)}**" for p in page_items)
        embed = discord.Embed(
            title=f"{self.title} ({len(self.items)})",
            description=formatted,
            color=DARK_BLUE
        )
        embed.set_footer(text=f"Page {self.current_page + 1} of {self.max_pages}")
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ This menu is not for you!", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="◀", style=discord.ButtonStyle.primary, custom_id="prev_page_cl")
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.current_page > 0:
            self.current_page -= 1
            self._update_buttons()
            await interaction.response.edit_message(embed=self.get_embed(), view=self)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.primary, custom_id="next_page_cl")
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.current_page < self.max_pages - 1:
            self.current_page += 1
            self._update_buttons()
            await interaction.response.edit_message(embed=self.get_embed(), view=self)


class ReservePaginatorView(discord.ui.View):
    def __init__(self, author_id: int, title: str, items: list[str], get_display_name_fn=None, per_page: int = 30):
        super().__init__(timeout=600.0)
        self.author_id = author_id
        self.title = title
        self.items = items
        self.get_display_name = get_display_name_fn
        self.per_page = per_page
        self.current_page = 0
        self.max_pages = max(1, (len(items) + per_page - 1) // per_page)
        self._update_buttons()

    def _update_buttons(self):
        self.prev_button.disabled = (self.current_page == 0)
        self.next_button.disabled = (self.current_page >= self.max_pages - 1)

    def get_embed(self) -> discord.Embed:
        start_idx = self.current_page * self.per_page
        end_idx = start_idx + self.per_page
        page_items = self.items[start_idx:end_idx]

        if self.get_display_name:
            formatted = "\n".join(f"• **{self.get_display_name(p)}**" for p in page_items)
        else:
            formatted = "\n".join(page_items)

        embed = discord.Embed(
            title=f"{self.title} ({len(self.items)})",
            description=formatted,
            color=DARK_BLUE
        )
        embed.set_footer(text=f"Page {self.current_page + 1} of {self.max_pages}")
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ This menu is not for you!", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="◀", style=discord.ButtonStyle.primary, custom_id="prev_page_res")
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.current_page > 0:
            self.current_page -= 1
            self._update_buttons()
            await interaction.response.edit_message(embed=self.get_embed(), view=self)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.primary, custom_id="next_page_res")
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.current_page < self.max_pages - 1:
            self.current_page += 1
            self._update_buttons()
            await interaction.response.edit_message(embed=self.get_embed(), view=self)


class TypePingSelect(discord.ui.Select):
    def __init__(self, guild_id: int, current_types: list[str]):
        self.guild_id = guild_id
        options = [
            discord.SelectOption(
                label=t,
                value=t.lower(),
                default=(t.lower() in current_types),
            )
            for t in ALL_TYPES
        ]
        super().__init__(
            placeholder="Select Pokémon types to ping...",
            min_values=0,
            max_values=len(ALL_TYPES),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        user_id = interaction.user.id
        selected_types = self.values
        await interaction.client.get_cog("Pings").set_user_type_pings(
            self.guild_id, user_id, selected_types
        )

        for option in self.options:
            option.default = option.value in selected_types

        types_fmt = (
            ", ".join(t.title() for t in selected_types)
            if selected_types
            else "None"
        )

        if interaction.message and interaction.message.embeds:
            embed = interaction.message.embeds[0]
            embed.description = f"Active Types: {types_fmt}"
            await interaction.response.edit_message(embed=embed, view=self.view)
            await interaction.followup.send(
                f"✅ Updated your Type Ping targets for this server to: {types_fmt}", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"✅ Updated your Type Ping targets for this server to: {types_fmt}", ephemeral=True
            )


class TypePingSelectView(discord.ui.View):
    def __init__(self, guild_id: int, author_id: int, current_types: list[str]):
        super().__init__(timeout=600.0)
        self.author_id = author_id
        self.add_item(TypePingSelect(guild_id, current_types))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ This menu is not for you!", ephemeral=True
            )
            return False
        return True


class RegionPingSelect(discord.ui.Select):
    def __init__(self, guild_id: int, current_regions: list[str]):
        self.guild_id = guild_id
        options = [
            discord.SelectOption(
                label=r,
                value=r.lower(),
                default=(r.lower() in current_regions),
            )
            for r in ALL_REGIONS
        ]
        super().__init__(
            placeholder="Select regions to ping...",
            min_values=0,
            max_values=len(ALL_REGIONS),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        user_id = interaction.user.id
        selected_regions = self.values
        await interaction.client.get_cog("Pings").set_user_region_pings(
            self.guild_id, user_id, selected_regions
        )

        for option in self.options:
            option.default = option.value in selected_regions

        regions_fmt = (
            ", ".join(r.title() for r in selected_regions)
            if selected_regions
            else "None"
        )

        if interaction.message and interaction.message.embeds:
            embed = interaction.message.embeds[0]
            embed.description = f"Active Regions: {regions_fmt}"
            await interaction.response.edit_message(embed=embed, view=self.view)
            await interaction.followup.send(
                f"✅ Updated your Region Ping targets for this server to: {regions_fmt}", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"✅ Updated your Region Ping targets for this server to: {regions_fmt}", ephemeral=True
            )


class RegionPingSelectView(discord.ui.View):
    def __init__(self, guild_id: int, author_id: int, current_regions: list[str]):
        super().__init__(timeout=600.0)
        self.author_id = author_id
        self.add_item(RegionPingSelect(guild_id, current_regions))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ This menu is not for you!", ephemeral=True
            )
            return False
        return True


# ---------------------------------------------------------
# PINGS COG
# ---------------------------------------------------------
class Pings(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.rare_pokemon: set[str] = set()
        self.regional_pokemon: set[str] = set()
        self.paradox_pokemon: set[str] = set()
        self.pokemon_vars: dict | list = {}
        self.poke_info_map: dict[str, dict] = {}
        self.converts_data: dict = {}
        self.alt_names_clean_map: dict[str, str] = {}
        self._load_static_files()

    async def cog_load(self):
        # AFK OFF = no document. Removes the leftover "afk: false" documents from before this change.
        try:
            await afk_col.delete_many({"afk": {"$ne": True}})
        except Exception as e:
            print(f"[pings] couldn't clean up afk_status: {e!r}")

        set_group = get_or_create_set_group(self.bot)
        role_cmds = [
            self.set_rarole,
            self.set_regrole,
            self.set_gmaxrole,
            self.set_eevosrole,
            self.set_paradoxrole,
            self.set_resrole
        ]
        for cmd in role_cmds:
            if cmd.name not in [c.name for c in set_group.commands]:
                set_group.add_command(cmd)

    def _parse_alt_names(self, raw_alt):
        self.alt_names_clean_map = {}
        if isinstance(raw_alt, dict):
            for k, v in raw_alt.items():
                if isinstance(v, list):
                    canonical_clean = self._clean_pokemon_name(k)
                    self.alt_names_clean_map[canonical_clean] = canonical_clean
                    for alt in v:
                        alt_clean = self._clean_pokemon_name(str(alt))
                        self.alt_names_clean_map[alt_clean] = canonical_clean
                elif isinstance(v, str):
                    alt_clean = self._clean_pokemon_name(k)
                    canonical_clean = self._clean_pokemon_name(v)
                    self.alt_names_clean_map[alt_clean] = canonical_clean
                    self.alt_names_clean_map[canonical_clean] = canonical_clean
        elif isinstance(raw_alt, list):
            for item in raw_alt:
                if isinstance(item, dict):
                    canonical = item.get("name") or item.get("canonical") or item.get("pokemon")
                    alts = item.get("alts") or item.get("aliases") or []
                    if canonical:
                        c_clean = self._clean_pokemon_name(canonical)
                        self.alt_names_clean_map[c_clean] = c_clean
                        for alt in alts:
                            a_clean = self._clean_pokemon_name(str(alt))
                            self.alt_names_clean_map[a_clean] = c_clean

    def _load_static_files(self):
        try:
            if CONVERTS_PATH.exists():
                with open(CONVERTS_PATH, "r", encoding="utf-8") as f:
                    self.converts_data = json.load(f)

            if ALT_NAME_PATH.exists():
                with open(ALT_NAME_PATH, "r", encoding="utf-8") as f:
                    raw_alt = json.load(f)
                    self._parse_alt_names(raw_alt)

            with open(VARIANTS_PATH, "r", encoding="utf-8") as f:
                self.pokemon_vars = json.load(f)

            with open(POKEINFO_PATH, "r", encoding="utf-8") as f:
                raw_info = json.load(f)
                if isinstance(raw_info, list):
                    self.poke_info_map = {
                        self._clean_pokemon_name(item.get("name", "")): item
                        for item in raw_info
                        if isinstance(item, dict) and "name" in item
                    }
                else:
                    self.poke_info_map = raw_info

            with open(RARE_PATH, "r", encoding="utf-8") as f:
                self.rare_pokemon = {self._clean_pokemon_name(p) for p in json.load(f)}
            with open(REGIONAL_PATH, "r", encoding="utf-8") as f:
                self.regional_pokemon = {self._clean_pokemon_name(p) for p in json.load(f)}
            
            try:
                with open(PARADOX_PATH, "r", encoding="utf-8") as f:
                    self.paradox_pokemon = {self._clean_pokemon_name(p) for p in json.load(f)}
            except Exception as e:
                print(f"[Pings] Failed to load paradox.json: {e}")

        except Exception as e:
            print(f"[Pings] Failed to load static files: {e}")

    def _clean_pokemon_name(self, name: str) -> str:
        if not name:
            return ""
        text = name.lower().strip()
        
        if hasattr(self, "converts_data") and isinstance(self.converts_data, dict):
            if text in self.converts_data:
                text = str(self.converts_data[text]).lower()
            for k, v in self.converts_data.items():
                if isinstance(k, str) and isinstance(v, str) and k in text:
                    text = text.replace(k, v)

        text = text.replace("é", "e").replace("è", "e").replace("ê", "e")
        cleaned = re.sub(r'[^a-zA-Z0-9]', '', text)
        return cleaned

    def _get_display_name(self, name: str) -> str:
        clean = self._clean_pokemon_name(name)
        if clean in self.alt_names_clean_map:
            clean = self.alt_names_clean_map[clean]
        info = self.poke_info_map.get(clean)
        if isinstance(info, dict) and "name" in info:
            return info["name"]
        return name.title()

    def _expand_groups(self, items: list[str]) -> list[str]:
        expanded = []
        for item in items:
            clean_item = item.strip().lower()
            if clean_item == "gmax":
                clean_item = "gigantamax"

            if clean_item in ["eevos", "gigantamax", "paradox"]:
                group_path = DATA_DIR / f"{clean_item}.json"
                if group_path.exists():
                    try:
                        with open(group_path, "r", encoding="utf-8") as f:
                            group_pkms = json.load(f)
                            expanded.extend([p.lower() for p in group_pkms])
                    except Exception as e:
                        print(f"Failed to load {clean_item}.json: {e}")
                        expanded.append(item)
                else:
                    expanded.append(item)
            elif clean_item == "rare":
                if self.rare_pokemon:
                    expanded.extend([p.lower() for p in self.rare_pokemon])
                else:
                    expanded.append(item)
            elif clean_item == "regional":
                if self.regional_pokemon:
                    expanded.extend([p.lower() for p in self.regional_pokemon])
                else:
                    expanded.append(item)
            else:
                expanded.append(item)
        return list(dict.fromkeys(expanded))

    def _find_pokemon_and_forms(self, query: str) -> tuple[str | None, list[str]]:
        cleaned_query = self._clean_pokemon_name(query)
        if not cleaned_query:
            return None, []

        if cleaned_query in self.alt_names_clean_map:
            canonical = self.alt_names_clean_map[cleaned_query]
            return canonical, [canonical]

        if isinstance(self.pokemon_vars, dict):
            for key, value in self.pokemon_vars.items():
                cleaned_key = self._clean_pokemon_name(key)

                if isinstance(value, list):
                    cleaned_list = [self._clean_pokemon_name(v) for v in value]
                    if cleaned_query == cleaned_key or cleaned_query in cleaned_list:
                        return cleaned_key, list(dict.fromkeys(cleaned_list))

                elif isinstance(value, str):
                    cleaned_val = self._clean_pokemon_name(value)
                    if cleaned_query in (cleaned_key, cleaned_val):
                        forms = list(dict.fromkeys([cleaned_key, cleaned_val]))
                        return cleaned_key, forms

                elif cleaned_query == cleaned_key:
                    return cleaned_key, [cleaned_key]

        elif isinstance(self.pokemon_vars, list):
            cleaned_list = [self._clean_pokemon_name(p) for p in self.pokemon_vars if isinstance(p, str)]
            if cleaned_query in cleaned_list:
                return cleaned_query, [cleaned_query]

        if cleaned_query in self.poke_info_map:
            return cleaned_query, [cleaned_query]
            
        for base_name, info in self.poke_info_map.items():
            if cleaned_query.isdigit():
                title = info.get("title", "")
                id_match = re.search(r"#(\d+)", title)
                if id_match and str(int(id_match.group(1))) == str(int(cleaned_query)):
                    return base_name, [base_name]

            fields = info.get("fields", {})
            for k, v in fields.items():
                if k.lower() == "names":
                    names_list = [self._clean_pokemon_name(n) for n in str(v).split('\n') if self._clean_pokemon_name(n)]
                    if cleaned_query in names_list:
                        return base_name, [base_name]

        return None, []

    # ------------------ DATABASE HELPERS ------------------ #
    async def get_user_afk(self, user_id: int) -> bool:
        doc = await afk_col.find_one({"user_id": user_id})
        return doc.get("afk", False) if doc else False
    
    async def set_user_hunt(self, guild_id: int, user_id: int, pokemon: str):
        cleaned = self._clean_pokemon_name(pokemon)
        if cleaned in self.alt_names_clean_map:
            cleaned = self.alt_names_clean_map[cleaned]
        await shinyhunt_col.update_one(
            {"guild_id": guild_id, "user_id": user_id},
            {"$set": {"shiny_hunt": cleaned}},
            upsert=True,
        )

    async def get_user_hunt(self, guild_id: int, user_id: int) -> str | None:
        doc = await shinyhunt_col.find_one({"guild_id": guild_id, "user_id": user_id})
        return doc.get("shiny_hunt") if doc else None

    async def clear_user_hunts(self, guild_id: int, user_id: int):
        await shinyhunt_col.delete_one({"guild_id": guild_id, "user_id": user_id})

    async def add_user_collection(self, guild_id: int, user_id: int, pokemon_list: list[str]):
        cleaned_pkm = [
            self.alt_names_clean_map.get(self._clean_pokemon_name(p), self._clean_pokemon_name(p))
            for p in pokemon_list
        ]
        await collection_col.update_one(
            {"guild_id": guild_id, "user_id": user_id},
            {"$addToSet": {"collection": {"$each": cleaned_pkm}}},
            upsert=True,
        )

    async def remove_user_collection(self, guild_id: int, user_id: int, pokemon_list: list[str]):
        cleaned_pkm = [
            self.alt_names_clean_map.get(self._clean_pokemon_name(p), self._clean_pokemon_name(p))
            for p in pokemon_list
        ]
        await collection_col.update_one(
            {"guild_id": guild_id, "user_id": user_id},
            {"$pull": {"collection": {"$in": cleaned_pkm}}},
        )

    async def get_user_collection(self, guild_id: int, user_id: int) -> list[str]:
        doc = await collection_col.find_one({"guild_id": guild_id, "user_id": user_id})
        return doc.get("collection", []) if doc else []

    async def clear_user_collection(self, guild_id: int, user_id: int):
        await collection_col.delete_one({"guild_id": guild_id, "user_id": user_id})

    async def add_user_reserves(self, guild_id: int, user_id: int, pokemon_list: list[str]):
        cleaned_pkm = [
            self.alt_names_clean_map.get(self._clean_pokemon_name(p), self._clean_pokemon_name(p))
            for p in pokemon_list
        ]
        await reserves_col.update_one(
            {"guild_id": guild_id, "user_id": user_id},
            {"$addToSet": {"reserves": {"$each": cleaned_pkm}}},
            upsert=True,
        )

    async def remove_user_reserves(self, guild_id: int, user_id: int, pokemon_list: list[str]):
        cleaned_pkm = [
            self.alt_names_clean_map.get(self._clean_pokemon_name(p), self._clean_pokemon_name(p))
            for p in pokemon_list
        ]
        await reserves_col.update_one(
            {"guild_id": guild_id, "user_id": user_id},
            {"$pull": {"reserves": {"$in": cleaned_pkm}}},
        )

    async def get_user_reserves(self, guild_id: int, user_id: int) -> list[str]:
        doc = await reserves_col.find_one({"guild_id": guild_id, "user_id": user_id})
        return doc.get("reserves", []) if doc else []

    async def get_guild_reserves(self, guild_id: int) -> list[tuple[str, int]]:
        cursor = reserves_col.find({"guild_id": guild_id})
        docs = await cursor.to_list(length=None)
        reserves = []
        for doc in docs:
            user_id = doc.get("user_id")
            for pkm in doc.get("reserves", []):
                reserves.append((pkm, user_id))
        return reserves

    async def clear_user_reserves(self, guild_id: int, user_id: int):
        await reserves_col.delete_one({"guild_id": guild_id, "user_id": user_id})

    async def set_user_type_pings(self, guild_id: int, user_id: int, types: list[str]):
        cleaned_types = [t.lower().strip() for t in types]
        await type_col.update_one(
            {"guild_id": guild_id, "user_id": user_id},
            {"$set": {"type_pings": cleaned_types}},
            upsert=True,
        )

    async def add_user_type_pings(self, guild_id: int, user_id: int, types: list[str]):
        cleaned_types = [t.lower().strip() for t in types]
        await type_col.update_one(
            {"guild_id": guild_id, "user_id": user_id},
            {"$addToSet": {"type_pings": {"$each": cleaned_types}}},
            upsert=True,
        )

    async def remove_user_type_pings(self, guild_id: int, user_id: int, types: list[str]):
        cleaned_types = [t.lower().strip() for t in types]
        await type_col.update_one(
            {"guild_id": guild_id, "user_id": user_id},
            {"$pull": {"type_pings": {"$in": cleaned_types}}},
        )

    async def get_user_type_pings(self, guild_id: int, user_id: int) -> list[str]:
        doc = await type_col.find_one({"guild_id": guild_id, "user_id": user_id})
        return doc.get("type_pings", []) if doc else []

    async def clear_user_type_pings(self, guild_id: int, user_id: int):
        await type_col.delete_one({"guild_id": guild_id, "user_id": user_id})

    async def set_user_region_pings(self, guild_id: int, user_id: int, regions: list[str]):
        cleaned_regions = [r.lower().strip() for r in regions]
        await region_col.update_one(
            {"guild_id": guild_id, "user_id": user_id},
            {"$set": {"region_pings": cleaned_regions}},
            upsert=True,
        )

    async def add_user_region_pings(self, guild_id: int, user_id: int, regions: list[str]):
        cleaned_regions = [r.lower().strip() for r in regions]
        await region_col.update_one(
            {"guild_id": guild_id, "user_id": user_id},
            {"$addToSet": {"region_pings": {"$each": cleaned_regions}}},
            upsert=True,
        )

    async def remove_user_region_pings(self, guild_id: int, user_id: int, regions: list[str]):
        cleaned_regions = [r.lower().strip() for r in regions]
        await region_col.update_one(
            {"guild_id": guild_id, "user_id": user_id},
            {"$pull": {"region_pings": {"$in": cleaned_regions}}},
        )

    async def get_user_region_pings(self, guild_id: int, user_id: int) -> list[str]:
        doc = await region_col.find_one({"guild_id": guild_id, "user_id": user_id})
        return doc.get("region_pings", []) if doc else []

    async def clear_user_region_pings(self, guild_id: int, user_id: int):
        await region_col.delete_one({"guild_id": guild_id, "user_id": user_id})

    async def set_guild_role(self, guild_id: int, role_type: str, role_id: int | None):
        if role_id is None:
            await toggles_col.update_one({"_id": guild_id}, {"$unset": {role_type: ""}})
        else:
            await toggles_col.update_one({"_id": guild_id}, {"$set": {role_type: role_id}}, upsert=True)

    async def _check_resadmin_perms(self, ctx: commands.Context) -> bool:
        if ctx.author.guild_permissions.administrator:
            return True
        guild_cfg = await toggles_col.find_one({"_id": ctx.guild.id}) or {}
        resrole_id = guild_cfg.get("reserve_role")
        if resrole_id:
            role = ctx.guild.get_role(resrole_id)
            if role and role in ctx.author.roles:
                return True
        return False

    # ------------------ COMMANDS ------------------ #
    @commands.group(name="afk", invoke_without_command=True, description="Toggle your AFK status and view ping settings.")
    async def afk_group(self, ctx: commands.Context):
        doc = await afk_col.find_one({"user_id": ctx.author.id}) or {
            "user_id": ctx.author.id,
            "afk": False,
            "settings": {"sh": False, "col": False, "type": False, "region": False}
        }
        view = AFKView(ctx.author.id, doc)
        await ctx.reply(embed=view.build_embed(), view=view, mention_author=False)

    @afk_group.command(description="Toggle whether you still get Shiny Hunt pings while AFK.", name="sh")
    async def afk_sh(self, ctx: commands.Context):
        doc = await afk_col.find_one({"user_id": ctx.author.id}) or {}
        if not doc.get("afk"):
            return await ctx.reply("❌ You're not AFK. Turn AFK on with `?afk` first.", mention_author=False)
        curr = doc.get("settings", {}).get("sh", False)
        new_val = not curr
        await afk_col.update_one({"user_id": ctx.author.id}, {"$set": {"settings.sh": new_val}}, upsert=True)
        await ctx.reply(f"✅ Shiny Hunt pings while AFK set to: **{'ENABLED' if new_val else 'DISABLED'}**", mention_author=False)

    @afk_group.command(description="Toggle whether you still get Collection pings while AFK.", name="cl", aliases=["col"])
    async def afk_cl(self, ctx: commands.Context):
        doc = await afk_col.find_one({"user_id": ctx.author.id}) or {}
        if not doc.get("afk"):
            return await ctx.reply("❌ You're not AFK. Turn AFK on with `?afk` first.", mention_author=False)
        curr = doc.get("settings", {}).get("col", False)
        new_val = not curr
        await afk_col.update_one({"user_id": ctx.author.id}, {"$set": {"settings.col": new_val}}, upsert=True)
        await ctx.reply(f"✅ Collection pings while AFK set to: **{'ENABLED' if new_val else 'DISABLED'}**", mention_author=False)

    @afk_group.command(description="Toggle whether you still get Type pings while AFK.", name="tp", aliases=["type"])
    async def afk_tp(self, ctx: commands.Context):
        doc = await afk_col.find_one({"user_id": ctx.author.id}) or {}
        if not doc.get("afk"):
            return await ctx.reply("❌ You're not AFK. Turn AFK on with `?afk` first.", mention_author=False)
        curr = doc.get("settings", {}).get("type", False)
        new_val = not curr
        await afk_col.update_one({"user_id": ctx.author.id}, {"$set": {"settings.type": new_val}}, upsert=True)
        await ctx.reply(f"✅ Type pings while AFK set to: **{'ENABLED' if new_val else 'DISABLED'}**", mention_author=False)

    @afk_group.command(description="Toggle whether you still get Region pings while AFK.", name="rp", aliases=["region"])
    async def afk_rp(self, ctx: commands.Context):
        doc = await afk_col.find_one({"user_id": ctx.author.id}) or {}
        if not doc.get("afk"):
            return await ctx.reply("❌ You're not AFK. Turn AFK on with `?afk` first.", mention_author=False)
        curr = doc.get("settings", {}).get("region", False)
        new_val = not curr
        await afk_col.update_one({"user_id": ctx.author.id}, {"$set": {"settings.region": new_val}}, upsert=True)
        await ctx.reply(f"✅ Region pings while AFK set to: **{'ENABLED' if new_val else 'DISABLED'}**", mention_author=False)

    @commands.command(name="shinyhunt", aliases=["sh"], description="Set or view your active Shiny Hunt target.")
    async def shinyhunt(self, ctx: commands.Context, *, pokemon: str = None):
        if not ctx.guild:
            return await ctx.reply("❌ This command can only be used in a server.", mention_author=False)

        user_id, guild_id = ctx.author.id, ctx.guild.id
        if pokemon is None:
            user_hunt = await self.get_user_hunt(guild_id, user_id)
            if not user_hunt:
                return await ctx.reply("🔍 You are not currently shiny hunting any Pokémon. Use `?sh <pokemon>`!", mention_author=False)
            display_hunt = self._get_display_name(user_hunt)
            embed = discord.Embed(title=f"✨ {ctx.author.display_name}'s Shiny Hunt", description=f"Current Target: **{display_hunt}**", color=DARK_BLUE)
            return await ctx.reply(embed=embed, mention_author=False)

        if pokemon.strip().lower() == "clear":
            await self.clear_user_hunts(guild_id, user_id)
            return await ctx.reply("✨ Cleared your active shiny hunt target!", mention_author=False)

        target_match, _ = self._find_pokemon_and_forms(pokemon)
        if not target_match:
            cleaned = self._clean_pokemon_name(pokemon)
            if cleaned in self.alt_names_clean_map:
                target_match = self.alt_names_clean_map[cleaned]
            elif cleaned in self.rare_pokemon or cleaned in self.regional_pokemon:
                target_match = cleaned
                
        if not target_match:
            return await ctx.reply(f"❌ No such pokemon named **{pokemon}**.", mention_author=False)

        await self.set_user_hunt(guild_id, user_id, target_match)
        display_match = self._get_display_name(target_match)
        await ctx.reply(f"✅ Set your shiny hunt target to **{display_match}**!", mention_author=False)

    @commands.group(description="Manage the Pokémon you collect (you get pinged when they spawn).", name="collection", aliases=["cl"], invoke_without_command=True)
    async def collection_group(self, ctx: commands.Context):
        embed = discord.Embed(
            title="📦 Collection Commands",
            description="`?cl list` - Show list\n`?cl add <pkm>` - Add Pokémon/groups\n`?cl remove <pkm>` - Remove\n`?cl clear` - Clear list",
            color=DARK_BLUE
        )
        await ctx.reply(embed=embed, mention_author=False)

    @collection_group.command(description="Show your collection list.", name="list")
    async def collection_list(self, ctx: commands.Context):
        if not ctx.guild: return
        pkm_list = await self.get_user_collection(ctx.guild.id, ctx.author.id)
        if not pkm_list:
            return await ctx.reply("📦 Your collection list is empty!", mention_author=False)
        
        view = CollectionPaginatorView(
            author_id=ctx.author.id,
            title=f"📦 {ctx.author.display_name}'s Collection",
            items=pkm_list,
            get_display_name_fn=self._get_display_name,
            per_page=30
        )
        await ctx.reply(embed=view.get_embed(), view=view, mention_author=False)

    @collection_group.command(description="Add Pokémon or groups to your collection list.", name="add")
    @app_commands.describe(pokemon="Pokémon name(s) or group(s) to add, separated by commas")
    async def collection_add(self, ctx: commands.Context, *, pokemon: str):
        if not ctx.guild: return
        raw_items = [p.strip() for p in pokemon.split(",") if p.strip()]
        if not raw_items:
            return await ctx.reply("❌ Provide at least one Pokémon or group.", mention_author=False)

        valid_added = []
        invalid_items = []

        for raw in raw_items:
            expanded = self._expand_groups([raw])
            item_added = False
            for item in expanded:
                target_match, _ = self._find_pokemon_and_forms(item)
                if not target_match:
                    cleaned = self._clean_pokemon_name(item)
                    if cleaned in self.alt_names_clean_map:
                        target_match = self.alt_names_clean_map[cleaned]
                    elif cleaned in self.rare_pokemon or cleaned in self.regional_pokemon:
                        target_match = cleaned
                if target_match:
                    valid_added.append(target_match)
                    item_added = True

            if not item_added:
                invalid_items.append(raw)

        valid_added = list(dict.fromkeys(valid_added))
        invalid_items = list(dict.fromkeys(invalid_items))

        if valid_added:
            await self.add_user_collection(ctx.guild.id, ctx.author.id, valid_added)
            if len(valid_added) > 15:
                msg = f"✅ Added **{len(valid_added)} Pokémon** to your collection!"
            else:
                fmt = ", ".join(f"**{self._get_display_name(p)}**" for p in valid_added)
                msg = f"✅ Added {fmt} to your collection!"
                if len(msg) > 1800:
                    msg = f"✅ Added **{len(valid_added)} Pokémon** to your collection!"

            if invalid_items:
                invalid_fmt = ", ".join(f'"{i}"' for i in invalid_items)
                msg += f"\n⚠️ Could not add: {invalid_fmt}"

            await ctx.reply(msg, mention_author=False)
        else:
            invalid_fmt = ", ".join(f'"{i}"' for i in invalid_items)
            await ctx.reply(f"❌ Could not find any valid Pokémon to add: {invalid_fmt}", mention_author=False)

    @collection_group.command(description="Remove Pokémon or groups from your collection list.", name="remove")
    @app_commands.describe(pokemon="Pokémon name(s) or group(s) to remove, separated by commas")
    async def collection_remove(self, ctx: commands.Context, *, pokemon: str):
        if not ctx.guild: return
        raw_items = [p.strip() for p in pokemon.split(",") if p.strip()]
        if not raw_items:
            return await ctx.reply("❌ Provide at least one Pokémon or group.", mention_author=False)

        current_collection = await self.get_user_collection(ctx.guild.id, ctx.author.id)
        
        valid_remove = []
        invalid_items = []

        for raw in raw_items:
            expanded = self._expand_groups([raw])
            item_removed = False
            for item in expanded:
                target_match, _ = self._find_pokemon_and_forms(item)
                if not target_match:
                    cleaned = self._clean_pokemon_name(item)
                    if cleaned in self.alt_names_clean_map:
                        target_match = self.alt_names_clean_map[cleaned]
                    elif cleaned in self.rare_pokemon or cleaned in self.regional_pokemon:
                        target_match = cleaned
                
                if target_match and target_match in current_collection:
                    valid_remove.append(target_match)
                    item_removed = True

            if not item_removed:
                invalid_items.append(raw)

        valid_remove = list(dict.fromkeys(valid_remove))
        invalid_items = list(dict.fromkeys(invalid_items))

        if valid_remove:
            await self.remove_user_collection(ctx.guild.id, ctx.author.id, valid_remove)
            if len(valid_remove) > 15:
                msg = f"🗑️ Removed **{len(valid_remove)} Pokémon** from your collection!"
            else:
                fmt = ", ".join(f"**{self._get_display_name(p)}**" for p in valid_remove)
                msg = f"🗑️ Removed {fmt} from your collection!"
                if len(msg) > 1800:
                    msg = f"🗑️ Removed **{len(valid_remove)} Pokémon** from your collection!"

            if invalid_items:
                invalid_fmt = ", ".join(f'"{i}"' for i in invalid_items)
                msg += f"\n⚠️ Could not remove: {invalid_fmt}"

            await ctx.reply(msg, mention_author=False)
        else:
            invalid_fmt = ", ".join(f'"{i}"' for i in invalid_items)
            await ctx.reply(f"❌ Could not remove any of those: {invalid_fmt}", mention_author=False)

    @collection_group.command(description="Clear your entire collection list.", name="clear", aliases=["clr"])
    async def collection_clear(self, ctx: commands.Context):
        if not ctx.guild: return
        await self.clear_user_collection(ctx.guild.id, ctx.author.id)
        await ctx.reply("✨ Cleared your entire collection list!", mention_author=False)

    @commands.group(description="Manage reserved Pokémon (only the reserver is pinged and may unlock).", name="reserve", aliases=["res"], invoke_without_command=True)
    async def reserve_group(self, ctx: commands.Context, *, pokemon: typing.Optional[str] = None):
        # A bare "?res pikachu" no longer reserves anything: it has to be "?res add/remove {poke1}, {poke2}"
        hint = "❌ Use `?res add {poke1}, {poke2}` to reserve (or `?res remove {poke1}, {poke2}`).\n\n" if pokemon else ""
        embed = discord.Embed(
            title="📌 Reserve Commands",
            description=(
                hint +
                "`?res add {poke1}, {poke2}` - Reserve for yourself (mass incense buyers)\n"
                "`?res remove {poke1}, {poke2}` - Remove your own reserves\n"
                "`?res add {user} {poke1}, {poke2}` - Add for user\n"
                "`?res remove {user} {poke1}, {poke2}` - Remove for user\n"
                "`?res give {user} {poke1}, {poke2}` - Give one of your reserves to another buyer\n"
                "`?res list [user]` - View server or user reserves\n"
                "`?res clear {user}` - Clear user's list"
            ),
            color=DARK_BLUE
        )
        await ctx.reply(embed=embed, mention_author=False)

    @reserve_group.command(description="View the server's reserves, or one member's reserves.", name="list")
    @app_commands.describe(member="Show only this member's reserves (optional)")
    async def reserve_list(self, ctx: commands.Context, member: discord.Member = None):
        if not ctx.guild: return

        if member:
            pkm_list = await self.get_user_reserves(ctx.guild.id, member.id)
            if not pkm_list:
                return await ctx.reply(f"📌 {member.display_name}'s reserve list is empty!", mention_author=False)

            sorted_pkm = sorted(pkm_list, key=lambda p: self._get_display_name(p).lower())
            items = [f"• **{self._get_display_name(p)}** <@{member.id}>" for p in sorted_pkm]
            title = f"📌 {member.display_name}'s Reserved Pokémon"
        else:
            reserves_data = await self.get_guild_reserves(ctx.guild.id)
            if not reserves_data:
                return await ctx.reply("📌 Server reserve list is empty!", mention_author=False)

            sorted_reserves = sorted(reserves_data, key=lambda x: (self._get_display_name(x[0]).lower(), x[1]))
            items = [f"• **{self._get_display_name(pkm)}** <@{u_id}>" for pkm, u_id in sorted_reserves]
            title = f"📌 {ctx.guild.name}'s Reserved Pokémon"

        view = ReservePaginatorView(
            author_id=ctx.author.id,
            title=title,
            items=items,
            per_page=30
        )
        await ctx.reply(embed=view.get_embed(), view=view, mention_author=False)

    @reserve_group.command(description="Reserve Pokémon for a member (Reserve Admin only).", name="add")
    @app_commands.describe(member="Member to reserve the Pokémon for", pokemon="Pokémon name(s) to reserve, separated by commas")
    async def reserve_add(self, ctx: commands.Context, member: typing.Optional[discord.Member] = None, *, pokemon: str):
        if not ctx.guild: return
        # During a mass incense round, buyers reserve for themselves in the reserves channel: ?res add pikachu, eevee
        mass = self.bot.get_cog("MassIncense")
        if mass is not None and await mass.handles_reserve(ctx, member):
            return await mass.reserve_add(ctx, pokemon)
        if member is None:
            return await ctx.reply("❌ Usage: `?res add {user} {poke1}, {poke2}`", mention_author=False)
        if not await self._check_resadmin_perms(ctx):
            return await ctx.reply("❌ You need the Reserve Admin role or Administrator permissions to manage reserves.", mention_author=False)

        raw_items = [p.strip() for p in pokemon.split(",") if p.strip()]
        if not raw_items:
            return await ctx.reply("❌ Provide at least one Pokémon or group.", mention_author=False)

        valid_added = []
        invalid_items = []

        for raw in raw_items:
            expanded = self._expand_groups([raw])
            item_added = False
            for item in expanded:
                target_match, _ = self._find_pokemon_and_forms(item)
                if not target_match:
                    cleaned = self._clean_pokemon_name(item)
                    if cleaned in self.alt_names_clean_map:
                        target_match = self.alt_names_clean_map[cleaned]
                    elif cleaned in self.rare_pokemon or cleaned in self.regional_pokemon:
                        target_match = cleaned
                if target_match:
                    valid_added.append(target_match)
                    item_added = True

            if not item_added:
                invalid_items.append(raw)

        valid_added = list(dict.fromkeys(valid_added))
        invalid_items = list(dict.fromkeys(invalid_items))

        if valid_added:
            await self.add_user_reserves(ctx.guild.id, member.id, valid_added)
            if len(valid_added) > 15:
                msg = f"✅ Reserved **{len(valid_added)} Pokémon** for **{member.display_name}**!"
            else:
                fmt = ", ".join(f"**{self._get_display_name(p)}**" for p in valid_added)
                msg = f"✅ Reserved {fmt} for **{member.display_name}**!"
                if len(msg) > 1800:
                    msg = f"✅ Reserved **{len(valid_added)} Pokémon** for **{member.display_name}**!"

            if invalid_items:
                invalid_fmt = ", ".join(f'"{i}"' for i in invalid_items)
                msg += f"\n⚠ Could not reserve: {invalid_fmt}"

            await ctx.reply(msg, mention_author=False)
        else:
            invalid_fmt = ", ".join(f'"{i}"' for i in invalid_items)
            await ctx.reply(f"❌ Could not find any valid Pokémon to reserve: {invalid_fmt}", mention_author=False)

    @reserve_group.command(description="Remove reserved Pokémon from a member (Reserve Admin only).", name="remove")
    @app_commands.describe(member="Member to remove reserves from", pokemon="Pokémon name(s) to remove, separated by commas")
    async def reserve_remove(self, ctx: commands.Context, member: typing.Optional[discord.Member] = None, *, pokemon: str):
        if not ctx.guild: return
        mass = self.bot.get_cog("MassIncense")
        if mass is not None and await mass.handles_reserve(ctx, member):
            return await mass.reserve_remove(ctx, pokemon)
        if member is None:
            return await ctx.reply("❌ Usage: `?res remove {user} {poke1}, {poke2}`", mention_author=False)
        if not await self._check_resadmin_perms(ctx):
            return await ctx.reply("❌ You need the Reserve Admin role or Administrator permissions to manage reserves.", mention_author=False)

        raw_items = [p.strip() for p in pokemon.split(",") if p.strip()]
        if not raw_items:
            return await ctx.reply("❌ Provide at least one Pokémon or group.", mention_author=False)

        current_reserves = await self.get_user_reserves(ctx.guild.id, member.id)
        
        valid_remove = []
        invalid_items = []

        for raw in raw_items:
            expanded = self._expand_groups([raw])
            item_removed = False
            for item in expanded:
                target_match, _ = self._find_pokemon_and_forms(item)
                if not target_match:
                    cleaned = self._clean_pokemon_name(item)
                    if cleaned in self.alt_names_clean_map:
                        target_match = self.alt_names_clean_map[cleaned]
                    elif cleaned in self.rare_pokemon or cleaned in self.regional_pokemon:
                        target_match = cleaned
                
                if target_match and target_match in current_reserves:
                    valid_remove.append(target_match)
                    item_removed = True

            if not item_removed:
                invalid_items.append(raw)

        valid_remove = list(dict.fromkeys(valid_remove))
        invalid_items = list(dict.fromkeys(invalid_items))

        if valid_remove:
            await self.remove_user_reserves(ctx.guild.id, member.id, valid_remove)
            if len(valid_remove) > 15:
                msg = f"🗑️ Removed **{len(valid_remove)} Pokémon** from **{member.display_name}**'s reserves!"
            else:
                fmt = ", ".join(f"**{self._get_display_name(p)}**" for p in valid_remove)
                msg = f"🗑️ Removed {fmt} from **{member.display_name}**'s reserves!"
                if len(msg) > 1800:
                    msg = f"🗑️ Removed **{len(valid_remove)} Pokémon** from **{member.display_name}**'s reserves!"

            if invalid_items:
                invalid_fmt = ", ".join(f'"{i}"' for i in invalid_items)
                msg += f"\n⚠️ Could not remove: {invalid_fmt}"

            await ctx.reply(msg, mention_author=False)
        else:
            invalid_fmt = ", ".join(f'"{i}"' for i in invalid_items)
            await ctx.reply(f"❌ Could not remove any of those from {member.display_name}: {invalid_fmt}", mention_author=False)

    @reserve_group.command(description="Give one of your mass incense reserves to another member.", name="give")
    @app_commands.describe(member="Member who gets the reserve", pokemon="Pokémon name(s) to give, separated by commas")
    async def reserve_give(self, ctx: commands.Context, member: discord.Member, *, pokemon: str):
        if not ctx.guild: return
        mass = self.bot.get_cog("MassIncense")
        if mass is None:
            return await ctx.reply("❌ Mass incense isn't loaded.", mention_author=False)
        await mass.reserve_give(ctx, member, pokemon)

    @reserve_group.command(description="Clear all of a member's reserves (Reserve Admin only).", name="clear", aliases=["clr"])
    @app_commands.describe(member="Member whose reserves will be cleared")
    async def reserve_clear(self, ctx: commands.Context, member: discord.Member):
        if not ctx.guild: return
        if not await self._check_resadmin_perms(ctx):
            return await ctx.reply("❌ You need the Reserve Admin role or Administrator permissions to manage reserves.", mention_author=False)

        await self.clear_user_reserves(ctx.guild.id, member.id)
        await ctx.reply(f"✨ Cleared all reserves for **{member.display_name}**!", mention_author=False)

    @commands.group(description="Choose which Pokémon types you want to be pinged for.", name="typeping", aliases=["tp"], invoke_without_command=True)
    async def typeping_group(self, ctx: commands.Context):
        if not ctx.guild: return
        user_types = await self.get_user_type_pings(ctx.guild.id, ctx.author.id)
        formatted = ", ".join(t.title() for t in user_types) if user_types else "None"
        embed = discord.Embed(title="⚡ Type Pings", description=f"Active Types: {formatted}", color=DARK_BLUE)
        await ctx.reply(embed=embed, view=TypePingSelectView(ctx.guild.id, ctx.author.id, user_types), mention_author=False)

    @commands.group(description="Choose which regions you want to be pinged for.", name="regionping", aliases=["rp"], invoke_without_command=True)
    async def regionping_group(self, ctx: commands.Context):
        if not ctx.guild: return
        user_regions = await self.get_user_region_pings(ctx.guild.id, ctx.author.id)
        formatted = ", ".join(r.title() for r in user_regions) if user_regions else "None"
        embed = discord.Embed(title="🌍 Region Pings", description=f"Active Regions: {formatted}", color=DARK_BLUE)
        await ctx.reply(embed=embed, view=RegionPingSelectView(ctx.guild.id, ctx.author.id, user_regions), mention_author=False)

    # ------------------ ROLE CONFIGURATION HELPERS & COMMANDS ------------------ #
    async def _handle_role_set(self, ctx: commands.Context, role_key: str, role_name: str, role: discord.Role | str | None):
        if not ctx.guild:
            return await ctx.reply("❌ This command can only be used in a server.", mention_author=False)

        if role is None:
            guild_cfg = await toggles_col.find_one({"_id": ctx.guild.id}) or {}
            role_id = guild_cfg.get(role_key)
            if role_id:
                r = ctx.guild.get_role(role_id)
                msg = f"📌 Current {role_name} Ping Role: {r.mention}" if r else f"📌 Current {role_name} Ping Role ID is `{role_id}`."
            else:
                msg = f"📌 No {role_name} Ping Role is currently set."
            return await ctx.reply(msg, mention_author=False)

        if isinstance(role, str):
            if role.lower() in ["clear", "clr", "none", "remove"]:
                await self.set_guild_role(ctx.guild.id, role_key, None)
                return await ctx.reply(f"✨ Cleared {role_name} Ping Role.", mention_author=False)
            else:
                return await ctx.reply(f"❌ Invalid role or action: `{role}`.", mention_author=False)

        if isinstance(role, discord.Role):
            await self.set_guild_role(ctx.guild.id, role_key, role.id)
            return await ctx.reply(f"✅ Updated {role_name} Ping Role to {role.mention}.", mention_author=False)

    @commands.command(description="View, set or clear the Rare ping role.", name="rarole", aliases=["rarerole", "rareping-role", "rarepingrole"])
    @commands.has_permissions(manage_roles=True)
    async def set_rarole(self, ctx: commands.Context, role: discord.Role | str | None = None):
        await self._handle_role_set(ctx, "rare", "Rare", role)

    @commands.command(description="View, set or clear the Regional ping role.", name="regrole", aliases=["regionalrole", "regpingrole", "regionalping-role", "regionalpingrole"])
    @commands.has_permissions(manage_roles=True)
    async def set_regrole(self, ctx: commands.Context, role: discord.Role | str | None = None):
        await self._handle_role_set(ctx, "regional", "Regional", role)

    @commands.command(description="View, set or clear the GMax ping role.", name="gmaxrole", aliases=["gmaxping-role", "gmaxpingrole"])
    @commands.has_permissions(manage_roles=True)
    async def set_gmaxrole(self, ctx: commands.Context, role: discord.Role | str | None = None):
        await self._handle_role_set(ctx, "gmax", "GMax", role)

    @commands.command(description="View, set or clear the Eevos ping role.", name="eevosrole", aliases=["eevorole", "eevosping-role", "eevospingrole"])
    @commands.has_permissions(manage_roles=True)
    async def set_eevosrole(self, ctx: commands.Context, role: discord.Role | str | None = None):
        await self._handle_role_set(ctx, "eevos", "Eevos", role)

    @commands.command(description="View, set or clear the Paradox ping role.", name="paradoxrole", aliases=["pxrole", "paradoxping-role", "paradoxpingrole", "paradoxping"])
    @commands.has_permissions(manage_roles=True)
    async def set_paradoxrole(self, ctx: commands.Context, role: discord.Role | str | None = None):
        await self._handle_role_set(ctx, "paradox", "Paradox", role)

    @commands.command(description="View, set or clear the Reserve Admin role.", name="resrole", aliases=["reserverole", "reservepingrole"])
    @commands.has_permissions(manage_roles=True)
    async def set_resrole(self, ctx: commands.Context, role: discord.Role | str | None = None):
        await self._handle_role_set(ctx, "reserve_role", "Reserve", role)


async def setup(bot: commands.Bot):
    await bot.add_cog(Pings(bot))