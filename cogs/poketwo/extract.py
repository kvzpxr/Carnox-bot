import re
import discord
from view.theme import DARK_BLUE
from discord.ext import commands

class CopyView(discord.ui.View):
    """Interactive view providing buttons for easy copying of extracted data."""
    def __init__(self, market_ids: list = None, names: list = None, dex_nums: list = None):
        super().__init__(timeout=600.0) # View times out after 3 minutes
        self.market_ids = market_ids or []
        self.names = names or []
        self.dex_nums = dex_nums or []

        # Hide buttons if data is missing
        if not self.market_ids:
            self.remove_item(self.copy_ids_btn)
        if not self.names:
            self.remove_item(self.copy_names_btn)
        if not self.dex_nums:
            self.remove_item(self.copy_dex_btn)

    @discord.ui.button(label="Copy Market IDs", style=discord.ButtonStyle.primary, emoji="📋", custom_id="copy_ids")
    async def copy_ids_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        content = " ".join(self.market_ids)
        await interaction.response.send_message(f"```\n{content}\n```", ephemeral=True)

    @discord.ui.button(label="Copy Pokémon Names", style=discord.ButtonStyle.secondary, emoji="📝", custom_id="copy_names")
    async def copy_names_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        content = ", ".join(self.names)
        await interaction.response.send_message(f"```\n{content}\n```", ephemeral=True)

    @discord.ui.button(label="Copy Dex Numbers", style=discord.ButtonStyle.secondary, emoji="🔢", custom_id="copy_dex")
    async def copy_dex_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        content = " ".join([f"#{num}" for num in self.dex_nums])
        await interaction.response.send_message(f"```\n{content}\n```", ephemeral=True)


class ExtractCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.command(name="extract")
    async def extract(self, ctx: commands.Context):
        """Extracts Pokémon names, Dex numbers, and Market IDs from a replied message."""
        
        # 1. Ensure the user replied to a message
        ref = ctx.message.reference
        if not ref or not ref.message_id:
            await ctx.send("❌ Please reply to a Pokétwo message and type `?extract`!")
            return

        # 2. Fetch the target message
        try:
            target_msg = await ctx.channel.fetch_message(ref.message_id)
        except discord.NotFound:
            await ctx.send("❌ Could not find the referenced message.")
            return

        # 3. Combine text from message content and all embed fields
        text_content = [target_msg.content] if target_msg.content else []
        for embed in target_msg.embeds:
            if embed.title:
                text_content.append(embed.title)
            if embed.description:
                text_content.append(embed.description)
            if embed.author and embed.author.name:
                text_content.append(embed.author.name)
            for field in embed.fields:
                text_content.append(f"{field.name}\n{field.value}")

        full_text = "\n".join(text_content)

        if not full_text.strip():
            await ctx.send("❌ The replied message contains no text or embeds.")
            return

        # 4. Pattern matching
        # Matches Pokétwo Marketplace: ID, Level, Pokémon Name
        market_matches = re.findall(
            r"(?:`?(\d{6,12})`?).*?Level\s+\d+\s+([A-Za-z0-9\s'-]+?)(?:\s+[♂♀])?\s+•",
            full_text
        )

        # Matches Pokédex/Listings: Pokémon Name #DexNumber
        dex_matches = re.findall(
            r"([A-Za-z0-9\s'-]+?)\s+#(\d+)",
            full_text
        )

        # 5. Build response embed
        embed_response = discord.Embed(
            title="📦 Extracted Pokétwo Data",
            color=DARK_BLUE
        )

        extracted_ids = []
        extracted_names = []
        extracted_dex = []

        if market_matches:
            formatted_items = []
            for market_id, name in market_matches:
                clean_name = name.strip()
                extracted_ids.append(market_id)
                extracted_names.append(clean_name)
                formatted_items.append(f"**ID:** `{market_id}` | **Name:** `{clean_name}`")

            output_text = "\n".join(formatted_items)
            if len(output_text) > 1024:
                output_text = output_text[:1000] + "\n... (truncated)"

            embed_response.add_field(name="Market Listings", value=output_text, inline=False)

        elif dex_matches:
            formatted_dex = []
            for name, dex_num in dex_matches:
                clean_name = re.sub(r"^[^\w]+", "", name.strip()).strip("* ")
                if clean_name:
                    extracted_names.append(clean_name)
                    extracted_dex.append(dex_num)
                    formatted_dex.append(f"**Dex #:** `{dex_num}` | **Name:** `{clean_name}`")

            output_text = "\n".join(formatted_dex)
            if len(output_text) > 1024:
                output_text = output_text[:1000] + "\n... (truncated)"

            embed_response.add_field(name="Pokédex / Quest Listings", value=output_text, inline=False)

        else:
            # Fallback matching for general level listings (e.g. Level 23 Whismur)
            level_matches = re.findall(r"Level\s+\d+\s+([A-Za-z0-9\s'-]+?)(?:\s+[♂♀])?\b", full_text)
            if level_matches:
                extracted_names = list(dict.fromkeys([n.strip() for n in level_matches if n.strip()]))
                formatted_names = [f"`{name}`" for name in extracted_names[:25]]
                embed_response.add_field(
                    name="Extracted Pokémon Names",
                    value=", ".join(formatted_names),
                    inline=False
                )
            else:
                await ctx.send("⚠️ No Pokétwo market IDs or Pokémon names found in that message.")
                return

        # Attach interactive UI buttons for copying
        view = CopyView(market_ids=extracted_ids, names=extracted_names, dex_nums=extracted_dex)
        await ctx.send(embed=embed_response, view=view)


async def setup(bot: commands.Bot):
    await bot.add_cog(ExtractCog(bot))