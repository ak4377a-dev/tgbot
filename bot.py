import html
import math
import os
import re
import sqlite3
from datetime import datetime, timezone

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
DB_PATH = os.getenv("DB_PATH", "data/tg_search.db")
PAGE_SIZE = int(os.getenv("PAGE_SIZE", "6"))

# 支持单个 ID 或英文逗号分隔的多个 ID（未配置则默认不限制）
_raw_allowed = os.getenv("ALLOWED_USER_ID", "").strip()
ALLOWED_USER_IDS = {uid.strip() for uid in _raw_allowed.split(",") if uid.strip()}


def is_authorized(update: Update) -> bool:
    if not ALLOWED_USER_IDS:
        return True
    user = update.effective_user
    return bool(user and str(user.id) in ALLOWED_USER_IDS)


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def build_fts_query(raw_query: str) -> str:
    tokens = re.findall(r"[\u4e00-\u9fff]+|[A-Za-z0-9_]+", raw_query.strip())
    if not tokens:
        return ""
    tokens = tokens[:8]
    return " OR ".join(f'"{t}"*' for t in tokens)


def format_active_label(ts: int) -> str:
    if not ts:
        return "活跃度未知"
    days = max(0, int((datetime.now(timezone.utc).timestamp() - ts) / 86400))
    if days == 0:
        return "今日活跃"
    if days <= 7:
        return f"{days}天前活跃"
    if days <= 30:
        return "近30天活跃"
    return "较久未更"


def search_entities(query: str, page: int = 1, page_size: int = PAGE_SIZE) -> tuple[list[dict], int]:
    raw_query = query.strip()
    if not raw_query:
        return [], 0

    fts_expr = build_fts_query(raw_query)
    offset = max(0, (page - 1) * page_size)
    conn = get_conn()
    try:
        # 1. 优先使用 FTS5 全文检索
        if fts_expr:
            try:
                count_sql = """
                    SELECT COUNT(*) AS cnt
                    FROM entities_fts
                    JOIN entities e ON e.rowid = entities_fts.rowid
                    WHERE entities_fts MATCH ?
                      AND e.spam_score < 15.0
                """
                total = conn.execute(count_sql, (fts_expr,)).fetchone()["cnt"]
                if total > 0:
                    sql = """
                        SELECT
                            e.username,
                            e.entity_type,
                            e.title,
                            e.bio,
                            e.subscribers,
                            e.last_active_ts,
                            e.rank_score,
                            bm25(entities_fts, 4.0, 6.0, 2.5, 1.0) AS bm25_val
                        FROM entities_fts
                        JOIN entities e ON e.rowid = entities_fts.rowid
                        WHERE entities_fts MATCH ?
                          AND e.spam_score < 15.0
                        ORDER BY (e.rank_score - bm25(entities_fts, 4.0, 6.0, 2.5, 1.0) * 2.0) DESC
                        LIMIT ? OFFSET ?
                    """
                    rows = conn.execute(sql, (fts_expr, page_size, offset)).fetchall()
                    return [dict(r) for r in rows], total
            except sqlite3.OperationalError:
                pass

        # 2. 中文短词/无空格词兜底：同时模糊匹配用户名、标题、简介与近期消息正文
        like_pat = f"%{raw_query}%"
        like_count_sql = """
            SELECT COUNT(*) AS cnt
            FROM entities e
            WHERE e.spam_score < 15.0
              AND (
                  e.username LIKE ?
                  OR e.title LIKE ?
                  OR e.bio LIKE ?
                  OR e.sample_posts LIKE ?
              )
        """
        total = conn.execute(like_count_sql, (like_pat, like_pat, like_pat, like_pat)).fetchone()["cnt"]
        if total == 0:
            return [], 0

        like_sql = """
            SELECT
                e.username,
                e.entity_type,
                e.title,
                e.bio,
                e.subscribers,
                e.last_active_ts,
                e.rank_score
            FROM entities e
            WHERE e.spam_score < 15.0
              AND (
                  e.username LIKE ?
                  OR e.title LIKE ?
                  OR e.bio LIKE ?
                  OR e.sample_posts LIKE ?
              )
            ORDER BY e.rank_score DESC, e.last_active_ts DESC
            LIMIT ? OFFSET ?
        """
        rows = conn.execute(like_sql, (like_pat, like_pat, like_pat, like_pat, page_size, offset)).fetchall()
        return [dict(r) for r in rows], total
    finally:
        conn.close()


