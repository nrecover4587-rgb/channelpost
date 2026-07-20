import os
import asyncio
import re
import logging
from telegram import Update, Chat
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    ContextTypes, filters, ConversationHandler, ChatMemberHandler
)
from telegram.error import NetworkError, TimedOut, RetryAfter, TelegramError
from pymongo import MongoClient
from pymongo.errors import ConnectionFailure, ServerSelectionTimeoutError
from dotenv import load_dotenv

load_dotenv()

# ─── Logging Setup ───────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ─── Env Variables ───────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN")
MONGO_URI = os.getenv("MONGO_URI")
OWNER_ID = int(os.getenv("OWNER_ID"))

# ─── MongoDB Connection (auto-reconnect) ─────────────────────────
def get_db():
    try:
        mongo_client = MongoClient(
            MONGO_URI,
            serverSelectionTimeoutMS=5000,
            connectTimeoutMS=5000,
            socketTimeoutMS=10000,
            retryWrites=True
        )
        mongo_client.admin.command("ping")
        db = mongo_client["tgbot"]
        logger.info("✅ MongoDB connected!")
        return mongo_client, db
    except Exception as e:
        logger.error(f"❌ MongoDB connection failed: {e}")
        raise

mongo_client, db = get_db()
channels_col = db["channels"]
sessions_col = db["sessions"]
posts_col = db["posts"]

# Helpful indexes (safe to call every startup — no-op if already exist)
channels_col.create_index("channel_id", unique=True)
sessions_col.create_index("user_id", unique=True)

WAITING_LINKS = 1

# ─── Helper ──────────────────────────────────────────────────────
def is_owner(update: Update) -> bool:
    return update.effective_user.id == OWNER_ID

def safe_db_call(fn, *args, **kwargs):
    """MongoDB call with auto-reconnect on failure."""
    global mongo_client, db, channels_col, sessions_col, posts_col
    try:
        return fn(*args, **kwargs)
    except (ConnectionFailure, ServerSelectionTimeoutError) as e:
        logger.warning(f"⚠️ MongoDB disconnected, reconnecting... ({e})")
        try:
            mongo_client, db = get_db()
            channels_col = db["channels"]
            sessions_col = db["sessions"]
            posts_col = db["posts"]
            return fn(*args, **kwargs)
        except Exception as e2:
            logger.error(f"❌ MongoDB reconnect failed: {e2}")
            raise

async def safe_send(bot, chat_id, text, **kwargs):
    """Send message with retry on rate limit / network error."""
    for attempt in range(3):
        try:
            return await bot.send_message(chat_id=chat_id, text=text, **kwargs)
        except RetryAfter as e:
            logger.warning(f"Rate limited, waiting {e.retry_after}s...")
            await asyncio.sleep(e.retry_after + 1)
        except (TimedOut, NetworkError) as e:
            logger.warning(f"Network error (attempt {attempt+1}): {e}")
            await asyncio.sleep(2 ** attempt)
        except TelegramError as e:
            logger.error(f"Telegram error: {e}")
            raise
    raise Exception(f"Failed to send to {chat_id} after 3 attempts")

# ─── Handlers ────────────────────────────────────────────────────
async def track_channel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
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
            if not safe_db_call(channels_col.find_one, {"channel_id": chat_id}):
                safe_db_call(channels_col.insert_one, {
                    "channel_id": chat_id,
                    "title": chat_title,
                    "username": chat_username
                })
                logger.info(f"✅ Channel add: {chat_title} ({chat_id})")
        elif new_status in ("left", "kicked", "member", "restricted"):
            safe_db_call(channels_col.delete_one, {"channel_id": chat_id})
            logger.info(f"🗑️ Channel remove: {chat_title} ({chat_id})")
    except Exception as e:
        logger.error(f"track_channel error: {e}")

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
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
                "/checkperms — bot ki delete permission check karo\n"
                "/addchannel `@username` — purana channel manually add karo\n"
                "/bulkadd `@ch1 @ch2 ...` — ek saath bahut saare channels add karo\n"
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
    except Exception as e:
        logger.error(f"start error: {e}")

