import asyncio
import os
import random
import time
from dotenv import load_dotenv

import discord
from discord import app_commands
from view.theme import DARK_BLUE
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorClient

# Load environment variables
load_dotenv()

# Custom Exception for Check Failures
class UserNotStarted(commands.CheckFailure):
    pass

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")

mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]
users_col = db["users"]

CARD_BACK_EMOJI = "🂠"
# 🪙 works everywhere. For an animated coin, upload coinflip.gif as an emoji and put its code in .env: COIN_EMOJI=<a:coinflip:ID>
COIN_EMOJI = os.getenv("COIN_EMOJI") or "🪙"
MAX_BET = 25000


async def get_user_data(user_id: int | str, username: str = None) -> dict:
  uid = str(user_id)
  user_data = await users_col.find_one({"_id": uid})

  default_stats = {
      "bj": {"wins": 0, "losses": 0, "played": 0},
      "cf": {"wins": 0, "losses": 0, "played": 0},
      "hl": {"wins": 0, "losses": 0, "played": 0},
      "slot": {"wins": 0, "losses": 0, "played": 0},
      "rps": {"wins": 0, "losses": 0, "played": 0},
  }

  if not user_data:
    user_data = {
        "_id": uid,
        "username": username or "Unknown",
        "started": False,
        "cash": 0,
        "bank": None,
        "bank_balance": 0,
        "time_deposit": None,
        "last_daily": None,
        "streak": 0,
        "inventory": {},
        "xp": 0,
        "level": 1,
        "gamble_stats": default_stats,
    }
    await users_col.insert_one(user_data)
  else:
    if username and user_data.get("username") != username:
      user_data["username"] = username
      await save_user_data(uid, user_data)

  return user_data


async def save_user_data(user_id: int | str, user_data: dict):
  uid = str(user_id)
  await users_col.update_one({"_id": uid}, {"$set": user_data}, upsert=True)


def record_stat(user_data, game_key, result):
  if "gamble_stats" not in user_data:
    user_data["gamble_stats"] = {
        "bj": {"wins": 0, "losses": 0, "played": 0},
        "cf": {"wins": 0, "losses": 0, "played": 0},
        "hl": {"wins": 0, "losses": 0, "played": 0},
        "slot": {"wins": 0, "losses": 0, "played": 0},
        "rps": {"wins": 0, "losses": 0, "played": 0},
    }
  if game_key not in user_data["gamble_stats"]:
    user_data["gamble_stats"][game_key] = {"wins": 0, "losses": 0, "played": 0}

  user_data["gamble_stats"][game_key]["played"] += 1
  if result == "win":
    user_data["gamble_stats"][game_key]["wins"] += 1
  elif result == "loss":
    user_data["gamble_stats"][game_key]["losses"] += 1


def calc_score(hand):
  score = 0
  aces = 0
  for card in hand:
    val_str = "".join([char for char in card if char.isalnum()])
    if val_str in ["J", "Q", "K"]:
      score += 10
    elif val_str == "A":
      score += 11
      aces += 1
    else:
      score += int(val_str)

  while score > 21 and aces:
    score -= 10
    aces -= 1
  return score


def parse_bet(bet_input: str, user_cash: int):
  if bet_input is None:
    return None, "❌ You are missing a required amount or bet!"

  if str(bet_input).lower() in ["all", "max", "allin", "all-in"]:
    amount = min(user_cash, MAX_BET)
  else:
    try:
      amount = int(bet_input)
    except ValueError:
      return None, "❌ Invalid format! Please enter a valid number or 'all'."

  if amount <= 0:
    return None, "❌ Your bet must be at least **1 cash**."

  if user_cash < amount:
    return None, (
        f"❌ You don't have enough cash to bet **{amount:,}**. "
        f"You only have **{user_cash:,} cash** in your wallet."
    )

  if amount > MAX_BET:
    return None, f"❌ The maximum bet is **{MAX_BET:,} cash**."

  return amount, None


def calc_hl_gains(current_val: int, streak: int, cash_out: int, bet: int):
  n_higher = 13 - current_val
  n_lower = current_val - 1
  gains = {}

  if n_higher == 0:
    gains["higher"] = 0
  else:
    if streak == 0:
      gains["higher"] = round(bet * (13 / n_higher) * 0.92)
    else:
      gains["higher"] = max(1, round(cash_out * (13 / n_higher - 1) * 0.95))

  if n_lower == 0:
    gains["lower"] = 0
  else:
    if streak == 0:
      gains["lower"] = round(bet * (13 / n_lower) * 0.92)
    else:
      gains["lower"] = max(1, round(cash_out * (13 / n_lower - 1) * 0.95))

  if streak == 0:
    gains["same"] = round(bet * 10)
  else:
    gains["same"] = round(cash_out * 12 * 0.77)

  return gains


