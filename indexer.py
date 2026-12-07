import argparse
import math
import os
import re
import sqlite3
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

DB_PATH = os.getenv("DB_PATH", "data/tg_search.db")
TME_LINK_RE = re.compile(r"(?:https?://)?t\.me/(?:s/)?([A-Za-z0-9_]{4,32})", re.I)
SPAM_KEYWORDS = ("免费领", "日赚", "博彩", "棋牌", "兼职刷单", "约炮", "代开", "包过")

RESERVED_USERNAMES = {
    "s", "joinchat", "addstickers", "addtheme", "proxy", "socks",
    "share", "iv", "login", "setlanguage", "boost", "giftcode"
}


def init_db(conn: sqlite3.Connection) -> None:
    db_file = Path(DB_PATH)
    if db_file.parent and str(db_file.parent) not in ("", "."):
        db_file.parent.mkdir(parents=True, exist_ok=True)
    schema_path = Path(__file__).resolve().parent / "schema.sql"
    with open(schema_path, "r", encoding="utf-8") as f:
        conn.executescript(f.read())
    conn.commit()


def normalize_username(raw: str) -> str | None:
    raw = raw.strip().lstrip("@")
    if raw.lower().startswith(("http://", "https://", "t.me/")):
        m = TME_LINK_RE.search(raw)
        if not m:
            return None
        raw = m.group(1)
    u = raw.lower()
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


def calc_spam_score(title: str, bio: str, posts_text: str) -> float:
    blob = f"{title} {bio} {posts_text}"
    score = 0.0
    for kw in SPAM_KEYWORDS:
        if kw in blob:
            score += 2.5
    at_count = blob.count("@") + len(TME_LINK_RE.findall(blob))
    if at_count >= 15:
        score += min(5.0, (at_count - 10) * 0.25)
    return round(score, 2)


def calc_rank_score(subscribers: int, last_active_ts: int, spam_score: float, now_ts: int) -> float:
    pop_score = math.log1p(max(0, subscribers)) * 1.2
    if last_active_ts > 0:
        days_ago = max(0.0, (now_ts - last_active_ts) / 86400.0)
        freshness_score = 8.0 * math.exp(-days_ago / 45.0)
    else:
        freshness_score = 0.0
    return round(pop_score + freshness_score - spam_score, 4)


def fetch_profile_card(client: httpx.Client, username: str) -> dict | None:
    """当 t.me/s/ 预览被屏蔽时，兜底抓取 t.me/ 名片页的标题、简介与订阅数"""
    url = f"https://t.me/{username}"
    try:
        resp = client.get(url, follow_redirects=True)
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

    discovered: set[str] = set()
    for m in TME_LINK_RE.findall(bio):
        nu = normalize_username(m)
        if nu and nu != username:
            discovered.add(nu)

    return {
        "username": username,
        "entity_type": "group" if "member" in extra.lower() or "成员" in extra else "channel",
        "title": title[:120],
        "bio": bio[:500],
        "sample_posts": "",
        "subscribers": subscribers,
        "last_active_ts": 0,
        "discovered": sorted(discovered),
    }


def fetch_public_preview(client: httpx.Client, username: str) -> dict | None:
    url = f"https://t.me/s/{username}"
    try:
        resp = client.get(url, follow_redirects=True)
        if resp.status_code != 200 or "tgme_channel_info" not in resp.text:
            return fetch_profile_card(client, username)
    except httpx.HTTPError:
        return fetch_profile_card(client, username)

    soup = BeautifulSoup(resp.text, "html.parser")
    title_el = soup.select_one(".tgme_channel_info_header_title")
    bio_el = soup.select_one(".tgme_channel_info_description")

    title = title_el.get_text(" ", strip=True) if title_el else username
    bio = bio_el.get_text(" ", strip=True) if bio_el else ""

    messages: list[str] = []
    discovered: set[str] = set()
    latest_ts = 0

    for msg_wrap in soup.select(".tgme_widget_message_wrap"):
        text_el = msg_wrap.select_one(".tgme_widget_message_text")
        time_el = msg_wrap.select_one(".tgme_widget_message_date time")

        if time_el and time_el.has_attr("datetime"):
            dt_str = time_el["datetime"]
            try:
                ts = int(datetime.fromisoformat(dt_str).timestamp())
                if ts > latest_ts:
                    latest_ts = ts
            except ValueError:
                pass

        msg_text = text_el.get_text(" ", strip=True) if text_el else ""
        if msg_text:
            messages.append(msg_text[:240])

        for m in TME_LINK_RE.findall(msg_text):
            nu = normalize_username(m)
            if nu and nu != username:
                discovered.add(nu)

        for a_el in msg_wrap.select("a[href]"):
            href = a_el.get("href", "")
            if "t.me/" in href:
                nu = normalize_username(href)
                if nu and nu != username:
                    discovered.add(nu)

    for m in TME_LINK_RE.findall(bio):
        nu = normalize_username(m)
        if nu and nu != username:
            discovered.add(nu)

    sample_posts = " | ".join(messages[-20:])[:4000]
    return {
        "username": username,
        "entity_type": "channel",
        "title": title[:120],
        "bio": bio[:500],
        "sample_posts": sample_posts,
        "subscribers": 0,
        "last_active_ts": latest_ts,
        "discovered": sorted(discovered),
    }


