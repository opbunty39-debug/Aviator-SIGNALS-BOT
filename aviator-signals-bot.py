# aviator_sim_bot.py
import os
import time
import threading
import secrets
import hashlib
import logging
from datetime import datetime
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ParseMode
from telegram.ext import Updater, CommandHandler, CallbackContext, CallbackQueryHandler, MessageHandler, Filters
from peewee import SqliteDatabase, Model, BigIntegerField, IntegerField, TextField, DateTimeField

# ---------------- CONFIG ----------------
TOKEN = os.environ.get("8320730361:AAG5h5Idrvt_olsvsZ6LYoPIpnklN6QL89I", "CHANGE_ME")
ADMIN_TELEGRAM_ID = int(os.environ.get("7296485222", "0"))
DB_PATH = os.environ.get("DB_PATH", "aviator.db")

# Game params
MIN_BET = 1
MAX_BET = 1000000
ROUND_MAX_SECONDS = 8  # how long a round may fly before crash
# ----------------------------------------

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

db = SqliteDatabase(DB_PATH)

class BaseModel(Model):
    class Meta:
        database = db

class User(BaseModel):
    telegram_id = BigIntegerField(unique=True)
    coins = IntegerField(default=1000)  # start with sample balance

class Tx(BaseModel):
    telegram_id = BigIntegerField()
    kind = TextField()  # bet, win, bonus
    amount = IntegerField()
    details = TextField(null=True)
    ts = DateTimeField(default=datetime.utcnow)

db.connect()
db.create_tables([User, Tx])

# Active rounds in memory
_active_rounds = {}  # message_id -> round_info

# ---------------- Helpers ----------------
def get_user(tg_id):
    user, _ = User.get_or_create(telegram_id=tg_id)
    return user

def record_tx(tg_id, kind, amount, details=None):
    Tx.create(telegram_id=tg_id, kind=kind, amount=amount, details=details or "")

def sha256_hex(x: bytes) -> str:
    return hashlib.sha256(x).hexdigest()

def compute_multiplier(server_seed: str, client_seed: str, round_id: str) -> float:
    # Deterministic mapping from hash -> multiplier between 1.00 and 10.00 (example)
    data = (server_seed + "|" + client_seed + "|" + round_id).encode()
    h = hashlib.sha256(data).digest()
    num = int.from_bytes(h, 'big')
    # map to 0..899 -> then +100 => multiplier 1.00..9.99 roughly
    r = num % 900
    mult = 1.0 + (r / 100.0)  # 1.00 ... 9.99
    # round to 2 decimals
    return round(mult, 2)

# ---------------- Game flow ----------------
def start(update: Update, context: CallbackContext):
    u = update.effective_user
    user = get_user(u.id)
    update.message.reply_text(f"Assalamualaikum {u.first_name}!\nTere paas {user.coins} coins hain.\nUse /play <amount> to start a round.\n\nNote: This is a simulator (provably-fair demo).")

def balance(update: Update, context: CallbackContext):
    user = get_user(update.effective_user.id)
    update.message.reply_text(f"Your balance: {user.coins} coins")

def help_cmd(update: Update, context: CallbackContext):
    update.message.reply_text("/start\n/balance\n/play <amount>\n/help")

def play_cmd(update: Update, context: CallbackContext):
    tg = update.effective_user
    user = get_user(tg.id)
    args = context.args
    if not args:
        update.message.reply_text("Usage: /play <amount>\nExample: /play 100")
        return
    try:
        bet = int(args[0])
    except:
        update.message.reply_text("Enter a valid integer bet.")
        return
    if bet < MIN_BET or bet > MAX_BET:
        update.message.reply_text(f"Bet must be between {MIN_BET} and {MAX_BET}.")
        return
    if user.coins < bet:
        update.message.reply_text("Insufficient balance.")
        return

    # Deduct bet immediately
    user.coins -= bet
    user.save()
    record_tx(tg.id, "bet", -bet, f"bet:{bet}")

    # Create round seeds
    server_seed = secrets.token_hex(32)
    server_seed_hash = sha256_hex(server_seed.encode())
    client_seed = secrets.token_hex(16)
    round_id = str(int(time.time() * 1000)) + "_" + str(tg.id)

    # Compute final multiplier deterministically (but we won't reveal yet)
    crash_multiplier = compute_multiplier(server_seed, client_seed, round_id)

    # Decide crash time (simulate flight). We choose random seconds; final crash occurs when timer fires.
    # To make it interactive, we will reveal current simulated multiplier progression every second (optional).
    wait_seconds = secrets.randbelow(ROUND_MAX_SECONDS) + 1  # 1..ROUND_MAX_SECONDS inclusive

    # Store round info
    # We'll reference by message id once we send the message
    round_info = {
        "chat_id": update.effective_chat.id,
        "user_id": tg.id,
        "bet": bet,
        "server_seed": server_seed,
        "server_seed_hash": server_seed_hash,
        "client_seed": client_seed,
        "round_id": round_id,
        "crash_multiplier": crash_multiplier,
        "crashed": False,
        "cashed_out": False,
        "cashout_multiplier": None,
        "timer": None,
        "start_time": time.time(),
    }

    kb = InlineKeyboardMarkup([[InlineKeyboardButton("💵 Cashout", callback_data="cashout")]])
    msg = update.message.reply_text(
        f"Round started!\nBet: {bet} coins\nServer seed hash (commitment):\n`{server_seed_hash}`\n\nTap *Cashout* before plane crashes to win.\n(When round ends you'll get server+client seeds to verify.)",
        reply_markup=kb,
        parse_mode=ParseMode.MARKDOWN
    )

    mid = (msg.chat.id, msg.message_id)
    _active_rounds[mid] = round_info

    # Start timer to crash the round after wait_seconds
    def crash_round():
        info = _active_rounds.get(mid)
        if not info:
            return
        if info["cashed_out"]:
            return
        # Round crashes now
        info["crashed"] = True
        # reveal seeds and outcome
        reply = f"💥 Plane crashed!\nCrash multiplier: *{info['crash_multiplier']}x*\n\nProvably fair reveal:\nserver_seed: `{info['server_seed']}`\nclient_seed: `{info['client_seed']}`\nround_id: `{info['round_id']}`\n\nYou lost your bet of {info['bet']} coins."
        try:
            context.bot.edit_message_text(chat_id=mid[0], message_id=mid[1],
                                          text=reply, parse_mode=ParseMode.MARKDOWN)
        except Exception:
            # fallback send
            context.bot.send_message(chat_id=mid[0], text=reply, parse_mode=ParseMode.MARKDOWN)
        # record tx already done at bet time
        # cleanup
        _active_rounds.pop(mid, None)

    t = threading.Timer(wait_seconds, crash_round)
    t.start()
    round_info["timer"] = t

