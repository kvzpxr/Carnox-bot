# Guild Cleanup Cog - when the bot leaves / is kicked from / is banned from a server (or the server is deleted),
# the data saved for that server is deleted from MongoDB.
#
# (Not triggered by a Discord outage: that fires on_guild_unavailable, not on_guild_remove.)
import os

import discord
from discord.ext import commands
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

load_dotenv()

MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]

# Set to True to ALSO delete the members' data of that server (warns, catches, message counts, invite stats,
# join history and the ?sh / ?cl / ?tp / ?rp / reserve ping lists). Left False, those are kept in case the bot is re-invited.
PURGE_MEMBER_DATA = False

# collection -> the field that holds the server id ("_id" for config documents keyed by the server id).
# The id is matched both as text and as a number, because some cogs save it one way and some the other.
CONFIGS_AND_RUNTIME = {
    "gtn_config": "guild_id",
    "gtn_games": "guild_id",
    "giveaway_configs": "_id",
    "giveaways": "guild_id",
    "ticket_config": "_id",
    "apply_config": "_id",
    "apply_submissions": "guild_id",
    "verify_config": "_id",
    "roll_config": "_id",
    "server_config": "_id",
    "welcome_configs": "_id",
    "automod_configs": "_id",
    "starboard": "_id",
    "p2_config": "_id",             # ?lockconfig + ?spawnsconfig
    "invites_logs": "guild_id",     # invite log channel + tracking toggle
    "stickies": "guild_id",
    "stick_reactions": "guild_id",
    "reminders": "guild_id",
    "timed_roles": "guild_id",
    "reaction_roles": "guild_id",
    "lock_messages": "guild_id",
    "boost_role_grants": "guild_id",
    "temp_channel_locks": "guild_id",
    "mass_config": "_id",
    "mass_sessions": "guild_id",
}

MEMBER_DATA = {
    "warns": "guild_id",
    "catches": "guild_id",
    "message_counts": "guild_id",
    "invites": "guild_id",
    "join_history": "guild_id",
    "shinyhunt_ping": "guild_id",
    "collection_ping": "guild_id",
    "type_ping": "guild_id",
    "region_ping": "guild_id",
    "reserve_ping": "guild_id",
}


class GuildCleanup(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        ids = [str(guild.id), guild.id]

        # stop the giveaway timers of that server first, so they don't try to end giveaways in a server we left
        giveaway_cog = self.bot.get_cog("Giveaway")
        if giveaway_cog:
            try:
                async for doc in db["giveaways"].find({"guild_id": {"$in": ids}}, projection={"message_id": 1}):
                    task = giveaway_cog.active_giveaways.pop(doc["message_id"], None)
                    if task:
                        task.cancel()
                    giveaway_cog.msg_trackers.pop(doc["message_id"], None)
                giveaway_cog.entry_roles.pop(str(guild.id), None)
                giveaway_cog.blacklisted_roles.pop(str(guild.id), None)
            except Exception as e:
                print(f"[cleanup] couldn't stop the giveaways of {guild.id}: {e!r}")

        groups = dict(CONFIGS_AND_RUNTIME)
        if PURGE_MEMBER_DATA:
            groups.update(MEMBER_DATA)

        deleted = 0
        for name, field in groups.items():
            try:
                result = await db[name].delete_many({field: {"$in": ids}})
                deleted += result.deleted_count
            except Exception as e:     # one failing collection must not stop the others
                print(f"[cleanup] couldn't clean {name} for {guild.id}: {e!r}")
        print(f"[cleanup] left {guild.name} ({guild.id}): deleted {deleted} document(s)")


async def setup(bot: commands.Bot):
    await bot.add_cog(GuildCleanup(bot))
