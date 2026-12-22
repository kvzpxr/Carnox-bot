import asyncio
import io
import json
import re
import unicodedata
from pathlib import Path
import os
from dotenv import load_dotenv

import aiohttp
import discord
from discord.ext import commands
import numpy as np
from motor.motor_asyncio import AsyncIOMotorClient
from cogs.poketwo.lockconfig import resolve_lock_settings
from view.embeds import send_plain

try:
    import onnxruntime as ort
except ImportError:
    ort = None

from PIL import Image, UnidentifiedImageError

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
ONNX_PATH = DATA_DIR / "model.onnx"
LABELS_PATH = DATA_DIR / "labels.json"
CONFIG_PATH = DATA_DIR / "config.json"
RARE_PATH = DATA_DIR / "rare.json"
REGIONAL_PATH = DATA_DIR / "regional.json"
EEVOS_PATH = DATA_DIR / "eevos.json"
GMAX_PATH = DATA_DIR / "gigantamax.json"
PARADOX_PATH = DATA_DIR / "paradox.json"
VARIANTS_PATH = DATA_DIR / "pokemonvar.json"
POKEINFO_PATH = DATA_DIR / "pokeinfo.json"
ALT_NAME_PATH = DATA_DIR / "alt_name.json"

# Classes the model can output that are NOT real spawns. They are never announced/pinged/locked.
IGNORED_LABELS = {"missingno"}

MAX_IMAGE_BYTES = 12 * 1024 * 1024

ALL_TYPES = [
    "Normal", "Fire", "Water", "Grass", "Electric", "Ice",
    "Fighting", "Poison", "Ground", "Flying", "Psychic", "Bug",
    "Rock", "Ghost", "Dragon", "Steel", "Fairy", "Dark"
]