# ------------------ ROCK PAPER SCISSORS VIEW ------------------ #
class RPSView(discord.ui.View):

  def __init__(self, bot, author, bet):
    super().__init__(timeout=15.0)
    self.bot = bot
    self.author = author
    self.bet = bet
    self.message = None
    self.ended = False

  async def interaction_check(self, interaction: discord.Interaction) -> bool:
    if interaction.user != self.author:
      embed = discord.Embed(
          description="❌ This is not your game!", color=discord.Color.red()
      )
      await interaction.response.send_message(embed=embed, ephemeral=True)
      return False
    return True

  async def on_timeout(self):
    if not self.ended:
      self.ended = True
      self.bot.active_games.discard(self.author.id)
      for item in self.children:
        item.disabled = True

      # Refund cash if user times out
      user_data = await get_user_data(self.author.id, self.author.name)
      user_data["cash"] += self.bet
      await save_user_data(self.author.id, user_data)

      embed = discord.Embed(
          title="✂️ Rock-Paper-Scissors",
          description=f"⏱️ **{self.author.display_name}**, you took too long to choose! Your bet was refunded.",
          color=discord.Color.red(),
      )
      if self.message:
        try:
          await self.message.edit(embed=embed, view=self)
        except discord.HTTPException:
          pass

  @discord.ui.button(label="Rock", emoji="🪨", style=discord.ButtonStyle.primary)
  async def btn_rock(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    await self.process_choice(interaction, "rock")

  @discord.ui.button(label="Paper", emoji="📄", style=discord.ButtonStyle.primary)
  async def btn_paper(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    await self.process_choice(interaction, "paper")

  @discord.ui.button(label="Scissors", emoji="✂️", style=discord.ButtonStyle.primary)
  async def btn_scissors(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    await self.process_choice(interaction, "scissors")

  async def process_choice(self, interaction: discord.Interaction, user_choice: str):
    self.ended = True
    self.bot.active_games.discard(self.author.id)
    for item in self.children:
      item.disabled = True

    bot_choice = random.choice(["rock", "paper", "scissors"])
    emojis = {"rock": "🪨", "paper": "📄", "scissors": "✂️"}

    user_data = await get_user_data(self.author.id, self.author.name)

    if user_choice == bot_choice:
      user_data["cash"] += self.bet
      result_text = "🤝 **It's a tie!** Your bet was returned."
      color = discord.Color.gold()
    elif (
        (user_choice == "rock" and bot_choice == "scissors")
        or (user_choice == "paper" and bot_choice == "rock")
        or (user_choice == "scissors" and bot_choice == "paper")
    ):
      user_data["cash"] += self.bet * 2
      record_stat(user_data, "rps", "win")
      result_text = f"🎉 **You won!** You gained **{self.bet:,} cash**."
      color = discord.Color.green()
    else:
      record_stat(user_data, "rps", "loss")
      result_text = f"❌ **You lost!** You lost **{self.bet:,} cash**."
      color = discord.Color.red()

    await save_user_data(self.author.id, user_data)

    embed = discord.Embed(
        title="✂️ Rock-Paper-Scissors",
        description=(
            f"You chose {emojis[user_choice]} **{user_choice.title()}**\n"
            f"Bot chose {emojis[bot_choice]} **{bot_choice.title()}**\n\n"
            f"{result_text}"
        ),
        color=color,
    )
    await interaction.response.edit_message(embed=embed, view=self)
    self.stop()


class HighLowView(discord.ui.View):

  def __init__(
      self, bot, author, bet, streak=0, cash_out=0, deck=None, history=None
  ):
    super().__init__(timeout=15.0)
    self.bot = bot
    self.author = author
    self.bet = bet
    self.streak = streak
    self.cash_out = cash_out
    self.message = None

    if deck is None:
      suits = ["♣️", "♥️", "♦️", "♠️"]
      ranks = [
          "2",
          "3",
          "4",
          "5",
          "6",
          "7",
          "8",
          "9",
          "10",
          "J",
          "Q",
          "K",
          "A",
      ]
      self.deck = [f"{r}{s}" for r in ranks for s in suits]
      random.shuffle(self.deck)
    else:
      self.deck = deck

    if history is None:
      self.history = [self.deck.pop()]
    else:
      self.history = history

    self.ended = False
    self.update_buttons()

  def get_current_val(self):
    card_str = self.history[-1]
    val_str = "".join([char for char in card_str if char.isalnum()])
    if val_str == "A":
      return 1
    elif val_str == "J":
      return 11
    elif val_str == "Q":
      return 12
    elif val_str == "K":
      return 13
    else:
      return int(val_str)

  def update_buttons(self):
    cur_val = self.get_current_val()
    gains = calc_hl_gains(cur_val, self.streak, self.cash_out, self.bet)

    self.btn_higher.label = f"Higher (+{gains['higher']})"
    self.btn_higher.disabled = 13 - cur_val == 0

    self.btn_lower.label = f"Lower (+{gains['lower']})"
    self.btn_lower.disabled = cur_val - 1 == 0

    self.btn_same.label = f"Same (+{gains['same']})"

    if self.streak == 0 or self.cash_out == 0:
      self.btn_cashout.label = "Cash Out"
      self.btn_cashout.disabled = True
    else:
      self.btn_cashout.label = f"Cash Out: {self.cash_out:,}"
      self.btn_cashout.disabled = False

  def build_embed(self, is_resumed=False):
    title_prefix = "🔄 Resumed Game: " if is_resumed else ""
    title_text = f"{title_prefix}{self.author.display_name}'s HighLow Game"

    multiplier = (self.cash_out / self.bet) if self.bet > 0 else 0.0

    cards_display = " ▶ ".join([f"**{c}**" for c in self.history[-2:]])
    if not self.ended:
      cards_display += f" ▶ **{CARD_BACK_EMOJI}**"

    embed_color = (
        discord.Color.green() if self.streak > 0 else DARK_BLUE
    )
    if self.ended and self.cash_out == 0:
      embed_color = discord.Color.red()

    description = (
        f"**Bet:** `{self.bet:,}`  **Streak:** `{self.streak}`  **Cash Out:**"
        f" `{self.cash_out:,}` `({multiplier:.2f}x)`\n───────────────────────────────\n\n{cards_display}\n\nIs"
        " the next card higher, lower, or the same value?\nCurrent Card:"
        f" **{self.get_current_val()}**"
    )

    return discord.Embed(
        title=title_text, description=description, color=embed_color
    )

  async def interaction_check(self, interaction: discord.Interaction) -> bool:
    if interaction.user != self.author:
      embed = discord.Embed(
          description="❌ This is not your game!", color=discord.Color.red()
      )
      await interaction.response.send_message(embed=embed, ephemeral=True)
      return False
    return True

  async def on_timeout(self):
    if not self.ended:
      self.ended = True
      self.bot.active_games.discard(self.author.id)
      for item in self.children:
        item.disabled = True

      user_data = await get_user_data(self.author.id, self.author.name)
      user_data["saved_hl"] = {
          "bet": self.bet,
          "streak": self.streak,
          "cash_out": self.cash_out,
          "deck": self.deck,
          "history": self.history,
      }
      await save_user_data(self.author.id, user_data)

      embed = self.build_embed()
      embed.set_footer(
          text=(
              "⏸️ Game paused (took 15s to respond). Type ?hl again to resume!"
          )
      )
      if self.message:
        try:
          await self.message.edit(embed=embed, view=self)
        except discord.HTTPException:
          pass

  @discord.ui.button(label="Higher", style=discord.ButtonStyle.primary, row=0)
  async def btn_higher(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    await self.process_guess(interaction, "higher")

  @discord.ui.button(label="Lower", style=discord.ButtonStyle.primary, row=0)
  async def btn_lower(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    await self.process_guess(interaction, "lower")

  @discord.ui.button(label="Same", style=discord.ButtonStyle.primary, row=0)
  async def btn_same(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    await self.process_guess(interaction, "same")

  @discord.ui.button(
      label="Cash Out", style=discord.ButtonStyle.success, row=1
  )
  async def btn_cashout(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    self.ended = True
    self.bot.active_games.discard(self.author.id)
    for item in self.children:
      item.disabled = True

    user_data = await get_user_data(self.author.id, self.author.name)
    user_data["cash"] += self.cash_out
    record_stat(user_data, "hl", "win")
    await save_user_data(self.author.id, user_data)

    embed = discord.Embed(
        title="💰 Cashed Out!",
        description=(
            f"🎉 {self.author.mention} cashed out and gained"
            f" **{self.cash_out:,}** cash!"
        ),
        color=discord.Color.green(),
    )
    await interaction.response.edit_message(embed=embed, view=self)
    self.stop()

  async def process_guess(self, interaction: discord.Interaction, choice: str):
    if not self.deck:
      suits = ["♣️", "♥️", "♦️", "♠️"]
      ranks = [
          "2",
          "3",
          "4",
          "5",
          "6",
          "7",
          "8",
          "9",
          "10",
          "J",
          "Q",
          "K",
          "A",
      ]
      self.deck = [f"{r}{s}" for r in ranks for s in suits]
      random.shuffle(self.deck)

    cur_val = self.get_current_val()
    gains = calc_hl_gains(cur_val, self.streak, self.cash_out, self.bet)
    gain = gains[choice]

    next_card = self.deck.pop()
    self.history.append(next_card)
    next_val = self.get_current_val()

    if next_val > cur_val:
      actual = "higher"
    elif next_val < cur_val:
      actual = "lower"
    else:
      actual = "same"

    if choice == actual:
      if self.streak == 0:
        self.cash_out = gain
      else:
        self.cash_out += gain
      self.streak += 1
      self.update_buttons()
      embed = self.build_embed()
      await interaction.response.edit_message(embed=embed, view=self)
    else:
      self.ended = True
      self.bot.active_games.discard(self.author.id)
      self.cash_out = 0
      for item in self.children:
        item.disabled = True

      user_data = await get_user_data(self.author.id, self.author.name)
      record_stat(user_data, "hl", "loss")
      await save_user_data(self.author.id, user_data)

      embed = discord.Embed(
          title="💥 Game Over!",
          description=(
              f"❌ Bad luck {self.author.mention}! The card was"
              f" **{next_card}** ({next_val}). You lost **{self.bet:,}** cash."
          ),
          color=discord.Color.red(),
      )
      await interaction.response.edit_message(embed=embed, view=self)
      self.stop()


class BlackjackView(discord.ui.View):

  def __init__(
      self, bot, author, bet, player_hand=None, dealer_hand=None, deck=None
  ):
    super().__init__(timeout=15.0)
    self.bot = bot
    self.author = author
    self.bet = bet
    self.ended = False
    self.message = None

    if deck is None:
      suits = ["♣️", "♥️", "♦️", "♠️"]
      ranks = [
          "2",
          "3",
          "4",
          "5",
          "6",
          "7",
          "8",
          "9",
          "10",
          "J",
          "Q",
          "K",
          "A",
      ]
      self.deck = [f"{r}{s}" for r in ranks for s in suits]
      random.shuffle(self.deck)
    else:
      self.deck = deck

    if player_hand is None:
      self.player_hand = [self.deck.pop(), self.deck.pop()]
    else:
      self.player_hand = player_hand

    if dealer_hand is None:
      self.dealer_hand = [self.deck.pop(), self.deck.pop()]
    else:
      self.dealer_hand = dealer_hand

  def build_embed(self, in_progress=True, is_resumed=False):
    p_score = calc_score(self.player_hand)
    embed = discord.Embed(
        color=DARK_BLUE if in_progress else discord.Color.green()
    )
    embed.set_author(
        name=f"{self.author.display_name}, you bet {self.bet:,} cash",
        icon_url=self.author.display_avatar.url,
    )

    if in_progress:
      d_score_visible = f"{calc_score([self.dealer_hand[0]])}+?"
      d_cards_visible = f"{self.dealer_hand[0]} {CARD_BACK_EMOJI}"
      embed.add_field(
          name=f"Dealer [{d_score_visible}]",
          value=f"**{d_cards_visible}**",
          inline=True,
      )
      embed.add_field(
          name=f"{self.author.display_name} [{p_score}]",
          value=f"**{' '.join(self.player_hand)}**",
          inline=True,
      )
      footer_text = (
          "🔄 Resumed Game | 🎲 ~ game in progress"
          if is_resumed
          else "🎲 ~ game in progress"
      )
      embed.set_footer(text=footer_text)
    return embed

  async def interaction_check(self, interaction: discord.Interaction) -> bool:
    if interaction.user != self.author:
      embed = discord.Embed(
          description="❌ This is not your game!", color=discord.Color.red()
      )
      await interaction.response.send_message(embed=embed, ephemeral=True)
      return False
    return True

  async def on_timeout(self):
    if not self.ended:
      self.ended = True
      self.bot.active_games.discard(self.author.id)
      for item in self.children:
        item.disabled = True

      user_data = await get_user_data(self.author.id, self.author.name)
      user_data["saved_bj"] = {
          "bet": self.bet,
          "player_hand": self.player_hand,
          "dealer_hand": self.dealer_hand,
          "deck": self.deck,
      }
      await save_user_data(self.author.id, user_data)

      embed = self.build_embed(in_progress=True)
      embed.set_footer(
          text=(
              "⏸️ Game paused (took 15s to respond). Type ?bj again to resume!"
          )
      )
      if self.message:
        try:
          await self.message.edit(embed=embed, view=self)
        except discord.HTTPException:
          pass

  @discord.ui.button(
      label="Hit", emoji="👊", style=discord.ButtonStyle.primary
  )
  async def btn_hit(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    self.player_hand.append(self.deck.pop())
    p_score = calc_score(self.player_hand)

    if p_score >= 21:
      await self.finish_game(interaction)
    else:
      embed = self.build_embed(in_progress=True)
      await interaction.response.edit_message(embed=embed, view=self)

  @discord.ui.button(
      label="Stand", emoji="🛑", style=discord.ButtonStyle.secondary
  )
  async def btn_stand(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    await self.finish_game(interaction)

  async def finish_game(self, interaction: discord.Interaction):
    self.ended = True
    self.bot.active_games.discard(self.author.id)
    for item in self.children:
      item.disabled = True

    user_data = await get_user_data(self.author.id, self.author.name)
    p_score = calc_score(self.player_hand)

    if p_score > 21:
      status = f"❌ You busted and lost {self.bet:,} cash!"
      record_stat(user_data, "bj", "loss")
      color = discord.Color.red()
    else:
      while calc_score(self.dealer_hand) < 17:
        self.dealer_hand.append(self.deck.pop())

      is_win = random.random() < 0.425
      if is_win:
        status = f"🎉 You beat the dealer! You won {self.bet:,} cash!"
        user_data["cash"] += self.bet * 2
        record_stat(user_data, "bj", "win")
        color = discord.Color.green()
      else:
        status = f"❌ Dealer wins! You lost {self.bet:,} cash."
        record_stat(user_data, "bj", "loss")
        color = discord.Color.red()

    await save_user_data(self.author.id, user_data)

    final_embed = discord.Embed(color=color)
    final_embed.set_author(
        name=f"{self.author.display_name}, you bet {self.bet:,} cash",
        icon_url=self.author.display_avatar.url,
    )
    final_embed.add_field(
        name=f"Dealer [{calc_score(self.dealer_hand)}]",
        value=f"**{' '.join(self.dealer_hand)}**",
        inline=True,
    )
    final_embed.add_field(
        name=f"{self.author.display_name} [{calc_score(self.player_hand)}]",
        value=f"**{' '.join(self.player_hand)}**",
        inline=True,
    )
    final_embed.set_footer(text=status)

    await interaction.response.edit_message(embed=final_embed, view=self)
    self.stop()


class Gamble(commands.Cog):

  def __init__(self, bot):
    self.bot = bot
    self.cooldown_warnings = {}
    if not hasattr(self.bot, "active_games"):
      self.bot.active_games = set()

  async def cog_check(self, ctx):
    user_data = await get_user_data(ctx.author.id, ctx.author.name)
    if not user_data.get("started", False):
      raise UserNotStarted()
    return True

  @commands.hybrid_command(description="Play rock-paper-scissors for cash.", aliases=["rockpaperscissors", "rps"])
  @commands.cooldown(1, 15, commands.BucketType.user)
  @app_commands.describe(bet="Cash to bet, e.g. 100 or all")
  async def rock_paper_scissors(self, ctx, bet: str):
    if ctx.author.id in self.bot.active_games:
      embed = discord.Embed(
          description="❌ You already have an active game in progress! Finish it first.",
          color=discord.Color.red(),
      )
      await ctx.send(embed=embed)
      return

    if not bet:
      embed = discord.Embed(
          description="❌ Usage: `?rps <bet>`\nExample: `?rps 100` or `?rps all`",
          color=discord.Color.red(),
      )
      await ctx.send(embed=embed)
      return

    user_data = await get_user_data(ctx.author.id, ctx.author.name)

    bet_val, err = parse_bet(bet, user_data["cash"])
    if err:
      embed = discord.Embed(description=err, color=discord.Color.red())
      await ctx.send(embed=embed)
      return
    bet = bet_val

    # Deduct bet upfront
    user_data["cash"] -= bet
    await save_user_data(ctx.author.id, user_data)

    self.bot.active_games.add(ctx.author.id)
    view = RPSView(self.bot, ctx.author, bet)
    embed = discord.Embed(
        title="✂️ Rock-Paper-Scissors",
        description=(
            f"**Bet:** `{bet:,}` cash\n\n"
            "Click a button below to make your choice!"
        ),
        color=DARK_BLUE,
    )
    msg = await ctx.send(embed=embed, view=view)
    view.message = msg

  @commands.hybrid_command(description="Play blackjack against the dealer. Run it again to resume a paused game.", aliases=["bj"])
  @commands.cooldown(1, 15, commands.BucketType.user)
  @app_commands.describe(bet="Cash to bet, e.g. 100 or all")
  async def blackjack(self, ctx, bet: str):
    if ctx.author.id in self.bot.active_games:
      embed = discord.Embed(
          description="❌ You already have an active game in progress! Finish it first.",
          color=discord.Color.red(),
      )
      await ctx.send(embed=embed)
      return

    user_data = await get_user_data(ctx.author.id, ctx.author.name)
    saved_game = user_data.get("saved_bj")

    if saved_game:
      bet = saved_game["bet"]
      player_hand = saved_game["player_hand"]
      dealer_hand = saved_game["dealer_hand"]
      deck = saved_game["deck"]
      del user_data["saved_bj"]
      await save_user_data(ctx.author.id, user_data)

      self.bot.active_games.add(ctx.author.id)
      view = BlackjackView(self.bot, ctx.author, bet, player_hand, dealer_hand, deck)
      embed = view.build_embed(in_progress=True, is_resumed=True)
      msg = await ctx.send(embed=embed, view=view)
      view.message = msg
    else:
      bet_val, err = parse_bet(bet, user_data["cash"])
      if err:
        embed = discord.Embed(description=err, color=discord.Color.red())
        await ctx.send(embed=embed)
        return
      bet = bet_val

      # Deduct bet upfront
      user_data["cash"] -= bet
      await save_user_data(ctx.author.id, user_data)

      self.bot.active_games.add(ctx.author.id)
      view = BlackjackView(self.bot, ctx.author, bet)
      embed = view.build_embed(in_progress=True)
      msg = await ctx.send(embed=embed, view=view)
      view.message = msg

  @commands.hybrid_command(description="Bet cash on a coin flip.", aliases=["cf"])
  @commands.cooldown(1, 15, commands.BucketType.user)
  @app_commands.describe(bet="Cash to bet, e.g. 100 or all")
  async def coinflip(self, ctx, bet: str):
    user_data = await get_user_data(ctx.author.id, ctx.author.name)

    bet_val, err = parse_bet(bet, user_data["cash"])
    if err:
      embed = discord.Embed(description=err, color=discord.Color.red())
      await ctx.send(embed=embed)
      return
    bet = bet_val

    initial_embed = discord.Embed(
        description=f"{COIN_EMOJI} Coinflipping **{bet:,} cash**...",
        color=DARK_BLUE,
    )
    msg = await ctx.send(embed=initial_embed)
    await asyncio.sleep(0.9)

    if random.random() < 0.47:
      user_data["cash"] += bet
      record_stat(user_data, "cf", "win")
      result_embed = discord.Embed(
          title=f"{COIN_EMOJI} Coinflip Result",
          description=(
              "🎉 **You won!** The coin landed in your favor. You gained"
              f" **{bet:,} cash**."
          ),
          color=discord.Color.green(),
      )
    else:
      user_data["cash"] -= bet
      record_stat(user_data, "cf", "loss")
      result_embed = discord.Embed(
          title=f"{COIN_EMOJI} Coinflip Result",
          description=(
              f"❌ **You lost!** Better luck next time. You lost **{bet:,}"
              " cash**."
          ),
          color=discord.Color.red(),
      )

    await save_user_data(ctx.author.id, user_data)
    await msg.edit(embed=result_embed)

  @commands.hybrid_command(description="Guess higher or lower to build a streak. Run it again to resume a paused game.", aliases=["hl"])
  @commands.cooldown(1, 15, commands.BucketType.user)
  @app_commands.describe(bet="Cash to bet, e.g. 100 or all")
  async def highlow(self, ctx, bet: str):
    if ctx.author.id in self.bot.active_games:
      embed = discord.Embed(
          description="❌ You already have an active game in progress! Finish it first.",
          color=discord.Color.red(),
      )
      await ctx.send(embed=embed)
      return

    user_data = await get_user_data(ctx.author.id, ctx.author.name)
    saved_game = user_data.get("saved_hl")

    if saved_game:
      bet = saved_game["bet"]
      streak = saved_game["streak"]
      cash_out = saved_game["cash_out"]
      deck = saved_game["deck"]
      history = saved_game["history"]
      del user_data["saved_hl"]
      await save_user_data(ctx.author.id, user_data)

      self.bot.active_games.add(ctx.author.id)
      view = HighLowView(self.bot, ctx.author, bet, streak, cash_out, deck, history)
      embed = view.build_embed(is_resumed=True)
      msg = await ctx.send(embed=embed, view=view)
      view.message = msg
    else:
      bet_val, err = parse_bet(bet, user_data["cash"])
      if err:
        embed = discord.Embed(description=err, color=discord.Color.red())
        await ctx.send(embed=embed)
        return
      bet = bet_val

      user_data["cash"] -= bet
      await save_user_data(ctx.author.id, user_data)

      self.bot.active_games.add(ctx.author.id)
      view = HighLowView(self.bot, ctx.author, bet)
      embed = view.build_embed()
      msg = await ctx.send(embed=embed, view=view)
      view.message = msg

  @commands.hybrid_command(description="Spin the slot machine for a chance to win.", aliases=["slots"])
  @commands.cooldown(1, 15, commands.BucketType.user)
  @app_commands.describe(bet="Cash to bet, e.g. 100 or all")
  async def slot(self, ctx, bet: str):
    user_data = await get_user_data(ctx.author.id, ctx.author.name)

    bet_val, err = parse_bet(bet, user_data["cash"])
    if err:
      embed = discord.Embed(description=err, color=discord.Color.red())
      await ctx.send(embed=embed)
      return
    bet = bet_val

    symbols = ["🍇", "🍊", "🍋", "🔔", "💎", "7️⃣"]

    spinning_embed = discord.Embed(
        title="🎰 Slot Machine",
        description=(
            f"**[ 🌀 | 🌀 | 🌀 ]**\n\nSpinning the reels for **{bet:,} cash**..."
        ),
        color=DARK_BLUE,
    )
    msg = await ctx.send(embed=spinning_embed)
    await asyncio.sleep(1.2)

    reel1 = random.choice(symbols)
    reel2 = random.choice(symbols)
    reel3 = random.choice(symbols)

    reels_display = f"**[ {reel1} | {reel2} | {reel3} ]**"

    if reel1 == reel2 == reel3:
      winnings = bet * 5
      user_data["cash"] += winnings - bet
      record_stat(user_data, "slot", "win")
      result_embed = discord.Embed(
          title="🎰 JACKPOT WIN!",
          description=(
              f"{reels_display}\n\n🎉 **JACKPOT!** All 3 matched! You won"
              f" **{winnings:,} cash** (+{winnings - bet:,})!"
          ),
          color=discord.Color.green(),
      )
    elif reel1 == reel2 or reel2 == reel3 or reel1 == reel3:
      winnings = bet * 2
      user_data["cash"] += winnings - bet
      record_stat(user_data, "slot", "win")
      result_embed = discord.Embed(
          title="🎰 Slot Machine Win!",
          description=(
              f"{reels_display}\n\n🎉 **2 Matches!** You won **{winnings:,}"
              f" cash** (+{winnings - bet:,})!"
          ),
          color=discord.Color.green(),
      )
    else:
      user_data["cash"] -= bet
      record_stat(user_data, "slot", "loss")
      result_embed = discord.Embed(
          title="🎰 Slot Machine Result",
          description=(
              f"{reels_display}\n\n❌ **No match!** You lost **{bet:,} cash**."
          ),
          color=discord.Color.red(),
      )

    await save_user_data(ctx.author.id, user_data)
    await msg.edit(embed=result_embed)


async def setup(bot):
  await bot.add_cog(Gamble(bot))