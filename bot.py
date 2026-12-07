import asyncio
import html
import math
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from urllib.parse import unquote

import httpx
from bs4 import BeautifulSoup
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
SERPER_API_KEY = os.getenv("SERPER_API_KEY", "").strip()

_raw_allowed = os.getenv("ALLOWED_USER_ID", "").strip()
ALLOWED_USER_IDS = {uid.strip() for uid in _raw_allowed.split(",") if uid.strip()}

TME_LINK_RE = re.compile(r"(?:https?://)?t\.me/(?:s/)?([A-Za-z0-9_]{4,32})", re.I)
RESERVED_USERNAMES = {
    "s", "joinchat", "addstickers", "addtheme", "proxy", "socks",
    "share", "iv", "login", "setlanguage", "boost", "giftcode", "c"
}
WEB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def is_authorized(update: Update) -> bool:
    if not ALLOWED_USER_IDS:
        return True
    user = update.effective_user
    return bool(user and str(user.id) in ALLOWED_USER_IDS)


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def normalize_username(raw: str) -> str | None:
    u = raw.strip().lstrip("@").lower()
    if not re.fullmatch(r"[a-z0-9_]{4,32}", u) or u in RESERVED_USERNAMES:
        return None
    return u


def parse_subscribers(text: str) -> int:
    if not text:
        return 0
    m = re.search(r"([\d\s,]+)\s*(?:subscribers|members|位订阅者|名成员)", text, re.I)
    if not m:
        return 0
    digits = re.sub(r"[^\d]", "", m.group(1))
    return int(digits) if digits else 0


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
                            e.rank_score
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


async def fetch_card_async(client: httpx.AsyncClient, username: str) -> dict | None:
    url = f"https://t.me/{username}"
    try:
        resp = await client.get(url, follow_redirects=True)
        if resp.status_code != 200 or "tgme_page_title" not in resp.text:
            return None
    except httpx.HTTPError:
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    title_el = soup.select_one(".tgme_page_title")
    bio_el = soup.select_one(".tgme_page_description")
    extra_el = soup.select_one(".tgme_page_extra")

    title = title_el.get_text(" ", strip=True) if title_el else ""
    if not title:
        return None
    bio = bio_el.get_text(" ", strip=True) if bio_el else ""
    extra = extra_el.get_text(" ", strip=True) if extra_el else ""
    subscribers = parse_subscribers(extra)

    if subscribers == 0 and not any(k in extra.lower() for k in ("subscriber", "member", "订阅", "成员")):
        return None

    return {
        "username": username,
        "entity_type": "group" if "member" in extra.lower() or "成员" in extra else "channel",
        "title": title[:120],
        "bio": bio[:500],
        "subscribers": subscribers,
        "last_active_ts": 0,
        "rank_score": round(math.log1p(max(0, subscribers)) * 1.2, 4),
    }


