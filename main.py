import os
import sys
sys.dont_write_bytecode = True

import discord
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

# --- HELP COMMAND ---
# Fully dynamic (see helpsystem.py): reads the live command list, so renaming a command
# never needs a change here.
from helpsystem import CustomHelpCommand
from errors import handle_command_error
import view.button as viewbutton

class MyBot(commands.Bot):
    async def setup_hook(self):
            # Moderation folder
            await self.load_extension('cogs.moderation.category')
            await self.load_extension('cogs.moderation.channels')
            await self.load_extension('cogs.moderation.members')
            await self.load_extension('cogs.moderation.message')
            await self.load_extension('cogs.moderation.role')

            # Event folder
            await self.load_extension('cogs.utility.giveaway')
            await self.load_extension('cogs.utility.guessthenumber')
            await self.load_extension('cogs.utility.util')
            await self.load_extension('cogs.utility.roll')
            await self.load_extension('cogs.utility.ticket')
            await self.load_extension('cogs.utility.invite')
            await self.load_extension('cogs.utility.verify')
            await self.load_extension('cogs.utility.apply')
            await self.load_extension('cogs.utility.guildcleanup')

            # User subfolder
            await self.load_extension('cogs.users.economy')
            await self.load_extension('cogs.users.gamble')
            await self.load_extension('cogs.users.game')

            # Poketwo subfolder
            await self.load_extension('cogs.poketwo.lock')
            await self.load_extension('cogs.poketwo.recognize')
            await self.load_extension('cogs.poketwo.pings')
            await self.load_extension('cogs.poketwo.catches')
            await self.load_extension("cogs.poketwo.hint")
            await self.load_extension("cogs.poketwo.starboard")
            await self.load_extension("cogs.poketwo.pokeinfo")
            await self.load_extension("cogs.poketwo.lockconfig")
            await self.load_extension("cogs.poketwo.spawnsconfig")
            await self.load_extension("cogs.poketwo.extract")
            await self.load_extension("cogs.poketwo.massincense")

            # Owner commands (root)
            await self.load_extension("owner")

            # SYNCS THE SLASH COMMANDS TO DISCORD
            await self.tree.sync()
            print("Slash commands synced!")

viewbutton.install()  # 10-minute button expiry + auto-disable on timeout

bot = MyBot(
    command_prefix='?', 
    intents=intents, 
    help_command=CustomHelpCommand()
)

@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    """Single place that answers every command error (see errors.py)."""
    await handle_command_error(ctx, error)

@bot.event
async def on_ready():
    print(f'Logged in as {bot.user} (ID: {bot.user.id})')
    print('------')

if __name__ == "__main__":
    bot.run(os.getenv("TOKEN"))