async def list_channels(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    try:
        channels = list(safe_db_call(channels_col.find))
        if not channels:
            await update.message.reply_text("📭 Kisi channel mein admin nahi hoon abhi.")
            return
        lines = []
        for doc in channels:
            ch_id = doc["channel_id"]
            title = doc.get("title", "Unknown")
            username = doc.get("username", None)
            display = f"@{username}" if username else "Private (no username)"
            lines.append(f"• {title}\n  ID: {ch_id}\n  Username: {display}")
        # Telegram message limit ~4096 chars — chunk it if list is huge
        header = f"📋 Channels ({len(channels)}):\n\n"
        body = "\n\n".join(lines)
        full = header + body
        if len(full) <= 4000:
            await update.message.reply_text(full)
        else:
            await update.message.reply_text(header)
            chunk = ""
            for line in lines:
                if len(chunk) + len(line) + 2 > 4000:
                    await update.message.reply_text(chunk)
                    chunk = ""
                chunk += line + "\n\n"
            if chunk:
                await update.message.reply_text(chunk)
    except Exception as e:
        logger.error(f"list_channels error: {e}")
        await update.message.reply_text("❌ Error aaya, thodi der baad try karo.")

async def fix_channels(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    try:
        channels = list(safe_db_call(channels_col.find))
        if not channels:
            await update.message.reply_text("❌ Koi channel nahi hai.")
            return
        updated = 0
        for doc in channels:
            ch_id = doc["channel_id"]
            try:
                chat = await ctx.bot.get_chat(ch_id)
                username = chat.username or None
                safe_db_call(
                    channels_col.update_one,
                    {"channel_id": ch_id},
                    {"$set": {"username": username, "title": chat.title}}
                )
                updated += 1
            except Exception as e:
                logger.error(f"fix_channels error for {ch_id}: {e}")
            await asyncio.sleep(0.3)
        await update.message.reply_text(f"✅ {updated} channels update ho gaye! Ab /listchannels try karo.")
    except Exception as e:
        logger.error(f"fix_channels error: {e}")
        await update.message.reply_text("❌ Error aaya.")

async def add_channel_manual(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Manually add an old channel: /addchannel @username or /addchannel -100xxxx"""
    if not is_owner(update):
        return
    try:
        if not ctx.args:
            await update.message.reply_text(
                "❌ Usage: `/addchannel @channelusername`\nya\n`/addchannel -1001234567890`",
                parse_mode="Markdown"
            )
            return
        target = ctx.args[0]
        try:
            chat = await ctx.bot.get_chat(target)
        except Exception as e:
            await update.message.reply_text(f"❌ Channel nahi mila: {e}")
            return
        if chat.type != Chat.CHANNEL:
            await update.message.reply_text("❌ Ye channel nahi hai!")
            return
        member = await ctx.bot.get_chat_member(chat.id, ctx.bot.id)
        if member.status != "administrator":
            await update.message.reply_text("❌ Bot is channel mein admin nahi hai!")
            return
        if safe_db_call(channels_col.find_one, {"channel_id": chat.id}):
            await update.message.reply_text(f"ℹ️ Already tracked: {chat.title}")
            return
        safe_db_call(channels_col.insert_one, {
            "channel_id": chat.id,
            "title": chat.title or str(chat.id),
            "username": chat.username or None
        })
        await update.message.reply_text(f"✅ Added: {chat.title} ({chat.id})")
    except Exception as e:
        logger.error(f"add_channel_manual error: {e}")
        await update.message.reply_text(f"❌ Error: {e}")

async def bulk_add_channels(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Bulk add channels: /bulkadd @ch1 @ch2 @ch3 ... (space or newline separated)"""
    if not is_owner(update):
        return
    try:
        text = update.message.text.replace("/bulkadd", "", 1).strip()
        if not text:
            await update.message.reply_text(
                "❌ Usage:\n`/bulkadd @channel1 @channel2 @channel3`\n\n"
                "ya har line pe ek username (naya message me):\n"
                "@channel1\n@channel2\n@channel3",
                parse_mode="Markdown"
            )
            return

        usernames = [u.strip() for u in re.split(r'[\s,]+', text) if u.strip()]
        usernames = list(dict.fromkeys(usernames))  # remove duplicates, keep order

        if not usernames:
            await update.message.reply_text("❌ Koi valid username nahi mila!")
            return

        status_msg = await update.message.reply_text(
            f"⏳ {len(usernames)} channels process ho rahe hain..."
        )

        added, already, failed = [], [], []

        for uname in usernames:
            if not uname.startswith("@"):
                uname = "@" + uname
            try:
                chat = await ctx.bot.get_chat(uname)
                if chat.type != Chat.CHANNEL:
                    failed.append(f"{uname} — channel nahi hai")
                    continue
                member = await ctx.bot.get_chat_member(chat.id, ctx.bot.id)
                if member.status != "administrator":
                    failed.append(f"{uname} — bot admin nahi hai")
                    continue
                if safe_db_call(channels_col.find_one, {"channel_id": chat.id}):
                    already.append(uname)
                    continue
                safe_db_call(channels_col.insert_one, {
                    "channel_id": chat.id,
                    "title": chat.title or str(chat.id),
                    "username": chat.username or None
                })
                added.append(f"{uname} ({chat.title})")
            except Exception as e:
                failed.append(f"{uname} — {str(e)[:50]}")
            await asyncio.sleep(0.3)

        result = f"✅ *Done!*\n\n"
        result += f"🆕 Added: {len(added)}\n"
        result += f"ℹ️ Already tracked: {len(already)}\n"
        result += f"❌ Failed: {len(failed)}\n"

        if failed:
            result += "\n*Failed list:*\n" + "\n".join(failed[:20])
            if len(failed) > 20:
                result += f"\n...aur {len(failed) - 20} more"

        await status_msg.edit_text(result, parse_mode="Markdown")

    except Exception as e:
        logger.error(f"bulk_add_channels error: {e}")
        await update.message.reply_text(f"❌ Error: {e}")

async def detect_forwarded_channel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Auto-detect old channel when owner forwards a post from it into bot's DM."""
    if not is_owner(update):
        return
    try:
        msg = update.message
        if not msg or not msg.forward_from_chat:
            return
        chat = msg.forward_from_chat
        if chat.type != Chat.CHANNEL:
            return
        try:
            member = await ctx.bot.get_chat_member(chat.id, ctx.bot.id)
        except Exception as e:
            await update.message.reply_text(f"❌ Bot is channel mein nahi hai ya access nahi: {e}")
            return
        if member.status != "administrator":
            await update.message.reply_text(f"❌ Bot '{chat.title}' mein admin nahi hai.")
            return
        if safe_db_call(channels_col.find_one, {"channel_id": chat.id}):
            await update.message.reply_text(f"ℹ️ Already tracked: {chat.title}")
            return
        safe_db_call(channels_col.insert_one, {
            "channel_id": chat.id,
            "title": chat.title or str(chat.id),
            "username": chat.username or None
        })
        await update.message.reply_text(f"✅ Auto-added: {chat.title} ({chat.id})")
    except Exception as e:
        logger.error(f"detect_forwarded_channel error: {e}")

async def target(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return ConversationHandler.END
    try:
        if not ctx.args or not ctx.args[0].isdigit():
            await update.message.reply_text("❌ Usage: `/target 3`", parse_mode="Markdown")
            return ConversationHandler.END
        count = int(ctx.args[0])
        if count < 1 or count > 20:
            await update.message.reply_text("❌ 1 se 20 ke beech number do!")
            return ConversationHandler.END
        user_id = update.effective_user.id
        safe_db_call(sessions_col.delete_one, {"user_id": user_id})
        safe_db_call(sessions_col.insert_one, {"user_id": user_id, "target": count, "links": []})
        await update.message.reply_text(
            f"🎯 Target: *{count} links*\n\nAb *1st link* bhejo 👇",
            parse_mode="Markdown"
        )
        return WAITING_LINKS
    except Exception as e:
        logger.error(f"target error: {e}")
        await update.message.reply_text("❌ Error aaya.")
        return ConversationHandler.END

async def collect_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return ConversationHandler.END
    try:
        user_id = update.effective_user.id
        session = safe_db_call(sessions_col.find_one, {"user_id": user_id})
        if not session:
            return ConversationHandler.END
        text = update.message.text.strip()
        links = session["links"]
        links.append(text)
        safe_db_call(sessions_col.update_one, {"user_id": user_id}, {"$set": {"links": links}})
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
            await post_to_channels(update, links, bot=ctx.bot)
            safe_db_call(sessions_col.delete_one, {"user_id": user_id})
            return ConversationHandler.END
    except Exception as e:
        logger.error(f"collect_link error: {e}")
        await update.message.reply_text("❌ Error aaya, /cancel karke dobara try karo.")
        return ConversationHandler.END

async def post_to_channels(update: Update, links: list, bot=None):
    try:
        channels = list(safe_db_call(channels_col.find))
        if not channels:
            await update.message.reply_text("❌ Kisi channel mein admin nahi hoon!")
            return
        safe_db_call(posts_col.delete_many, {})
        success = 0
        failed = []
        for ch in channels:
            ch_id = ch["channel_id"]
            ch_title = ch.get("title", str(ch_id))
            msg_ids = []
            try:
                for link in links:
                    msg = await safe_send(bot or update.get_bot(), ch_id, link)
                    msg_ids.append(msg.message_id)
                    await asyncio.sleep(0.4)
                safe_db_call(posts_col.insert_one, {
                    "channel_id": ch_id,
                    "title": ch_title,
                    "message_ids": msg_ids,
                    "links": links
                })
                success += 1
            except Exception as e:
                failed.append(f"{ch_title} — {str(e)[:50]}")
                logger.error(f"post_to_channels failed for {ch_title}: {e}")
        msg = f"🎉 *Done!* {success}/{len(channels)} channels mein post ho gaya!\n"
        if failed:
            msg += "\n❌ *Failed:*\n" + "\n".join(failed)
        msg += "\n\n💡 `/deleteall` se delete · `/pin 2` se pin karo"
        await update.message.reply_text(msg, parse_mode="Markdown")
    except Exception as e:
        logger.error(f"post_to_channels error: {e}")
        await update.message.reply_text("❌ Posting mein error aaya.")

async def delete_all(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    try:
        posts = list(safe_db_call(posts_col.find))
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
                    await ctx.bot.delete_message(chat_id=ch_id, message_id=msg_id)
                    await asyncio.sleep(0.3)
                success += 1
            except Exception as e:
                failed.append(f"{ch_title} (chat_id={ch_id}, msg_id={msg_id}) — {str(e)}")
        safe_db_call(posts_col.delete_many, {})
        msg = f"🗑️ *Deleted!* {success}/{len(posts)} channels se links delete ho gaye!\n"
        if failed:
            msg += "\n❌ *Failed:*\n" + "\n".join(failed)
        await update.message.reply_text(msg, parse_mode="Markdown")
    except Exception as e:
        logger.error(f"delete_all error: {e}")
        await update.message.reply_text("❌ Delete mein error aaya.")

async def delete_specific(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    try:
        if not ctx.args:
            await update.message.reply_text(
                "❌ Usage: `/delete https://t.me/channelname/123`\n\nMessage pe right click → Copy Link → yahan paste karo",
                parse_mode="Markdown"
            )
            return
        link = ctx.args[0]
        match = re.search(r't\.me/(?:c/\d+|[^/]+)/(\d+)', link)
        if not match:
            await update.message.reply_text("❌ Valid Telegram message link nahi hai!")
            return
        msg_id = int(match.group(1))
        channels = list(safe_db_call(channels_col.find))
        if not channels:
            await update.message.reply_text("❌ Koi channel tracked nahi hai!")
            return
        success = 0
        failed = []
        for ch in channels:
            ch_id = ch["channel_id"]
            ch_title = ch.get("title", str(ch_id))
            try:
                await ctx.bot.delete_message(chat_id=ch_id, message_id=msg_id)
                success += 1
            except Exception as e:
                failed.append(f"{ch_title} — {str(e)[:50]}")
            await asyncio.sleep(0.3)
        msg = f"🗑️ *Deleted!* {success}/{len(channels)} channels se message delete ho gaya!\n"
        if failed:
            msg += "\n❌ *Failed:*\n" + "\n".join(failed)
        await update.message.reply_text(msg, parse_mode="Markdown")
    except Exception as e:
        logger.error(f"delete_specific error: {e}")
        await update.message.reply_text("❌ Delete mein error aaya.")

async def pin_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    try:
        if not ctx.args or not ctx.args[0].isdigit():
            await update.message.reply_text("❌ Usage: `/pin 2`", parse_mode="Markdown")
            return
        pin_index = int(ctx.args[0]) - 1
        posts = list(safe_db_call(posts_col.find))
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
                await ctx.bot.pin_chat_message(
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
    except Exception as e:
        logger.error(f"pin_link error: {e}")
        await update.message.reply_text("❌ Pin mein error aaya.")

async def check_perms(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    try:
        channels = list(safe_db_call(channels_col.find))
        if not channels:
            await update.message.reply_text("❌ Koi channel tracked nahi hai!")
            return
        lines = []
        for ch in channels:
            ch_id = ch["channel_id"]
            ch_title = ch.get("title", str(ch_id))
            try:
                member = await ctx.bot.get_chat_member(ch_id, ctx.bot.id)
                status = member.status
                can_delete = getattr(member, "can_delete_messages", None)
                can_post = getattr(member, "can_post_messages", None)
                lines.append(
                    f"• {ch_title}\n"
                    f"  Status: {status}\n"
                    f"  can_delete_messages: {can_delete}\n"
                    f"  can_post_messages: {can_post}"
                )
            except Exception as e:
                lines.append(f"• {ch_title}\n  ❌ Error: {str(e)[:80]}")
        header = "🔍 *Permission Check:*\n\n"
        full = header + "\n\n".join(lines)
        if len(full) <= 4000:
            await update.message.reply_text(full, parse_mode="Markdown")
        else:
            chunk = ""
            for line in lines:
                if len(chunk) + len(line) + 2 > 4000:
                    await update.message.reply_text(chunk)
                    chunk = ""
                chunk += line + "\n\n"
            if chunk:
                await update.message.reply_text(chunk)
    except Exception as e:
        logger.error(f"check_perms error: {e}")
        await update.message.reply_text("❌ Error aaya.")

async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return ConversationHandler.END
    try:
        safe_db_call(sessions_col.delete_one, {"user_id": update.effective_user.id})
        await update.message.reply_text("❌ Session cancel ho gaya.")
    except Exception as e:
        logger.error(f"cancel error: {e}")
    return ConversationHandler.END

async def error_handler(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    """Global error handler — bot band nahi hoga ab."""
    logger.error(f"❌ Unhandled error: {ctx.error}", exc_info=ctx.error)
    if isinstance(ctx.error, (NetworkError, TimedOut)):
        logger.warning("⚠️ Network issue — bot retry karega automatically.")
        return
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text("⚠️ Kuch error aaya, dobara try karo.")
        except Exception:
            pass

# ─── Main ────────────────────────────────────────────────────────
def main():
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(30)
        .build()
    )

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("target", target)],
        states={
            WAITING_LINKS: [MessageHandler(filters.TEXT & ~filters.COMMAND, collect_link)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        per_user=True,
        per_chat=True,
        allow_reentry=True,
    )

    app.add_handler(ChatMemberHandler(track_channel, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("listchannels", list_channels))
    app.add_handler(CommandHandler("fixchannels", fix_channels))
    app.add_handler(CommandHandler("deleteall", delete_all))
    app.add_handler(CommandHandler("delete", delete_specific))
    app.add_handler(CommandHandler("pin", pin_link))
    app.add_handler(CommandHandler("checkperms", check_perms))
    app.add_handler(CommandHandler("addchannel", add_channel_manual))
    app.add_handler(CommandHandler("bulkadd", bulk_add_channels))
    # Forwarded channel post in bot's DM -> auto-detect old channel
    app.add_handler(MessageHandler(filters.FORWARDED & filters.ChatType.PRIVATE, detect_forwarded_channel))
    app.add_handler(conv_handler)
    app.add_error_handler(error_handler)

    logger.info("✅ Bot chalu ho gaya!")
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
        poll_interval=1.0,
    )

if __name__ == "__main__":
    main()
