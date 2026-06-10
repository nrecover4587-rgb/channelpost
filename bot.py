import os
import asyncio
import re
import logging
from telegram import Update, Chat
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    ContextTypes, filters, ConversationHandler, ChatMemberHandler
)
from pymongo import MongoClient
from dotenv import load_dotenv

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
MONGO_URI = os.getenv("MONGO_URI")
OWNER_ID = int(os.getenv("OWNER_ID"))

client = MongoClient(MONGO_URI)
db = client["tgbot"]
channels_col = db["channels"]
sessions_col = db["sessions"]
posts_col = db["posts"]

WAITING_LINKS = 1

def is_owner(update: Update) -> bool:
    return update.effective_user.id == OWNER_ID

async def track_channel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    result = update.my_chat_member
    if not result:
        return
    chat = result.chat
    new_status = result.new_chat_member.status
    if chat.type != Chat.CHANNEL:
        return
    chat_id = chat.id
    chat_title = chat.title or str(chat_id)
    chat_username = chat.username or None
    if new_status == "administrator":
        if not channels_col.find_one({"channel_id": chat_id}):
            channels_col.insert_one({
                "channel_id": chat_id,
                "title": chat_title,
                "username": chat_username
            })
            logger.info(f"✅ Channel add: {chat_title} ({chat_id})")
    elif new_status in ("left", "kicked", "member", "restricted"):
        channels_col.delete_one({"channel_id": chat_id})
        logger.info(f"🗑️ Channel remove: {chat_title} ({chat_id})")

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user.id == OWNER_ID:
        await update.message.reply_text(
            "👋 *Bot Ready!*\n\n"
            "🔧 Bot ko channel mein Admin banao → auto track!\n\n"
            "📌 *Commands:*\n"
            "/listchannels — sabhi channels dekho\n"
            "/target `3` — 3 links collect karke post karo\n"
            "/deleteall — last post ke saare links delete karo\n"
            "/delete `link` — kisi bhi post ko saare channels se delete karo\n"
            "/pin `2` — last post ka 2nd link pin karo\n"
            "/fixchannels — channels ka username fix karo\n"
            "/cancel — session cancel karo",
            parse_mode="Markdown"
        )
    else:
        owner = await ctx.bot.get_chat(OWNER_ID)
        owner_username = f"@{owner.username}" if owner.username else "Admin"
        await update.message.reply_text(
            "🔒 *Premium Required!*\n\n"
            "Is bot ka use karne ke liye *Premium* lena hoga.\n\n"
            f"📩 Contact karo: {owner_username}",
            parse_mode="Markdown"
        )

