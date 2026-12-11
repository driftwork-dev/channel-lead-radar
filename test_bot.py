import asyncio, tempfile, os
import httpx
from bot import init_db, ensure_user, normalize_source, parse_tg_channel_html, parse_rss_xml, match_keywords, fetch_source_posts

def test_unit():
    assert normalize_source("@durov") == ("tg", "durov")
    assert normalize_source("https://t.me/s/toncoin") == ("tg", "toncoin")
    assert normalize_source("r/forhire") == ("reddit", "forhire")
    assert normalize_source("hn:jobs") == ("hn", "hn:jobs")
    assert normalize_source("https://example.com/feed.xml") == ("rss", "https://example.com/feed.xml")

    sample_html = '''
    <div class="tgme_widget_message" data-post="jobs/42">
      <div class="tgme_widget_message_text">Looking for a Python Telegram bot developer $200<br>DM now</div>
    </div>
    '''
    posts = parse_tg_channel_html(sample_html, "jobs")
    assert len(posts) == 1 and posts[0]["url"] == "https://t.me/jobs/42"

    conn = init_db(":memory:")
    ensure_user(conn, 1001, "alice")
    conn.execute("INSERT INTO keywords(user_id, pattern, is_exclude, is_regex, created_at) VALUES(1001, 'telegram bot', 0, 0, 1)")
    conn.execute("INSERT INTO keywords(user_id, pattern, is_exclude, is_regex, created_at) VALUES(1001, 'unpaid', 1, 0, 1)")
    kws = conn.execute("SELECT * FROM keywords WHERE user_id=1001").fetchall()
    assert match_keywords(posts[0]["text"], kws) == "telegram bot"
    assert match_keywords("unpaid telegram bot", kws) is None
    print("Unit tests passed!")

async def test_live():
    async with httpx.AsyncClient(follow_redirects=True) as client:
        p1 = await fetch_source_posts(client, "tg", "durov")
        p2 = await fetch_source_posts(client, "hn", "hn:jobs")
        print(f"Live fetch: @durov posts={len(p1)}, hn:jobs={len(p2)}")
        assert len(p1) > 0 and len(p2) > 0

test_unit()
asyncio.run(test_live())
