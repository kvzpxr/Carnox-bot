import json
import re
from pathlib import Path
import discord
from view.theme import DARK_BLUE
from discord import app_commands
from discord.ext import commands


class PokeInfo(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.data_dir = Path(__file__).parent / "data"
        if not self.data_dir.exists():
            self.data_dir = Path("cogs/poketwo/data")

        self.pokeinfo_path = self.data_dir / "pokeinfo.json"
        self.alt_name_path = self.data_dir / "alt_name.json"
        self.converts_path = self.data_dir / "converts.json"

        self.converts_data: dict = {}
        self.alt_names_clean_map: dict[str, str] = {}
        self.pokemon_data: list = []

        self.load_all_data()

    def _clean_name(self, name: str) -> str:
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
        return re.sub(r'[^a-zA-Z0-9]', '', text)

    def _parse_alt_names(self, raw_alt):
        self.alt_names_clean_map = {}
        if isinstance(raw_alt, dict):
            for k, v in raw_alt.items():
                if isinstance(v, list):
                    canonical_clean = self._clean_name(k)
                    self.alt_names_clean_map[canonical_clean] = canonical_clean
                    for alt in v:
                        alt_clean = self._clean_name(str(alt))
                        self.alt_names_clean_map[alt_clean] = canonical_clean
                elif isinstance(v, str):
                    alt_clean = self._clean_name(k)
                    canonical_clean = self._clean_name(v)
                    self.alt_names_clean_map[alt_clean] = canonical_clean
                    self.alt_names_clean_map[canonical_clean] = canonical_clean
        elif isinstance(raw_alt, list):
            for item in raw_alt:
                if isinstance(item, dict):
                    canonical = item.get("name") or item.get("canonical") or item.get("pokemon")
                    alts = item.get("alts") or item.get("aliases") or []
                    if canonical:
                        c_clean = self._clean_name(canonical)
                        self.alt_names_clean_map[c_clean] = c_clean
                        for alt in alts:
                            a_clean = self._clean_name(str(alt))
                            self.alt_names_clean_map[a_clean] = c_clean

    def load_all_data(self):
        """Loads pokeinfo, alt_name, and converts JSON files."""
        if self.converts_path.exists():
            try:
                with open(self.converts_path, "r", encoding="utf-8") as f:
                    self.converts_data = json.load(f)
            except Exception as e:
                print(f"[Error] Failed to load converts.json: {e}")

        if self.alt_name_path.exists():
            try:
                with open(self.alt_name_path, "r", encoding="utf-8") as f:
                    raw_alt = json.load(f)
                    self._parse_alt_names(raw_alt)
            except Exception as e:
                print(f"[Error] Failed to load alt_name.json: {e}")

        if self.pokeinfo_path.exists():
            try:
                with open(self.pokeinfo_path, "r", encoding="utf-8") as f:
                    self.pokemon_data = json.load(f)
            except Exception as e:
                print(f"[Error] Failed to parse {self.pokeinfo_path}: {e}")
                self.pokemon_data = []

    def _get_field_value(self, poke: dict, field_name: str) -> str:
        """Helper to extract raw value string of a specific field from the JSON fields dictionary."""
        fields = poke.get("fields", {})
        if not isinstance(fields, dict):
            return ""

        field_name_lower = field_name.lower()
        for key, value in fields.items():
            if key.lower() == field_name_lower:
                return str(value)
        return ""

    def filter_pokemon(self, query: str) -> list[dict]:
        """Filters Pokémon by Region or Type matching the given query."""
        query_clean = self._clean_name(query)
        matches = []

        for poke in self.pokemon_data:
            region = self._clean_name(self._get_field_value(poke, "Region"))
            if query_clean == region or query_clean in region:
                matches.append(poke)
                continue

            types = self._clean_name(self._get_field_value(poke, "Types"))
            if query_clean in types:
                matches.append(poke)
                continue

        return matches

    def _dex_number(self, poke: dict) -> int | None:
        """The national dex number of an entry, read from the title ('#1 Bulbasaur') or from a number field."""
        title = str(poke.get("title", "") or "")
        match = re.search(r"#\s*(\d+)", title)
        if match:
            return int(match.group(1))

        for key in ("id", "number", "dex", "dex_number", "dexNumber", "pokedex_number"):
            value = poke.get(key)
            if value is not None and str(value).strip().lstrip("#").isdigit():
                return int(str(value).strip().lstrip("#"))

        for field in ("Number", "Dex Number", "Pokedex Number", "ID"):
            value = self._get_field_value(poke, field).strip().lstrip("#")
            if value.isdigit():
                return int(value)
        return None

    def find_pokemon(self, query: str) -> dict | None:
        """Searches by dex number, official name, alt_name, converts, or localized names."""
        raw_query = query.strip().lower().lstrip("#").strip()

        # ?dex 1 / ?dex #1 -> look the number up on its own, so it can never be mistaken for a name
        if raw_query.isdigit():
            number = int(raw_query)
            for poke in self.pokemon_data:
                if self._dex_number(poke) == number:
                    return poke
            # the data has no numbers at all: fall back to the position in the list
            if not any(self._dex_number(p) is not None for p in self.pokemon_data):
                if 1 <= number <= len(self.pokemon_data):
                    return self.pokemon_data[number - 1]
            return None

        query_clean = self._clean_name(query)
        target_clean = self.alt_names_clean_map.get(query_clean, query_clean)

        for poke in self.pokemon_data:
            poke_name_clean = self._clean_name(poke.get("name", ""))

            if poke_name_clean == target_clean or poke_name_clean == query_clean:
                return poke

            names_field = self._get_field_value(poke, "Names")
            if names_field and query_clean in self._clean_name(names_field):
                return poke

        return None

    @commands.hybrid_command(
        name="dex",
        aliases=["pokedex", "pokeinfo"],
        description="Fetches Pokémon info or lists entries by region/type using -flag (e.g. -kanto, -grass).",
    )
    @app_commands.describe(pokemon="Pokémon name or number, or a -flag such as -kanto or -grass")
    async def dex(self, ctx: commands.Context, *, pokemon: str):
        """Fetches detailed info or filters Pokémon.
        
        Usage: 
          ?dex Bulbasaur
          ?dex 1
          ?dex -kanto
          ?dex -grass
        """
        if pokemon.startswith("-"):
            filter_term = pokemon[1:].strip()
            matches = self.filter_pokemon(filter_term)

            if not matches:
                embed = discord.Embed(
                    title="No Matching Pokémon Found",
                    description=f"Could not find any Pokémon matching region or type: `{filter_term}`",
                    color=discord.Color.red(),
                )
                return await ctx.send(embed=embed)

            names = [poke.get("name", "Unknown") for poke in matches]
            names_str = ", ".join(names)

            if len(names_str) > 3900:
                names_str = names_str[:3900] + "... and more."

            embed = discord.Embed(
                title=f"Filter Results for '{filter_term.title()}' ({len(matches)} found)",
                description=names_str,
                color=DARK_BLUE,
            )
            embed.set_footer(text="PokéInfo Dex Filter")
            return await ctx.send(embed=embed)

        poke = self.find_pokemon(pokemon)

        if not poke:
            embed = discord.Embed(
                title="Pokémon Not Found",
                description=f"Could not find any entry matching `{pokemon}`.",
                color=discord.Color.red(),
            )
            return await ctx.send(embed=embed)

        desc = poke.get("description", "No description available.")
        rarity = poke.get("rarity") or self._get_field_value(poke, "Rarity")
        if rarity:
            desc += f"\n\n**Rarity:** {rarity}"

        embed = discord.Embed(
            title=poke.get("title", poke.get("name", "Unknown")),
            description=desc,
            color=DARK_BLUE,
        )

        if poke.get("imageUrl"):
            embed.set_thumbnail(url=poke["imageUrl"])

        fields_dict = poke.get("fields", {}) or {}
        added_fields = {"rarity"}

        evolution_val = self._get_field_value(poke, "Evolution")
        if evolution_val:
            embed.add_field(name="Evolution", value=evolution_val, inline=False)
            added_fields.add("evolution")

        desired_order = [
            "Types", "Region", "Catchable",           # Row 1
            "Base Stats", "Names", "Appearance",     # Row 2
            "Gender Ratio", "Egg Groups", "Hatch Time" # Row 3
        ]

        for field_name in desired_order:
            val = self._get_field_value(poke, field_name)
            if val:
                embed.add_field(name=field_name, value=val, inline=True)
                added_fields.add(field_name.lower())

        for key, value in fields_dict.items():
            if key.lower() not in added_fields and value:
                embed.add_field(name=key, value=str(value), inline=True)

        embed.set_footer(text="PokéInfo Dex")
        await ctx.send(embed=embed)

async def setup(bot: commands.Bot):
    await bot.add_cog(PokeInfo(bot))