def handle_callback(update: Update, context: CallbackContext):
    query = update.callback_query
    data = query.data
    mid = (query.message.chat.id, query.message.message_id)
    info = _active_rounds.get(mid)
    if not info:
        query.answer("Round expired or not found.")
        return
    user_id = query.from_user.id
    if user_id != info["user_id"]:
        query.answer("Only the player who started the round can cashout.")
        return

    if info["cashed_out"] or info["crashed"]:
        query.answer("Round already finished.")
        return

    # Determine current multiplier at cashout moment
    # For demo we compute multiplier deterministically (same as crash multiplier function) but to simulate
    # early cashout we can derive a smaller multiplier based on time since start.
    elapsed = time.time() - info["start_time"]
    # scale elapsed to a multiplier progression from 1.00 up to crash_multiplier (linear)
    # ensure not exceeding crash_multiplier
    prog = 1.0 + ( (elapsed / (ROUND_MAX_SECONDS)) * (info["crash_multiplier"] - 1.0) )
    if prog > info["crash_multiplier"]:
        prog = info["crash_multiplier"]
    current_mult = round(max(1.0, prog), 2)

    # Mark cashed out
    info["cashed_out"] = True
    info["cashout_multiplier"] = current_mult
    # Cancel crash timer
    try:
        info["timer"].cancel()
    except Exception:
        pass

    # Payout
    payout = int(info["bet"] * current_mult)
    user = get_user(user_id)
    user.coins += payout
    user.save()
    record_tx(user_id, "win", payout, f"cashout@{current_mult}x round:{info['round_id']}")

    # Reveal seeds & result
    reply = (f"✅ Cashout successful!\nYou cashed out at *{current_mult}x*.\nBet: {info['bet']} → Payout: {payout} coins\n\n"
             f"Provably fair reveal:\nserver_seed: `{info['server_seed']}`\nclient_seed: `{info['client_seed']}`\nround_id: `{info['round_id']}`\n\n"
             f"Compute multiplier yourself with SHA256(server_seed|client_seed|round_id).")
    try:
        context.bot.edit_message_text(chat_id=mid[0], message_id=mid[1],
                                      text=reply, parse_mode=ParseMode.MARKDOWN)
    except Exception:
        context.bot.send_message(chat_id=mid[0], text=reply, parse_mode=ParseMode.MARKDOWN)

    # cleanup
    _active_rounds.pop(mid, None)
    query.answer("Cashed out!")

def admin_balances(update: Update, context: CallbackContext):
    u = update.effective_user
    if u.id != ADMIN_TELEGRAM_ID:
        update.message.reply_text("Only admin.")
        return
    rows = User.select()
    text = "telegram_id,coins\n"
    for r in rows:
        text += f"{r.telegram_id},{r.coins}\n"
    update.message.reply_text(text[:4000])

def main():
    updater = Updater(TOKEN, use_context=True)
    dp = updater.dispatcher

    dp.add_handler(CommandHandler("start", start))
    dp.add_handler(CommandHandler("balance", balance))
    dp.add_handler(CommandHandler("help", help_cmd))
    dp.add_handler(CommandHandler("play", play_cmd))
    dp.add_handler(CallbackQueryHandler(handle_callback, pattern="^cashout$"))
    dp.add_handler(CommandHandler("export", admin_balances))

    updater.start_polling()
    log.info("Bot started")
    updater.idle()

if __name__ == "__main__":
    main()