def render_page_message(query: str, items: list[dict], page: int, total: int) -> tuple[str, InlineKeyboardMarkup | None]:
    total_pages = max(1, math.ceil(total / PAGE_SIZE))
    if not items:
        return (
            f"未找到与 <b>{html.escape(query)}</b> 相关的公开频道或群组。\n"
            "建议换个更短的关键词或发送 /stats 查看当前词库收录情况。",
            None,
        )

    lines = [f"🔍 <b>{html.escape(query)}</b>（第 {page}/{total_pages} 页，共 {total} 条）\n"]
    start_idx = (page - 1) * PAGE_SIZE + 1

    for idx, item in enumerate(items, start=start_idx):
        title = html.escape(item["title"] or item["username"])
        username = html.escape(item["username"])
        bio_short = html.escape((item["bio"] or "暂无简介")[:75])
        if len(item["bio"] or "") > 75:
            bio_short += "..."
        active_str = format_active_label(item["last_active_ts"])
        link = f"https://t.me/{username}"

        lines.append(
            f"{idx}. <a href=\"{link}\"><b>{title}</b></a> (@{username})\n"
            f"    <i>{bio_short}</i>\n"
            f"    🕒 {active_str}"
        )

    buttons: list[InlineKeyboardButton] = []
    if page > 1:
        buttons.append(InlineKeyboardButton("⬅️ 上一页", callback_data=f"pg|{page - 1}|{query[:40]}"))
    if page < total_pages:
        buttons.append(InlineKeyboardButton("下一页 ➡️", callback_data=f"pg|{page + 1}|{query[:40]}"))

    markup = InlineKeyboardMarkup([buttons]) if buttons else None
    return "\n".join(lines), markup


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    text = (
        "👋 <b>公开 Telegram 频道/群组搜索引擎</b>\n\n"
        "• <b>私聊搜索</b>：直接发送关键词即可检索公开频道与群组\n"
        "• <b>内联搜索</b>：在任意聊天框输入 <code>@sosogaybot 关键词</code> 快速查找\n"
        "• <b>词库统计</b>：发送 /stats 查看已收录总数与最新入库频道\n"
        "• <b>收录说明</b>：发送 /about 查看数据范围与隐私说明"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def about_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    text = (
        "ℹ️ <b>关于本搜索 Bot</b>\n\n"
        "• <b>收录范围</b>：仅索引全网公开 Telegram 频道与群组的公开资料（名称、简介、部分公开动态及活跃度），用于快速检索与直达跳转。\n"
        "• <b>隐私说明</b>：不抓取任何私密聊天、非公开群组或个人账号信息。\n"
        "• <b>使用方式</b>：私聊直接发关键词即可搜索，也可在任意聊天框输入 <code>@sosogaybot 关键词</code> 快速查找。"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    conn = get_conn()
    try:
        total = conn.execute("SELECT COUNT(*) AS cnt FROM entities").fetchone()["cnt"]
        recent = conn.execute(
            "SELECT username, title FROM entities ORDER BY rowid DESC LIMIT 10"
        ).fetchall()
    finally:
        conn.close()

    lines = [f"📊 <b>当前词库统计</b>\n已收录公开频道/群组：<b>{total}</b> 个\n"]
    if recent:
        lines.append("🆕 <b>最新入库的 10 个频道：</b>")
        for r in recent:
            title = html.escape(r["title"] or r["username"])
            uname = html.escape(r["username"])
            lines.append(f"• {title} (@{uname})")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def handle_text_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    if not update.message or not update.message.text:
        return
    query = update.message.text.strip()
    if query.startswith("/"):
        return

    items, total = search_entities(query, page=1, page_size=PAGE_SIZE)
    text, markup = render_page_message(query, items, page=1, total=total)
    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
        disable_web_page_preview=True,
    )


async def handle_pagination(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    query_cb = update.callback_query
    if not query_cb or not query_cb.data:
        return
    await query_cb.answer()

    parts = query_cb.data.split("|", 2)
    if len(parts) != 3 or parts[0] != "pg":
        return

    try:
        page = int(parts[1])
    except ValueError:
        return
    keyword = parts[2]

    items, total = search_entities(keyword, page=page, page_size=PAGE_SIZE)
    text, markup = render_page_message(keyword, items, page=page, total=total)
    await query_cb.edit_message_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
        disable_web_page_preview=True,
    )


async def handle_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    inline_q = update.inline_query
    if not inline_q:
        return
    if not is_authorized(update):
        await inline_q.answer([], cache_time=5, is_personal=True)
        return

    keyword = (inline_q.query or "").strip()
    if not keyword:
        await inline_q.answer([], cache_time=5)
        return

    items, _ = search_entities(keyword, page=1, page_size=10)
    results = []
    for i, item in enumerate(items):
        title = item["title"] or item["username"]
        username = item["username"]
        link = f"https://t.me/{username}"
        bio = (item["bio"] or "公开 Telegram 频道")[:100]
        active_str = format_active_label(item["last_active_ts"])

        msg_content = InputTextMessageContent(
            message_text=(
                f"📌 <b>{html.escape(title)}</b> (@{html.escape(username)})\n"
                f"{html.escape(bio)}\n"
                f"🔗 {link}"
            ),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        results.append(
            InlineQueryResultArticle(
                id=f"{username}_{i}",
                title=title,
                description=f"@{username} · {active_str} · {bio}",
                input_message_content=msg_content,
            )
        )

    await inline_q.answer(results, cache_time=15, is_personal=True)


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("about", about_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CallbackQueryHandler(handle_pagination, pattern=r"^pg\|"))
    app.add_handler(InlineQueryHandler(handle_inline_query))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_search))

    print("TG Search Bot 已启动...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
