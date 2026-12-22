import json
import os
import re
import discord
from discord.ext import commands
from dotenv import load_dotenv

from motor.motor_asyncio import AsyncIOMotorClient

# Load environment variables
load_dotenv()

POKETWO_ID = 716390085896962058

MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]
toggles_col = db["p2_config"]

class HintSolver(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # Don't load on startup; set to None until triggered
        self.pokemon_list: list[str] | None = None

    def load_pokemon(self) -> list[str]:
        """Loads Pokémon names from pokemonvar.json in the current or root folder."""
        cog_dir = os.path.dirname(__file__)
        possible_paths = [
            os.path.join(cog_dir, "data/pokemonvar.json"),
            os.path.join(os.path.dirname(cog_dir), "data/pokemonvar.json"),
            "data/pokemonvar.json",
        ]

        for path in possible_paths:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    print(f"Loaded {len(data)} Pokémon from {path}.")
                    return data

        print("Warning: pokemonvar.json was not found.")
        return []

    def get_pokemon_list(self) -> list[str]:
        """Lazy loader: Loads and caches the list only when needed."""
        if self.pokemon_list is None:
            self.pokemon_list = self.load_pokemon()
        return self.pokemon_list

    def solve_hint(self, message_content: str) -> list[str]:
        """Extracts hint characters and matches names against pokemonvar.json."""
        pokemon_list = self.get_pokemon_list()

        hint = message_content.replace("The pokémon is", "").strip()

        if hint.endswith("."):
            hint = hint[:-1]

        # Strip Discord escape characters (e.g., '\_' -> '_')
        hint = hint.replace(r"\_", "_").replace("\\", "")

        # Convert '_' to wildcard '.' for regex
        pattern_parts = ["." if char == "_" else re.escape(char) for char in hint]
        pattern = f"^{''.join(pattern_parts)}$"

        regex = re.compile(pattern, re.IGNORECASE)
        return [name for name in pokemon_list if regex.match(name)]

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # Ignore messages not sent by Pokétwo
        if message.author.id != POKETWO_ID:
            return

        # Handle Pokétwo's actual hint response
        # Handle Pokétwo's actual hint response
        if message.content.startswith("The pokémon is"):
            
            # --- CHECK TOGGLES HERE ---
            if message.guild:
                toggles = await toggles_col.find_one({"_id": message.guild.id})
                if toggles and toggles.get("hintsolver", True) is False:
                    return # Exit silently if hint solver is toggled off
            # --------------------------

            matches = self.solve_hint(message.content)

            if not matches:
                return

            if len(matches) == 1:
                await message.channel.send(f"**Possible Pokemon:** `{matches[0]}`")
            else:
                names = ", ".join(f"`{m}`" for m in matches[:10])
                count_info = f" (+{len(matches) - 10} more)" if len(matches) > 10 else ""
                await message.channel.send(f"**Possible Matches:** {names}{count_info}")
                
async def setup(bot: commands.Bot):
    await bot.add_cog(HintSolver(bot))