class PoketwoRecognizer(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.poketwo_id = 716390085896962058
        self.correct_log_channel_id = 1573351387184496740
        self.wrong_log_channel_id = 1573351404867690568
        self.target_phrases = [
            "a wild pokémon has appeared!",
            "a new wild pokémon has appeared!",
        ]

        self.session: aiohttp.ClientSession | None = None
        self.last_predictions: dict[int, str] = {}
        self.rare_pokemon: set[str] = set()
        self.regional_pokemon: set[str] = set()
        self.eevos_pokemon: set[str] = set()
        self.gmax_pokemon: set[str] = set()
        self.paradox_pokemon: set[str] = set()
        self.pokemon_vars: dict | list = {}
        self.poke_info_map: dict[str, dict] = {}
        self.alt_names_map: dict[str, list[str]] = {}

        # MobileNetV3 classifier state (filled in by _load_models)
        self.ort_session = None
        self.labels: list[str] = []
        self.input_name = "images"
        self.output_name = "logits"
        self.image_size = 224
        self.mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
        self.std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
        self.background = (248, 248, 248)

        self._load_models()
        self._load_static_files()

    async def cog_load(self):
        """Reuse a single HTTP session across all recognition requests."""
        self.session = aiohttp.ClientSession()

    async def cog_unload(self):
        """Ensure session is properly closed on cog unload."""
        if self.session and not self.session.closed:
            await self.session.close()

    def _load_models(self):
        try:
            if ort is None:
                print("[PoketwoRecognizer] ONNX Runtime is not installed.")
                return

            with open(LABELS_PATH, "r", encoding="utf-8") as f:
                raw_labels = json.load(f)
            if isinstance(raw_labels, dict):
                raw_labels = raw_labels.get("labels")
            if not isinstance(raw_labels, list) or not raw_labels:
                raise ValueError(f"Invalid labels file: {LABELS_PATH}")
            self.labels = [str(x) for x in raw_labels]

            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                self.image_size = int(cfg.get("image_size", self.image_size))
                self.mean = np.array(cfg.get("mean", self.mean), dtype=np.float32)
                self.std = np.array(cfg.get("std", self.std), dtype=np.float32)
                self.background = tuple(int(x) for x in cfg.get("background", self.background))
            except FileNotFoundError:
                pass  # defaults above match the shipped config

            opts = ort.SessionOptions()
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            # MobileNetV3 is tiny; one thread keeps CPU use predictable alongside the bot.
            opts.intra_op_num_threads = 1
            opts.inter_op_num_threads = 1
            wanted = ["CUDAExecutionProvider", "CPUExecutionProvider"]
            providers = [p for p in wanted if p in ort.get_available_providers()] or ["CPUExecutionProvider"]

            self.ort_session = ort.InferenceSession(str(ONNX_PATH), sess_options=opts, providers=providers)
            self.input_name = self.ort_session.get_inputs()[0].name
            self.output_name = self.ort_session.get_outputs()[0].name

            n_out = self.ort_session.get_outputs()[0].shape[-1]
            if isinstance(n_out, int) and n_out != len(self.labels):
                raise ValueError(f"Model has {n_out} outputs but labels.json has {len(self.labels)} labels.")

            print(f"[PoketwoRecognizer] Classifier loaded ({len(self.labels)} classes).")
        except Exception as e:
            self.ort_session = None
            print(f"[PoketwoRecognizer] Failed to load models: {e}")

    def _load_static_files(self):
        try:
            with open(VARIANTS_PATH, "r", encoding="utf-8") as f:
                self.pokemon_vars = json.load(f)

            with open(POKEINFO_PATH, "r", encoding="utf-8") as f:
                raw_info = json.load(f)
                if isinstance(raw_info, list):
                    self.poke_info_map = {
                        self._clean_pokemon_name(item.get("name", "")): item
                        for item in raw_info if isinstance(item, dict) and "name" in item
                    }
                else:
                    self.poke_info_map = raw_info

            try:
                with open(ALT_NAME_PATH, "r", encoding="utf-8") as f:
                    raw_alt = json.load(f)
                    self.alt_names_map = {
                        self._clean_pokemon_name(k): v
                        for k, v in raw_alt.items() if isinstance(v, list)
                    }
            except FileNotFoundError: pass

            with open(RARE_PATH, "r", encoding="utf-8") as f:
                self.rare_pokemon = {self._clean_pokemon_name(p) for p in json.load(f)}
            with open(REGIONAL_PATH, "r", encoding="utf-8") as f:
                self.regional_pokemon = {self._clean_pokemon_name(p) for p in json.load(f)}
            try:
                with open(EEVOS_PATH, "r", encoding="utf-8") as f:
                    self.eevos_pokemon = {self._clean_pokemon_name(p) for p in json.load(f)}
            except FileNotFoundError: pass
            try:
                with open(GMAX_PATH, "r", encoding="utf-8") as f:
                    self.gmax_pokemon = {self._clean_pokemon_name(p) for p in json.load(f)}
            except FileNotFoundError: pass
            
            try:
                with open(PARADOX_PATH, "r", encoding="utf-8") as f:
                    self.paradox_pokemon = {self._clean_pokemon_name(p) for p in json.load(f)}
            except FileNotFoundError: pass
        except Exception as e:
            print(f"[PoketwoRecognizer] Failed to load static files: {e}")

    def _clean_pokemon_name(self, name: str) -> str:
        return re.sub(r'[^a-zA-Z0-9]', '', name).lower()

    def _is_correct_guess(self, actual_name: str, gender: str | None, predicted: str) -> bool:
        """Compare the guessed label with the name Pokétwo printed (caught/fled message).
        Accents are ignored (Flabébé == flabebe). Pokétwo prints Nidoran for both genders
        (the sex is only an icon), so nidoran-f / nidoran-m are checked against it."""
        strip = lambda t: "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))
        actual = self._clean_pokemon_name(strip(actual_name))
        guess = self._clean_pokemon_name(strip(predicted))
        if guess in ("nidoranf", "nidoranm"):
            if actual != "nidoran":
                return False
            if gender == "♀":
                return guess == "nidoranf"
            if gender == "♂":
                return guess == "nidoranm"
            return True   # gender icon unreadable: the species matches
        return actual == guess

    async def _log_guess_result(self, message: discord.Message, predicted: str, actual_name: str,
                                gender: str | None, how: str) -> None:
        is_correct = self._is_correct_guess(actual_name, gender, predicted)
        if is_correct:
            status = f"✅ Correct! Guessed: `{predicted}`"
        else:
            status = f"❌ Wrong! Guessed: `{predicted}` ({how}: `{actual_name.title()}`)"
        log_ch = self.bot.get_channel(
            self.correct_log_channel_id if is_correct else self.wrong_log_channel_id
        )
        if log_ch:
            await log_ch.send(f"{status}\n{message.jump_url}")

    def _get_shortest_alt_name(self, pokemon_name: str) -> str | None:
        clean_pkm = self._clean_pokemon_name(pokemon_name)
        aliases = self.alt_names_map.get(clean_pkm, [])
        if not aliases:
            return None
        
        candidates = [
            name for name in [pokemon_name] + aliases
            if name and name.isascii()
        ]
        if not candidates:
            return None
            
        return min(candidates, key=len)

    async def format_user_pings_batch(
        self, user_map: dict[str, list[int]]
    ) -> dict[str, tuple[list[str], list[str]]]:
        all_user_ids = set(uid for uids in user_map.values() for uid in uids)
        if not all_user_ids:
            return {key: ([], []) for key in user_map}

        afk_docs = await afk_col.find(
            {"user_id": {"$in": list(all_user_ids)}, "afk": True}
        ).to_list(length=None)
        
        afk_user_settings = {doc["user_id"]: doc.get("settings", {}) for doc in afk_docs}

        results = {}
        for key, user_ids in user_map.items():
            all_pings = []
            online_pings = []
            ping_type = "sh" if key == "sh" else "col" if key == "col" else "type" if key == "type" else "region" if key == "region" else None

            for uid in user_ids:
                is_afk = uid in afk_user_settings
                if is_afk and ping_type:
                    if afk_user_settings[uid].get(ping_type, False):
                        is_afk = False

                if is_afk:
                    all_pings.append(f"<{uid}>(AFK)")
                else:
                    ping_str = f"<@{uid}>"
                    all_pings.append(ping_str)
                    online_pings.append(ping_str)

            results[key] = (all_pings, online_pings)

        return results

    @staticmethod
    def _fmt_users(pings: list[str]) -> str:
        """Mentions of the users who are here, plus a tiny '💤 n' for users who are AFK (they are not pinged)."""
        online = [p for p in pings if p.startswith("<@")]
        afk = len(pings) - len(online)
        return " ".join(online + ([f"💤{afk}"] if afk else []))

    async def build_spawn_ping_message(self, guild_id: int | None, pokemon_name: str, confidence: float, toggles: dict,
                                       force_name: bool = False) -> tuple[str, list[str], list[str], list[str]]:
        """Returns (message, sh pings, collection pings, reservers). The message is "" when naming is OFF
        (?spawnsconfig) and nobody needs pinging. `force_name` (the ?recognize command) always shows the name."""
        alt_name = self._get_shortest_alt_name(pokemon_name)
        alt_str = f" [{alt_name}]" if alt_name else ""
        # Small, single-line header (the old "# Detected: ..." heading was huge).
        header_text = f"🔎 **{pokemon_name.title()}**{alt_str} · `{confidence:.1%}`"
        naming = force_name or bool((toggles.get("spawns") or {}).get("naming", True))

        if not guild_id:
            return header_text, [], [], []

        clean_pkm = self._clean_pokemon_name(pokemon_name)
        info = self.poke_info_map.get(clean_pkm, {})
        fields = info.get("fields", {}) if isinstance(info, dict) else {}
        p_region = fields.get("Region", "").strip().lower()
        p_types = [t.lower() for t in ALL_TYPES if t.lower() in fields.get("Types", "").lower()]

        sh_docs, col_docs, type_docs, region_docs, reserve_docs, guild_cfg = await asyncio.gather(
            shinyhunt_col.find({"guild_id": guild_id, "shiny_hunt": clean_pkm}, projection={"user_id": 1}).to_list(length=None),
            collection_col.find({"guild_id": guild_id, "collection": clean_pkm}, projection={"user_id": 1}).to_list(length=None),
            type_col.find({"guild_id": guild_id, "type_pings": {"$in": p_types}}, projection={"user_id": 1}).to_list(length=None) if p_types else asyncio.sleep(0, result=[]),
            region_col.find({"guild_id": guild_id, "region_pings": p_region}, projection={"user_id": 1}).to_list(length=None) if p_region else asyncio.sleep(0, result=[]),
            reserves_col.find({"guild_id": guild_id, "reserves": clean_pkm}, projection={"user_id": 1}).to_list(length=None),
            toggles_col.find_one({"_id": guild_id}),
        )

        guild_cfg = guild_cfg or {}
        user_map = {
            "sh": [d["user_id"] for d in sh_docs],
            "col": [d["user_id"] for d in col_docs],
            "type": [d["user_id"] for d in type_docs],
            "region": [d["user_id"] for d in region_docs],
            "reserve": [d["user_id"] for d in reserve_docs],
        }

        ping_results = await self.format_user_pings_batch(user_map)

        sh_all, sh_online = ping_results["sh"]
        col_all, col_online = ping_results["col"]
        type_all, type_online = ping_results["type"]
        region_all, region_online = ping_results["region"]
        reservers_all, reservers_online = ping_results["reserve"]

        if reservers_all:
            reserved = f"📌 **RESERVED** · {self._fmt_users(reservers_all)}"
            return (f"{header_text}\n{reserved}" if naming else reserved), [], [], reservers_online

        lines = [header_text] if naming else []
        if sh_all: lines.append(f"✨ **Shiny hunt** · {self._fmt_users(sh_all)}")
        if col_all: lines.append(f"📖 **Collection** · {self._fmt_users(col_all)}")
        if type_all: lines.append(f"🏷️ **Type** · {self._fmt_users(type_all)}")
        if region_all: lines.append(f"🌍 **Region** · {self._fmt_users(region_all)}")

        if guild_cfg.get("rare") and clean_pkm in self.rare_pokemon:
            lines.append(f"💎 **Rare** · <@&{guild_cfg['rare']}>")
        if guild_cfg.get("regional") and clean_pkm in self.regional_pokemon:
            lines.append(f"🗺️ **Regional** · <@&{guild_cfg['regional']}>")
        if guild_cfg.get("gmax") and clean_pkm in self.gmax_pokemon:
            lines.append(f"💥 **GMax** · <@&{guild_cfg['gmax']}>")
        if guild_cfg.get("eevos") and clean_pkm in self.eevos_pokemon:
            lines.append(f"🦊 **Eevos** · <@&{guild_cfg['eevos']}>")
        if guild_cfg.get("paradox") and clean_pkm in self.paradox_pokemon:
            lines.append(f"⏳ **Paradox** · <@&{guild_cfg['paradox']}>")

        return "\n".join(lines), sh_online, col_online, reservers_online

    def _preprocess_image(self, image: Image.Image) -> np.ndarray:
        """Must mirror training: flatten alpha onto the grey background, fit inside
        224x224 keeping aspect ratio (letterbox), normalise with ImageNet mean/std."""
        size = self.image_size
        rgba = image.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (*self.background, 255))
        rgb = Image.alpha_composite(bg, rgba).convert("RGB")
        rgb.thumbnail((size, size), Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", (size, size), self.background)
        canvas.paste(rgb, ((size - rgb.width) // 2, (size - rgb.height) // 2))

        arr = np.asarray(canvas, dtype=np.float32) / 255.0
        arr = (arr - self.mean) / self.std
        return np.ascontiguousarray(np.transpose(arr, (2, 0, 1))[None, ...], dtype=np.float32)

    def _predict_pokemon(self, image: Image.Image) -> tuple[str, float]:
        if not self.ort_session or not self.labels:
            raise RuntimeError("Model not loaded.")
        tensor = self._preprocess_image(image)
        logits = np.asarray(
            self.ort_session.run([self.output_name], {self.input_name: tensor})[0], dtype=np.float32
        ).reshape(-1)
        if logits.size != len(self.labels):
            raise RuntimeError(f"Model returned {logits.size} scores but there are {len(self.labels)} labels.")

        logits -= logits.max()
        probs = np.exp(logits)
        probs /= probs.sum()
        best = int(np.argmax(probs))
        return self.labels[best], float(probs[best])

    def _predict_from_bytes(self, data: bytes) -> tuple[str, float]:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            return self._predict_pokemon(image)

    async def identify_from_url(self, url: str) -> tuple[str, float]:
        """Returns (label, confidence 0..1). Confidence is now a softmax probability
        (it used to be a cosine similarity)."""
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()

        timeout = aiohttp.ClientTimeout(total=20, connect=5, sock_read=12)
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                async with self.session.get(url, timeout=timeout) as resp:
                    resp.raise_for_status()
                    buf = bytearray()
                    # iterate to EOF: StreamReader.read(n) can return a partial image
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        buf.extend(chunk)
                        if len(buf) > MAX_IMAGE_BYTES:
                            raise ValueError("Image is too large (max 12 MB).")
                if not buf:
                    raise ValueError("The downloaded image is empty.")
                return await asyncio.to_thread(self._predict_from_bytes, bytes(buf))
            except UnidentifiedImageError as exc:
                raise ValueError("That URL is not a valid image.") from exc
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                # network hiccup or truncated image -> retry once
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(0.25)
        raise RuntimeError("Could not download/read the full image. Please try again.") from last_exc

    def extract_image_url(self, message: discord.Message) -> str | None:
        for a in message.attachments:
            if a.content_type and a.content_type.startswith("image/"): return a.url
        if message.embeds:
            for e in message.embeds:
                if e.image and e.image.url: return e.image.url
                if e.thumbnail and e.thumbnail.url: return e.thumbnail.url
        return None

    @commands.command(description="Identify the Pokémon in an image (reply to a spawn, attach an image, or paste a URL).", name="recognize")
    async def recognize_command(self, ctx: commands.Context, url: str = None):
        image_url = None
        if ctx.message.reference and ctx.message.reference.message_id:
            try:
                msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
                image_url = self.extract_image_url(msg)
            except discord.HTTPException: pass
        if not image_url and ctx.message.attachments:
            image_url = self.extract_image_url(ctx.message)
        if not image_url and url: image_url = url

        if not image_url:
            return await ctx.reply("❌ No image found!", mention_author=False)

        async with ctx.typing():
            try:
                pokemon_name, confidence = await self.identify_from_url(image_url)
                if self._clean_pokemon_name(pokemon_name) in IGNORED_LABELS:
                    return await ctx.reply("❓ Couldn't identify a Pokémon in that image.", mention_author=False)
                self.last_predictions[ctx.channel.id] = pokemon_name
                guild_id = ctx.guild.id if ctx.guild else None
                toggles = await toggles_col.find_one({"_id": guild_id}) or {}
                ping_msg, _, _, _ = await self.build_spawn_ping_message(guild_id, pokemon_name, confidence, toggles, force_name=True)
                # plain text on purpose: the pings stay ONE message (no embed copy of them)
                await send_plain(ctx.channel, ping_msg, reference=ctx.message, mention_author=False)
            except Exception as e:
                await ctx.reply(f"❌ Error: {e}", mention_author=False)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.id != self.poketwo_id:
            return

        full_text_list = [message.content]
        for embed in message.embeds:
            if embed.title:
                full_text_list.append(embed.title)
            if embed.description:
                full_text_list.append(embed.description)
        
        text_to_check = " ".join(full_text_list).lower()
        # Pokétwo shows the gender as a custom emoji (e.g. <:male:123>) right after the
        # name. Turn it into ♂/♀ (or drop other emoji) so the name can be read cleanly.
        def _emoji_to_text(m):
            emoji_name = m.group(1)
            if "female" in emoji_name:
                return " ♀ "
            if "male" in emoji_name:
                return " ♂ "
            return " "
        text_to_check = re.sub(r"<a?:(\w+):\d+>", _emoji_to_text, text_to_check)

        name_chars = r"a-zà-ÿ0-9\s\-'\."

        # 1) "You caught a Level 15 Pikipek ♂ (18.28%)!"
        catch_match = re.search(
            rf"you caught a level \d+\s+([{name_chars}]+?)\s*([♂♀])?\s*(?:\([0-9\.\%]+\)|!|$)",
            text_to_check,
            re.IGNORECASE
        )
        if catch_match:
            raw_caught = catch_match.group(1).strip()
            predicted = self.last_predictions.pop(message.channel.id, None)
            if predicted:
                await self._log_guess_result(message, predicted, raw_caught, catch_match.group(2), "Caught")
            return

        # 2) "Wild Nidoran ♂ fled. A new wild pokémon has appeared!"
        #    The previous spawn ran away: its name tells us whether the last guess was right.
        #    This message is ALSO the next spawn, so check the old guess first, then carry on.
        flee_match = re.search(
            rf"\bwild\s+([{name_chars}]+?)\s*([♂♀])?\s*fled\b",
            text_to_check,
            re.IGNORECASE
        )
        if flee_match:
            raw_fled = flee_match.group(1).strip()
            predicted = self.last_predictions.pop(message.channel.id, None)
            if predicted:
                await self._log_guess_result(message, predicted, raw_fled, flee_match.group(2), "Fled")

        target_phrases = [
            "a wild pokémon has appeared!",
            "a new wild pokémon has appeared!",
            "a wild pokemon has appeared!",
            "a new wild pokemon has appeared!",
        ]

        if not any(phrase in text_to_check for phrase in target_phrases):
            return

        image_url = self.extract_image_url(message)
        if not image_url:
            return

        try:
            guild_id = message.guild.id if message.guild else None
            toggles = ((await toggles_col.find_one({"_id": guild_id})) if guild_id else {}) or {}
            pokemon_name, confidence = await self.identify_from_url(image_url)
            if self._clean_pokemon_name(pokemon_name) in IGNORED_LABELS:
                return
            self.last_predictions[message.channel.id] = pokemon_name
            clean_pkm = self._clean_pokemon_name(pokemon_name)

            ping_msg, sh_pings, col_pings, reservers = await self.build_spawn_ping_message(
                guild_id, pokemon_name, confidence, toggles
            )
            if ping_msg:      # empty when naming is OFF and nobody has to be pinged
                await send_plain(message.channel, ping_msg)

            # Shiny-hunt timer / steal detection (configured with ?spawnsconfig)
            spawn_cog = self.bot.get_cog("SpawnConfig")
            if spawn_cog and message.guild:
                await spawn_cog.handle_spawn(message, clean_pkm, pokemon_name, toggles)

            lock_cog = self.bot.get_cog("Lock")
            if lock_cog and message.guild:
                is_rare = bool(toggles.get("rare") and clean_pkm in self.rare_pokemon)
                is_regional = bool(toggles.get("regional") and clean_pkm in self.regional_pokemon)
                is_gmax = bool(clean_pkm in self.gmax_pokemon)
                is_eevos = bool(clean_pkm in self.eevos_pokemon)
                is_paradox = bool(clean_pkm in self.paradox_pokemon)

                # First category (in priority order) that applies to this spawn AND is allowed to lock
                # by ?p2config (overall Auto-Lock + the category's enabled/whitelist/blacklist) wins.
                chain = [
                    ("shinyhunt", bool(sh_pings)), ("collection", bool(col_pings)), ("reserve", bool(reservers)),
                    ("rare", is_rare), ("regional", is_regional), ("gmax", is_gmax),
                    ("eevos", is_eevos), ("paradox", is_paradox),
                ]
                lock_type, lock_delay, unlock_delay = None, 0, 0
                for candidate, applies in chain:
                    if not applies:
                        continue
                    resolved = resolve_lock_settings(toggles, candidate, message.channel)
                    if resolved:
                        lock_type = candidate
                        lock_delay, unlock_delay = resolved
                        break

                if lock_type:
                    # Users allowed to unlock when "Restricted Unlock" is ON for this category:
                    #   shinyhunt -> the pinged shiny hunters, collection -> the pinged collectors,
                    #   reserve -> the reservers. Role based locks are handled by the role id.
                    source = {"shinyhunt": sh_pings, "collection": col_pings, "reserve": reservers}.get(lock_type) or []
                    reserver_ids = [int(uid) for uid in re.findall(r'\d+', "".join(source))]

                    await lock_cog.auto_lock(
                        channel=message.channel,
                        lock_delay=lock_delay,
                        unlock_delay=unlock_delay,
                        lock_type=lock_type,
                        allowed_user_ids=reserver_ids
                    )
        except Exception as e:
            print(f"Spawn detection error: {e}")

async def setup(bot: commands.Bot):
    await bot.add_cog(PoketwoRecognizer(bot))