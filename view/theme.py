"""Central colour palette for the bot.

DARK_BLUE is the default colour for every normal embed (tickets, giveaways, info
commands, help, ...). Semantic colours stay as they are on purpose:
  * GREEN  -> success / ON / unlock / confirm
  * RED    -> error / OFF / lock / destructive confirmation
  * GOLD   -> warnings (missing / invalid arguments)
Change DARK_BLUE here to re-theme the whole bot.
"""
import discord

DARK_BLUE = discord.Color(0x1F3F8F)
SUCCESS = discord.Color.green()
DANGER = discord.Color.red()
WARNING = discord.Color.gold()