def upsert_entity(conn: sqlite3.Connection, data: dict, now_ts: int) -> None:
    cur = conn.execute("SELECT subscribers FROM entities WHERE username = ?", (data["username"],))
    row = cur.fetchone()
    subscribers = data.get("subscribers") or (row[0] if row else 0)

    spam_score = calc_spam_score(data["title"], data["bio"], data["sample_posts"])
    rank_score = calc_rank_score(subscribers, data["last_active_ts"], spam_score, now_ts)

    conn.execute(
        """
        INSERT INTO entities (
            username, entity_type, title, bio, sample_posts,
            subscribers, last_active_ts, spam_score, rank_score, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(username) DO UPDATE SET
            title = excluded.title,
            bio = excluded.bio,
            sample_posts = CASE
                WHEN excluded.sample_posts != '' THEN excluded.sample_posts
                ELSE entities.sample_posts
            END,
            subscribers = CASE
                WHEN excluded.subscribers > 0 THEN excluded.subscribers
                ELSE entities.subscribers
            END,
            last_active_ts = CASE
                WHEN excluded.last_active_ts > 0 THEN excluded.last_active_ts
                ELSE entities.last_active_ts
            END,
            spam_score = excluded.spam_score,
            rank_score = excluded.rank_score,
            updated_at = excluded.updated_at
        """,
        (
            data["username"],
            data["entity_type"],
            data["title"],
            data["bio"],
            data["sample_posts"],
            subscribers,
            data["last_active_ts"],
            spam_score,
            rank_score,
            now_ts,
        ),
    )
    conn.commit()


def load_existing_seeds(conn: sqlite3.Connection, limit: int = 30) -> list[str]:
    sql = "SELECT username FROM entities ORDER BY updated_at ASC LIMIT ?"
    rows = conn.execute(sql, (limit,)).fetchall()
    return [r[0] for r in rows]


def crawl_from_seeds(seeds: list[str], max_items: int = 50, delay_sec: float = 1.2) -> None:
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    queue: deque[str] = deque()
    seen: set[str] = set()

    combined_seeds = list(seeds) + load_existing_seeds(conn, limit=30)
    for s in combined_seeds:
        nu = normalize_username(s)
        if nu and nu not in seen:
            seen.add(nu)
            queue.append(nu)

    processed = 0
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }

    with httpx.Client(headers=headers, timeout=12.0) as client:
        while queue and processed < max_items:
            u = queue.popleft()
            now_ts = int(time.time())
            item = fetch_public_preview(client, u)
            processed += 1

            if item:
                upsert_entity(conn, item, now_ts)
                print(
                    f"[{processed}/{max_items}] 已收录: @{u} | {item['title']} | 发现外链: {len(item['discovered'])}",
                    flush=True,
                )
                for nu in item["discovered"]:
                    if nu not in seen:
                        seen.add(nu)
                        queue.append(nu)
            else:
                print(f"[{processed}/{max_items}] 跳过/无公开信息: @{u}", flush=True)

            time.sleep(delay_sec)

    conn.close()


def load_seeds(seeds_file: str | None, extra_seeds: list[str]) -> list[str]:
    seeds: list[str] = list(extra_seeds)
    if seeds_file and Path(seeds_file).exists():
        with open(seeds_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    seeds.append(line)
    return seeds or ["telegram", "durov"]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TG Public Channel Indexer")
    parser.add_argument("--seeds-file", default="seeds.txt", help="种子频道列表文件路径")
    parser.add_argument("--seed", action="append", default=[], help="额外传入的种子用户名或链接")
    parser.add_argument("--max-items", type=int, default=50, help="单次最多抓取数量")
    parser.add_argument("--delay", type=float, default=1.2, help="请求间隔秒数")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    all_seeds = load_seeds(args.seeds_file, args.seed)
    crawl_from_seeds(all_seeds, max_items=args.max_items, delay_sec=args.delay)
