#!/usr/bin/env python3
import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
import httpx

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("lead_radar")

DB_PATH = os.environ.get("RADAR_DB_PATH", "/home/nixos/exp/bots/lead_radar/radar.db")
SECRETS_PATH = os.environ.get("RADAR_BOTS_JSON", "/home/nixos/exp/secrets/bots.json")
CRYPTO_PAY_PATH = os.environ.get("CRYPTO_PAY_JSON", "/home/nixos/exp/secrets/cryptopay.json")

FREE_MAX_SOURCES = 3
FREE_MAX_KEYWORDS = 3
PRO_MAX_SOURCES = 50
PRO_MAX_KEYWORDS = 30

PLANS = {
    "pro_30d": {"title": "Lead Radar PRO — 30 Days", "desc": "Up to 50 channels/feeds, 30 regex/keywords, 60s fast polling, group forwarding.", "stars": 79, "days": 30, "usdt": "1.50"},
    "pro_90d": {"title": "Lead Radar PRO — 90 Days", "desc": "3 months of PRO monitoring (50 sources, regex, fast polling).", "stars": 199, "days": 90, "usdt": "3.50"},
    "pro_life": {"title": "Lead Radar PRO — Lifetime", "desc": "Lifetime PRO access + priority alert delivery.", "stars": 499, "days": 36500, "usdt": "9.00"},
}