def save_discovered_entities(items: list[dict], keyword: str) -> None:
    if not items:
        return
    now_ts = int(time.time())
    conn = get_conn()
    try:
        for item in items:
            conn.execute(
                """
                INSERT INTO entities (
                    username, entity_type, title, bio, sample_posts,
                    subscribers, last_active_ts, spam_score, rank_score, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?)
                ON CONFLICT(username) DO UPDATE SET
                    title = excluded.title,
                    bio = CASE WHEN excluded.bio != '' THEN excluded.bio ELSE entities.bio END,
                    subscribers = CASE WHEN excluded.subscribers > 0 THEN excluded.subscribers ELSE entities.subscribers END,
                    sample_posts = CASE
                        WHEN entities.sample_posts LIKE '%' || ? || '%' THEN entities.sample_posts
                        WHEN entities.sample_posts = '' THEN ?
                        ELSE entities.sample_posts || ' | ' || ?
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    item["username"],
                    item["entity_type"],
                    item["title"],
                    item["bio"],
                    keyword,
                    item["subscribers"],
                    0,
                    item["rank_score"],
                    now_ts,
                    keyword,
                    keyword,
                    keyword,
                ),
            )
        conn.commit()
    finally:
        conn.close()


async def external_web_search(keyword: str, max_results: int = 8) -> tuple[list[dict], str]:
    """通过 Serper Google 搜索 API 反查 t.me 公开频道并自动入库，返回 (结果列表, 诊断信息)"""
    if not SERPER_API_KEY:
        return [], "未读取到环境变量 SERPER_API_KEY（当前为空）"

    candidates: list[str] = []
    seen: set[str] = set()

    def collect_from_text(text: str) -> None:
        if not text:
            return
        decoded = unquote(text)
        for m in TME_LINK_RE.findall(decoded):
            nu = normalize_username(m)
            if nu and nu not in seen:
                seen.add(nu)
                candidates.append(nu)

    async with httpx.AsyncClient(headers=WEB_HEADERS, timeout=12.0) as client:
        try:
            resp = await client.post(
                "https://google.serper.dev/search",
                headers={
                    "X-API-KEY": SERPER_API_KEY,
                    "Content-Type": "application/json",
                },
                json={"q": f"t.me {keyword}", "hl": "zh-cn", "num": 20},
            )
        except Exception as e:
            return [], f"请求 Serper 网络异常：{type(e).__name__}: {e}"

        if resp.status_code != 200:
            snippet = resp.text[:160].replace("\n", " ")
            return [], f"Serper 返回 HTTP {resp.status_code}（Key长度={len(SERPER_API_KEY)}）：{snippet}"

        try:
            data = resp.json()
        except Exception as e:
            return [], f"Serper 响应解析失败：{e}"

        organic = data.get("organic", [])
        for item in organic:
            collect_from_text(item.get("link", ""))
            collect_from_text(item.get("snippet", ""))

        if not candidates:
            return [], f"Serper 请求成功（返回 {len(organic)} 条网页），但未提取到任何 t.me 频道链接"

        tasks = [fetch_card_async(client, u) for u in candidates[:12]]
        fetched = await asyncio.gather(*tasks)

    valid_items = [item for item in fetched if item]
    valid_items.sort(key=lambda x: x["subscribers"], reverse=True)
    valid_items = valid_items[:max_results]

    if not valid_items:
        sample_u = ", ".join(f"@{u}" for u in candidates[:3])
        return [], f"提取到 {len(candidates)} 个候选（{sample_u} 等），但抓名片页均未通过校验"

    save_discovered_entities(valid_items, keyword)
    return valid_items, ""


def render_page_message(
    query: str,
    items: list[dict],
    page: int,
    total: int,
    from_web: bool = False,
    debug_msg: str = "",
) -> tuple[str, InlineKeyboardMarkup | None]:
    total_pages = max(1, math.ceil(total / PAGE_SIZE))
    if not items:
        base_msg = (
            f"未找到与 <b>{html.escape(query)}</b> 相关的公开频道或群组。\n"
            "建议换个更短的关键词或发送 /stats 查看当前词库收录情况。"
        )
        if debug_msg:
            base_msg += f"\n\n🛠 <b>反查诊断：</b><code>{html.escape(debug_msg)}</code>"
        return base_msg, None

    header_tag = "🌐 <b>Google 反查</b> · " if from_web else "🔍 "
    lines = [f"{header_tag}<b>{html.escape(query)}</b>（第 {page}/{total_pages} 页，共 {total} 条）\n"]
    start_idx = (page - 1) * PAGE_SIZE + 1

    for idx, item in enumerate(items, start=start_idx):
        title = html.escape(item["title"] or item["username"])
        username = html.escape(item["username"])
        bio_short = html.escape((item["bio"] or "暂无简介")[:75])
        if len(item["bio"] or "") > 75:
            bio_short += "..."
        subs = item.get("subscribers") or 0
        subs_str = f"👥 {subs:,} 订阅 · " if subs > 0 else ""
        active_str = format_active_label(item["last_active_ts"])
        link = f"https://t.me/{username}"

        lines.append(
            f"{idx}. <a href=\"{link}\"><b>{title}</b></a> (@{username})\n"
            f"    <i>{bio_short}</i>\n"
            f"    {subs_str}🕒 {active_str}"
        )

    buttons: list[InlineKeyboardButton] = []
    if not from_web:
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
        "• <b>私聊搜索</b>：直接发送关键词，优先查本地库，未命中自动调用 Google 反查并入库\n"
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
        "• <b>收录范围</b>：索引全网公开 Telegram 频道与群组的公开资料，并在本地未命中时自动通过 Google 反查补全。\n"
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

    key_status = f"已加载（长度 {len(SERPER_API_KEY)}）" if SERPER_API_KEY else "未加载（为空）"
    lines = [
        f"📊 <b>当前词库统计</b>\n"
        f"已收录公开频道/群组：<b>{total}</b> 个\n"
        f"🔑 Serper API Key：<code>{key_status}</code>\n"
    ]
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
    if total > 0:
        text, markup = render_page_message(query, items, page=1, total=total)
        await update.message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )
        return

    wait_msg = await update.message.reply_text(
        f"🌐 本地词库暂无 <b>{html.escape(query)}</b>，正在通过 Google 反查公开频道...",
        parse_mode=ParseMode.HTML,
    )
    web_items, debug_msg = await external_web_search(query, max_results=PAGE_SIZE)
    text, markup = render_page_message(
        query, web_items, page=1, total=len(web_items), from_web=True, debug_msg=debug_msg
    )
    await wait_msg.edit_text(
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