async def list_channels(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    channels = list(channels_col.find())
    if not channels:
        await update.message.reply_text("📭 Kisi channel mein admin nahi hoon abhi.")
        return
    lines = []
    for doc in channels:
        ch_id = doc["channel_id"]
        title = doc.get("title", "Unknown")
        username = doc.get("username", None)
        display = f"@{username}" if username else "Private (no username)"
        lines.append(f"• *{title}*\n  ID: `{ch_id}`\n  Username: {display}")
    await update.message.reply_text(
        f"📋 *Channels ({len(channels)}):*\n\n" + "\n\n".join(lines),
        parse_mode="Markdown"
    )

async def fix_channels(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    channels = list(channels_col.find())
    if not channels:
        await update.message.reply_text("❌ Koi channel nahi hai.")
        return
    updated = 0
    for doc in channels:
        ch_id = doc["channel_id"]
        try:
            chat = await ctx.bot.get_chat(ch_id)
            channels_col.update_one(
                {"channel_id": ch_id},
                {"$set": {"username": chat.username or None, "title": chat.title}}
            )
            updated += 1
        except Exception as e:
            logger.error(f"Error {ch_id}: {e}")
        await asyncio.sleep(0.3)
    await update.message.reply_text(f"✅ {updated} channels update ho gaye! Ab /listchannels try karo.")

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
    sessions_col.insert_one({"user_id": user_id, "target": count, "links": []})
    await update.message.reply_text(
        f"🎯 Target: *{count} links*\n\nAb *1st link* bhejo 👇",
        parse_mode="Markdown"
    )
    return WAITING_LINKS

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
            f"✅ Link {received} saved!\n\nAb *{received + 1}st link* bhejo 👇",
            parse_mode="Markdown"
        )
        return WAITING_LINKS
    else:
        await update.message.reply_text(f"✅ Saare {total} links mil gaye! Posting shuru... 🚀")
        await post_to_channels(update, links)
        sessions_col.delete_one({"user_id": user_id})
        return ConversationHandler.END

async def post_to_channels(update: Update, links: list):
    channels = list(channels_col.find())
    if not channels:
        await update.message.reply_text("❌ Kisi channel mein admin nahi hoon!")
        return
    posts_col.delete_many({})
    success = 0
    failed = []
    for ch in channels:
        ch_id = ch["channel_id"]
        ch_title = ch.get("title", str(ch_id))
        msg_ids = []
        try:
            for link in links:
                msg = await update.get_bot().send_message(chat_id=ch_id, text=link, parse_mode=None)
                msg_ids.append(msg.message_id)
                await asyncio.sleep(0.4)
            posts_col.insert_one({
                "channel_id": ch_id,
                "title": ch_title,
                "message_ids": msg_ids,
                "links": links
            })
            success += 1
        except Exception as e:
            failed.append(f"{ch_title} — {str(e)[:50]}")
    msg = f"🎉 *Done!* {success}/{len(channels)} channels mein post ho gaya!\n"
    if failed:
        msg += "\n❌ *Failed:*\n" + "\n".join(failed)
    msg += "\n\n💡 `/deleteall` se delete · `/pin 2` se pin karo"
    await update.message.reply_text(msg, parse_mode="Markdown")

async def delete_all(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    posts = list(posts_col.find())
    if not posts:
        await update.message.reply_text("❌ Koi post record nahi mila. Pehle /target se post karo.")
        return
    success = 0
    failed = []
    for post in posts:
        ch_id = post["channel_id"]
        ch_title = post.get("title", str(ch_id))
        try:
            for msg_id in post["message_ids"]:
                await update.get_bot().delete_message(chat_id=ch_id, message_id=msg_id)
                await asyncio.sleep(0.3)
            success += 1
        except Exception as e:
            failed.append(f"{ch_title} — {str(e)[:50]}")
    posts_col.delete_many({})
    msg = f"🗑️ *Deleted!* {success}/{len(posts)} channels se links delete ho gaye!\n"
    if failed:
        msg += "\n❌ *Failed:*\n" + "\n".join(failed)
    await update.message.reply_text(msg, parse_mode="Markdown")

async def delete_specific(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    if not ctx.args:
        await update.message.reply_text(
            "❌ Usage: `/delete https://t.me/channelname/123`",
            parse_mode="Markdown"
        )
        return
    link = ctx.args[0]
    match = re.search(r't\.me/(?:c/\d+|[^/]+)/(\d+)', link)
    if not match:
        await update.message.reply_text("❌ Valid Telegram message link nahi hai!")
        return
    msg_id = int(match.group(1))
    channels = list(channels_col.find())
    if not channels:
        await update.message.reply_text("❌ Koi channel tracked nahi hai!")
        return
    success = 0
    failed = []
    for ch in channels:
        ch_id = ch["channel_id"]
        ch_title = ch.get("title", str(ch_id))
        try:
            await update.get_bot().delete_message(chat_id=ch_id, message_id=msg_id)
            success += 1
        except Exception as e:
            failed.append(f"{ch_title} — {str(e)[:50]}")
        await asyncio.sleep(0.3)
    msg = f"🗑️ *Deleted!* {success}/{len(channels)} channels se message delete ho gaya!\n"
    if failed:
        msg += "\n❌ *Failed:*\n" + "\n".join(failed)
    await update.message.reply_text(msg, parse_mode="Markdown")

async def pin_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    if not ctx.args or not ctx.args[0].isdigit():
        await update.message.reply_text("❌ Usage: `/pin 2`", parse_mode="Markdown")
        return
    pin_index = int(ctx.args[0]) - 1
    posts = list(posts_col.find())
    if not posts:
        await update.message.reply_text("❌ Koi post record nahi mila. Pehle /target se post karo.")
        return
    total_links = len(posts[0]["message_ids"])
    if pin_index < 0 or pin_index >= total_links:
        await update.message.reply_text(
            f"❌ Invalid! Last post mein *{total_links}* links hain. 1 se {total_links} ke beech do.",
            parse_mode="Markdown"
        )
        return
    success = 0
    failed = []
    for post in posts:
        ch_id = post["channel_id"]
        ch_title = post.get("title", str(ch_id))
        try:
            msg_id = post["message_ids"][pin_index]
            await update.get_bot().pin_chat_message(
                chat_id=ch_id,
                message_id=msg_id,
                disable_notification=True
            )
            success += 1
        except Exception as e:
            failed.append(f"{ch_title} — {str(e)[:50]}")
        await asyncio.sleep(0.3)
    msg = f"📌 *Pinned!* {success}/{len(posts)} channels mein link {pin_index + 1} pin ho gaya!\n"
    if failed:
        msg += "\n❌ *Failed:*\n" + "\n".join(failed)
    await update.message.reply_text(msg, parse_mode="Markdown")

async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    sessions_col.delete_one({"user_id": update.effective_user.id})
    await update.message.reply_text("❌ Session cancel ho gaya.")
    return ConversationHandler.END

def main():
    while True:
        try:
            logger.info("Bot start ho raha hai...")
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
            app.add_handler(ChatMemberHandler(track_channel, ChatMemberHandler.MY_CHAT_MEMBER))
            app.add_handler(CommandHandler("start", start))
            app.add_handler(CommandHandler("listchannels", list_channels))
            app.add_handler(CommandHandler("fixchannels", fix_channels))
            app.add_handler(CommandHandler("deleteall", delete_all))
            app.add_handler(CommandHandler("delete", delete_specific))
            app.add_handler(CommandHandler("pin", pin_link))
            app.add_handler(conv_handler)
            app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)
        except Exception as e:
            logger.error(f"Bot crash ho gaya: {e}")
            logger.info("5 second mein restart ho raha hai...")
            import time
            time.sleep(5)

if __name__ == "__main__":
    main()