def init_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        pro_until INTEGER DEFAULT 0,
        bonus_sources INTEGER DEFAULT 0,
        referred_by INTEGER,
        forward_chat_id INTEGER,
        created_at INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sources (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        target TEXT NOT NULL,
        last_seen_id TEXT DEFAULT '',
        created_at INTEGER NOT NULL,
        UNIQUE(user_id, kind, target)
    );
    CREATE TABLE IF NOT EXISTS keywords (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        pattern TEXT NOT NULL,
        is_exclude INTEGER DEFAULT 0,
        is_regex INTEGER DEFAULT 0,
        created_at INTEGER NOT NULL,
        UNIQUE(user_id, pattern, is_exclude)
    );
    CREATE TABLE IF NOT EXISTS payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        plan_id TEXT NOT NULL,
        method TEXT NOT NULL,
        amount TEXT NOT NULL,
        charge_id TEXT UNIQUE,
        created_at INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sent_alerts (
        user_id INTEGER NOT NULL,
        post_key TEXT NOT NULL,
        sent_at INTEGER NOT NULL,
        PRIMARY KEY(user_id, post_key)
    );
    """)
    conn.commit()
    return conn


def ensure_user(conn: sqlite3.Connection, user_id: int, username: str = "", ref_id: int | None = None):
    now = int(time.time())
    row = conn.execute("SELECT user_id FROM users WHERE user_id=?", (user_id,)).fetchone()
    if not row:
        valid_ref = ref_id if (ref_id and ref_id != user_id) else None
        conn.execute(
            "INSERT INTO users(user_id, username, referred_by, created_at) VALUES(?,?,?,?)",
            (user_id, username or "", valid_ref, now),
        )
        if valid_ref:
            conn.execute("UPDATE users SET bonus_sources = MIN(bonus_sources + 2, 10) WHERE user_id=?", (valid_ref,))
        conn.commit()


def is_pro(conn: sqlite3.Connection, user_id: int) -> bool:
    row = conn.execute("SELECT pro_until FROM users WHERE user_id=?", (user_id,)).fetchone()
    return bool(row and row["pro_until"] > int(time.time()))


def get_limits(conn: sqlite3.Connection, user_id: int) -> tuple[int, int]:
    row = conn.execute("SELECT pro_until, bonus_sources FROM users WHERE user_id=?", (user_id,)).fetchone()
    if row and row["pro_until"] > int(time.time()):
        return PRO_MAX_SOURCES, PRO_MAX_KEYWORDS
    bonus = row["bonus_sources"] if row else 0
    return FREE_MAX_SOURCES + bonus, FREE_MAX_KEYWORDS + bonus


def normalize_source(raw: str) -> tuple[str, str] | None:
    s = raw.strip()
    if not s:
        return None
    # Telegram channel handle or t.me link
    m = re.match(r"^(?:https?://)?t\.me/(?:s/)?([A-Za-z0-9_]{4,32})/?$", s, re.I)
    if m:
        return ("tg", m.group(1).lower())
    if re.match(r"^@?[A-Za-z][A-Za-z0-9_]{3,31}$", s):
        return ("tg", s.lstrip("@").lower())
    # Reddit subreddit
    m = re.match(r"^(?:https?://)?(?:www\.)?reddit\.com/r/([A-Za-z0-9_]+)(?:/.*)?$", s, re.I)
    if m:
        return ("reddit", m.group(1).lower())
    m = re.match(r"^r/([A-Za-z0-9_]+)$", s, re.I)
    if m:
        return ("reddit", m.group(1).lower())
    # Hacker News jobs / ask / new
    if s.lower() in ("hn", "hackernews", "hn:jobs", "hn:new"):
        return ("hn", s.lower())
    # Generic RSS/Atom URL
    if re.match(r"^https?://\S+$", s, re.I):
        return ("rss", s)
    return None


def parse_tg_channel_html(html_text: str, channel: str) -> list[dict]:
    posts = []
    # Split by message widget blocks
    blocks = re.split(r'<div class="tgme_widget_message\b', html_text)[1:]
    for blk in blocks:
        m_id = re.search(r'data-post="([^"]+)"', blk)
        if not m_id:
            continue
        post_ref = m_id.group(1)  # e.g. channel/1234
        m_txt = re.search(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', blk, re.S)
        raw_txt = m_txt.group(1) if m_txt else ""
        # Replace <br> with newlines and strip tags
        clean = re.sub(r'<br\s*/?>', '\n', raw_txt)
        clean = re.sub(r'<[^>]+>', '', clean)
        clean = html.unescape(clean).strip()
        if not clean:
            continue
        url = f"https://t.me/{post_ref}"
        posts.append({"key": f"tg:{post_ref}", "url": url, "text": clean, "source": f"@{channel}"})
    return posts


def parse_rss_xml(xml_text: str, feed_url: str) -> list[dict]:
    posts = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    # RSS 2.0
    for item in root.findall(".//item")[:20]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or feed_url).strip()
        desc = re.sub(r"<[^>]+>", " ", item.findtext("description") or "")
        text = html.unescape(f"{title}\n{desc}").strip()
        guid = (item.findtext("guid") or link or title)[:120]
        if text:
            posts.append({"key": f"rss:{guid}", "url": link, "text": text, "source": feed_url[:45]})
    # Atom
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for entry in root.findall(".//a:entry", ns)[:20]:
        title = (entry.findtext("a:title", default="", namespaces=ns) or "").strip()
        link_el = entry.find("a:link", ns)
        link = (link_el.attrib.get("href", "") if link_el is not None else "") or feed_url
        summ = re.sub(r"<[^>]+>", " ", entry.findtext("a:summary", default="", namespaces=ns) or entry.findtext("a:content", default="", namespaces=ns) or "")
        text = html.unescape(f"{title}\n{summ}").strip()
        eid = (entry.findtext("a:id", default="", namespaces=ns) or link or title)[:120]
        if text:
            posts.append({"key": f"atom:{eid}", "url": link, "text": text, "source": feed_url[:45]})
    return posts


def match_keywords(text: str, keywords: list[sqlite3.Row]) -> str | None:
    includes = [k for k in keywords if not k["is_exclude"]]
    excludes = [k for k in keywords if k["is_exclude"]]
    if not includes:
        return None
    low = text.lower()
    for ex in excludes:
        pat = ex["pattern"]
        if ex["is_regex"]:
            if re.search(pat, text, re.I):
                return None
        elif pat.lower() in low:
            return None
    for inc in includes:
        pat = inc["pattern"]
        if inc["is_regex"]:
            if re.search(pat, text, re.I):
                return pat
        elif pat.lower() in low:
            return pat
    return None


async def fetch_source_posts(client: httpx.AsyncClient, kind: str, target: str) -> list[dict]:
    headers = {"User-Agent": "Mozilla/5.0 (compatible; LeadRadarBot/1.0)"}
    if kind == "tg":
        r = await client.get(f"https://t.me/s/{target}", headers=headers, timeout=15)
        if r.status_code != 200:
            return []
        return parse_tg_channel_html(r.text, target)
    elif kind == "reddit":
        r = await client.get(f"https://old.reddit.com/r/{target}/new.rss?limit=20", headers=headers, timeout=15)
        if r.status_code != 200:
            return []
        children = r.json().get("data", {}).get("children", [])
        out = []
        for ch in children:
            d = ch.get("data", {})
            pid = d.get("id", "")
            title = d.get("title", "")
            body = d.get("selftext", "")
            link = "https://www.reddit.com" + d.get("permalink", "")
            out.append({"key": f"reddit:{pid}", "url": link, "text": f"{title}\n{body}".strip(), "source": f"r/{target}"})
        return out
    elif kind == "hn":
        ep = "jobstories" if target == "hn:jobs" else "newstories"
        r = await client.get(f"https://hacker-news.firebaseio.com/v0/{ep}.json", timeout=15)
        if r.status_code != 200:
            return []
        ids = r.json()[:15]
        out = []
        for iid in ids:
            ir = await client.get(f"https://hacker-news.firebaseio.com/v0/item/{iid}.json", timeout=10)
            if ir.status_code == 200:
                d = ir.json() or {}
                title = d.get("title", "")
                txt = re.sub(r"<[^>]+>", " ", d.get("text", "") or "")
                url = d.get("url") or f"https://news.ycombinator.com/item?id={iid}"
                out.append({"key": f"hn:{iid}", "url": url, "text": f"{title}\n{txt}".strip(), "source": target})
        return out
    elif kind == "rss":
        r = await client.get(target, headers=headers, timeout=15)
        if r.status_code != 200:
            return []
        return parse_rss_xml(r.text, target)
    return []


class LeadRadarBot:
    def __init__(self, token: str, conn: sqlite3.Connection):
        self.token = token
        self.api = f"https://api.telegram.org/bot{token}"
        self.conn = conn
        self.bot_username = "ChannelLeadRadarBot"
        self.crypto_token = None
        if os.path.exists(CRYPTO_PAY_PATH):
            try:
                self.crypto_token = json.load(open(CRYPTO_PAY_PATH)).get("token")
            except Exception:
                pass

    async def tg(self, client: httpx.AsyncClient, method: str, payload: dict | None = None):
        r = await client.post(f"{self.api}/{method}", json=payload or {}, timeout=35)
        return r.json()

    async def send_msg(self, client: httpx.AsyncClient, chat_id: int, text: str, reply_markup: dict | None = None):
        body = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if reply_markup:
            body["reply_markup"] = reply_markup
        return await self.tg(client, "sendMessage", body)

    async def create_cryptopay_invoice(self, client: httpx.AsyncClient, user_id: int, plan_id: str) -> str | None:
        if not self.crypto_token:
            return None
        plan = PLANS[plan_id]
        r = await client.post(
            "https://pay.crypt.bot/api/createInvoice",
            headers={"Crypto-Pay-API-Token": self.crypto_token},
            json={
                "currency_type": "fiat",
                "fiat": "USD",
                "accepted_assets": "USDT,TON,USDC,SOL",
                "amount": plan["usdt"],
                "description": plan["title"],
                "payload": json.dumps({"user_id": user_id, "plan_id": plan_id}),
                "expires_in": 3600,
            },
            timeout=15,
        )
        d = r.json()
        if d.get("ok"):
            return d["result"].get("bot_invoice_url")
        return None

    async def handle_message(self, client: httpx.AsyncClient, msg: dict):
        chat_id = msg["chat"]["id"]
        user = msg.get("from") or {}
        user_id = user.get("id", chat_id)
        username = user.get("username", "")

        if "successful_payment" in msg:
            sp = msg["successful_payment"]
            payload = json.loads(sp.get("invoice_payload", "{}"))
            plan_id = payload.get("plan_id", "pro_30d")
            days = PLANS.get(plan_id, PLANS["pro_30d"])["days"]
            now = int(time.time())
            row = self.conn.execute("SELECT pro_until FROM users WHERE user_id=?", (user_id,)).fetchone()
            base = max(now, row["pro_until"] if row else now)
            new_until = base + days * 86400
            self.conn.execute("UPDATE users SET pro_until=? WHERE user_id=?", (new_until, user_id))
            self.conn.execute(
                "INSERT OR IGNORE INTO payments(user_id, plan_id, method, amount, charge_id, created_at) VALUES(?,?,?,?,?,?)",
                (user_id, plan_id, "stars", str(sp.get("total_amount", 0)), sp.get("telegram_payment_charge_id", ""), now),
            )
            self.conn.commit()
            exp = datetime.fromtimestamp(new_until, tz=timezone.utc).strftime("%Y-%m-%d")
            await self.send_msg(client, chat_id, f"✅ <b>Payment received!</b> PRO is active until <code>{exp} UTC</code>.\nYou can now add up to 50 sources & 30 keywords/regex.")
            return

        text = (msg.get("text") or "").strip()
        if not text:
            return

        ref_id = None
        if text.startswith("/start"):
            parts = text.split(maxsplit=1)
            if len(parts) > 1 and parts[1].startswith("ref_"):
                try:
                    ref_id = int(parts[1][4:])
                except ValueError:
                    pass
            ensure_user(self.conn, user_id, username, ref_id)
            max_s, max_k = get_limits(self.conn, user_id)
            pro_badge = "PRO ⭐️" if is_pro(self.conn, user_id) else "Free"
            welcome = (
                f"📡 <b>Channel & Lead Radar</b> ({pro_badge})\n\n"
                "Monitor public Telegram channels, Reddit subreddits, Hacker News, and RSS feeds 24/7 for clients, jobs, alpha, or keywords.\n\n"
                "<b>Quick setup:</b>\n"
                "1️⃣ <code>/add @durov</code> or <code>/add r/forhire</code> or <code>/add hn:jobs</code> or any RSS URL\n"
                "2️⃣ <code>/kw python, telegram bot, hiring</code>\n"
                "3️⃣ Optional: <code>/ex unpaid, intern</code> (exclude words)\n"
                "4️⃣ <code>/status</code> — view sources & keywords\n"
                "5️⃣ <code>/pro</code> — upgrade (79 ⭐️ / month or USDT/TON) for 50 sources + regex + 60s alerts\n\n"
                f"Your current quota: <b>{max_s}</b> sources, <b>{max_k}</b> keywords.\n"
                f"🎁 Invite friends with <code>https://t.me/{self.bot_username}?start=ref_{user_id}</code> (+2 free sources per invite!)."
            )
            await self.send_msg(client, chat_id, welcome)
            return

        ensure_user(self.conn, user_id, username)
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()

        if cmd == "/help":
            await self.send_msg(client, chat_id,
                "<b>Commands:</b>\n"
                "/add &lt;channel|r/sub|hn:jobs|rss_url&gt; — add source\n"
                "/rm &lt;target&gt; — remove source\n"
                "/kw &lt;word1, word2&gt; — add keywords\n"
                "/regex &lt;pattern&gt; — add regex filter (PRO)\n"
                "/ex &lt;word1, word2&gt; — add exclude words\n"
                "/clearkw — clear all keywords\n"
                "/forward &lt;chat_id|off&gt; — forward alerts to a group/channel (PRO)\n"
                "/status — show config & stats\n"
                "/pro — upgrade with Telegram Stars ⭐️ or Crypto\n"
                "/paysupport — payment help & refund policy\n"
                "/terms — terms of service"
            )
        elif cmd == "/add":
            if not arg:
                await self.send_msg(client, chat_id, "Usage: <code>/add @channel</code>, <code>/add r/forhire</code>, <code>/add hn:jobs</code>, or an RSS URL.")
                return
            norm = normalize_source(arg)
            if not norm:
                await self.send_msg(client, chat_id, "❌ Invalid source. Use <code>@channel</code>, <code>https://t.me/channel</code>, <code>r/subreddit</code>, <code>hn:jobs</code>, or <code>https://.../feed.xml</code>.")
                return
            max_s, _ = get_limits(self.conn, user_id)
            cur_cnt = self.conn.execute("SELECT COUNT(*) FROM sources WHERE user_id=?", (user_id,)).fetchone()[0]
            if cur_cnt >= max_s:
                await self.send_msg(client, chat_id, f"⚠️ Limit reached ({cur_cnt}/{max_s} sources). Upgrade via /pro or invite friends (+2 sources each)!")
                return
            kind, target = norm
            self.conn.execute(
                "INSERT OR IGNORE INTO sources(user_id, kind, target, created_at) VALUES(?,?,?,?)",
                (user_id, kind, target, int(time.time())),
            )
            self.conn.commit()
            await self.send_msg(client, chat_id, f"✅ Added source <b>{kind}</b>: <code>{html.escape(target)}</code>\nMake sure you have keywords set via /kw!")
        elif cmd == "/rm":
            if not arg:
                await self.send_msg(client, chat_id, "Usage: <code>/rm target</code>")
                return
            norm = normalize_source(arg)
            tgt = norm[1] if norm else arg.strip().lstrip("@").lower()
            self.conn.execute("DELETE FROM sources WHERE user_id=? AND lower(target)=?", (user_id, tgt.lower()))
            self.conn.commit()
            await self.send_msg(client, chat_id, f"🗑 Removed source <code>{html.escape(tgt)}</code> (if present).")
        elif cmd in ("/kw", "/ex", "/regex"):
            if not arg:
                await self.send_msg(client, chat_id, f"Usage: <code>{cmd} keyword1, keyword2</code>")
                return
            is_ex = 1 if cmd == "/ex" else 0
            is_rx = 1 if cmd == "/regex" else 0
            if is_rx and not is_pro(self.conn, user_id):
                await self.send_msg(client, chat_id, "🔒 Regex filters are a PRO feature. Run /pro to unlock!")
                return
            if is_rx:
                try:
                    re.compile(arg)
                except re.error as e:
                    await self.send_msg(client, chat_id, f"❌ Invalid regex: {html.escape(str(e))}")
                    return
                pats = [arg]
            else:
                pats = [p.strip() for p in arg.split(",") if p.strip()]
            _, max_k = get_limits(self.conn, user_id)
            cur_k = self.conn.execute("SELECT COUNT(*) FROM keywords WHERE user_id=?", (user_id,)).fetchone()[0]
            if cur_k + len(pats) > max_k:
                await self.send_msg(client, chat_id, f"⚠️ Keyword limit ({cur_k}/{max_k}). Upgrade via /pro for up to 30!")
                return
            now = int(time.time())
            for p in pats:
                self.conn.execute(
                    "INSERT OR IGNORE INTO keywords(user_id, pattern, is_exclude, is_regex, created_at) VALUES(?,?,?,?,?)",
                    (user_id, p, is_ex, is_rx, now),
                )
            self.conn.commit()
            label = "exclude" if is_ex else ("regex" if is_rx else "keyword(s)")
            await self.send_msg(client, chat_id, f"✅ Added {len(pats)} {label}: <code>{html.escape(', '.join(pats))}</code>")
        elif cmd == "/clearkw":
            self.conn.execute("DELETE FROM keywords WHERE user_id=?", (user_id,))
            self.conn.commit()
            await self.send_msg(client, chat_id, "🧹 Cleared all keywords & excludes.")
        elif cmd == "/forward":
            if not is_pro(self.conn, user_id):
                await self.send_msg(client, chat_id, "🔒 Group/channel forwarding is a PRO feature (/pro).")
                return
            if arg.lower() == "off":
                self.conn.execute("UPDATE users SET forward_chat_id=NULL WHERE user_id=?", (user_id,))
                self.conn.commit()
                await self.send_msg(client, chat_id, "✅ Forwarding disabled.")
            else:
                try:
                    fid = int(arg)
                    self.conn.execute("UPDATE users SET forward_chat_id=? WHERE user_id=?", (fid, user_id))
                    self.conn.commit()
                    await self.send_msg(client, chat_id, f"✅ Alerts will also forward to <code>{fid}</code> (make sure the bot is a member/admin there).")
                except ValueError:
                    await self.send_msg(client, chat_id, "Usage: <code>/forward -1001234567890</code> or <code>/forward off</code>")
        elif cmd == "/status":
            srcs = self.conn.execute("SELECT kind, target FROM sources WHERE user_id=?", (user_id,)).fetchall()
            kws = self.conn.execute("SELECT pattern, is_exclude, is_regex FROM keywords WHERE user_id=?", (user_id,)).fetchall()
            max_s, max_k = get_limits(self.conn, user_id)
            row = self.conn.execute("SELECT pro_until FROM users WHERE user_id=?", (user_id,)).fetchone()
            pro_str = "Free"
            if row and row["pro_until"] > int(time.time()):
                pro_str = "PRO until " + datetime.fromtimestamp(row["pro_until"], tz=timezone.utc).strftime("%Y-%m-%d UTC")
            s_lines = "\n".join(f"• [{r['kind']}] <code>{html.escape(r['target'])}</code>" for r in srcs) or "None yet (/add)"
            k_lines = ", ".join(
                ("[EX] " if r["is_exclude"] else ("[RX] " if r["is_regex"] else "")) + html.escape(r["pattern"])
                for r in kws
            ) or "None yet (/kw)"
            await self.send_msg(client, chat_id,
                f"📊 <b>Radar Status</b> ({pro_str})\n\n"
                f"<b>Sources ({len(srcs)}/{max_s}):</b>\n{s_lines}\n\n"
                f"<b>Filters ({len(kws)}/{max_k}):</b>\n{k_lines}\n\n"
                f"🎁 Referral link: <code>https://t.me/{self.bot_username}?start=ref_{user_id}</code>"
            )
        elif cmd == "/pro":
            kb = {
                "inline_keyboard": [
                    [{"text": "⭐️ PRO 30 Days — 79 Stars", "callback_data": "buy:pro_30d"}],
                    [{"text": "⭐️ PRO 90 Days — 199 Stars (Save 16%)", "callback_data": "buy:pro_90d"}],
                    [{"text": "👑 PRO Lifetime — 499 Stars", "callback_data": "buy:pro_life"}],
                ]
            }
            if self.crypto_token:
                kb["inline_keyboard"].append([{"text": "💎 Pay with USDT / TON / SOL", "callback_data": "crypto:pro_30d"}])
            await self.send_msg(client, chat_id,
                "🚀 <b>Upgrade to Lead Radar PRO</b>\n\n"
                "• Up to <b>50</b> Telegram channels, subreddits & RSS feeds\n"
                "• Up to <b>30</b> keywords, excludes & <b>Regex filters</b>\n"
                "• <b>60-second</b> fast polling priority\n"
                "• Forward matched alerts straight to your team group/channel\n\n"
                "Choose a plan below (instant activation):",
                reply_markup=kb,
            )
        elif cmd == "/paysupport":
            await self.send_msg(client, chat_id, "💳 <b>Payment Support</b>\nPayments are processed natively via Telegram Stars (XTR). For billing issues or refund requests within 24h of purchase, reply with your transaction ID.")
        elif cmd == "/terms":
            await self.send_msg(client, chat_id, "📜 <b>Terms</b>\nThis bot monitors publicly available feeds and channels on user request. Digital PRO subscriptions activate immediately upon payment.")

    async def handle_callback(self, client: httpx.AsyncClient, cb: dict):
        cb_id = cb["id"]
        data = cb.get("data", "")
        user_id = cb["from"]["id"]
        chat_id = cb["message"]["chat"]["id"]
        await self.tg(client, "answerCallbackQuery", {"callback_query_id": cb_id})

        if data.startswith("buy:"):
            plan_id = data.split(":", 1)[1]
            plan = PLANS.get(plan_id)
            if not plan:
                return
            await self.tg(client, "sendInvoice", {
                "chat_id": chat_id,
                "title": plan["title"],
                "description": plan["desc"],
                "payload": json.dumps({"user_id": user_id, "plan_id": plan_id}),
                "provider_token": "",
                "currency": "XTR",
                "prices": [{"label": plan["title"], "amount": plan["stars"]}],
            })
        elif data.startswith("crypto:"):
            plan_id = data.split(":", 1)[1]
            url = await self.create_cryptopay_invoice(client, user_id, plan_id)
            if url:
                await self.send_msg(client, chat_id, f"💎 Pay via CryptoBot (USDT/TON/USDC/SOL):\n{url}")

    async def poll_telegram(self, client: httpx.AsyncClient):
        me = await self.tg(client, "getMe")
        if me.get("ok"):
            self.bot_username = me["result"].get("username", self.bot_username)
            log.info("Started bot @%s", self.bot_username)
        offset = 0
        while True:
            try:
                resp = await self.tg(client, "getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query", "pre_checkout_query"]})
                for upd in resp.get("result", []):
                    offset = upd["update_id"] + 1
                    if "pre_checkout_query" in upd:
                        pcq = upd["pre_checkout_query"]
                        await self.tg(client, "answerPreCheckoutQuery", {"pre_checkout_query_id": pcq["id"], "ok": True})
                    elif "callback_query" in upd:
                        await self.handle_callback(client, upd["callback_query"])
                    elif "message" in upd:
                        await self.handle_message(client, upd["message"])
            except Exception as e:
                log.warning("poll error: %s", e)
                await asyncio.sleep(3)

    async def monitor_loop(self, client: httpx.AsyncClient):
        cache: dict[tuple[str, str], list[dict]] = {}
        tick = 0
        while True:
            try:
                rows = self.conn.execute("SELECT DISTINCT kind, target FROM sources").fetchall()
                cache.clear()
                for r in rows:
                    kind, target = r["kind"], r["target"]
                    try:
                        posts = await fetch_source_posts(client, kind, target)
                        cache[(kind, target)] = posts
                    except Exception as e:
                        log.debug("fetch %s:%s err %s", kind, target, e)
                    await asyncio.sleep(0.3)

                now = int(time.time())
                users = self.conn.execute("SELECT user_id, pro_until, forward_chat_id FROM users").fetchall()
                for u in users:
                    uid = u["user_id"]
                    user_pro = u["pro_until"] > now
                    # Free users checked every 3rd tick (~3 min), PRO every tick (~60s)
                    if not user_pro and (tick % 3 != 0):
                        continue
                    kws = self.conn.execute("SELECT pattern, is_exclude, is_regex FROM keywords WHERE user_id=?", (uid,)).fetchall()
                    if not kws:
                        continue
                    srcs = self.conn.execute("SELECT id, kind, target, last_seen_id FROM sources WHERE user_id=?", (uid,)).fetchall()
                    for s in srcs:
                        posts = cache.get((s["kind"], s["target"]), [])
                        if not posts:
                            continue
                        first_run = not s["last_seen_id"]
                        if first_run:
                            # Seed latest key so we don't spam historical posts on first add
                            self.conn.execute("UPDATE sources SET last_seen_id=? WHERE id=?", (posts[-1]["key"], s["id"]))
                            for p in posts:
                                self.conn.execute("INSERT OR IGNORE INTO sent_alerts(user_id, post_key, sent_at) VALUES(?,?,?)", (uid, p["key"], now))
                            self.conn.commit()
                            continue
                        for p in posts:
                            seen = self.conn.execute("SELECT 1 FROM sent_alerts WHERE user_id=? AND post_key=?", (uid, p["key"])).fetchone()
                            if seen:
                                continue
                            self.conn.execute("INSERT OR IGNORE INTO sent_alerts(user_id, post_key, sent_at) VALUES(?,?,?)", (uid, p["key"], now))
                            hit = match_keywords(p["text"], kws)
                            if hit:
                                snippet = html.escape(p["text"][:600])
                                alert_txt = (
                                    f"🔔 <b>Match:</b> <code>{html.escape(hit)}</code> in <b>{html.escape(p['source'])}</b>\n\n"
                                    f"{snippet}\n\n"
                                    f"🔗 {html.escape(p['url'])}"
                                )
                                await self.send_msg(client, uid, alert_txt)
                                if user_pro and u["forward_chat_id"]:
                                    await self.send_msg(client, u["forward_chat_id"], alert_txt)
                        self.conn.execute("UPDATE sources SET last_seen_id=? WHERE id=?", (posts[-1]["key"], s["id"]))
                        self.conn.commit()
                tick += 1
            except Exception as e:
                log.warning("monitor error: %s", e)
            await asyncio.sleep(60)


async def main():
    bots = json.load(open(SECRETS_PATH))
    token = bots["ChannelLeadRadarBot"]["token"]
    conn = init_db()
    bot = LeadRadarBot(token, conn)
    async with httpx.AsyncClient(follow_redirects=True) as client:
        await asyncio.gather(bot.poll_telegram(client), bot.monitor_loop(client))


if __name__ == "__main__":
    asyncio.run(main())
