import os
import asyncio
from telegram import Update, Chat
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    ContextTypes, filters, ConversationHandler, ChatMemberHandler
)
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
MONGO_URI = os.getenv("MONGO_URI")
OWNER_ID = int(os.getenv("OWNER_ID"))

client = MongoClient(MONGO_URI)
db = client["tgbot"]
channels_col = db["channels"]
sessions_col = db["sessions"]

# Conversation states
WAITING_LINKS = 1

# ─────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────

def is_owner(update: Update) -> bool:
    return update.effective_user.id == OWNER_ID

def get_channels():
    return [doc["channel_id"] for doc in channels_col.find()]

# ─────────────────────────────────────────
# Auto-detect: Bot added/removed as admin in channel
# ─────────────────────────────────────────

async def track_channel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    result = update.my_chat_member
    if not result:
        return

    chat = result.chat
    new_status = result.new_chat_member.status

    # Only care about channels
    if chat.type != Chat.CHANNEL:
        return

    chat_id = chat.id
    chat_title = chat.title or str(chat_id)

    if new_status in ("administrator",):
        # Bot became admin — save channel
        if not channels_col.find_one({"channel_id": chat_id}):
            channels_col.insert_one({
                "channel_id": chat_id,
                "title": chat_title
            })
            print(f"✅ Channel add: {chat_title} ({chat_id})")

    elif new_status in ("left", "kicked", "member", "restricted"):
        # Bot removed or lost admin — delete channel
        channels_col.delete_one({"channel_id": chat_id})
        print(f"🗑️ Channel remove: {chat_title} ({chat_id})")

# ─────────────────────────────────────────
# /start
# ─────────────────────────────────────────

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    await update.message.reply_text(
        "👋 *Bot Ready!*\n\n"
        "🔧 *Kaise kaam karta hai:*\n"
        "Bot ko kisi bhi channel mein Admin banao → automatically track ho jayega!\n"
        "Admin hatao → automatically remove!\n\n"
        "📌 *Commands:*\n"
        "/listchannels — sabhi tracked channels dekho\n"
        "/target `3` — 3 links maango aur post karo\n"
        "/cancel — current session cancel karo",
        parse_mode="Markdown"
    )

# ─────────────────────────────────────────
# /listchannels
# ─────────────────────────────────────────

async def list_channels(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    channels = list(channels_col.find())
    if not channels:
        await update.message.reply_text(
            "📭 Abhi kisi bhi channel mein admin nahi hoon.\n"
            "Mujhe kisi channel mein admin banao!"
        )
        return
    lines = [f"• {doc.get('title', 'Unknown')} (`{doc['channel_id']}`)" for doc in channels]
    text = f"📋 *Channels ({len(channels)}):*\n\n" + "\n".join(lines)
    await update.message.reply_text(text, parse_mode="Markdown")

# ─────────────────────────────────────────
# /target — start link collection
# ─────────────────────────────────────────

async def target(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    if not ctx.args or not ctx.args[0].isdigit():
        await update.message.reply_text("❌ Usage: `/target 3`", parse_mode="Markdown")
        return

    count = int(ctx.args[0])
    if count < 1 or count > 20:
        await update.message.reply_text("❌ 1 se 20 ke beech number do!")
        return

    user_id = update.effective_user.id
    sessions_col.delete_one({"user_id": user_id})
    sessions_col.insert_one({
        "user_id": user_id,
        "target": count,
        "links": []
    })

    await update.message.reply_text(
        f"🎯 Target set: *{count} links*\n\n"
        f"Ab *1st link* bhejo 👇",
        parse_mode="Markdown"
    )
    return WAITING_LINKS

# ─────────────────────────────────────────
# Collecting links one by one
# ─────────────────────────────────────────

async def collect_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return

    user_id = update.effective_user.id
    session = sessions_col.find_one({"user_id": user_id})

    if not session:
        return ConversationHandler.END

    text = update.message.text.strip()

    links = session["links"]
    links.append(text)
    sessions_col.update_one({"user_id": user_id}, {"$set": {"links": links}})

    received = len(links)
    total = session["target"]

    if received < total:
        await update.message.reply_text(
            f"✅ Link {received} saved!\n\n"
            f"Ab *{received + 1}st link* bhejo 👇",
            parse_mode="Markdown"
        )
        return WAITING_LINKS
    else:
        await update.message.reply_text(f"✅ Saare {total} links mil gaye! Posting shuru... 🚀")
        await post_to_channels(update, links)
        sessions_col.delete_one({"user_id": user_id})
        return ConversationHandler.END

# ─────────────────────────────────────────
# Post links to all channels
# ─────────────────────────────────────────

async def post_to_channels(update: Update, links: list):
    channels = list(channels_col.find())
    if not channels:
        await update.message.reply_text(
            "❌ Kisi bhi channel mein admin nahi hoon abhi!\n"
            "Pehle mujhe kisi channel ka admin banao.",
            parse_mode="Markdown"
        )
        return

    success = 0
    failed = []

    for ch in channels:
        ch_id = ch["channel_id"]
        ch_title = ch.get("title", str(ch_id))
        try:
            for link in links:
                await update.get_bot().send_message(chat_id=ch_id, text=link)
                await asyncio.sleep(0.4)  # Flood control
            success += 1
        except Exception as e:
            failed.append(f"{ch_title} — {str(e)[:50]}")

    msg = f"🎉 *Done!* {success}/{len(channels)} channels mein post ho gaya!\n"
    if failed:
        msg += "\n❌ *Failed:*\n" + "\n".join(failed)

    await update.message.reply_text(msg, parse_mode="Markdown")

# ─────────────────────────────────────────
# /cancel
# ─────────────────────────────────────────

async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    user_id = update.effective_user.id
    sessions_col.delete_one({"user_id": user_id})
    await update.message.reply_text("❌ Session cancel ho gaya.")
    return ConversationHandler.END

# ─────────────────────────────────────────
# Main
# ─────────────────────────────────────────

def main():
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("target", target)],
        states={
            WAITING_LINKS: [MessageHandler(filters.TEXT & ~filters.COMMAND, collect_link)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        per_user=True,
        per_chat=True,
    )

    # Auto-track channels where bot becomes admin
    app.add_handler(ChatMemberHandler(track_channel, ChatMemberHandler.MY_CHAT_MEMBER))

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("listchannels", list_channels))
    app.add_handler(conv_handler)

    print("✅ Bot chalu ho gaya!")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
