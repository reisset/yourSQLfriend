#!/usr/bin/env python3
"""Build the deterministic forensic-artifact SQLite fixtures for the accuracy eval.

    python evals/build_fixtures.py            # writes evals/fixtures/*.db
    python evals/build_fixtures.py --out DIR

Stdlib only. Every database is generated from a fixed random.Random(seed), so two
runs produce identical data. Schemas imitate the real artifacts (table names,
column names, declared types, native timestamp encodings, junk/empty tables).

Data rule: every event timestamp falls between 2025-06-01 and 2026-11-30 and only
between 08:00 and 16:00 UTC, so a calendar-day question has the same answer in
any timezone from UTC-8 to UTC+8.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import random
import sqlite3
from pathlib import Path

UTC = dt.UTC
WINDOW_START = dt.date(2025, 6, 1)
WINDOW_END = dt.date(2026, 11, 30)
NDAYS = (WINDOW_END - WINDOW_START).days + 1
DAY_START_H, DAY_END_H = 8, 16


# ---------------------------------------------------------------- time helpers
def D(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def day_epoch(d: dt.date) -> int:
    return int(dt.datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp())


def rand_day(rng, exclude=frozenset()):
    while True:
        d = WINDOW_START + dt.timedelta(days=rng.randrange(NDAYS))
        if d not in exclude:
            return d


def rand_ts(rng, day=None, exclude=frozenset()) -> int:
    """Unix seconds on `day` (or a random window day) between 08:00 and 15:59:59 UTC."""
    if day is None:
        day = rand_day(rng, exclude)
    elif isinstance(day, str):
        day = D(day)
    return day_epoch(day) + rng.randrange(DAY_START_H * 3600, DAY_END_H * 3600)


def rand_ts_between(rng, start: str, end: str) -> int:
    a, b = D(start), D(end)
    return rand_ts(rng, a + dt.timedelta(days=rng.randrange((b - a).days + 1)))


def later(ts: int, rng, lo: int, hi: int) -> int:
    """ts + random delay, clamped so it never leaves the 08:00-16:00 UTC band of its day."""
    cap = ts - ts % 86400 + DAY_END_H * 3600 - 1
    return min(ts + rng.randint(lo, hi), cap)


def webkit(ts, rng=None):  # Chrome: microseconds since 1601-01-01
    return (ts + 11644473600) * 1_000_000 + (rng.randrange(1_000_000) if rng else 0)


def cocoa_ns(ts, rng=None):  # iOS Messages: nanoseconds since 2001-01-01
    return (ts - 978307200) * 1_000_000_000 + (rng.randrange(1_000_000_000) if rng else 0)


def cocoa_s(ts):  # iOS attachment.created_date: seconds since 2001-01-01
    return ts - 978307200


def unix_ms(ts, rng=None):  # WhatsApp
    return ts * 1000 + (rng.randrange(1000) if rng else 0)


def filetime(ts, rng=None):  # Windows: 100-ns intervals since 1601-01-01
    return (ts + 11644473600) * 10_000_000 + (rng.randrange(10_000_000) if rng else 0)


def ymd(ts):
    return dt.datetime.fromtimestamp(ts, UTC).strftime("%Y%m%d")


# --------------------------------------------------------------- misc helpers
def uuid_upper(rng):
    h = f"{rng.getrandbits(128):032X}"
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def hexs(rng, n, upper=False):
    s = "".join(rng.choice("0123456789abcdef") for _ in range(n))
    return s.upper() if upper else s


def insert(cur, table, row: dict):
    cols = ", ".join(f'"{k}"' for k in row)
    marks = ",".join("?" * len(row))
    cur.execute(f'INSERT INTO "{table}" ({cols}) VALUES ({marks})', list(row.values()))


def fresh_db(path: Path) -> sqlite3.Connection:
    if path.exists():
        path.unlink()
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=DELETE")
    return con


PHRASES = [
    "ok", "Ok sounds good", "on my way", "running 10 min late", "did you see this?",
    "lol", "haha yes", "can you call me when you get a sec", "Thanks!", "thank you so much",
    "where are you?", "I'll be there at 3", "what time works for you", "nope", "yep",
    "Got it", "let me check and get back to you", "sure thing", "no worries",
    "did the package arrive?", "I left it at the front desk", "see you tomorrow",
    "call me", "Can't talk right now, in a meeting", "sounds like a plan", "😂😂",
    "👍", "what's the address again?", "Happy birthday!! 🎉", "miss you",
    "Don't forget to bring the keys", "picking up groceries, need anything?",
    "how did it go?", "That's wild", "I'm outside", "Traffic is terrible today",
    "send me the pics when you can", "Meeting moved to Thursday", "ok I'll handle it",
    "are we still on for tonight?", "Just landed ✈️", "good night", "Morning!",
    "I'll transfer the money tonight", "check your email", "who is this?",
    "can we talk later", "the code is 4471", "delete this after you read it",
    "I paid the deposit", "they changed the lock", "did you tell anyone?",
    "the car is in the garage", "I need the rest by Friday", "forget about it",
    "it's done", "Leaving now", "be there in 5", "what did he say?", "no idea",
]


# ============================================================ 1. Chrome History
CHROME_DDL = r"""
CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR);
CREATE TABLE urls(id INTEGER PRIMARY KEY AUTOINCREMENT,url LONGVARCHAR,title LONGVARCHAR,visit_count INTEGER DEFAULT 0 NOT NULL,typed_count INTEGER DEFAULT 0 NOT NULL,last_visit_time INTEGER NOT NULL,hidden INTEGER DEFAULT 0 NOT NULL);
CREATE TABLE visits(id INTEGER PRIMARY KEY AUTOINCREMENT,url INTEGER NOT NULL,visit_time INTEGER NOT NULL,from_visit INTEGER,external_referrer_url TEXT,transition INTEGER DEFAULT 0 NOT NULL,segment_id INTEGER,visit_duration INTEGER DEFAULT 0 NOT NULL,incremented_omnibox_typed_score BOOLEAN DEFAULT FALSE NOT NULL,opener_visit INTEGER,originator_cache_guid TEXT,originator_visit_id INTEGER,originator_from_visit INTEGER,originator_opener_visit INTEGER,is_known_to_sync BOOLEAN DEFAULT FALSE NOT NULL,consider_for_ntp_most_visited BOOLEAN DEFAULT FALSE NOT NULL,visited_link_id INTEGER DEFAULT 0 NOT NULL,app_id TEXT);
CREATE TABLE visit_source(id INTEGER PRIMARY KEY,source INTEGER NOT NULL);
CREATE TABLE keyword_search_terms (keyword_id INTEGER NOT NULL,url_id INTEGER NOT NULL,term LONGVARCHAR NOT NULL,normalized_term LONGVARCHAR NOT NULL);
CREATE TABLE downloads (id INTEGER PRIMARY KEY,guid VARCHAR NOT NULL,current_path LONGVARCHAR NOT NULL,target_path LONGVARCHAR NOT NULL,start_time INTEGER NOT NULL,received_bytes INTEGER NOT NULL,total_bytes INTEGER NOT NULL,state INTEGER NOT NULL,danger_type INTEGER NOT NULL,interrupt_reason INTEGER NOT NULL,hash BLOB NOT NULL,end_time INTEGER NOT NULL,opened INTEGER NOT NULL,last_access_time INTEGER NOT NULL,transient INTEGER NOT NULL,referrer VARCHAR NOT NULL,site_url VARCHAR NOT NULL,embedder_download_data VARCHAR NOT NULL,tab_url VARCHAR NOT NULL,tab_referrer_url VARCHAR NOT NULL,http_method VARCHAR NOT NULL,by_ext_id VARCHAR NOT NULL,by_ext_name VARCHAR NOT NULL,by_web_app_id VARCHAR NOT NULL,etag VARCHAR NOT NULL,last_modified VARCHAR NOT NULL,mime_type VARCHAR(255) NOT NULL,original_mime_type VARCHAR(255) NOT NULL);
CREATE TABLE downloads_url_chains (id INTEGER NOT NULL,chain_index INTEGER NOT NULL,url LONGVARCHAR NOT NULL, PRIMARY KEY (id, chain_index) );
CREATE TABLE downloads_slices (download_id INTEGER NOT NULL,offset INTEGER NOT NULL,received_bytes INTEGER NOT NULL,finished INTEGER NOT NULL DEFAULT 0,PRIMARY KEY (download_id, offset) );
CREATE TABLE segments (id INTEGER PRIMARY KEY,name VARCHAR,url_id INTEGER NON NULL);
CREATE TABLE segment_usage (id INTEGER PRIMARY KEY,segment_id INTEGER NOT NULL,time_slot INTEGER NOT NULL,visit_count INTEGER DEFAULT 0 NOT NULL);
CREATE TABLE typed_url_sync_metadata (storage_key INTEGER PRIMARY KEY NOT NULL,value BLOB);
CREATE TABLE content_annotations (visit_id INTEGER PRIMARY KEY,visibility_score NUMERIC,floc_protected_score NUMERIC,categories VARCHAR,page_topics_model_version INTEGER,annotation_flags INTEGER NOT NULL,entities VARCHAR,related_searches VARCHAR,search_normalized_url VARCHAR,search_terms LONGVARCHAR,alternative_title VARCHAR,page_language VARCHAR,password_state INTEGER DEFAULT 0 NOT NULL,has_url_keyed_image BOOLEAN DEFAULT FALSE NOT NULL);
CREATE TABLE context_annotations(visit_id INTEGER PRIMARY KEY,context_annotation_flags INTEGER NOT NULL,duration_since_last_visit INTEGER,page_end_reason INTEGER,total_foreground_duration INTEGER,browser_type INTEGER DEFAULT 0 NOT NULL,window_id INTEGER DEFAULT -1 NOT NULL,tab_id INTEGER DEFAULT -1 NOT NULL,task_id INTEGER DEFAULT -1 NOT NULL,root_task_id INTEGER DEFAULT -1 NOT NULL,parent_task_id INTEGER DEFAULT -1 NOT NULL,response_code INTEGER DEFAULT 0 NOT NULL);
CREATE TABLE clusters(cluster_id INTEGER PRIMARY KEY AUTOINCREMENT,should_show_on_prominent_ui_surfaces BOOLEAN NOT NULL,label VARCHAR NOT NULL,raw_label VARCHAR NOT NULL,triggerability_calculated BOOLEAN NOT NULL,originator_cache_guid TEXT NOT NULL,originator_cluster_id INTEGER NOT NULL);
CREATE TABLE clusters_and_visits(cluster_id INTEGER NOT NULL,visit_id INTEGER NOT NULL,score NUMERIC DEFAULT 0 NOT NULL,engagement_score NUMERIC DEFAULT 0 NOT NULL,url_for_deduping LONGVARCHAR NOT NULL,normalized_url LONGVARCHAR NOT NULL,url_for_display LONGVARCHAR NOT NULL,interaction_state INTEGER DEFAULT 0 NOT NULL,PRIMARY KEY(cluster_id,visit_id))WITHOUT ROWID;
CREATE TABLE cluster_keywords(cluster_id INTEGER NOT NULL,keyword VARCHAR NOT NULL,type INTEGER NOT NULL,score NUMERIC NOT NULL,collections VARCHAR NOT NULL);
CREATE TABLE cluster_visit_duplicates(visit_id INTEGER NOT NULL,duplicate_visit_id INTEGER NOT NULL,PRIMARY KEY(visit_id,duplicate_visit_id))WITHOUT ROWID;
CREATE TABLE visited_links(id INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL,link_url_id INTEGER NOT NULL,top_level_url LONGVARCHAR NOT NULL,frame_url LONGVARCHAR NOT NULL,visit_count INTEGER DEFAULT 0 NOT NULL);
CREATE TABLE history_sync_metadata (storage_key INTEGER PRIMARY KEY NOT NULL,value BLOB);
CREATE INDEX visits_url_index ON visits (url);
CREATE INDEX visits_from_index ON visits (from_visit);
CREATE INDEX visits_time_index ON visits (visit_time);
CREATE INDEX visits_originator_id_index ON visits (originator_visit_id);
CREATE INDEX urls_url_index ON urls (url);
CREATE INDEX keyword_search_terms_index1 ON keyword_search_terms (keyword_id, normalized_term);
CREATE INDEX keyword_search_terms_index2 ON keyword_search_terms (url_id);
CREATE INDEX keyword_search_terms_index3 ON keyword_search_terms (term);
CREATE INDEX segments_name ON segments(name);
CREATE INDEX segments_url_id ON segments(url_id);
CREATE INDEX segment_usage_time_slot_segment_id ON segment_usage(time_slot, segment_id);
CREATE INDEX segments_usage_seg_id ON segment_usage(segment_id);
CREATE INDEX clusters_for_visit ON clusters_and_visits(visit_id);
CREATE INDEX cluster_keywords_cluster_id_index ON cluster_keywords(cluster_id);
CREATE UNIQUE INDEX visited_links_index ON visited_links (link_url_id, top_level_url, frame_url);
"""

CHROME_SITES = [
    ("www.amazon.com", "Amazon.com"), ("en.wikipedia.org", "Wikipedia"),
    ("stackoverflow.com", "Stack Overflow"), ("www.nytimes.com", "The New York Times"),
    ("www.bbc.com", "BBC News"), ("www.linkedin.com", "LinkedIn"), ("www.facebook.com", "Facebook"),
    ("x.com", "X"), ("www.instagram.com", "Instagram"), ("www.ebay.com", "eBay"),
    ("www.zillow.com", "Zillow"), ("weather.com", "The Weather Channel"), ("www.espn.com", "ESPN"),
    ("www.imdb.com", "IMDb"), ("docs.google.com", "Google Docs"), ("drive.google.com", "Google Drive"),
    ("www.paypal.com", "PayPal"), ("secure.chase.com", "Chase Online"), ("www.craigslist.org", "craigslist"),
    ("www.walmart.com", "Walmart.com"), ("www.target.com", "Target"), ("www.homedepot.com", "The Home Depot"),
    ("www.cnn.com", "CNN"), ("news.ycombinator.com", "Hacker News"), ("www.etsy.com", "Etsy"),
    ("www.booking.com", "Booking.com"), ("www.airbnb.com", "Airbnb"), ("www.uber.com", "Uber"),
    ("www.netflix.com", "Netflix"), ("open.spotify.com", "Spotify"), ("www.coinbase.com", "Coinbase"),
    ("www.indeed.com", "Indeed"), ("www.fedex.com", "FedEx"), ("www.ups.com", "UPS"),
    ("www.usps.com", "USPS.com"), ("www.reuters.com", "Reuters"), ("medium.com", "Medium"),
    ("www.quora.com", "Quora"), ("www.wikihow.com", "wikiHow"), ("www.bestbuy.com", "Best Buy"),
    ("www.kayak.com", "KAYAK"), ("www.yelp.com", "Yelp"), ("www.dropbox.com", "Dropbox"),
]
WORDS = ["account", "settings", "orders", "news", "world", "tech", "deals", "help", "profile",
         "search", "review", "travel", "listing", "item", "watch", "story", "guide", "jobs",
         "photos", "video", "cart", "checkout", "tracking", "rentals", "music", "playlist",
         "budget", "privacy", "security", "login", "inbox", "files", "share", "comments"]

SEARCH_TERMS = [
    "weather tomorrow", "cheap flights to denver", "how to wipe iPhone remotely",
    "iphone factory reset without passcode", "turn off find my iPhone", "port of newark hours",
    "best vpn 2026", "how long do texts stay on icloud", "container tracking msc",
    "faraday bag", "how to clear chrome history permanently", "pizza near me",
    "lawyer consultation free", "bitcoin price", "burner phone walmart", "storage unit rental",
    "how to change car title", "dmv appointment", "nba scores", "taylor swift tickets",
    "1099 form deadline", "wire transfer limit chase", "cash app limits", "what is a shell company",
    "ups store hours", "rent truck one way", "ssd secure erase", "best password manager",
    "signal vs telegram", "how to recover deleted texts", "zip code lookup", "mortgage rates",
    "flights newark to miami", "airbnb cancellation policy", "used car prices", "gym near me",
    "how to make sourdough", "dentist open saturday", "tax extension 2026", "movie times",
]
IPHONE_SEARCH_VISITS = {"how to wipe iPhone remotely": 3, "iphone factory reset without passcode": 2,
                        "turn off find my iPhone": 1}

# Chrome page-transition constants (ui/base/page_transition_types.h)
T_LINK, T_TYPED, T_AUTO_BOOKMARK, T_AUTO_SUBFRAME, T_GENERATED, T_AUTO_TOPLEVEL, T_FORM_SUBMIT, T_RELOAD = 0, 1, 2, 3, 5, 6, 7, 8
Q_FORWARD_BACK, Q_FROM_ADDRESS_BAR = 0x01000000, 0x02000000
Q_CHAIN_START, Q_CHAIN_END, Q_SERVER_REDIRECT = 0x10000000, 0x20000000, 0x80000000


def signed32(v):
    return v - (1 << 32) if v & 0x80000000 else v


def build_chrome(path: Path):
    rng = random.Random(1001)
    con = fresh_db(path)
    cur = con.cursor()
    cur.executescript(CHROME_DDL)
    for k, v in [("mmap_status", "-1"), ("version", "70"), ("last_compatible_version", "16"),
                 ("early_expiration_threshold", str(webkit(day_epoch(WINDOW_START) + 9 * 3600)))]:
        insert(cur, "meta", {"key": k, "value": v})

    PLANT_DAY = D("2026-03-14")
    excl = frozenset({PLANT_DAY})
    urls = {}  # url -> dict(title, visits=[(ts, core, qual)], hidden)

    def add_url(u, title, hidden=0):
        if u not in urls:
            urls[u] = {"title": title, "visits": [], "hidden": hidden}
        return urls[u]

    def rand_visit(entry, n, core=None, day=None):
        for _ in range(n):
            c = core
            if c is None:
                c = rng.choices([T_LINK, T_TYPED, T_AUTO_BOOKMARK, T_AUTO_SUBFRAME, T_GENERATED,
                                 T_AUTO_TOPLEVEL, T_FORM_SUBMIT, T_RELOAD],
                                [62, 9, 4, 2, 6, 2, 5, 10])[0]
            entry["visits"].append((rand_ts(rng, day, excl), c))

    # top-5 most visited (distinct counts)
    top = [("https://mail.google.com/mail/u/0/#inbox", "Inbox (3) - jdoe.private@gmail.com - Gmail", 182),
           ("https://www.youtube.com/", "YouTube", 151), ("https://www.reddit.com/", "Reddit - Dive into anything", 118),
           ("https://chatgpt.com/", "ChatGPT", 97), ("https://github.com/", "GitHub", 79)]
    for u, t, n in top:
        e = add_url(u, t)
        for _ in range(n):
            e["visits"].append((rand_ts(rng, exclude=excl), rng.choices([T_TYPED, T_LINK, T_AUTO_BOOKMARK, T_RELOAD], [5, 3, 2, 1])[0]))
    # ProtonMail (stored as proton.me)
    for u, t, n in [("https://account.proton.me/login", "Proton Account: Sign-in", 5),
                    ("https://mail.proton.me/u/0/inbox", "Inbox | jd0e_secure | Proton Mail", 7),
                    ("https://mail.proton.me/u/0/sent", "Sent | jd0e_secure | Proton Mail", 3)]:
        rand_visit(add_url(u, t), n)
    # mega.nz visited, but nothing downloaded from it
    rand_visit(add_url("https://mega.nz/", "MEGA"), 2)
    rand_visit(add_url("https://mega.nz/file/Xk3aQZbT#n2V9cQ7m", "File folder on MEGA"), 1)
    # search terms
    term_url = {}
    for term in SEARCH_TERMS:
        u = "https://www.google.com/search?q=" + term.replace(" ", "+") + "&sourceid=chrome&ie=UTF-8"
        e = add_url(u, f"{term} - Google Search")
        term_url[term] = u
        n = IPHONE_SEARCH_VISITS.get(term, rng.randint(1, 3))
        rand_visit(e, n, core=T_GENERATED)
    # planted day 2026-03-14 (no other visits happen that day)
    for u, t, core, hh in [
        ("https://www.dhl.com/us-en/home/tracking.html?tracking-id=4471203398&submit=1", "Track & Trace | DHL", T_LINK, 9),
        ("https://www.dhl.com/us-en/home/tracking.html?tracking-id=4471203398&submit=1", "Track & Trace | DHL", T_RELOAD, 9),
        ("https://www.bestbuy.com/site/apple-iphone-16-pro-128gb/6443314.p", "Apple iPhone 16 Pro 128GB - Best Buy", T_LINK, 10),
        ("https://en.wikipedia.org/wiki/Faraday_cage", "Faraday cage - Wikipedia", T_LINK, 11),
        ("https://en.wikipedia.org/wiki/Faraday_cage", "Faraday cage - Wikipedia", T_LINK, 13),
        ("https://www.google.com/maps/place/Port+Newark+Container+Terminal", "Port Newark Container Terminal - Google Maps", T_TYPED, 14),
        ("https://www.reddit.com/r/legaladvice/comments/1b9x2k/", "Is my employer allowed to read my texts? : r/legaladvice", T_LINK, 15),
    ]:
        e = add_url(u, t)
        e["visits"].append((day_epoch(PLANT_DAY) + hh * 3600 + rng.randrange(3000), core))
    # bulk random urls
    while len(urls) < 785:
        host, site = rng.choice(CHROME_SITES)
        w1, w2 = rng.choice(WORDS), rng.choice(WORDS)
        u = f"https://{host}/{w1}/{w2}-{rng.randrange(10, 99999)}"
        if rng.random() < 0.3:
            u += f"?ref={rng.choice(WORDS)}"
        e = add_url(u, f"{w2.title()} {w1} | {site}")
        rand_visit(e, min(40, 1 + int(rng.expovariate(1 / 4.6))))
    # never-visited / hidden urls (visit_count 0, last_visit_time 0)
    while len(urls) < 800:
        host, site = rng.choice(CHROME_SITES)
        add_url(f"https://{host}/embed/{hexs(rng, 10)}", "", hidden=1)

    # url ids in first-visit order, unvisited last
    def first_ts(item):
        v = item[1]["visits"]
        return min(x[0] for x in v) if v else 1 << 62
    ordered = sorted(urls.items(), key=first_ts)
    url_id = {u: i + 1 for i, (u, _) in enumerate(ordered)}

    all_visits = []
    for u, e in ordered:
        for ts, core in e["visits"]:
            all_visits.append((ts, url_id[u], core))
    all_visits.sort()
    url_stats = {}
    seg_for_host = {}
    vid_rows = []
    for i, (ts, uid, core) in enumerate(all_visits, start=1):
        if core == T_TYPED:
            qual = Q_CHAIN_START | Q_CHAIN_END | (Q_FROM_ADDRESS_BAR if rng.random() < 0.8 else 0)
        elif core == T_GENERATED:
            qual = Q_CHAIN_START | Q_CHAIN_END | Q_FROM_ADDRESS_BAR
        elif core == T_LINK and rng.random() < 0.05:
            qual = Q_SERVER_REDIRECT | Q_CHAIN_END  # stored sign-extended (negative)
        elif core == T_LINK and rng.random() < 0.06:
            qual = Q_CHAIN_START | Q_CHAIN_END | Q_FORWARD_BACK
        else:
            qual = Q_CHAIN_START | Q_CHAIN_END
        transition = signed32(qual | core)
        from_visit = i - rng.randint(1, 3) if core == T_LINK and i > 3 and rng.random() < 0.6 else 0
        wk = webkit(ts, rng)
        st = url_stats.setdefault(uid, [0, 0, 0])
        st[0] += 1
        st[1] += core == T_TYPED
        st[2] = max(st[2], wk)
        vid_rows.append((i, uid, wk, from_visit, transition))
    for i, uid, wk, fv, tr in vid_rows:
        insert(cur, "visits", {"id": i, "url": uid, "visit_time": wk, "from_visit": fv, "external_referrer_url": "",
                               "transition": tr, "segment_id": 0, "visit_duration": rng.randrange(0, 900_000_000),
                               "incremented_omnibox_typed_score": int(tr & 0xFF == T_TYPED), "opener_visit": 0,
                               "originator_cache_guid": "", "originator_visit_id": 0, "originator_from_visit": 0,
                               "originator_opener_visit": 0, "is_known_to_sync": 1,
                               "consider_for_ntp_most_visited": int(rng.random() < 0.3), "visited_link_id": 0, "app_id": None})
    for u, e in ordered:
        uid = url_id[u]
        vc, tc, lv = url_stats.get(uid, [0, 0, 0])
        insert(cur, "urls", {"id": uid, "url": u, "title": e["title"], "visit_count": vc, "typed_count": tc,
                             "last_visit_time": lv, "hidden": e["hidden"]})

    # keyword_search_terms (keyword_id 2 = Google in Web Data)
    for term, u in term_url.items():
        insert(cur, "keyword_search_terms", {"keyword_id": 2, "url_id": url_id[u], "term": term, "normalized_term": term.lower()})

    # segments + segment_usage
    for sid, (u, _, _) in enumerate(top, start=1):
        host = u.split("/")[2]
        seg_for_host[host] = sid
        insert(cur, "segments", {"id": sid, "name": f"http://{host.removeprefix('www.')}/", "url_id": url_id[u]})
    for k in range(1, 400):
        d = rand_day(rng)
        insert(cur, "segment_usage", {"id": k, "segment_id": rng.randint(1, len(top)),
                                      "time_slot": webkit(day_epoch(d)), "visit_count": rng.randint(1, 9)})
    cur.execute("UPDATE visits SET segment_id = (SELECT s.id FROM segments s WHERE s.url_id = visits.url) "
                "WHERE url IN (SELECT url_id FROM segments)")
    # visit_source: some visits synced from another device (source 0 = SYNCED)
    for vid in sorted(rng.sample(range(1, len(vid_rows) + 1), 140)):
        if all_visits[vid - 1][0] // 86400 != day_epoch(PLANT_DAY) // 86400:
            insert(cur, "visit_source", {"id": vid, "source": 0})
    # context / content annotations
    for vid, *_ in vid_rows:
        if rng.random() < 0.55:
            insert(cur, "context_annotations", {"visit_id": vid, "context_annotation_flags": rng.choice([0, 1, 4, 5]),
                                                "duration_since_last_visit": rng.choice([-1, rng.randrange(10**6, 10**11)]),
                                                "page_end_reason": rng.choice([0, 1, 3, 5, 8]),
                                                "total_foreground_duration": rng.randrange(0, 600_000_000), "browser_type": 1,
                                                "window_id": rng.choice([1, 1, 2, 4]), "tab_id": rng.randrange(100, 2000),
                                                "task_id": -1, "root_task_id": -1, "parent_task_id": -1,
                                                "response_code": rng.choice([200, 200, 200, 304, 404])})
        if rng.random() < 0.2:
            insert(cur, "content_annotations", {"visit_id": vid, "visibility_score": -1, "floc_protected_score": -1,
                                                "categories": "", "page_topics_model_version": -1,
                                                "annotation_flags": rng.choice([0, 16, 32]), "entities": "", "related_searches": "",
                                                "search_normalized_url": "", "search_terms": "", "alternative_title": "",
                                                "page_language": "en", "password_state": 0, "has_url_keyed_image": 0})
    # clusters
    labels = ["Shipping & tracking", "iPhone", "Travel to Miami", "Banking", "Legal advice",
              "Music", "Home rentals", "News", "Shopping", "Recipes"]
    for cid, lab in enumerate(labels, start=1):
        insert(cur, "clusters", {"cluster_id": cid, "should_show_on_prominent_ui_surfaces": 1, "label": lab,
                                 "raw_label": lab, "triggerability_calculated": 1, "originator_cache_guid": "",
                                 "originator_cluster_id": 0})
        for vid in sorted(rng.sample(range(1, len(vid_rows) + 1), 6)):
            u = ordered[vid_rows[vid - 1][1] - 1][0]
            insert(cur, "clusters_and_visits", {"cluster_id": cid, "visit_id": vid, "score": round(rng.random(), 3),
                                                "engagement_score": round(rng.random() * 10, 2), "url_for_deduping": u,
                                                "normalized_url": u, "url_for_display": u.split("//")[1][:60],
                                                "interaction_state": 0})
        for kw in lab.lower().split()[:2]:
            insert(cur, "cluster_keywords", {"cluster_id": cid, "keyword": kw, "type": 3, "score": 100, "collections": ""})
    # visited_links
    for k, (u, e) in enumerate(ordered[:300], start=1):
        top_level = "https://" + u.split("/")[2] + "/"
        insert(cur, "visited_links", {"id": k, "link_url_id": url_id[u], "top_level_url": top_level,
                                      "frame_url": top_level, "visit_count": max(1, len(e["visits"]))})

    # downloads
    files = [("setup_vlc-3.0.21-win64.exe", "application/x-msdownload"), ("resume_final.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
             ("IMG_2041.jpg", "image/jpeg"), ("tax_return_2025.pdf", "application/pdf"), ("ccsetup624.exe", "application/x-msdownload"),
             ("tor-browser-windows-x86_64-portable-14.0.exe", "application/x-msdownload"), ("statement_Oct.pdf", "application/pdf"),
             ("lease_agreement.pdf", "application/pdf"), ("shipping_manifest_4471.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
             ("BleachBit-4.6.2-setup.exe", "application/x-msdownload"), ("photos_backup.zip", "application/zip"),
             ("boarding_pass.pdf", "application/pdf"), ("Invoice_INV-10234.pdf", "application/pdf"), ("ChromeSetup.exe", "application/x-msdownload"),
             ("bank_export.csv", "text/csv"), ("Zoom_cm_fo42mnktZ9.exe", "application/x-msdownload"), ("receipt_88213.pdf", "application/pdf"),
             ("map_route.kml", "application/vnd.google-earth.kml+xml"), ("wallpaper_4k.png", "image/png"), ("contract_v3.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")]
    dl_hosts = ["https://download.videolan.org", "https://dl.dropboxusercontent.com", "https://drive.usercontent.google.com",
                "https://www.torproject.org/dist", "https://download.ccleaner.com", "https://files.slack.com",
                "https://cdn.discordapp.com/attachments", "https://download.bleachbit.org", "https://zoom.us/client"]
    dls = []
    for _ in range(59):
        name, mime = rng.choice(files)
        if rng.random() < 0.4:
            stem, ext = name.rsplit(".", 1)
            name = f"{stem} ({rng.randint(1, 3)}).{ext}"
        dls.append((rand_ts(rng, exclude=excl), name, mime, None))
    dls.append((rand_ts(rng, "2026-04-17"), "invoice_2026_0417.pdf", "application/pdf", "planted"))
    dls.sort()
    states = [1] * 60
    for idx in rng.sample(range(60), 12):
        states[idx] = 2 if idx % 2 == 0 or idx < 14 else 4
    for i, (ts, name, mime, tag) in enumerate(dls, start=1):
        state = 1 if tag else states[i - 1]
        total = rng.randrange(40_000, 180_000_000)
        recv = total if state == 1 else rng.randrange(0, total)
        target = "C:\\Users\\jdoe\\Downloads\\" + name
        danger = 0
        if name.endswith(".exe"):
            danger = rng.choice([0, 1, 6])
        if tag:
            danger = 0
        end = webkit(later(ts, rng, 1, 300), rng)
        opened = int(state == 1 and rng.random() < 0.6)
        host = rng.choice(dl_hosts) if not tag else "https://mail-attachment.googleusercontent.com/attachment/u/0"
        src = f"{host}/{hexs(rng, 12)}/{name.replace(' ', '%20')}"
        tab = "https://mail.google.com/mail/u/0/#inbox/FMfcgzQ" + hexs(rng, 20) if tag else f"{host}/"
        insert(cur, "downloads", {
            "id": i, "guid": uuid_upper(rng), "current_path": target if state == 1 else (target + ".crdownload" if state == 4 else ""),
            "target_path": target, "start_time": webkit(ts, rng), "received_bytes": recv, "total_bytes": total,
            "state": state, "danger_type": danger, "interrupt_reason": {1: 0, 2: 40, 4: rng.choice([2, 20, 21])}[state],
            "hash": hashlib.sha256(f"{i}{name}".encode()).digest() if state == 1 else b"", "end_time": end,
            "opened": opened, "last_access_time": webkit(later(ts, rng, 300, 4000), rng) if opened else 0, "transient": 0,
            "referrer": tab, "site_url": "", "embedder_download_data": "", "tab_url": tab, "tab_referrer_url": "",
            "http_method": "", "by_ext_id": "", "by_ext_name": "", "by_web_app_id": "", "etag": f'"{hexs(rng, 16)}"' if rng.random() < .5 else "",
            "last_modified": "", "mime_type": mime, "original_mime_type": mime})
        chain = [src] if rng.random() < 0.6 else [f"{host}/redirect?id={hexs(rng, 8)}", src]
        for ci, cu in enumerate(chain):
            insert(cur, "downloads_url_chains", {"id": i, "chain_index": ci, "url": cu})
        if state == 4:
            insert(cur, "downloads_slices", {"download_id": i, "offset": 0, "received_bytes": recv, "finished": 0})
    con.commit()
    con.close()


# ============================================================== 2. iOS sms.db
SMS_DDL = r"""
CREATE TABLE _SqliteDatabaseProperties (key TEXT, value TEXT, UNIQUE(key));
CREATE TABLE deleted_messages (ROWID INTEGER PRIMARY KEY AUTOINCREMENT UNIQUE, guid TEXT NOT NULL);
CREATE TABLE chat_handle_join (chat_id INTEGER REFERENCES chat (ROWID) ON DELETE CASCADE, handle_id INTEGER REFERENCES handle (ROWID) ON DELETE CASCADE, UNIQUE(chat_id, handle_id));
CREATE TABLE sync_deleted_messages (ROWID INTEGER PRIMARY KEY AUTOINCREMENT UNIQUE, guid TEXT NOT NULL, recordID TEXT );
CREATE TABLE message_processing_task (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT NOT NULL, task_flags INTEGER NOT NULL, reasons INTEGER NOT NULL DEFAULT 0, CONSTRAINT message_processing_task_unique UNIQUE(guid, task_flags));
CREATE TABLE handle (ROWID INTEGER PRIMARY KEY AUTOINCREMENT UNIQUE, id TEXT NOT NULL, country TEXT, service TEXT NOT NULL, uncanonicalized_id TEXT, person_centric_id TEXT, UNIQUE (id, service) );
CREATE TABLE sync_deleted_chats (ROWID INTEGER PRIMARY KEY AUTOINCREMENT UNIQUE, guid TEXT NOT NULL, recordID TEXT,timestamp INTEGER);
CREATE TABLE message_attachment_join (message_id INTEGER REFERENCES message (ROWID) ON DELETE CASCADE, attachment_id INTEGER REFERENCES attachment (ROWID) ON DELETE CASCADE, UNIQUE(message_id, attachment_id));
CREATE TABLE sync_deleted_attachments (ROWID INTEGER PRIMARY KEY AUTOINCREMENT UNIQUE, guid TEXT NOT NULL, recordID TEXT );
CREATE TABLE kvtable (ROWID INTEGER PRIMARY KEY AUTOINCREMENT UNIQUE, key TEXT UNIQUE NOT NULL, value BLOB NOT NULL);
CREATE TABLE chat_message_join (chat_id INTEGER REFERENCES chat (ROWID) ON DELETE CASCADE, message_id INTEGER REFERENCES message (ROWID) ON DELETE CASCADE, message_date INTEGER DEFAULT 0, PRIMARY KEY (chat_id, message_id));
CREATE TABLE message (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, text TEXT, replace INTEGER DEFAULT 0, service_center TEXT, handle_id INTEGER DEFAULT 0, subject TEXT, country TEXT, attributedBody BLOB, version INTEGER DEFAULT 0, type INTEGER DEFAULT 0, service TEXT, account TEXT, account_guid TEXT, error INTEGER DEFAULT 0, date INTEGER, date_read INTEGER, date_delivered INTEGER, is_delivered INTEGER DEFAULT 0, is_finished INTEGER DEFAULT 0, is_emote INTEGER DEFAULT 0, is_from_me INTEGER DEFAULT 0, is_empty INTEGER DEFAULT 0, is_delayed INTEGER DEFAULT 0, is_auto_reply INTEGER DEFAULT 0, is_prepared INTEGER DEFAULT 0, is_read INTEGER DEFAULT 0, is_system_message INTEGER DEFAULT 0, is_sent INTEGER DEFAULT 0, has_dd_results INTEGER DEFAULT 0, is_service_message INTEGER DEFAULT 0, is_forward INTEGER DEFAULT 0, was_downgraded INTEGER DEFAULT 0, is_archive INTEGER DEFAULT 0, cache_has_attachments INTEGER DEFAULT 0, cache_roomnames TEXT, was_data_detected INTEGER DEFAULT 0, was_deduplicated INTEGER DEFAULT 0, is_audio_message INTEGER DEFAULT 0, is_played INTEGER DEFAULT 0, date_played INTEGER, item_type INTEGER DEFAULT 0, other_handle INTEGER DEFAULT 0, group_title TEXT, group_action_type INTEGER DEFAULT 0, share_status INTEGER DEFAULT 0, share_direction INTEGER DEFAULT 0, is_expirable INTEGER DEFAULT 0, expire_state INTEGER DEFAULT 0, message_action_type INTEGER DEFAULT 0, message_source INTEGER DEFAULT 0, associated_message_guid TEXT, associated_message_type INTEGER DEFAULT 0, balloon_bundle_id TEXT, payload_data BLOB, expressive_send_style_id TEXT, associated_message_range_location INTEGER DEFAULT 0, associated_message_range_length INTEGER DEFAULT 0, time_expressive_send_played INTEGER, message_summary_info BLOB, ck_sync_state INTEGER DEFAULT 0, ck_record_id TEXT DEFAULT NULL, ck_record_change_tag TEXT DEFAULT NULL, destination_caller_id TEXT DEFAULT NULL, is_corrupt INTEGER DEFAULT 0, reply_to_guid TEXT DEFAULT NULL, sort_id INTEGER, is_spam INTEGER DEFAULT 0, has_unseen_mention INTEGER DEFAULT 0, thread_originator_guid TEXT DEFAULT NULL, thread_originator_part TEXT DEFAULT NULL, syndication_ranges TEXT DEFAULT NULL, synced_syndication_ranges TEXT DEFAULT NULL, was_delivered_quietly INTEGER DEFAULT 0, did_notify_recipient INTEGER DEFAULT 0, date_retracted INTEGER DEFAULT 0, date_edited INTEGER DEFAULT 0, was_detonated INTEGER DEFAULT 0, part_count INTEGER, is_stewie INTEGER DEFAULT 0, is_kt_verified INTEGER DEFAULT 0, is_sos INTEGER DEFAULT 0, is_critical INTEGER DEFAULT 0, bia_reference_id TEXT DEFAULT NULL, fallback_hash TEXT DEFAULT NULL, associated_message_emoji TEXT DEFAULT NULL, is_pending_satellite_send INTEGER DEFAULT 0, needs_relay INTEGER DEFAULT 0, schedule_type INTEGER DEFAULT 0, schedule_state INTEGER DEFAULT 0, sent_or_received_off_grid INTEGER DEFAULT 0);
CREATE TABLE chat (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, style INTEGER, state INTEGER, account_id TEXT, properties BLOB, chat_identifier TEXT, service_name TEXT, room_name TEXT, account_login TEXT, is_archived INTEGER DEFAULT 0, last_addressed_handle TEXT, display_name TEXT, group_id TEXT, is_filtered INTEGER DEFAULT 0, successful_query INTEGER, engram_id TEXT, server_change_token TEXT, ck_sync_state INTEGER DEFAULT 0, original_group_id TEXT, last_read_message_timestamp INTEGER DEFAULT 0, cloudkit_record_id TEXT, last_addressed_sim_id TEXT, is_blackholed INTEGER DEFAULT 0, syndication_date INTEGER DEFAULT 0, syndication_type INTEGER DEFAULT 0, is_recovered INTEGER DEFAULT 0, is_deleting_incoming_messages INTEGER DEFAULT 0, is_pending_review INTEGER DEFAULT 0);
CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, created_date INTEGER DEFAULT 0, start_date INTEGER DEFAULT 0, filename TEXT, uti TEXT, mime_type TEXT, transfer_state INTEGER DEFAULT 0, is_outgoing INTEGER DEFAULT 0, user_info BLOB, transfer_name TEXT, total_bytes INTEGER DEFAULT 0, is_sticker INTEGER DEFAULT 0, sticker_user_info BLOB, attribution_info BLOB, hide_attachment INTEGER DEFAULT 0, ck_sync_state INTEGER DEFAULT 0, ck_server_change_token_blob BLOB, ck_record_id TEXT, original_guid TEXT UNIQUE NOT NULL, sr_ck_sync_state INTEGER DEFAULT 0, sr_ck_server_change_token_blob BLOB, sr_ck_record_id TEXT, is_commsafety_sensitive INTEGER DEFAULT 0, emoji_image_content_identifier TEXT DEFAULT NULL, emoji_image_short_description TEXT DEFAULT NULL, preview_generation_state INTEGER DEFAULT 0);
CREATE TABLE chat_recoverable_message_join (chat_id INTEGER REFERENCES chat (ROWID) ON DELETE CASCADE, message_id INTEGER REFERENCES message (ROWID) ON DELETE CASCADE, delete_date INTEGER, ck_sync_state INTEGER DEFAULT 0, PRIMARY KEY (chat_id, message_id), CHECK (delete_date != 0));
CREATE TABLE recoverable_message_part (chat_id INTEGER REFERENCES chat (ROWID) ON DELETE CASCADE, message_id INTEGER REFERENCES message (ROWID) ON DELETE CASCADE, part_index INTEGER, delete_date INTEGER, part_text BLOB NOT NULL, ck_sync_state INTEGER DEFAULT 0, PRIMARY KEY (chat_id, message_id, part_index), CHECK (delete_date != 0));
CREATE TABLE unsynced_removed_recoverable_messages (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, chat_guid TEXT NOT NULL, message_guid TEXT NOT NULL, part_index INTEGER);
CREATE TABLE chat_lookup (identifier TEXT NOT NULL, domain TEXT NOT NULL, chat INTEGER NOT NULL REFERENCES chat (ROWID) ON DELETE CASCADE, priority INTEGER DEFAULT 0, PRIMARY KEY (identifier, domain, chat));
CREATE TABLE chat_service (service TEXT NOT NULL, chat INTEGER NOT NULL REFERENCES chat (ROWID) ON DELETE CASCADE, PRIMARY KEY (service, chat));
CREATE TABLE sync_chat_slice (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, service_name TEXT NOT NULL, chat_identifier TEXT NOT NULL, ck_record_id TEXT, ck_sync_state INTEGER DEFAULT 0);
CREATE TABLE scheduled_messages_pending_cloudkit_delete (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT NOT NULL, recordID TEXT);
CREATE INDEX message_idx_is_read ON message(is_read, is_from_me, is_finished);
CREATE INDEX message_idx_failed ON message(is_finished, is_from_me, error);
CREATE INDEX message_idx_handle ON message(handle_id, date);
CREATE INDEX message_idx_handle_id ON message(handle_id);
CREATE INDEX message_idx_cache_has_attachments ON message(cache_has_attachments);
CREATE INDEX message_idx_associated_message ON message(associated_message_guid);
CREATE INDEX message_idx_date ON message(date);
CREATE INDEX message_idx_thread_originator_guid ON message(thread_originator_guid);
CREATE INDEX message_idx_expire_state ON message(expire_state);
CREATE INDEX message_idx_other_handle ON message(other_handle);
CREATE INDEX message_idx_was_downgraded ON message(was_downgraded);
CREATE INDEX message_idx_undelivered_one_to_one_imessage ON message(cache_roomnames, service, is_sent, is_delivered, was_downgraded, item_type) WHERE cache_roomnames IS NULL AND service IN ('iMessage','RCS') AND is_sent = 1 AND is_delivered = 0 AND was_downgraded = 0 AND item_type == 0;
CREATE INDEX chat_message_join_idx_message_id_only ON chat_message_join(message_id);
CREATE INDEX chat_message_join_idx_message_date_id_chat_id ON chat_message_join(chat_id, message_date, message_id);
CREATE INDEX chat_handle_join_idx_handle_id ON chat_handle_join(handle_id);
CREATE INDEX message_attachment_join_idx_message_id ON message_attachment_join(message_id);
CREATE INDEX message_attachment_join_idx_attachment_id ON message_attachment_join(attachment_id);
CREATE INDEX attachment_idx_purged_attachments_v2 ON attachment(hide_attachment,ck_sync_state,transfer_state) WHERE hide_attachment=0 AND (ck_sync_state=1 OR ck_sync_state=4) AND transfer_state=0;
CREATE INDEX chat_idx_chat_identifier_service_name ON chat(chat_identifier, service_name);
CREATE INDEX chat_idx_chat_room_name_service_name ON chat(room_name, service_name);
CREATE INDEX chat_idx_is_archived ON chat(is_archived);
CREATE INDEX chat_idx_group_id ON chat(group_id);
"""

SMS_TRIGGERS = r"""
CREATE TRIGGER after_delete_on_chat_message_join AFTER DELETE ON chat_message_join BEGIN UPDATE message SET cache_roomnames = (SELECT group_concat(c.room_name) FROM chat c INNER JOIN chat_message_join j ON c.ROWID = j.chat_id WHERE j.message_id = OLD.message_id) WHERE message.ROWID = OLD.message_id; DELETE FROM message WHERE message.ROWID = OLD.message_id AND OLD.message_id NOT IN (SELECT chat_message_join.message_id from chat_message_join WHERE chat_message_join.message_id = OLD.message_id LIMIT 1) AND OLD.message_id NOT IN (SELECT chat_recoverable_message_join.message_id from chat_recoverable_message_join WHERE chat_recoverable_message_join.message_id = OLD.message_id LIMIT 1); END;
CREATE TRIGGER after_delete_on_chat_handle_join AFTER DELETE ON chat_handle_join BEGIN DELETE FROM handle WHERE handle.ROWID = OLD.handle_id AND (SELECT 1 from chat_handle_join WHERE handle_id = OLD.handle_id LIMIT 1) IS NULL AND (SELECT 1 from message WHERE handle_id = OLD.handle_id LIMIT 1) IS NULL AND (SELECT 1 from message WHERE other_handle = OLD.handle_id LIMIT 1) IS NULL; END;
CREATE TRIGGER after_delete_on_message_attachment_join AFTER DELETE ON message_attachment_join BEGIN DELETE FROM attachment WHERE attachment.ROWID = OLD.attachment_id AND (SELECT 1 from message_attachment_join WHERE attachment_id = OLD.attachment_id LIMIT 1) IS NULL; END;
CREATE TRIGGER after_delete_on_chat AFTER DELETE ON chat BEGIN DELETE FROM chat_message_join WHERE chat_id = OLD.ROWID; END;
CREATE TRIGGER after_delete_on_attachment AFTER DELETE ON attachment BEGIN SELECT delete_attachment_path(OLD.filename); END;
CREATE TRIGGER before_delete_on_attachment BEFORE DELETE ON attachment BEGIN SELECT before_delete_attachment_path(OLD.ROWID, OLD.guid); END;
CREATE TRIGGER after_delete_on_message_plugin AFTER DELETE ON message WHEN OLD.balloon_bundle_id IS NOT NULL BEGIN SELECT after_delete_message_plugin(OLD.ROWID, OLD.guid); END;
CREATE TRIGGER add_to_deleted_messages AFTER DELETE ON message BEGIN INSERT INTO deleted_messages (guid) VALUES (OLD.guid); END;
CREATE TRIGGER update_message_date_after_update_on_message AFTER UPDATE OF date ON message BEGIN UPDATE chat_message_join SET message_date = NEW.date WHERE message_id = NEW.ROWID AND message_date != NEW.date; END;
"""

TAPBACK_VERBS = {2000: "Loved", 2001: "Liked", 2002: "Disliked", 2003: "Laughed at", 2004: "Emphasized", 2005: "Questioned"}


def build_sms(path: Path):
    rng = random.Random(2002)
    con = fresh_db(path)
    cur = con.cursor()
    cur.executescript(SMS_DDL)

    handles = []  # (id, service, country)

    def H(hid, service="iMessage", country="us"):
        handles.append((hid, service, country))
        return len(handles)

    h = {}
    h["top1"] = H("+15556120044")
    h["lake_a"] = H("+15553104422")
    h["dana"] = H("+15552013344")
    h["jen"] = H("jen.alvarez@me.com")
    h["pdf"] = H("+15559087766")
    h["lake_b"] = H("+15557781209")
    h["lake_c"] = H("+15554450918")
    h["koduya"] = H("k.oduya@icloud.com")
    h["bank"] = H("72975", "SMS")
    fillers = []
    for num in ["+15558123390", "+15552267781", "+15550198342", "+447700900123", "+15556650021",
                "+15554102267", "+15553338190", "+15559921455", "+15551174520", "mike.t.88@gmail.com",
                "+15557006113", "+15552209847", "+15555541180", "+15558870032", "+15551230765",
                "+15556789043", "+15553014598", "rachel.kim@icloud.com", "+15559410078"]:
        fillers.append(H(num, rng.choice(["iMessage", "iMessage", "SMS"]), "gb" if num.startswith("+44") else "us"))
        if len(handles) == 16:
            h["dana_sms"] = H("+15552013344", "SMS")
    for i, (hid, svc, ctry) in enumerate(handles, start=1):
        insert(cur, "handle", {"ROWID": i, "id": hid, "country": ctry, "service": svc,
                               "uncanonicalized_id": hid.replace("+1", "") if svc == "SMS" and hid.startswith("+1") else None,
                               "person_centric_id": None})

    chats = []

    def C(handle_ids, n, group_name=None, clean=False, style=None):
        svc = handles[handle_ids[0] - 1][1] if len(handle_ids) == 1 else "iMessage"
        if len(handle_ids) == 1:
            ident = handles[handle_ids[0] - 1][0]
            guid = f"{svc};-;{ident}"
            disp = ""
        else:
            ident = "chat" + str(rng.randrange(10**17, 10**18))
            guid = f"iMessage;+;{ident}"
            disp = group_name or ""
        chats.append({"handles": handle_ids, "n": n, "svc": svc, "ident": ident, "guid": guid,
                      "disp": disp, "group": len(handle_ids) > 1, "clean": clean})
        return len(chats)

    c = {}
    c["top1"] = C([h["top1"]], 500)
    c["lake_a"] = C([h["lake_a"]], 300)
    c["dana"] = C([h["dana"]], 60, clean=True)
    c["jen"] = C([h["jen"]], 200)
    c["pdf"] = C([h["pdf"]], 80)
    c["koduya"] = C([h["koduya"]], 40)
    c["bank"] = C([h["bank"]], 20)
    c["lake"] = C([h["lake_a"], h["lake_b"], h["jen"], h["lake_c"]], 300, "Lake House 🏡")
    c["dana_sms"] = C([h["dana_sms"]], 15, clean=True)
    c["soccer"] = C([fillers[0], fillers[1], fillers[2], fillers[4], fillers[5]], 200, "Soccer Parents ⚽")
    filler_chats = []
    for fh in fillers:
        filler_chats.append(C([fh], rng.randint(20, 95)))
    c["work"] = C([fillers[6], fillers[7], fillers[9], fillers[11]], 150, "work crew")
    c["unnamed"] = C([fillers[3], fillers[12], fillers[14]], 80)
    total_planned = sum(ch["n"] for ch in chats)
    # top up filler chats so the total lands near 3000
    k = 0
    while total_planned < 2960:
        chats[filler_chats[k % len(filler_chats)] - 1]["n"] += 1
        total_planned += 1
        k += 1

    VDAY = D("2026-02-14")
    excl = frozenset({VDAY})
    specs = []  # (ts, chat_idx, from_me, sender_handle, kind, payload)
    for ci, ch in enumerate(chats, start=1):
        for _ in range(ch["n"]):
            if ch["handles"] == [h["bank"]]:
                fm = 0
            else:
                fm = int(rng.random() < (0.25 if ch["group"] else 0.5))
            sender = 0 if fm and ch["group"] else (rng.choice(ch["handles"]) if ch["group"] else ch["handles"][0])
            specs.append([rand_ts(rng, exclude=excl), ci, fm, sender, None, None])
    # Valentine's Day: only plain text, 12 received + 6 sent
    vday_chats = [c["top1"], c["lake_a"], c["jen"], c["lake"], c["koduya"], filler_chats[3], filler_chats[7]]
    for j in range(18):
        ci = vday_chats[j % len(vday_chats)]
        ch = chats[ci - 1]
        fm = int(j >= 12)
        sender = 0 if fm and ch["group"] else (rng.choice(ch["handles"]) if ch["group"] else ch["handles"][0])
        specs.append([rand_ts(rng, VDAY), ci, fm, sender, "text", rng.choice(["Happy Valentine's Day ❤️", "dinner tonight?", "love you", "🌹🌹", "reservation is at 7"])])
    # planted PDFs from (555) 908-7766
    for name in ["Lease_Agreement_signed.pdf", "bank_statement_aug.pdf", "W2_2025.pdf", "transfer_receipt_0912.pdf"]:
        specs.append([rand_ts(rng, exclude=excl), c["pdf"], 0, h["pdf"], "pdf", name])
    specs.append([rand_ts(rng, exclude=excl), c["pdf"], 1, h["pdf"], "pdf", "signed_copy_return.pdf"])
    specs.sort(key=lambda s: (s[0], s[1]))

    att_rows, maj_rows, cmj_rows, msg_rows = [], [], [], []
    last_text = {}
    group_started = set()
    for rowid, (ts, ci, fm, sender, kind, payload) in enumerate(specs, start=1):
        ch = chats[ci - 1]
        day = dt.datetime.fromtimestamp(ts, UTC).date()
        if kind is None:
            if ch["clean"] or day == VDAY:
                kind = "text"
            elif ch["group"] and ci not in group_started:
                kind = "sys_add"
            else:
                r = rng.random()
                if r < 0.055 and ci in last_text:
                    kind = "tapback"
                elif r < 0.10:
                    kind = "att"
                elif ch["group"] and r < 0.107:
                    kind = "sys_rename"
                else:
                    kind = "text"
        if ch["group"]:
            group_started.add(ci)
        guid = uuid_upper(rng)
        svc = ch["svc"]
        m = {"ROWID": rowid, "guid": guid, "text": None, "handle_id": sender, "service": svc,
             "account": "E:jdoe.private@icloud.com" if svc == "iMessage" else "P:+15550104477",
             "account_guid": "4C1E9A72-0B4D-4F64-9B1D-9E7F6E2C1A10" if svc == "iMessage" else "p:0",
             "date": cocoa_ns(ts, rng), "date_read": 0, "date_delivered": 0, "is_delivered": 1, "is_finished": 1,
             "is_from_me": fm, "is_read": 0, "is_sent": fm, "cache_roomnames": ch["ident"] if ch["group"] else None,
             "destination_caller_id": "jdoe.private@icloud.com" if svc == "iMessage" else "+15550104477",
             "sort_id": 0, "part_count": 1, "version": 10, "type": 0}
        if kind in ("sys_add", "sys_rename"):
            m.update({"item_type": 1 if kind == "sys_add" else 2, "is_from_me": 0, "handle_id": sender or ch["handles"][0],
                      "other_handle": rng.choice(ch["handles"]) if kind == "sys_add" else 0,
                      "group_title": ch["disp"] if kind == "sys_rename" else None, "part_count": None, "is_sent": 0,
                      "group_action_type": 0})
            fm = 0
        elif kind == "tapback":
            tgt_guid, tgt_text = last_text[ci]
            amt = rng.choices([2000, 2001, 2003, 2004, 2002, 2005, 3000, 3001], [30, 30, 18, 8, 3, 4, 4, 3])[0]
            verb = TAPBACK_VERBS.get(amt, "Removed a " + ("heart" if amt == 3000 else "like") + " from")
            m.update({"text": f"{verb} “{tgt_text[:60]}”", "associated_message_guid": f"p:0/{tgt_guid}",
                      "associated_message_type": amt, "associated_message_range_length": len(tgt_text)})
        elif kind in ("att", "pdf"):
            m.update({"text": "\ufffc", "cache_has_attachments": 1})
            if kind == "pdf":
                mime, uti, name = "application/pdf", "com.adobe.pdf", payload
            else:
                mime, uti, name = rng.choices([
                    ("image/heic", "public.heic", f"IMG_{rng.randint(1000, 9999)}.HEIC"),
                    ("image/jpeg", "public.jpeg", f"IMG_{rng.randint(1000, 9999)}.JPG"),
                    ("video/quicktime", "com.apple.quicktime-movie", f"IMG_{rng.randint(1000, 9999)}.MOV"),
                    ("audio/x-caf", "com.apple.coreaudio-format", "Audio Message.caf"),
                    ("application/pdf", "com.adobe.pdf", rng.choice(["menu.pdf", "tickets.pdf", "Boarding_Pass.pdf", "receipt.pdf"])),
                    ("text/vcard", "public.vcard", rng.choice(["Mom.vcf", "Tony Reyes.vcf"])),
                ], [40, 20, 12, 12, 5, 3])[0]
                if mime == "application/pdf" and ci == c["pdf"]:
                    mime, uti, name = "image/jpeg", "public.jpeg", f"IMG_{rng.randint(1000, 9999)}.JPG"
            if mime == "audio/x-caf":
                m.update({"is_audio_message": 1, "is_played": int(not fm), "date_played": cocoa_ns(later(ts, rng, 10, 900), rng) if not fm else 0})
            agid = uuid_upper(rng)
            aid = len(att_rows) + 1
            att_rows.append({"ROWID": aid, "guid": agid, "created_date": cocoa_s(ts), "start_date": 0,
                             "filename": f"~/Library/SMS/Attachments/{hexs(rng, 2)}/{rng.randint(0, 15):02d}/{agid}/{name}",
                             "uti": uti, "mime_type": mime, "transfer_state": 5, "is_outgoing": fm, "transfer_name": name,
                             "total_bytes": rng.randrange(20_000, 25_000_000), "original_guid": agid})
            maj_rows.append((rowid, aid))
        else:
            txt = payload or rng.choice(PHRASES)
            m["text"] = txt
            last_text[ci] = (guid, txt)
        # read / delivered state
        if fm:
            m["date_delivered"] = cocoa_ns(later(ts, rng, 1, 30), rng) if svc == "iMessage" else 0
            m["date_read"] = cocoa_ns(later(ts, rng, 20, 5000), rng) if svc == "iMessage" and rng.random() < 0.6 else 0
        elif m.get("item_type", 0) == 0:
            if rng.random() < 0.04:
                m["is_read"] = 0
            else:
                m["is_read"] = 1
                m["date_read"] = cocoa_ns(later(ts, rng, 3, 4000), rng)
        else:
            m["is_read"] = 1
        msg_rows.append(m)
        cmj_rows.append((ci, rowid, m["date"]))

    for m in msg_rows:
        insert(cur, "message", m)
    for a in att_rows:
        insert(cur, "attachment", a)
    for mid, aid in maj_rows:
        insert(cur, "message_attachment_join", {"message_id": mid, "attachment_id": aid})
    # Recently Deleted (iOS 16+): 5 messages from a filler chat moved to chat_recoverable_message_join
    fill_ci = filler_chats[10]
    recov = [r for r in cmj_rows if r[0] == fill_ci][:5]
    for ci, mid, mdate in cmj_rows:
        if (ci, mid, mdate) in recov:
            m = msg_rows[mid - 1]
            ddate = cocoa_ns(later(mdate // 1_000_000_000 + 978307200, rng, 1, 3), rng)
            insert(cur, "chat_recoverable_message_join", {"chat_id": ci, "message_id": mid, "delete_date": ddate, "ck_sync_state": 0})
            insert(cur, "recoverable_message_part", {"chat_id": ci, "message_id": mid, "part_index": 0, "delete_date": ddate,
                                                     "part_text": b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@" + (m["text"] or "").encode()})
        else:
            insert(cur, "chat_message_join", {"chat_id": ci, "message_id": mid, "message_date": mdate})
    for ci, ch in enumerate(chats, start=1):
        last = max((r[2] for r in cmj_rows if r[0] == ci), default=0)
        insert(cur, "chat", {"ROWID": ci, "guid": ch["guid"], "style": 43 if ch["group"] else 45, "state": 3,
                             "account_id": "4C1E9A72-0B4D-4F64-9B1D-9E7F6E2C1A10", "properties": None,
                             "chat_identifier": ch["ident"], "service_name": ch["svc"],
                             "room_name": ch["ident"] if ch["group"] else None,
                             "account_login": "E:jdoe.private@icloud.com" if ch["svc"] == "iMessage" else "P:+15550104477",
                             "is_archived": 0, "last_addressed_handle": "jdoe.private@icloud.com",
                             "display_name": ch["disp"], "group_id": uuid_upper(rng), "is_filtered": 0,
                             "successful_query": 1, "last_read_message_timestamp": last})
        for hid in ch["handles"]:
            insert(cur, "chat_handle_join", {"chat_id": ci, "handle_id": hid})
        insert(cur, "chat_service", {"service": ch["svc"], "chat": ci})
        insert(cur, "chat_lookup", {"identifier": ch["ident"], "domain": "chat_identifier", "chat": ci, "priority": 0})
        insert(cur, "chat_lookup", {"identifier": ch["guid"], "domain": "guid", "chat": ci, "priority": 0})
    for k, v in [("counter_in_all", str(sum(1 for m in msg_rows if not m["is_from_me"]))),
                 ("counter_out_all", str(sum(1 for m in msg_rows if m["is_from_me"]))),
                 ("counter_last_all_messages", str(len(msg_rows))), ("_ClientVersion", "17110"),
                 ("_UniqueIdentifier", uuid_upper(rng)), ("LastHashCheck", "0")]:
        insert(cur, "_SqliteDatabaseProperties", {"key": k, "value": v})
    insert(cur, "kvtable", {"key": "lastFailedMessageDate", "value": b"bplist00\x10\x00\x08\x00\x00\x00"})
    insert(cur, "kvtable", {"key": "lastFailedMessageRowID", "value": b"bplist00\x10\x00\x08\x00\x00\x00"})
    for _ in range(25):
        insert(cur, "deleted_messages", {"guid": uuid_upper(rng)})
    for _ in range(9):
        insert(cur, "sync_deleted_messages", {"guid": uuid_upper(rng), "recordID": hexs(rng, 40)})
    insert(cur, "sync_deleted_chats", {"guid": "iMessage;-;+15550001111", "recordID": hexs(rng, 40), "timestamp": cocoa_ns(rand_ts(rng))})
    cur.executescript(SMS_TRIGGERS)
    con.commit()
    con.close()


# ==================================================== 3. Android WhatsApp msgstore.db
WA_CORE_DDL = r"""
CREATE TABLE props (_id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, value TEXT);
CREATE TABLE android_metadata (locale TEXT);
CREATE TABLE jid (_id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT NOT NULL, server TEXT NOT NULL, agent INTEGER, device INTEGER, type INTEGER, raw_string TEXT);
CREATE UNIQUE INDEX jid_key_index ON jid (user, server, agent, device);
CREATE TABLE chat (_id INTEGER PRIMARY KEY AUTOINCREMENT, jid_row_id INTEGER UNIQUE, hidden INTEGER, subject TEXT, created_timestamp INTEGER, display_message_row_id INTEGER, last_message_row_id INTEGER, last_read_message_row_id INTEGER, last_read_receipt_sent_message_row_id INTEGER, last_important_message_row_id INTEGER, archived INTEGER, sort_timestamp INTEGER, mod_tag INTEGER, gen REAL, spam_detection INTEGER, unseen_earliest_message_received_time INTEGER, unseen_message_count INTEGER, unseen_missed_calls_count INTEGER, unseen_row_count INTEGER, plaintext_disabled INTEGER, vcard_ui_dismissed INTEGER, change_number_notified_message_row_id INTEGER, show_group_description INTEGER, ephemeral_expiration INTEGER, last_read_ephemeral_message_row_id INTEGER, ephemeral_setting_timestamp INTEGER, unseen_important_message_count INTEGER, ephemeral_disappearing_messages_initiator INTEGER, group_type INTEGER, last_message_reaction_row_id INTEGER, last_seen_message_reaction_row_id INTEGER, unseen_message_reaction_count INTEGER, growth_lock_level INTEGER, growth_lock_expiration_ts INTEGER, last_read_message_sort_id INTEGER, display_message_sort_id INTEGER, last_message_sort_id INTEGER, last_read_receipt_sent_message_sort_id INTEGER, has_new_community_admin_dialog_been_acknowledged INTEGER, history_sync_progress INTEGER);
CREATE TABLE message (_id INTEGER PRIMARY KEY AUTOINCREMENT, chat_row_id INTEGER NOT NULL, from_me INTEGER NOT NULL, key_id TEXT NOT NULL, sender_jid_row_id INTEGER, status INTEGER, broadcast INTEGER, recipient_count INTEGER, participant_hash TEXT, origination_flags INTEGER, origin INTEGER, timestamp INTEGER, received_timestamp INTEGER, receipt_server_timestamp INTEGER, message_type INTEGER, text_data TEXT, starred INTEGER, lookup_tables INTEGER, message_add_on_flags INTEGER, sort_id INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX message_key_index ON message (chat_row_id, from_me, key_id, sender_jid_row_id);
CREATE INDEX message_sort_id_index ON message (sort_id);
CREATE INDEX message_chat_id_index ON message (chat_row_id, sort_id);
CREATE INDEX message_type_index ON message (chat_row_id, message_type, from_me, sort_id);
CREATE INDEX message_starred_index ON message (starred, sort_id);
CREATE TABLE message_media (message_row_id INTEGER PRIMARY KEY, chat_row_id INTEGER, autotransfer_retry_enabled INTEGER, multicast_id TEXT, media_job_uuid TEXT, transferred INTEGER, transcoded INTEGER, file_path TEXT, file_size INTEGER, suspicious_content INTEGER, trim_from INTEGER, trim_to INTEGER, face_x INTEGER, face_y INTEGER, media_key BLOB, media_key_timestamp INTEGER, width INTEGER, height INTEGER, has_streaming_sidecar INTEGER, gif_attribution INTEGER, thumbnail_height_width_ratio REAL, direct_path TEXT, first_scan_sidecar BLOB, first_scan_length INTEGER, message_url TEXT, mime_type TEXT, file_length INTEGER, media_name TEXT, file_hash TEXT, media_duration INTEGER, page_count INTEGER, enc_file_hash TEXT, partial_media_hash TEXT, partial_media_enc_hash TEXT, is_animated_sticker INTEGER, original_file_hash TEXT, mute_video INTEGER, media_caption TEXT);
CREATE INDEX media_hash_index ON message_media (file_hash);
CREATE INDEX message_media_chat_index ON message_media (chat_row_id, message_row_id);
CREATE TABLE call_log (_id INTEGER PRIMARY KEY AUTOINCREMENT, jid_row_id INTEGER, from_me INTEGER, call_id TEXT, transaction_id INTEGER, timestamp INTEGER, video_call INTEGER, duration INTEGER, call_result INTEGER, is_dnd_mode_on INTEGER, bytes_transferred INTEGER, group_jid_row_id INTEGER NOT NULL DEFAULT 0, is_joinable_group_call INTEGER, call_creator_device_jid_row_id INTEGER NOT NULL DEFAULT 0, call_random_id TEXT, call_link_row_id INTEGER NOT NULL DEFAULT 0, call_type INTEGER, offer_silence_reason INTEGER, scheduled_id TEXT);
CREATE UNIQUE INDEX call_log_key_index ON call_log (jid_row_id, from_me, call_id, transaction_id);
CREATE TABLE call_log_participant_v2 (_id INTEGER PRIMARY KEY AUTOINCREMENT, call_log_row_id INTEGER, jid_row_id INTEGER, call_result INTEGER);
CREATE TABLE group_participant_user (_id INTEGER PRIMARY KEY AUTOINCREMENT, group_jid_row_id INTEGER NOT NULL, user_jid_row_id INTEGER NOT NULL, rank INTEGER, pending INTEGER, add_timestamp INTEGER, label TEXT);
CREATE UNIQUE INDEX group_participant_user_index ON group_participant_user (group_jid_row_id, user_jid_row_id);
CREATE TABLE group_participant_device (_id INTEGER PRIMARY KEY AUTOINCREMENT, group_participant_row_id INTEGER, device_jid_row_id INTEGER, sent_sender_key INTEGER);
CREATE TABLE group_past_participant_user (_id INTEGER PRIMARY KEY AUTOINCREMENT, group_jid_row_id INTEGER NOT NULL, user_jid_row_id INTEGER NOT NULL, state INTEGER, timestamp INTEGER);
CREATE TABLE message_quoted (message_row_id INTEGER PRIMARY KEY, chat_row_id INTEGER NOT NULL, parent_message_chat_row_id INTEGER NOT NULL, from_me INTEGER NOT NULL, sender_jid_row_id INTEGER, key_id TEXT NOT NULL, timestamp INTEGER, message_type INTEGER, origin INTEGER, text_data TEXT, payment_transaction_id TEXT, lookup_tables INTEGER);
CREATE TABLE message_link (_id INTEGER PRIMARY KEY AUTOINCREMENT, chat_row_id INTEGER, message_row_id INTEGER, link_index INTEGER);
CREATE TABLE message_location (message_row_id INTEGER PRIMARY KEY, chat_row_id INTEGER, latitude REAL, longitude REAL, place_name TEXT, place_address TEXT, url TEXT, live_location_share_duration INTEGER, live_location_sequence_number INTEGER, live_location_final_latitude REAL, live_location_final_longitude REAL, live_location_final_timestamp INTEGER, map_download_status INTEGER);
CREATE TABLE receipt_user (_id INTEGER PRIMARY KEY AUTOINCREMENT, message_row_id INTEGER NOT NULL, receipt_user_jid_row_id INTEGER NOT NULL, receipt_timestamp INTEGER, read_timestamp INTEGER, played_timestamp INTEGER);
CREATE UNIQUE INDEX receipt_user_index ON receipt_user (message_row_id, receipt_user_jid_row_id);
CREATE VIRTUAL TABLE message_ftsv2 USING FTS4(content, fts_jid, fts_namespace);
CREATE TABLE message_system (message_row_id INTEGER PRIMARY KEY, action_type INTEGER NOT NULL);
CREATE TABLE message_system_group (message_row_id INTEGER PRIMARY KEY, is_me_joined INTEGER);
CREATE TABLE message_system_chat_participant (message_row_id INTEGER, user_jid_row_id INTEGER);
CREATE VIEW chat_view AS SELECT c._id AS _id, j.raw_string AS raw_string_jid, c.hidden AS hidden, c.subject AS subject, c.created_timestamp AS created_timestamp, c.display_message_row_id AS display_message_row_id, c.last_message_row_id AS last_message_row_id, c.archived AS archived, c.sort_timestamp AS sort_timestamp FROM chat c LEFT JOIN jid j ON c.jid_row_id = j._id;
"""

WA_JUNK = """
labels (_id INTEGER PRIMARY KEY AUTOINCREMENT, label_name TEXT, predefined_id INTEGER, color_id INTEGER, sort_id INTEGER, type INTEGER)
labeled_jid (_id INTEGER PRIMARY KEY AUTOINCREMENT, label_id INTEGER NOT NULL, jid_row_id INTEGER NOT NULL)
labeled_messages (_id INTEGER PRIMARY KEY AUTOINCREMENT, label_id INTEGER NOT NULL, message_row_id INTEGER NOT NULL)
status (_id INTEGER PRIMARY KEY AUTOINCREMENT, jid_row_id INTEGER UNIQUE, message_table_id INTEGER, last_read_message_table_id INTEGER, last_read_receipt_sent_message_table_id INTEGER, first_unread_message_table_id INTEGER, autodownload_limit_message_table_id INTEGER, timestamp INTEGER, unseen_count INTEGER, total_count INTEGER, last_read_message_sort_id INTEGER, last_read_receipt_sent_message_sort_id INTEGER)
status_list (_id INTEGER PRIMARY KEY AUTOINCREMENT, key_remote_jid TEXT UNIQUE, message_table_id INTEGER, timestamp INTEGER, unseen_count INTEGER, total_count INTEGER)
message_add_on (_id INTEGER PRIMARY KEY AUTOINCREMENT, chat_row_id INTEGER NOT NULL, from_me INTEGER NOT NULL, key_id TEXT NOT NULL, sender_jid_row_id INTEGER, parent_message_row_id INTEGER, timestamp INTEGER, status INTEGER, message_add_on_type INTEGER)
message_add_on_reaction (message_add_on_row_id INTEGER PRIMARY KEY, reaction TEXT, sender_timestamp INTEGER)
message_add_on_receipt_device (_id INTEGER PRIMARY KEY AUTOINCREMENT, message_add_on_row_id INTEGER, receipt_device_jid_row_id INTEGER, receipt_device_timestamp INTEGER)
message_system_value_change (message_row_id INTEGER PRIMARY KEY, old_data TEXT)
message_system_number_change (message_row_id INTEGER PRIMARY KEY, old_jid_row_id INTEGER, new_jid_row_id INTEGER)
message_system_photo_change (message_row_id INTEGER PRIMARY KEY, new_photo_id TEXT, old_photo BLOB, new_photo BLOB)
message_system_block_contact (message_row_id INTEGER PRIMARY KEY, is_blocked INTEGER)
message_system_ephemeral_setting_not_applied (message_row_id INTEGER PRIMARY KEY, setting_duration INTEGER)
message_system_initial_privacy_provider (message_row_id INTEGER PRIMARY KEY, verified_biz_name TEXT, privacy_provider INTEGER)
message_vcard (_id INTEGER PRIMARY KEY AUTOINCREMENT, message_row_id INTEGER, vcard TEXT)
message_vcard_jid (_id INTEGER PRIMARY KEY AUTOINCREMENT, vcard_jid_row_id INTEGER, vcard_row_id INTEGER, message_row_id INTEGER)
message_thumbnail (message_row_id INTEGER PRIMARY KEY, thumbnail BLOB)
message_future (message_row_id INTEGER PRIMARY KEY, version INTEGER, data BLOB, future_message_type INTEGER)
message_text (message_row_id INTEGER PRIMARY KEY, description TEXT, page_title TEXT, url TEXT, font_style INTEGER, text_color INTEGER, background_color INTEGER, preview_type INTEGER)
message_send_count (message_row_id INTEGER PRIMARY KEY, send_count INTEGER)
message_revoked (message_row_id INTEGER PRIMARY KEY, revoked_key_id TEXT NOT NULL, admin_jid_row_id INTEGER, revoke_timestamp INTEGER)
message_rating (message_row_id INTEGER PRIMARY KEY, forward_score INTEGER)
message_forwarded (message_row_id INTEGER PRIMARY KEY, forward_score INTEGER)
message_mentions (_id INTEGER PRIMARY KEY AUTOINCREMENT, message_row_id INTEGER NOT NULL, jid_row_id INTEGER NOT NULL)
message_ephemeral (message_row_id INTEGER PRIMARY KEY, duration INTEGER NOT NULL, expire_timestamp INTEGER NOT NULL)
message_ephemeral_setting (message_row_id INTEGER PRIMARY KEY, setting_duration INTEGER NOT NULL)
message_view_once_media (message_row_id INTEGER PRIMARY KEY, state INTEGER NOT NULL)
message_orphaned_edit (_id INTEGER PRIMARY KEY AUTOINCREMENT, key_id TEXT NOT NULL, from_me INTEGER NOT NULL, chat_row_id INTEGER NOT NULL, sender_jid_row_id INTEGER, timestamp INTEGER, message_type INTEGER, text_data TEXT, edit_type INTEGER)
message_edit_info (message_row_id INTEGER PRIMARY KEY, original_key_id TEXT NOT NULL, edited_timestamp INTEGER NOT NULL, sender_timestamp INTEGER NOT NULL)
message_poll (message_row_id INTEGER PRIMARY KEY, enc_key BLOB, selectable_options_count INTEGER)
message_poll_option (_id INTEGER PRIMARY KEY AUTOINCREMENT, message_row_id INTEGER NOT NULL, option_name TEXT NOT NULL, vote_total INTEGER)
message_template (message_row_id INTEGER PRIMARY KEY, content_text_data TEXT, footer_text_data TEXT, template_id TEXT, csat_trigger_expiration_ts INTEGER)
message_template_button (_id INTEGER PRIMARY KEY AUTOINCREMENT, message_row_id INTEGER, text_data TEXT, extra_data TEXT, button_type INTEGER, used INTEGER, selected_index INTEGER)
message_ui_elements (_id INTEGER PRIMARY KEY AUTOINCREMENT, message_row_id INTEGER, element_type INTEGER, element_content TEXT)
message_order (message_row_id INTEGER PRIMARY KEY, order_id TEXT, thumbnail BLOB, order_title TEXT, item_count INTEGER, status INTEGER, surface INTEGER, message TEXT, seller_jid INTEGER, token TEXT, currency_code TEXT, total_amount_1000 INTEGER)
message_product (message_row_id INTEGER PRIMARY KEY, business_owner_jid INTEGER, product_id TEXT, title TEXT, description TEXT, currency_code TEXT, amount_1000 INTEGER, retailer_id TEXT, url TEXT, product_image_count INTEGER, sale_amount_1000 INTEGER)
message_payment (message_row_id INTEGER PRIMARY KEY, sender_jid_row_id INTEGER, receiver_jid_row_id INTEGER, amount_with_symbol TEXT, remote_resource TEXT, remote_message_sender_jid_row_id INTEGER, remote_message_from_me INTEGER, remote_message_key TEXT)
message_payment_transaction_reminder (message_row_id INTEGER PRIMARY KEY, web_stub TEXT, amount TEXT, transfer_date TEXT, payment_sender_name TEXT, expiration INTEGER, remote_message_key TEXT)
payment_transaction (_id INTEGER PRIMARY KEY AUTOINCREMENT, key_remote_jid TEXT, key_from_me INTEGER, key_id TEXT, id TEXT, timestamp INTEGER, status INTEGER, error_code TEXT, sender TEXT, receiver TEXT, type INTEGER, currency TEXT, amount_1000 INTEGER, credential_id TEXT, methods TEXT, bank_transaction_id TEXT, metadata TEXT, init_timestamp INTEGER, request_key_id TEXT, country TEXT, version INTEGER, future_data BLOB, service_id INTEGER, background_id TEXT)
quick_replies (_id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, content TEXT NOT NULL, attachments TEXT, usage_count INTEGER)
quick_reply_keywords (_id INTEGER PRIMARY KEY AUTOINCREMENT, quick_reply_id INTEGER, keyword_id INTEGER)
keywords (_id INTEGER PRIMARY KEY AUTOINCREMENT, keyword TEXT UNIQUE)
frequents (_id INTEGER PRIMARY KEY AUTOINCREMENT, jid TEXT NOT NULL, type INTEGER NOT NULL, message_count INTEGER NOT NULL)
keys (_id INTEGER PRIMARY KEY AUTOINCREMENT, key_data BLOB, timestamp INTEGER, fingerprint BLOB, key_id BLOB)
receipt_device (_id INTEGER PRIMARY KEY AUTOINCREMENT, message_row_id INTEGER NOT NULL, receipt_device_jid_row_id INTEGER NOT NULL, receipt_device_timestamp INTEGER, primary_device_version INTEGER)
receipt_orphaned (_id INTEGER PRIMARY KEY AUTOINCREMENT, chat_row_id INTEGER NOT NULL, from_me INTEGER NOT NULL, key_id TEXT NOT NULL, receipt_device_jid_row_id INTEGER, receipt_recipient_jid_row_id INTEGER, status INTEGER, timestamp INTEGER)
mms_thumbnail_metadata (message_row_id INTEGER PRIMARY KEY, direct_path TEXT, media_key BLOB, media_key_timestamp INTEGER, enc_thumb_hash TEXT, thumb_hash TEXT, thumb_width INTEGER, thumb_height INTEGER, transferred INTEGER, micro_thumbnail BLOB)
media_hash_thumbnail (media_hash TEXT PRIMARY KEY, thumbnail BLOB)
missed_call_logs (_id INTEGER PRIMARY KEY AUTOINCREMENT, message_row_id INTEGER, timestamp INTEGER, video_call INTEGER, group_jid_row_id INTEGER, is_joinable_group_call INTEGER)
missed_call_log_participant (_id INTEGER PRIMARY KEY AUTOINCREMENT, call_logs_row_id INTEGER, jid TEXT, call_result INTEGER)
joinable_call_log (call_log_row_id INTEGER PRIMARY KEY, call_id TEXT NOT NULL, joined_id INTEGER, is_joinable INTEGER)
jid_map (lid_row_id INTEGER PRIMARY KEY, jid_row_id INTEGER, sort_id INTEGER)
lid_display_name (lid_row_id INTEGER PRIMARY KEY, display_name TEXT, username TEXT)
group_notification_version (group_jid_row_id INTEGER PRIMARY KEY, subject_timestamp INTEGER, announcement_version INTEGER, participant_version INTEGER)
community_chat (chat_row_id INTEGER PRIMARY KEY, linked_parent_group_jid_row_id INTEGER, community_type INTEGER)
parent_group_participants (_id INTEGER PRIMARY KEY AUTOINCREMENT, parent_group_jid_row_id INTEGER, user_jid_row_id INTEGER, rank INTEGER)
user_device (_id INTEGER PRIMARY KEY AUTOINCREMENT, user_jid_row_id INTEGER, device_jid_row_id INTEGER, key_index INTEGER)
user_device_info (user_jid_row_id INTEGER PRIMARY KEY, raw_id INTEGER, timestamp INTEGER, expected_timestamp INTEGER, expected_ts_last_device_job_ts INTEGER, expected_timestamp_update_ts INTEGER)
primary_device_version (user_jid_row_id INTEGER PRIMARY KEY, version INTEGER)
away_messages (_id INTEGER PRIMARY KEY AUTOINCREMENT, jid TEXT UNIQUE)
away_messages_exemptions (_id INTEGER PRIMARY KEY AUTOINCREMENT, jid TEXT UNIQUE)
deleted_chat_job (_id INTEGER PRIMARY KEY AUTOINCREMENT, chat_row_id INTEGER NOT NULL, deleted_message_row_id INTEGER, deleted_starred_message_row_id INTEGER, deleted_messages_remove_files INTEGER, deleted_categories_message_row_id INTEGER, deleted_categories_starred_message_row_id INTEGER, deleted_categories_remove_files INTEGER, deleted_message_categories TEXT)
conversion_tuples (jid_row_id INTEGER PRIMARY KEY, data TEXT, source TEXT, biz_count INTEGER, has_user_sent_last_message INTEGER, last_interaction INTEGER)
audio_data (message_row_id INTEGER PRIMARY KEY, waveform BLOB)
message_streaming_sidecar (message_row_id INTEGER PRIMARY KEY, sidecar BLOB, chunk_lengths BLOB, timestamp INTEGER)
""".strip().splitlines()

WA_CONTACTS = ["15552013344", "15559087766", "15553104422", "15556120044", "15557781209", "447700900456",
               "919876543210", "5511987654321", "15558123390", "15552267781", "15550198342", "15556650021",
               "15554102267", "15553338190", "15559921455", "15551174520", "15557006113", "15552209847",
               "15555541180", "15558870032", "15551230765", "15556789043", "15553014598", "15559410078",
               "4915112345678"]


def build_whatsapp(path: Path):
    rng = random.Random(3003)
    con = fresh_db(path)
    cur = con.cursor()
    cur.executescript(WA_CORE_DDL)
    for line in WA_JUNK:
        name, cols = line.split(" ", 1)
        cur.execute(f"CREATE TABLE {name} {cols}")
    insert(cur, "android_metadata", {"locale": "en_US"})
    for k, v in [("fts_ready", "5"), ("migration_jid_store", "1"), ("call_log_ready", "1"),
                 ("message_main_migration_completed", "1"), ("db_schema_version", "1"),
                 ("gdpr_report_state", "0"), ("backup_quota_size", "0")]:
        insert(cur, "props", {"key": k, "value": v})

    jids = []

    def J(user, server, typ):
        jids.append((user, server, typ))
        return len(jids)

    J("status", "broadcast", 5)
    cj = {}
    for u in WA_CONTACTS:
        cj[u] = J(u, "s.whatsapp.net", 0)
        if rng.random() < 0.2:
            J(str(rng.randrange(10**14, 10**15)), "lid", 17)
    groups = {}
    for name, members in [("Family 👨‍👩‍👧", ["15552013344", "15556120044", "15557781209", "919876543210", "15553104422"]),
                          ("Shipment crew", ["15559087766", "447700900456", "15558123390", "15552267781", "15550198342", "4915112345678"]),
                          ("Book club 📚", ["15556650021", "15554102267", "15553338190", "15559921455", "15551174520", "15557006113", "15552209847", "15556120044"]),
                          ("Neighborhood Watch", ["15555541180", "15558870032", "15551230765", "15556789043", "15553014598", "15552013344"])]:
        gid = J("120363" + str(rng.randrange(10**11, 10**12)), "g.us", 1)
        groups[name] = (gid, [cj[m] for m in members])
    for i, (u, s, t) in enumerate(jids, start=1):
        insert(cur, "jid", {"_id": i, "user": u, "server": s, "agent": 0, "device": 0, "type": t, "raw_string": f"{u}@{s}"})

    chats = []  # (jid_row_id, subject, members, n, opts)
    one_to_one = WA_CONTACTS[:22]
    sizes = {"15552013344": 150, "15559087766": 120, "15556120044": 260, "15553104422": 200}
    for u in one_to_one:
        chats.append({"jid": cj[u], "subject": None, "members": [cj[u]], "n": sizes.get(u, rng.randint(40, 130)), "group": False, "user": u})
    for name, (gid, members) in groups.items():
        n = {"Family 👨‍👩‍👧": 400, "Shipment crew": 250, "Book club 📚": 300, "Neighborhood Watch": 200}[name]
        chats.append({"jid": gid, "subject": name, "members": members, "n": n, "group": True, "user": None})
    total = sum(ch["n"] for ch in chats)
    k = 0
    while total < 3990:
        ch = chats[4 + (k % 18)]
        ch["n"] += 1
        total += 1
        k += 1
    chat_ix = {ch["subject"] or ch["user"]: i for i, ch in enumerate(chats, start=1)}
    dana_ci, ship_ci = chat_ix["15552013344"], chat_ix["Shipment crew"]
    dana_jid = cj["15552013344"]
    SHIP_DAY = D("2026-04-03")

    specs = []
    for ci, ch in enumerate(chats, start=1):
        excl = frozenset({SHIP_DAY}) if ci == ship_ci else frozenset()
        for _ in range(ch["n"]):
            ts = rand_ts(rng, exclude=excl)
            fm = int(rng.random() < (0.3 if ch["group"] else 0.5))
            sender = 0 if fm or not ch["group"] else rng.choice(ch["members"])
            specs.append([ts, ci, fm, sender, None, None])
    for txt, who in [("Container 4471 cleared customs this morning", 1), ("Truck leaves dock B at 2", 0),
                     ("who's signing for the pallets?", 2), ("I'll sign, I'm on site", 0),
                     ("Seal number is 88213-K, don't lose the paperwork", 3), ("Driver says 40 min out", 4),
                     ("Copy. Gate code is 4471#", 0), ("Done. All 12 pallets in bay 3", 1)]:
        members = chats[ship_ci - 1]["members"]
        fm = int(who == 0)
        specs.append([rand_ts(rng, SHIP_DAY), ship_ci, fm, 0 if fm else members[who - 1], "text", txt])
    specs.sort(key=lambda s: (s[0], s[1]))

    seen_group = set()
    msg_rows, media_rows, loc_rows, quoted_rows, link_rows, receipt_rows, fts_rows = [], [], [], [], [], [], []
    last_by_chat = {}
    media_seq = 0
    for mid, (ts, ci, fm, sender, kind, payload) in enumerate(specs, start=1):
        ch = chats[ci - 1]
        if kind is None:
            if ch["group"] and ci not in seen_group:
                kind = "system"
            else:
                r = rng.random()
                allow_loc = ci != dana_ci and sender != dana_jid
                if r < 0.75:
                    kind = "text"
                elif r < 0.83:
                    kind = "image"
                elif r < 0.88:
                    kind = "audio"
                elif r < 0.91:
                    kind = "video"
                elif r < 0.93:
                    kind = "document"
                elif r < 0.95:
                    kind = "sticker"
                elif r < 0.975:
                    kind = "deleted"
                elif r < 0.985 and allow_loc:
                    kind = "location"
                elif ch["group"] and r < 0.99:
                    kind = "system"
                else:
                    kind = "text"
        if ch["group"]:
            seen_group.add(ci)
        if kind == "system":
            fm, sender = 0, sender or ch["members"][0]
        mtype = {"text": 0, "image": 1, "audio": 2, "video": 3, "location": 5, "system": 7, "document": 9,
                 "deleted": 15, "sticker": 20}[kind]
        tms = unix_ms(ts, rng)
        text = None
        if kind == "text":
            text = payload or rng.choice(PHRASES)
            if payload is None and rng.random() < 0.03:
                text = rng.choice(["check this https://maps.app.goo.gl/" + hexs(rng, 10), "https://www.dhl.com/track?id=" + str(rng.randrange(10**9, 10**10)),
                                   "lol https://youtu.be/" + hexs(rng, 11)])
                link_rows.append((ci, mid))
        elif kind == "image" and rng.random() < 0.25:
            text = rng.choice(["look at this", "the new place", "📸", "receipt"])
        msg_rows.append({"_id": mid, "chat_row_id": ci, "from_me": fm, "key_id": hexs(rng, 20, True) if fm else ("3A" + hexs(rng, 18, True)),
                         "sender_jid_row_id": sender if ch["group"] else 0, "status": 13 if fm else (6 if kind == "system" else 0),
                         "broadcast": 0, "recipient_count": len(ch["members"]) if fm else 0, "participant_hash": None,
                         "origination_flags": 0, "origin": 0, "timestamp": tms,
                         "received_timestamp": tms + rng.randrange(200, 4000) if not fm else tms,
                         "receipt_server_timestamp": tms + rng.randrange(100, 900) if fm else -1,
                         "message_type": mtype, "text_data": text, "starred": int(rng.random() < 0.01),
                         "lookup_tables": 0, "message_add_on_flags": 0, "sort_id": mid})
        if text and kind == "text":
            fts_rows.append((mid, text, f"{jids[ch['jid'] - 1][0]}", "0"))
        if kind in ("image", "audio", "video", "document", "sticker"):
            media_seq += 1
            date = ymd(ts)
            sent = "Sent/" if fm else ""
            wa = f"WA{media_seq % 10000:04d}"
            if kind == "image":
                fp, mime, name, dur = f"Media/WhatsApp Images/{sent}IMG-{date}-{wa}.jpg", "image/jpeg", None, 0
            elif kind == "audio":
                week = dt.datetime.fromtimestamp(ts, UTC).strftime("%Y%W")
                fp, mime, name, dur = f"Media/WhatsApp Voice Notes/{week}/PTT-{date}-{wa}.opus", "audio/ogg; codecs=opus", None, rng.randint(2, 180)
            elif kind == "video":
                fp, mime, name, dur = f"Media/WhatsApp Video/{sent}VID-{date}-{wa}.mp4", "video/mp4", None, rng.randint(3, 240)
            elif kind == "document":
                name = rng.choice(["bill_of_lading_4471.pdf", "rates_2026.xlsx", "scan0042.pdf", "agenda.docx", "manifest.pdf"])
                fp, mime, dur = f"Media/WhatsApp Documents/{sent}{name}", "application/pdf" if name.endswith(".pdf") else "application/octet-stream", 0
            else:
                fp, mime, name, dur = f"Media/WhatsApp Stickers/{hexs(rng, 40, True)}.webp", "image/webp", None, 0
            media_rows.append({"message_row_id": mid, "chat_row_id": ci, "autotransfer_retry_enabled": 0, "transferred": 1,
                               "file_path": fp if rng.random() > 0.05 else None, "file_size": rng.randrange(8_000, 30_000_000),
                               "media_key": bytes(rng.getrandbits(8) for _ in range(32)), "media_key_timestamp": ts,
                               "width": 1600 if kind == "image" else 0, "height": 1200 if kind == "image" else 0,
                               "direct_path": f"/v/t62.7118-24/{rng.randrange(10**8, 10**9)}_n.enc?ccb=11-4",
                               "mime_type": mime, "media_name": name, "file_hash": hexs(rng, 43),
                               "media_duration": dur, "page_count": rng.randint(1, 9) if kind == "document" else 0,
                               "enc_file_hash": hexs(rng, 43), "is_animated_sticker": 0})
        if kind == "location":
            lat, lon = round(40.6 + rng.random() * 0.2, 6), round(-74.2 + rng.random() * 0.2, 6)
            loc_rows.append({"message_row_id": mid, "chat_row_id": ci, "latitude": lat, "longitude": lon,
                             "place_name": rng.choice([None, "Port Newark", "Starbucks", "Penn Station"]),
                             "place_address": None, "url": None, "live_location_share_duration": 0,
                             "live_location_sequence_number": 0, "map_download_status": 0})
        if kind == "text" and ci in last_by_chat and rng.random() < 0.04:
            pm = last_by_chat[ci]
            quoted_rows.append({"message_row_id": mid, "chat_row_id": ci, "parent_message_chat_row_id": ci,
                                "from_me": pm["from_me"], "sender_jid_row_id": pm["sender_jid_row_id"], "key_id": pm["key_id"],
                                "timestamp": pm["timestamp"], "message_type": pm["message_type"], "origin": 0,
                                "text_data": pm["text_data"], "lookup_tables": 0})
        if fm and ch["group"] and rng.random() < 0.3:
            for mj in ch["members"]:
                rts = later(ts, rng, 1, 3000)
                receipt_rows.append({"message_row_id": mid, "receipt_user_jid_row_id": mj, "receipt_timestamp": unix_ms(rts, rng),
                                     "read_timestamp": unix_ms(later(rts, rng, 1, 3000), rng) if rng.random() < .7 else 0, "played_timestamp": 0})
        if kind in ("text", "image"):
            last_by_chat[ci] = msg_rows[-1]
    for row in msg_rows:
        insert(cur, "message", row)
    for row in media_rows:
        insert(cur, "message_media", row)
    for row in loc_rows:
        insert(cur, "message_location", row)
    for row in quoted_rows:
        insert(cur, "message_quoted", row)
    for li, (ci, mid) in enumerate(link_rows, start=1):
        insert(cur, "message_link", {"_id": li, "chat_row_id": ci, "message_row_id": mid, "link_index": 0})
    for row in receipt_rows:
        insert(cur, "receipt_user", row)
    for mid, text, fj, ns in fts_rows:
        cur.execute("INSERT INTO message_ftsv2(docid, content, fts_jid, fts_namespace) VALUES (?,?,?,?)", (mid, text, fj, ns))
    for row in msg_rows:
        if row["message_type"] == 7:
            insert(cur, "message_system", {"message_row_id": row["_id"], "action_type": rng.choice([11, 12, 20])})
        if row["message_type"] == 15:
            insert(cur, "message_revoked", {"message_row_id": row["_id"], "revoked_key_id": row["key_id"],
                                            "admin_jid_row_id": 0, "revoke_timestamp": row["timestamp"] + rng.randrange(1000, 60000)})
    # chats
    for ci, ch in enumerate(chats, start=1):
        rows = [r for r in msg_rows if r["chat_row_id"] == ci]
        first, last = rows[0], rows[-1]
        insert(cur, "chat", {"_id": ci, "jid_row_id": ch["jid"], "hidden": 0, "subject": ch["subject"],
                             "created_timestamp": first["timestamp"] if ch["group"] else None,
                             "display_message_row_id": last["_id"], "last_message_row_id": last["_id"],
                             "last_read_message_row_id": last["_id"], "last_read_receipt_sent_message_row_id": last["_id"],
                             "last_important_message_row_id": 1 if ch["group"] else None, "archived": int(rng.random() < 0.1),
                             "sort_timestamp": last["timestamp"], "mod_tag": 0, "gen": 0.0, "spam_detection": 0,
                             "unseen_message_count": 0, "unseen_missed_calls_count": 0, "unseen_row_count": 0,
                             "plaintext_disabled": 1, "ephemeral_expiration": 0, "group_type": 0,
                             "last_read_message_sort_id": last["_id"], "display_message_sort_id": last["_id"],
                             "last_message_sort_id": last["_id"], "history_sync_progress": 0})
        if ch["group"]:
            ct = first["timestamp"] // 1000
            for rank, mj in enumerate(ch["members"]):
                insert(cur, "group_participant_user", {"group_jid_row_id": ch["jid"], "user_jid_row_id": mj,
                                                       "rank": 2 if rank == 0 else 0, "pending": 0,
                                                       "add_timestamp": unix_ms(later(ct, rng, 0, 600), rng), "label": None})
    # calls
    call_specs = []
    others = [u for u in WA_CONTACTS if u not in ("15559087766",)]
    for _ in range(64):
        call_specs.append((rand_ts(rng), rng.choice(others), rng.random() < .5, rng.random() < .25))
    for _ in range(6):
        call_specs.append((rand_ts(rng), "15559087766", rng.random() < .5, True))
    for _ in range(4):
        call_specs.append((rand_ts(rng), "15559087766", rng.random() < .5, False))
    for u in ["15556120044", "15552013344", "447700900456"]:
        call_specs.append((rand_ts_between(rng, "2026-10-01", "2026-10-31"), u, True, True))
    for _ in range(3):
        call_specs.append((rand_ts_between(rng, "2026-10-01", "2026-10-31"), rng.choice(others), False, False))
    call_specs.sort()
    for i, (ts, u, fm, video) in enumerate(call_specs, start=1):
        answered = rng.random() < 0.7
        dur = rng.randint(15, 3200) if answered else 0
        result = 5 if answered else rng.choice([2, 4])
        insert(cur, "call_log", {"_id": i, "jid_row_id": cj[u], "from_me": int(fm), "call_id": hexs(rng, 32, True),
                                 "transaction_id": rng.randrange(1, 2**31), "timestamp": unix_ms(ts, rng), "video_call": int(video),
                                 "duration": dur, "call_result": result, "is_dnd_mode_on": 0,
                                 "bytes_transferred": dur * rng.randint(8000, 60000) if dur else 0, "group_jid_row_id": 0,
                                 "is_joinable_group_call": 0, "call_creator_device_jid_row_id": 0, "call_link_row_id": 0,
                                 "call_type": 0, "offer_silence_reason": 0})
    insert(cur, "labels", {"label_name": "New customer", "predefined_id": 1, "color_id": 1, "sort_id": 1, "type": 0})
    insert(cur, "quick_replies", {"title": "/addr", "content": "Bay 3, Port Newark terminal", "usage_count": 4})
    con.commit()
    con.close()


# ================================================================ 4. Skype main.db
SKYPE_COLUMNS = {
    "DbMeta": "key TEXT NOT NULL PRIMARY KEY, value TEXT",
    "AppSchemaVersion": "ClientVersion TEXT NOT NULL, SQLiteSchemaVersion INTEGER NOT NULL, SchemaUpdateType INTEGER NOT NULL",
    "Contacts": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, type INTEGER, skypename TEXT, pstnnumber TEXT, aliases TEXT, fullname TEXT, birthday INTEGER, gender INTEGER, languages TEXT, country TEXT, province TEXT, city TEXT, phone_home TEXT, phone_office TEXT, phone_mobile TEXT, emails TEXT, hashed_emails TEXT, homepage TEXT, about TEXT, avatar_image BLOB, mood_text TEXT, rich_mood_text TEXT, timezone INTEGER, capabilities BLOB, profile_timestamp INTEGER, nrof_authed_buddies INTEGER, ipcountry TEXT, avatar_timestamp INTEGER, mood_timestamp INTEGER, received_authrequest TEXT, authreq_timestamp INTEGER, lastonline_timestamp INTEGER, availability INTEGER, displayname TEXT, refreshing INTEGER, given_authlevel INTEGER, given_displayname TEXT, assigned_speeddial TEXT, assigned_comment TEXT, alertstring TEXT, lastused_timestamp INTEGER, authrequest_count INTEGER, assigned_phone1 TEXT, assigned_phone1_label TEXT, assigned_phone2 TEXT, assigned_phone2_label TEXT, assigned_phone3 TEXT, assigned_phone3_label TEXT, buddystatus INTEGER, isauthorized INTEGER, popularity_ord INTEGER, external_id TEXT, external_system_id TEXT, isblocked INTEGER, authorization_certificate BLOB, certificate_send_count INTEGER, account_modification_serial_nr INTEGER, saved_directory_blob BLOB, nr_of_buddies INTEGER, server_synced INTEGER, contactlist_track INTEGER, last_used_networktime INTEGER, authorized_time INTEGER, sent_authrequest TEXT, sent_authrequest_time INTEGER, sent_authrequest_serial INTEGER, buddyblob BLOB, cbl_future BLOB, node_capabilities INTEGER, revoked_auth INTEGER, added_in_shared_group INTEGER, in_shared_group INTEGER, authreq_history BLOB, profile_attachments BLOB, stack_version INTEGER, offline_authreq_id INTEGER, node_capabilities_and INTEGER, authreq_crc INTEGER, authreq_src INTEGER, pop_score INTEGER, authreq_nodeinfo BLOB, main_phone TEXT, unified_servants TEXT, phone_home_normalized TEXT, phone_office_normalized TEXT, phone_mobile_normalized TEXT, sent_authrequest_initmethod INTEGER, authreq_initmethod INTEGER, verified_email BLOB, verified_company BLOB, sent_authrequest_extrasbitmask INTEGER, liveid_cid TEXT, extprop_seen_birthday INTEGER, extprop_sms_target INTEGER, extprop_external_data TEXT, extprop_must_hide_avatar INTEGER, mutual_friend_count INTEGER, network_availability INTEGER, avatar_hiresurl TEXT, avatar_hiresurl_new TEXT, avatar_url TEXT, avatar_url_new TEXT, dirblob_last_search_time INTEGER, firstname TEXT, lastname TEXT, is_auto_buddy INTEGER, group_membership INTEGER, is_mobile INTEGER, is_trusted INTEGER, extprop_contact_ab_uuid TEXT",
    "Accounts": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, status INTEGER, pwdchangestatus INTEGER, logoutreason INTEGER, commitstatus INTEGER, suggested_skypename TEXT, skypeout_balance_currency TEXT, skypeout_balance INTEGER, skypeout_precision INTEGER, skypein_numbers TEXT, subscriptions TEXT, cblsyncstatus INTEGER, offline_callforward TEXT, chat_policy INTEGER, skype_call_policy INTEGER, pstn_call_policy INTEGER, avatar_policy INTEGER, buddycount_policy INTEGER, timezone_policy INTEGER, webpresence_policy INTEGER, phonenumbers_policy INTEGER, voicemail_policy INTEGER, authrequest_policy INTEGER, ad_policy INTEGER, partner_optedout TEXT, service_provider_info TEXT, registration_timestamp INTEGER, nr_of_other_instances INTEGER, partner_channel_status TEXT, flamingo_xmpp_status INTEGER, federated_presence_policy INTEGER, liveid_membername TEXT, roaming_history_enabled INTEGER, cobrand_id INTEGER, owner_under_legal_age INTEGER, type INTEGER, skypename TEXT, pstnnumber TEXT, fullname TEXT, birthday INTEGER, gender INTEGER, languages TEXT, country TEXT, province TEXT, city TEXT, phone_home TEXT, phone_office TEXT, phone_mobile TEXT, emails TEXT, homepage TEXT, about TEXT, profile_timestamp INTEGER, received_authrequest TEXT, displayname TEXT, refreshing INTEGER, given_authlevel INTEGER, aliases TEXT, authreq_timestamp INTEGER, mood_text TEXT, timezone INTEGER, nrof_authed_buddies INTEGER, ipcountry TEXT, given_displayname TEXT, availability INTEGER, lastonline_timestamp INTEGER, capabilities BLOB, avatar_image BLOB, assigned_speeddial TEXT, lastused_timestamp INTEGER, authrequest_count INTEGER, assigned_comment TEXT, alertstring TEXT, avatar_timestamp INTEGER, mood_timestamp INTEGER, rich_mood_text TEXT, synced_email BLOB, set_availability INTEGER, options_change_future BLOB, cbl_profile_blob BLOB, authorized_time INTEGER, sent_authrequest TEXT, sent_authrequest_time INTEGER, sent_authrequest_serial INTEGER, buddyblob BLOB, cbl_future BLOB, node_capabilities INTEGER, node_capabilities_and INTEGER, revoked_auth INTEGER, added_in_shared_group INTEGER, in_shared_group INTEGER, authreq_history BLOB, profile_attachments BLOB, stack_version INTEGER, offline_authreq_id INTEGER, verified_email BLOB, verified_company BLOB, uses_jcs INTEGER",
    "Conversations": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, identity TEXT, type INTEGER, live_host TEXT, live_start_timestamp INTEGER, live_is_muted INTEGER, alert_string TEXT, is_bookmarked INTEGER, given_displayname TEXT, displayname TEXT, local_livestatus INTEGER, inbox_timestamp INTEGER, inbox_message_id INTEGER, unconsumed_suppressed_messages INTEGER, unconsumed_normal_messages INTEGER, unconsumed_elevated_messages INTEGER, unconsumed_messages_voice INTEGER, active_vm_id INTEGER, context_horizon INTEGER, consumption_horizon INTEGER, last_activity_timestamp INTEGER, active_invoice_message INTEGER, spawned_from_convo_id INTEGER, pinned_order INTEGER, creator TEXT, creation_timestamp INTEGER, my_status INTEGER, opt_joining_enabled INTEGER, opt_access_token TEXT, opt_entry_level_rank INTEGER, opt_disclose_history INTEGER, opt_history_limit_in_days INTEGER, opt_admin_only_activities INTEGER, passwordhint TEXT, meta_name TEXT, meta_topic TEXT, meta_guidelines TEXT, meta_picture BLOB, picture TEXT, is_p2p_migrated INTEGER, premium_video_status INTEGER, premium_video_is_grace_period INTEGER, guid TEXT, dialog_partner TEXT, meta_description TEXT, premium_video_sponsor_list TEXT, mcr_caller TEXT, chat_dbid INTEGER, history_horizon INTEGER, history_sync_state TEXT, thread_version TEXT, consumption_horizon_set_at INTEGER, alt_identity TEXT, extprop_profile_height INTEGER, extprop_chat_width INTEGER, extprop_chat_left_margin INTEGER, extprop_chat_right_margin INTEGER, extprop_entry_height INTEGER, extprop_windowpos_x INTEGER, extprop_windowpos_y INTEGER, extprop_windowpos_w INTEGER, extprop_windowpos_h INTEGER, extprop_window_maximized INTEGER, extprop_window_detached INTEGER, last_message_id INTEGER, is_blocked INTEGER, picture_url TEXT",
    "Participants": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, convo_id INTEGER, identity TEXT, rank INTEGER, requested_rank INTEGER, text_status INTEGER, voice_status INTEGER, video_status INTEGER, live_identity TEXT, live_price_for_me TEXT, live_fwd_identities TEXT, live_start_timestamp INTEGER, sound_level INTEGER, debuginfo TEXT, next_redial_time INTEGER, nrof_redials_left INTEGER, last_voice_error TEXT, quality_problems TEXT, live_type INTEGER, live_country TEXT, transferred_by TEXT, transferred_to TEXT, adder TEXT, last_leavereason INTEGER, is_premium_video_sponsor INTEGER, is_multiparty_video_capable INTEGER, live_identity_to_use TEXT, livesession_recovery_in_progress INTEGER, is_multiparty_video_updatable INTEGER, real_identity TEXT, extprop_default_identity INTEGER, live_ip_address TEXT, live_voicechannel INTEGER, read_horizon INTEGER, is_seamlessly_upgraded_conversation INTEGER, live_session_guid TEXT",
    "Messages": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, convo_id INTEGER, chatname TEXT, author TEXT, from_dispname TEXT, author_was_live INTEGER, guid BLOB, dialog_partner TEXT, timestamp INTEGER, type INTEGER, sending_status INTEGER, consumption_status INTEGER, edited_by TEXT, edited_timestamp INTEGER, param_key INTEGER, param_value INTEGER, body_xml TEXT, identities TEXT, reason TEXT, leavereason INTEGER, participant_count INTEGER, error_code INTEGER, chatmsg_type INTEGER, chatmsg_status INTEGER, body_is_rawxml INTEGER, oldoptions INTEGER, newoptions INTEGER, newrole INTEGER, pk_id INTEGER, crc INTEGER, remote_id INTEGER, call_guid TEXT, extprop_contact_review_date TEXT, extprop_contact_received_stamp INTEGER, extprop_contact_reviewed INTEGER, option_bits INTEGER, server_id INTEGER, annotation_version INTEGER, timestamp__ms INTEGER, language TEXT, bots_settings TEXT, reaction_thread TEXT, content_flags INTEGER",
    "Calls": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, begin_timestamp INTEGER, topic TEXT, is_muted INTEGER, is_unseen_missed INTEGER, host_identity TEXT, mike_status INTEGER, duration INTEGER, soundlevel INTEGER, access_token TEXT, active_members INTEGER, is_active INTEGER, name TEXT, video_disabled INTEGER, joined_existing INTEGER, server_identity TEXT, vaa_input_status INTEGER, is_incoming INTEGER, is_conference INTEGER, is_on_hold INTEGER, start_timestamp INTEGER, quality_problems TEXT, current_video_audience TEXT, premium_video_status INTEGER, premium_video_is_grace_period INTEGER, is_premium_video_sponsor INTEGER, premium_video_sponsor_list TEXT, old_members BLOB, partner_handle TEXT, partner_dispname TEXT, type INTEGER, status INTEGER, failurereason INTEGER, failurecode INTEGER, pstn_number TEXT, old_duration INTEGER, conf_participants BLOB, pstn_status TEXT, members BLOB, conv_dbid INTEGER, forwarding_destination_type TEXT, incoming_type TEXT, onbehalfof TEXT, transferor_type TEXT, transfer_failure_reason INTEGER, endpoint_details TEXT, extprop_hide_from_history INTEGER, technology INTEGER, meeting_details TEXT, platform_type TEXT, caller_mri_identity TEXT, member_count_changed INTEGER",
    "CallMembers": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, identity TEXT, dispname TEXT, languages TEXT, call_duration INTEGER, price_per_minute INTEGER, price_precision INTEGER, price_currency TEXT, payment_category TEXT, type INTEGER, status INTEGER, failurereason INTEGER, sounderror_code INTEGER, soundlevel INTEGER, pstn_statustext TEXT, pstn_feedback TEXT, forward_targets TEXT, forwarded_by TEXT, debuginfo TEXT, videostatus INTEGER, target_identity TEXT, mike_status INTEGER, is_read_only INTEGER, quality_status INTEGER, call_name TEXT, transfer_status INTEGER, transfer_active INTEGER, transferred_by TEXT, transferred_to TEXT, guid TEXT, next_redial_time INTEGER, nrof_redials_done INTEGER, nrof_redials_left INTEGER, transfer_topic TEXT, real_identity TEXT, start_timestamp INTEGER, is_conference INTEGER, quality_problems TEXT, identity_type INTEGER, country TEXT, creation_timestamp INTEGER, stats_xml TEXT, is_premium_video_sponsor INTEGER, is_multiparty_video_capable INTEGER, recovery_in_progress INTEGER, nonse_word TEXT, nr_of_delivered_push_notifications INTEGER, call_session_guid TEXT, version_string TEXT, ip_address TEXT, is_video_codec_compatible INTEGER, group_calling_capabilities INTEGER, mri_identity TEXT, is_seamlessly_upgraded_call INTEGER, voicechannel INTEGER, video_count_changed INTEGER, is_active_speaker INTEGER, dominant_speaker_rank INTEGER, endpoint_details TEXT, endpoint_type INTEGER, call_db_id INTEGER, admit_failure_reason INTEGER, capabilities INTEGER",
    "Transfers": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, type INTEGER, partner_handle TEXT, partner_dispname TEXT, status INTEGER, failurereason INTEGER, starttime INTEGER, finishtime INTEGER, filepath TEXT, filename TEXT, filesize TEXT, bytestransferred TEXT, bytespersecond INTEGER, chatmsg_guid BLOB, chatmsg_index INTEGER, convo_id INTEGER, pk_id INTEGER, nodeid BLOB, last_activity INTEGER, flags INTEGER, old_status INTEGER, old_filepath INTEGER, accepttime INTEGER, parent_id INTEGER, offer_send_list TEXT, extprop_localfilename TEXT, extprop_hide_from_history INTEGER, extprop_window_visible INTEGER, extprop_handled_by_chat INTEGER",
    "Voicemails": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, type INTEGER, partner_handle TEXT, partner_dispname TEXT, status INTEGER, failurereason INTEGER, subject TEXT, timestamp INTEGER, duration INTEGER, allowed_duration INTEGER, playback_progress INTEGER, convo_id INTEGER, chatmsg_guid BLOB, notification_id INTEGER, flags INTEGER, size INTEGER, path TEXT, failures INTEGER, vflags INTEGER, xmsg TEXT, extprop_hide_from_history INTEGER",
    "SMSes": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, type INTEGER, outgoing_reply_type INTEGER, status INTEGER, failurereason INTEGER, is_failed_unseen INTEGER, timestamp INTEGER, price INTEGER, price_precision INTEGER, price_currency TEXT, reply_to_number TEXT, target_numbers TEXT, target_statuses BLOB, body TEXT, chatmsg_id INTEGER, identity TEXT, notification_id INTEGER, event_flags INTEGER, reply_id_number TEXT, convo_name TEXT, extprop_hide_from_history INTEGER, extprop_extended INTEGER",
    "Videos": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, status INTEGER, error TEXT, debuginfo TEXT, dimensions TEXT, media_type INTEGER, duration_1080 INTEGER, duration_720 INTEGER, duration_hqv INTEGER, duration_vgad2 INTEGER, duration_ltvgad2 INTEGER, timestamp INTEGER, hq_present INTEGER, duration_ss INTEGER, ss_timestamp INTEGER, convo_id INTEGER, device_path TEXT",
    "ContactGroups": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, type INTEGER, custom_group_id INTEGER, given_displayname TEXT, nrofcontacts INTEGER, nrofcontacts_online INTEGER, given_sortorder INTEGER, type_old INTEGER, proposer TEXT, description TEXT, associated_chat TEXT, members TEXT, cbl_id INTEGER, cbl_blob BLOB, fixed INTEGER, keep_sharedgroup_contacts INTEGER, chats TEXT, extprop_is_hidden INTEGER, extprop_sortorder_value INTEGER, extprop_is_expanded INTEGER",
    "Chats": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, name TEXT, options INTEGER, friendlyname TEXT, description TEXT, timestamp INTEGER, activity_timestamp INTEGER, dialog_partner TEXT, adder TEXT, type INTEGER, mystatus INTEGER, myrole INTEGER, posters TEXT, participants TEXT, applicants TEXT, banned_users TEXT, name_text TEXT, topic TEXT, topic_xml TEXT, guidelines TEXT, picture BLOB, alertstring TEXT, is_bookmarked INTEGER, passwordhint TEXT, unconsumed_suppressed_msg INTEGER, unconsumed_normal_msg INTEGER, unconsumed_elevated_msg INTEGER, unconsumed_msg_voice INTEGER, activemembers TEXT, state_data BLOB, lifesigns INTEGER, last_change INTEGER, first_unread_message INTEGER, pk_type INTEGER, dbpath TEXT, split_friendlyname TEXT, conv_dbid INTEGER",
    "ChatMembers": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, chatname TEXT, identity TEXT, role INTEGER, is_active INTEGER, cur_activities INTEGER, adder TEXT",
    "Alerts": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, timestamp INTEGER, partner_name TEXT, is_unseen INTEGER, partner_id INTEGER, partner_event TEXT, partner_history TEXT, partner_header TEXT, partner_logo TEXT, message_content TEXT, message_footer TEXT, meta_expiry INTEGER, message_header_caption TEXT, message_header_title TEXT, message_header_subject TEXT, message_header_cancel TEXT, message_header_later TEXT, message_button_caption TEXT, message_button_uri TEXT, message_type INTEGER, window_size INTEGER, notification_id INTEGER, extprop_hide_from_history INTEGER, chatmsg_guid BLOB, event_flags INTEGER",
    "MediaDocuments": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, storage_document_id INTEGER, status INTEGER, doc_type INTEGER, uri TEXT, original_name TEXT, title TEXT, description TEXT, thumbnail_url TEXT, web_url TEXT, mime_type TEXT, type TEXT, service TEXT, consumption_status INTEGER, convo_id INTEGER, message_id INTEGER, sending_status INTEGER, ams_id TEXT",
    "LegacyMessages": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER",
    "VideoMessages": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, qik_id BLOB, attached_msg_ids TEXT, sharing_id TEXT, status INTEGER, vod_status INTEGER, vod_path TEXT, local_path TEXT, public_link TEXT, progress INTEGER, title TEXT, description TEXT, author TEXT, creation_timestamp INTEGER, type TEXT",
    "MessageAnnotations": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, message_id INTEGER, type INTEGER, key TEXT, value TEXT, author TEXT, timestamp INTEGER, status INTEGER",
    "Translators": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER",
    "tracker_segments": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER",
    "ContentSharings": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER, call_id INTEGER, identity TEXT, status INTEGER, sharing_id TEXT, state TEXT, failurereason INTEGER, failurecode INTEGER, failuresubcode INTEGER",
    "PriceQuotes": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER",
    "DataChannels": "id INTEGER NOT NULL PRIMARY KEY, is_permanent INTEGER",
}
SKYPE_INDEXES = """
CREATE INDEX IX_Contacts_skypename ON Contacts(skypename);
CREATE INDEX IX_Contacts_pstnnumber ON Contacts(pstnnumber);
CREATE INDEX IX_Conversations_identity ON Conversations(identity);
CREATE INDEX IX_Conversations_inbox_timestamp ON Conversations(inbox_timestamp);
CREATE INDEX IX_Participants_convo_id ON Participants(convo_id);
CREATE INDEX IX_Messages_chatname ON Messages(chatname);
CREATE INDEX IX_Messages_timestamp ON Messages(timestamp);
CREATE INDEX IX_Messages_convo_id_timestamp ON Messages(convo_id, timestamp);
CREATE INDEX IX_Messages_author ON Messages(author);
CREATE INDEX IX_Calls_begin_timestamp ON Calls(begin_timestamp);
CREATE INDEX IX_CallMembers_call_db_id ON CallMembers(call_db_id);
CREATE INDEX IX_Transfers_partner_handle ON Transfers(partner_handle);
CREATE INDEX IX_Transfers_convo_id ON Transfers(convo_id);
CREATE INDEX IX_Chats_name ON Chats(name);
CREATE INDEX IX_ChatMembers_chatname ON ChatMembers(chatname);
"""

ME_SKYPE = "live:jordan.doe_1"


def build_skype(path: Path):
    rng = random.Random(4004)
    con = fresh_db(path)
    cur = con.cursor()
    for t, cols in SKYPE_COLUMNS.items():
        cur.execute(f"CREATE TABLE {t} ({cols})")
    cur.executescript(SKYPE_INDEXES)
    for k, v in [("SchemaVersion", "2415"), ("ClientVersion", "7.41.0.101"), ("DbConvertedVersion", "8.0")]:
        insert(cur, "DbMeta", {"key": k, "value": v})
    insert(cur, "AppSchemaVersion", {"ClientVersion": "7.41.0.101", "SQLiteSchemaVersion": 2415, "SchemaUpdateType": 2})
    insert(cur, "Accounts", {"id": 1, "is_permanent": 1, "status": 7, "skypename": ME_SKYPE, "fullname": "Jordan Doe",
                             "displayname": "Jordan Doe", "liveid_membername": "jdoe.private@outlook.com",
                             "country": "us", "city": "Newark", "languages": "en", "registration_timestamp": rand_ts(rng),
                             "profile_timestamp": rand_ts(rng), "type": 1, "availability": 2, "emails": "jdoe.private@outlook.com",
                             "skypeout_balance_currency": "USD", "skypeout_balance": 0, "skypeout_precision": 2,
                             "cblsyncstatus": 3, "chat_policy": 1, "skype_call_policy": 1, "roaming_history_enabled": 1})
    contacts = [
        ("live:mwebb_77", "Marcus Webb", "Marcus", "Webb", "us", "Jersey City"),
        ("priya.n.1988", "Priya Natarajan", "Priya", "Natarajan", "us", "Edison"),
        ("live:tkowalski", "Tom Kowalski", "Tom", "Kowalski", "us", "Newark"),
        ("dhendricks_dad", "Dale Hendricks", "Dale", "Hendricks", "us", "Scranton"),
        ("live:.cid.4f2a9c81d03b7e65", None, None, None, None, None),
        ("anna.k.berlin", "Anna Krause", "Anna", "Krause", "de", "Berlin"),
        ("live:sofia.r", "Sofia Ramirez", "Sofia", "Ramirez", "mx", "Monterrey"),
        ("jlee_designs", "Jason Lee", "Jason", "Lee", "us", "Hoboken"),
        ("live:carlos.m.88", "Carlos Mendes", "Carlos", "Mendes", "br", "São Paulo"),
        ("echo123", "Echo / Sound Test Service", None, None, None, None),
    ]
    for _ in range(30):
        first = rng.choice(["Alex", "Sam", "Chris", "Jamie", "Taylor", "Morgan", "Pat", "Drew", "Kim", "Lee", "Ravi", "Olga", "Nina", "Omar", "Ivy"])
        last = rng.choice(["Smith", "Brown", "Nguyen", "Patel", "Garcia", "Cohen", "Novak", "Okafor", "Silva", "Rossi", "Haddad", "Larsen"])
        sk = rng.choice([f"live:{first.lower()}{last.lower()[:3]}{rng.randint(1, 99)}", f"{first.lower()}.{last.lower()}{rng.randint(70, 99)}"])
        contacts.append((sk, f"{first} {last}", first, last, rng.choice(["us", "us", "gb", "ca", "in"]), None))
    for cid, (sk, full, fn, ln, ctry, city) in enumerate(contacts, start=1):
        insert(cur, "Contacts", {"id": cid, "is_permanent": 1, "type": 1, "skypename": sk, "fullname": full,
                                 "displayname": full or sk, "firstname": fn, "lastname": ln, "country": ctry, "city": city,
                                 "birthday": int(f"{rng.randint(1960, 2001)}{rng.randint(1, 12):02d}{rng.randint(1, 28):02d}") if rng.random() < .4 else None,
                                 "gender": rng.choice([None, 1, 2]), "languages": "en" if ctry in ("us", "gb", "ca") else None,
                                 "phone_mobile": f"+1555{rng.randrange(1000000, 9999999)}" if rng.random() < .25 else None,
                                 "profile_timestamp": rand_ts(rng), "lastonline_timestamp": rand_ts(rng) if rng.random() < .5 else None,
                                 "isauthorized": 1, "isblocked": 0, "buddystatus": 3, "availability": rng.choice([0, 1, 2, 7]),
                                 "mood_text": rng.choice([None, None, "busy", "on vacation 🌴", "WFH"]),
                                 "authorized_time": rand_ts(rng), "popularity_ord": rng.randint(0, 50), "main_phone": None,
                                 "server_synced": 1, "is_mobile": 0, "is_trusted": 1})
    insert(cur, "Contacts", {"id": len(contacts) + 1, "is_permanent": 1, "type": 2, "skypename": None, "pstnnumber": "+15552013344",
                             "fullname": "Dana Ruiz", "displayname": "Dana Ruiz", "isauthorized": 1, "buddystatus": 3})
    dispname = {sk: (full or sk) for sk, full, *_ in contacts}
    dispname[ME_SKYPE] = "Jordan Doe"
    short_disp = dict(dispname)
    short_disp["live:mwebb_77"] = "Marcus"

    # conversations
    convs = []  # dict(identity, type, displayname, members, n)
    dialog_partners = [c[0] for c in contacts[:9]] + [c[0] for c in contacts[10:31]]
    sizes = {"live:mwebb_77": 120, "priya.n.1988": 150, "live:tkowalski": 110, "dhendricks_dad": 90}
    for sk in dialog_partners:
        convs.append({"identity": sk, "type": 1, "displayname": dispname[sk], "members": [sk], "n": sizes.get(sk, rng.randint(25, 60))})
    falcon = ["priya.n.1988", "live:tkowalski", "jlee_designs", "anna.k.berlin", contacts[12][0]]
    convs.append({"identity": f"19:{hexs(rng, 32)}@thread.skype", "type": 2, "displayname": "Project Falcon", "members": falcon, "n": 300})
    convs.append({"identity": f"19:{hexs(rng, 32)}@thread.skype", "type": 2, "displayname": "Doe family", "members": ["dhendricks_dad", contacts[14][0], contacts[15][0]], "n": 120})
    convs.append({"identity": f"19:{hexs(rng, 32)}@thread.skype", "type": 2, "displayname": "Fantasy league 🏈", "members": [contacts[16][0], contacts[17][0], contacts[18][0], "live:carlos.m.88"], "n": 100})
    total = sum(cv["n"] for cv in convs)
    k = 0
    while total < 2380:
        convs[4 + k % 25]["n"] += 1
        total += 1
        k += 1
    conv_id = {cv["identity"]: i for i, cv in enumerate(convs, start=1)}

    msgs = []  # [ts, convo_idx, author, type, body]
    for ci, cv in enumerate(convs, start=1):
        for _ in range(cv["n"]):
            fm = rng.random() < (0.3 if cv["type"] == 2 else 0.5)
            author = ME_SKYPE if fm else rng.choice(cv["members"])
            r = rng.random()
            typ = 61 if r < 0.95 or author == "live:mwebb_77" else (60 if r < 0.98 else 61)
            msgs.append([rand_ts(rng), ci, author, typ, None])
        if cv["type"] == 2:
            first_ts = min(m[0] for m in msgs if m[1] == ci)
            msgs.append([first_ts - min(60, first_ts % 86400 - DAY_START_H * 3600), ci, ME_SKYPE if cv["displayname"] != "Project Falcon" else "priya.n.1988", 10,
                         "<partlist>" + "".join(f'<part identity="{x}"/>' for x in cv["members"]) + "</partlist>"])

    # calls
    weights = {"priya.n.1988": 9, "live:tkowalski": 6, "dhendricks_dad": 4, "live:mwebb_77": 2}
    partners = dialog_partners
    calls = []
    for _ in range(112):
        p = rng.choices(partners, [weights.get(x, 1) for x in partners])[0]
        calls.append((rand_ts(rng), p, rng.random() < 0.5))
    for _ in range(4):
        calls.append((rand_ts_between(rng, "2026-05-01", "2026-05-31"), rng.choice(partners), rng.random() < 0.5))
    for _ in range(4):
        calls.append((rand_ts(rng), "FALCON", False))
    calls.sort()
    cm_id = 0
    for i, (ts, p, incoming) in enumerate(calls, start=1):
        conf = p == "FALCON"
        members = falcon[:3] if conf else [p]
        answered = rng.random() < 0.8
        base = {"priya.n.1988": 2400, "live:tkowalski": 1800, "dhendricks_dad": 1500}.get(p, 600)
        dur = rng.randint(30, base) if answered else 0
        cv = convs[conv_id[convs[-3]["identity"]] - 1] if conf else convs[conv_id[p] - 1]
        insert(cur, "Calls", {"id": i, "is_permanent": 1, "begin_timestamp": ts, "topic": "Project Falcon" if conf else None,
                              "is_muted": 0, "is_unseen_missed": int(incoming and not answered and rng.random() < .3),
                              "host_identity": (p if incoming else ME_SKYPE) if not conf else "priya.n.1988", "duration": dur,
                              "is_active": 0, "name": f"{1 if not conf else 2}-{ts}", "video_disabled": int(rng.random() < .6),
                              "is_incoming": int(incoming), "is_conference": int(conf), "is_on_hold": 0,
                              "start_timestamp": ts if answered else None, "partner_handle": None, "partner_dispname": None,
                              "conv_dbid": conv_id[cv["identity"]], "old_duration": dur, "member_count_changed": 0})
        for mem in members:
            cm_id += 1
            insert(cur, "CallMembers", {"id": cm_id, "is_permanent": 1, "identity": mem, "dispname": dispname.get(mem, mem),
                                        "call_duration": dur, "type": 1, "status": 13 if answered else rng.choice([8, 10]),
                                        "failurereason": 0 if answered else rng.choice([0, 3, 7]), "videostatus": 1,
                                        "call_name": f"{1 if not conf else 2}-{ts}", "guid": hexs(rng, 32),
                                        "start_timestamp": ts if answered else None, "is_conference": int(conf),
                                        "identity_type": 1, "creation_timestamp": ts, "call_db_id": i})
        if not conf:
            ci = conv_id[p]
            author = p if incoming else ME_SKYPE
            guid = hexs(rng, 32)
            msgs.append([ts, ci, author, 30, f'<partlist type="started" alt=""><part identity="{author}"><name>{dispname.get(author)}</name></part></partlist>', guid])
            if answered:
                msgs.append([later(ts, rng, dur, dur), ci, author, 39, f'<partlist type="ended" alt=""><part identity="{author}"><name>{dispname.get(author)}</name><duration>{dur}</duration></part></partlist>', guid])

    # transfers
    tfiles = ["scan_0042.pdf", "IMG_0412.jpg", "budget_2026.xlsx", "photo.png", "notes.txt", "report_final.docx",
              "site_map.pdf", "screenshot 2026-01-12.png", "song.mp3", "presentation.pptx", "taxes.zip", "logo_v2.ai"]
    transfers = []
    for name, d in [("invoice_2026_03.pdf", "2026-03-11"), ("site_photos.zip", "2025-09-23"),
                    ("contract_v2.docx", "2026-01-08"), ("IMG_0388.jpg", "2026-07-30")]:
        transfers.append((rand_ts(rng, d), "live:mwebb_77", 1, 8, name))
    for _ in range(46):
        p = rng.choice([x for x in dialog_partners if x != "live:mwebb_77"])
        typ = rng.choice([1, 2])
        transfers.append((rand_ts(rng), p, typ, rng.choices([8, 7, 9], [70, 18, 12])[0], rng.choice(tfiles)))
    transfers.sort()
    for i, (ts, p, typ, status, name) in enumerate(transfers, start=1):
        size = rng.randrange(20_000, 60_000_000)
        insert(cur, "Transfers", {"id": i, "is_permanent": 1, "type": typ, "partner_handle": p, "partner_dispname": dispname[p],
                                  "status": status, "failurereason": 0 if status == 8 else (3 if status == 7 else 12),
                                  "starttime": ts, "finishtime": later(ts, rng, 2, 400) if status == 8 else 0,
                                  "filepath": ("C:\\Users\\jdoe\\Downloads\\" + name) if typ == 1 else ("C:\\Users\\jdoe\\Documents\\" + name),
                                  "filename": name, "filesize": str(size), "bytestransferred": str(size if status == 8 else rng.randrange(0, size)),
                                  "bytespersecond": 0, "chatmsg_guid": bytes(rng.getrandbits(8) for _ in range(16)), "chatmsg_index": 0,
                                  "convo_id": conv_id[p], "pk_id": rng.randrange(1, 10**6), "nodeid": bytes(rng.getrandbits(8) for _ in range(8)),
                                  "last_activity": later(ts, rng, 2, 400), "flags": 0, "accepttime": ts if typ == 1 else later(ts, rng, 1, 60)})
        author = p if typ == 1 else ME_SKYPE
        msgs.append([ts, conv_id[p], author, 68, f'<files alt="sent file &quot;{name}&quot;"><file size="{size}" index="0" tid="{rng.randrange(10**9)}">{name}</file></files>'])

    # make sure each dialog's most recent item is an ordinary text message (type 61)
    last_item = {}
    for m in msgs:
        if m[1] not in last_item or m[0] > last_item[m[1]][0]:
            last_item[m[1]] = m
    for ci, m in sorted(last_item.items()):
        if m[3] != 61:
            msgs.append([later(m[0], rng, 1, 120), ci, rng.choice([ME_SKYPE, convs[ci - 1]["members"][0]]), 61, None])
    msgs.sort(key=lambda m: (m[0], m[1]))
    for mid, m in enumerate(msgs, start=1):
        ts, ci, author, typ, body = m[:5]
        cv = convs[ci - 1]
        if body is None:
            body = rng.choice(PHRASES).replace("&", "&amp;").replace("'", "&apos;") if typ in (61, 60) else ""
            if typ == 61 and rng.random() < 0.03:
                body = f'<a href="https://www.dropbox.com/s/{hexs(rng, 15)}/file?dl=0">https://www.dropbox.com/s/{hexs(rng, 15)}/file?dl=0</a>'
        chatname = (f"#{ME_SKYPE}/${cv['identity']};{hexs(rng, 16)}" if cv["type"] == 1 else cv["identity"])
        edited = rng.random() < 0.02 and typ == 61
        insert(cur, "Messages", {"id": mid, "is_permanent": 1, "convo_id": ci, "chatname": chatname, "author": author,
                                 "from_dispname": short_disp.get(author, author), "author_was_live": 1,
                                 "guid": bytes(rng.getrandbits(8) for _ in range(32)),
                                 "dialog_partner": cv["identity"] if cv["type"] == 1 else None, "timestamp": ts,
                                 "type": typ, "sending_status": 2 if author == ME_SKYPE else None,
                                 "consumption_status": 0, "edited_by": author if edited else None,
                                 "edited_timestamp": later(ts, rng, 5, 300) if edited else None,
                                 "body_xml": body, "chatmsg_type": {61: 3, 60: 3, 68: 7, 30: 18, 39: 18, 10: 1}.get(typ, 3),
                                 "chatmsg_status": 4, "body_is_rawxml": int(typ != 61), "participant_count": len(cv["members"]) + 1 if cv["type"] == 2 else 0,
                                 "crc": rng.randrange(2**31), "remote_id": rng.randrange(2**31),
                                 "call_guid": m[5] if len(m) > 5 else None, "timestamp__ms": ts * 1000 + rng.randrange(1000),
                                 "server_id": rng.randrange(10**12, 10**13), "option_bits": 0, "content_flags": 0})
    # conversations + participants + legacy chats
    pid = 0
    for ci, cv in enumerate(convs, start=1):
        times = [m[0] for m in msgs if m[1] == ci]
        insert(cur, "Conversations", {"id": ci, "is_permanent": 1, "identity": cv["identity"], "type": cv["type"],
                                      "displayname": cv["displayname"], "given_displayname": None,
                                      "inbox_timestamp": max(times), "last_activity_timestamp": max(times),
                                      "creation_timestamp": min(times), "creator": ME_SKYPE if cv["type"] == 1 else cv["members"][0],
                                      "my_status": 1, "opt_joining_enabled": 0 if cv["type"] == 1 else 1,
                                      "dialog_partner": cv["identity"] if cv["type"] == 1 else None,
                                      "meta_topic": cv["displayname"] if cv["type"] == 2 else None,
                                      "unconsumed_normal_messages": 0, "consumption_horizon": max(times) * 1000,
                                      "is_blocked": 0, "chat_dbid": ci})
        for ident in [ME_SKYPE] + cv["members"]:
            pid += 1
            insert(cur, "Participants", {"id": pid, "is_permanent": 1, "convo_id": ci, "identity": ident,
                                         "rank": 1 if ident == ME_SKYPE and cv["type"] == 2 else 3, "requested_rank": 0,
                                         "text_status": 0, "voice_status": 1, "video_status": 1,
                                         "adder": cv["members"][0] if cv["type"] == 2 else None, "read_horizon": max(times)})
        if cv["type"] == 2:
            insert(cur, "Chats", {"id": ci, "is_permanent": 1, "name": cv["identity"], "options": 0,
                                  "friendlyname": cv["displayname"], "timestamp": min(times), "activity_timestamp": max(times),
                                  "type": 4, "mystatus": 2, "myrole": 3, "posters": " ".join(cv["members"]),
                                  "participants": " ".join([ME_SKYPE] + cv["members"]),
                                  "activemembers": " ".join([ME_SKYPE] + cv["members"]), "conv_dbid": ci})
            for ident in [ME_SKYPE] + cv["members"]:
                insert(cur, "ChatMembers", {"is_permanent": 1, "chatname": cv["identity"], "identity": ident, "role": 3, "is_active": 1})
    for gid, (typ, name) in enumerate([(1, None), (2, None), (3, None), (5, None), (7, None), (8, None), (10, None), (11, None), (13, None), (14, None), (10, "Work")], start=1):
        insert(cur, "ContactGroups", {"id": gid, "is_permanent": 1, "type": typ, "given_displayname": name,
                                      "nrofcontacts": rng.randint(0, 40), "nrofcontacts_online": 0, "fixed": int(name is None)})
    for aid in range(1, 4):
        insert(cur, "Alerts", {"id": aid, "is_permanent": 1, "timestamp": rand_ts(rng), "partner_name": "Skype",
                               "is_unseen": 0, "message_content": "Your Skype Credit is about to expire.", "message_type": 4})
    con.commit()
    con.close()


# ======================================================= 5. Windows wpndatabase.db
WPN_DDL = r"""
CREATE TABLE [Metadata] ([Key] TEXT PRIMARY KEY NOT NULL, [Value] TEXT NOT NULL);
CREATE TABLE [NotificationHandler] ([RecordId] INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL, [PrimaryId] TEXT NOT NULL, [ParentId] INTEGER, [HandlerType] TEXT NOT NULL, [WNSId] TEXT, [WNFEventName] INT, [SystemDataPropertySet] BLOB, [CreatedTime] INT NOT NULL, [ModifiedTime] INT NOT NULL, UNIQUE([PrimaryId]));
CREATE TABLE [HandlerAssets] ([HandlerId] INTEGER NOT NULL, [AssetKey] TEXT NOT NULL, [AssetValue] TEXT NOT NULL, FOREIGN KEY([HandlerId]) REFERENCES [NotificationHandler]([RecordId]) ON DELETE CASCADE, PRIMARY KEY([HandlerId], [AssetKey]));
CREATE TABLE [HandlerSettings] ([HandlerId] INTEGER NOT NULL, [SettingKey] TEXT NOT NULL, [Value] INT NOT NULL, FOREIGN KEY([HandlerId]) REFERENCES [NotificationHandler]([RecordId]) ON DELETE CASCADE, PRIMARY KEY([HandlerId], [SettingKey]));
CREATE TABLE [Notification] ([Order] INTEGER PRIMARY KEY AUTOINCREMENT, [Id] INTEGER NOT NULL, [HandlerId] INTEGER NOT NULL, [ActivityId] GUID, [Type] TEXT NOT NULL, [Payload] BLOB, [Tag] TEXT NOT NULL, [Group] TEXT NOT NULL, [ExpiryTime] INT NOT NULL, [ArrivalTime] INT NOT NULL, [DataVersion] INT NOT NULL, [PayloadType] TEXT NOT NULL, [BootId] INT NOT NULL, [ExpiresOnReboot] BOOLEAN NOT NULL, FOREIGN KEY([HandlerId]) REFERENCES [NotificationHandler]([RecordId]) ON DELETE CASCADE);
CREATE TABLE [NotificationData] ([NotificationId] INTEGER NOT NULL, [Key] TEXT NOT NULL, [Value] TEXT, PRIMARY KEY([NotificationId], [Key]));
CREATE TABLE [TransientTable] ([HandlerId] INTEGER NOT NULL, [Tag] TEXT NOT NULL, [Group] TEXT NOT NULL, [Payload] BLOB, [Type] TEXT NOT NULL, PRIMARY KEY([HandlerId], [Tag], [Group], [Type]));
CREATE TABLE [WNSPushChannel] ([ChannelId] TEXT PRIMARY KEY NOT NULL, [HandlerId] INTEGER NOT NULL, [Uri] TEXT NOT NULL, [ExpiryTime] INT NOT NULL, [CreatedTime] INT NOT NULL, FOREIGN KEY([HandlerId]) REFERENCES [NotificationHandler]([RecordId]) ON DELETE CASCADE);
CREATE INDEX [Notification_HandlerId] ON [Notification]([HandlerId]);
CREATE INDEX [Notification_Id] ON [Notification]([Id]);
CREATE INDEX [Notification_ExpiryTime] ON [Notification]([ExpiryTime]);
CREATE INDEX [Notification_ArrivalTime] ON [Notification]([ArrivalTime]);
CREATE UNIQUE INDEX [NotificationHandler_PrimaryId] ON [NotificationHandler]([PrimaryId]);
CREATE INDEX [WNSPushChannel_HandlerId] ON [WNSPushChannel]([HandlerId]);
"""

WPN_HANDLERS = [  # (PrimaryId, HandlerType, weight, kind)
    ("Microsoft.Office.OUTLOOK.EXE.15", "app", 0, "mail"),
    ("5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App", "app", 0, "chat"),
    ("MSTeams_8wekyb3d8bbwe!MSTeams", "app", 0, "chat"),
    ("Chrome", "app", 0, "web"),
    ("Microsoft.Windows.Explorer", "app", 0, "sys"),
    ("Microsoft.WindowsStore_8wekyb3d8bbwe!App", "app", 6, "store"),
    ("Microsoft.SkyDrive.Desktop", "app", 6, "sys"),
    ("Microsoft.Windows.SecHealthUI_cw5n1h2txyewy!SecHealthUI", "app", 5, "sec"),
    ("Microsoft.YourPhone_8wekyb3d8bbwe!App", "app", 6, "chat"),
    ("SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify", "app", 3, "music"),
    ("MSEdge", "app", 4, "web"),
    ("Microsoft.BingWeather_8wekyb3d8bbwe!App", "app", 4, "weather"),
    ("Microsoft.BingNews_8wekyb3d8bbwe!AppexNews", "app", 4, "news"),
    ("windows.immersivecontrolpanel_cw5n1h2txyewy!microsoft.windows.immersivecontrolpanel", "app", 2, "sys"),
    ("Microsoft.WindowsCalculator_8wekyb3d8bbwe!App", "app", 0, "sys"),
    ("Microsoft.windowscommunicationsapps_8wekyb3d8bbwe!microsoft.windowslive.calendar", "app", 4, "cal"),
    ("Microsoft.Windows.ShellExperienceHost_cw5n1h2txyewy!App", "app", 2, "sys"),
    ("Microsoft.Windows.Cortana_cw5n1h2txyewy!CortanaUI", "app", 1, "sys"),
    ("Microsoft.XboxGamingOverlay_8wekyb3d8bbwe!App", "app", 1, "sys"),
    ("Microsoft.ScreenSketch_8wekyb3d8bbwe!App", "app", 2, "sys"),
    ("{6D809377-6AF0-444B-8957-A3773F02200E}\\Dropbox\\Client\\Dropbox.exe", "app", 3, "sys"),
    ("Discord", "app", 4, "chat"),
    ("Zoom.Video.Meetings", "app", 2, "sys"),
    ("Windows.SystemToast.Winlogon", "app", 1, "sys"),
    ("Windows.SystemToast.SecurityAndMaintenance", "app", 2, "sys"),
    ("Windows.SystemToast.WindowsUpdate.MoNotification", "app", 2, "sys"),
    ("Windows.SystemToast.AutoPlay", "app", 2, "sys"),
    ("Windows.SystemToast.BackgroundAccess", "app", 0, "sys"),
    ("Windows.SystemToast.Calling", "app", 0, "sys"),
    ("Microsoft.Windows.Photos_8wekyb3d8bbwe!App", "app", 1, "sys"),
    ("Microsoft.Todos_8wekyb3d8bbwe!App", "app", 2, "cal"),
    ("Telegram.TelegramDesktop", "app", 3, "chat"),
    ("Microsoft.People_8wekyb3d8bbwe!x4c7a3b7dy2188y46d4ya362y19ac5a5805e5x", "app", 0, "sys"),
    ("Microsoft.Windows.ParentalControls_cw5n1h2txyewy!App", "app", 0, "sys"),
    ("Microsoft.ZuneMusic_8wekyb3d8bbwe!Microsoft.ZuneMusic", "app", 0, "music"),
    ("{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe", "app", 0, "sys"),
    ("System", "system", 0, "sys"),
    ("Microsoft.Windows.Defender", "app", 2, "sec"),
    ("NVIDIA.GeForceExperience", "app", 1, "sys"),
    ("Microsoft.OutlookForWindows_8wekyb3d8bbwe!Microsoft.OutlookforWindows", "app", 0, "mail"),
]
WPN_FIXED = {0: 262, 1: 214, 2: 171, 3: 133, 4: 96}  # top-5 counts (distinct, well separated)
SENDERS = ["Dana Ruiz", "Priya Natarajan", "Tom Kowalski", "Mom", "Jason Lee", "Anna Krause", "IT Helpdesk",
           "Sofia Ramirez", "Carlos Mendes", "Rachel Kim", "Dale Hendricks"]


def wpn_toast(rng, kind, sender=None):
    def esc(s):
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&apos;")
    if kind == "mail":
        who = sender or rng.choice(SENDERS)
        subj = rng.choice(["Re: shipment schedule", "Invoice attached", "Lunch?", "Your order has shipped", "Q3 numbers", "Updated contract"])
        lines = [who, subj, rng.choice(PHRASES)]
    elif kind == "chat":
        lines = [sender or rng.choice(SENDERS), rng.choice(PHRASES)]
    elif kind == "web":
        lines = [rng.choice(["mail.google.com", "www.linkedin.com", "calendar.google.com", "web.whatsapp.com"]), rng.choice(["New message", "You have 3 new notifications", "Meeting in 10 minutes"])]
    elif kind == "sec":
        lines = ["Virus & threat protection", rng.choice(["No current threats.", "Threats found. Start the recommended actions.", "Scan completed"])]
    elif kind == "store":
        lines = ["Microsoft Store", rng.choice(["Your apps were updated", "WhatsApp was installed", "Update available"])]
    elif kind == "cal":
        lines = [rng.choice(["Dentist", "Standup", "Call with landlord", "Pick up package"]), rng.choice(["10:00 AM", "In 15 minutes", "Tomorrow"])]
    elif kind == "music":
        lines = ["Now playing", rng.choice(["Midnight City — M83", "Get Lucky — Daft Punk", "Clocks — Coldplay"])]
    else:
        lines = [rng.choice(["Files uploaded", "USB drive (E:)", "Updates are available", "Screenshot saved", "Your PC will restart soon", "OneDrive is up to date"]),
                 rng.choice(["Select to choose what happens with removable drives.", "Restart outside active hours", "", "Snip copied to clipboard"])]
    texts = "".join(f"<text{' hint-maxLines=\"1\"' if i == 0 else ''}>{esc(t)}</text>" for i, t in enumerate(lines))
    return (f'<toast launch="0|0|Default|0|{rng.randrange(10**6)}" activationType="foreground"><visual><binding template="ToastGeneric">'
            f'{texts}</binding></visual><audio src="ms-winsoundevent:Notification.{"IM" if kind == "chat" else "Default"}"/></toast>')


def build_wpn(path: Path):
    rng = random.Random(5005)
    con = fresh_db(path)
    cur = con.cursor()
    cur.executescript(WPN_DDL)
    for k, v in [("Version", "8"), ("MigrationVersion", "5"), ("LastPurgeTime", str(filetime(rand_ts(rng, "2026-11-30"))))]:
        insert(cur, "Metadata", {"Key": k, "Value": v})
    teams_idx = 2
    for rid, (pid, htype, _, _) in enumerate(WPN_HANDLERS, start=1):
        if rid - 1 == teams_idx:
            created = rand_ts(rng, "2025-09-15")
        elif rng.random() < 0.6:
            created = rand_ts_between(rng, "2025-06-01", "2025-08-31")
        else:
            created = rand_ts(rng)
        created_ft = filetime(created, rng)
        insert(cur, "NotificationHandler", {"RecordId": rid, "PrimaryId": pid, "ParentId": None, "HandlerType": htype,
                                            "WNSId": "NonImmersivePackage" if "!" not in pid and htype == "app" and rng.random() < .3 else None,
                                            "WNFEventName": None, "SystemDataPropertySet": None,
                                            "CreatedTime": created_ft, "ModifiedTime": filetime(later(created, rng, 0, 7200), rng)})
        insert(cur, "HandlerSettings", {"HandlerId": rid, "SettingKey": "s:toast", "Value": 1})
        if rng.random() < 0.5:
            insert(cur, "HandlerSettings", {"HandlerId": rid, "SettingKey": "s:banner", "Value": int(rng.random() < .8)})
        if "!" in pid:
            insert(cur, "HandlerAssets", {"HandlerId": rid, "AssetKey": "IconUri",
                                          "AssetValue": f"ms-appx:///Assets/{rng.choice(['Square44x44Logo', 'AppList', 'StoreLogo'])}.png"})
        if "!" in pid and rng.random() < 0.35:
            insert(cur, "WNSPushChannel", {"ChannelId": uuid_upper(rng).lower(), "HandlerId": rid,
                                           "Uri": f"https://wns2-bl2p.notify.windows.com/w/?token=BQYAAA{hexs(rng, 60)}",
                                           "ExpiryTime": filetime(rand_ts(rng)), "CreatedTime": filetime(created)})
    # min created per handler so notifications arrive after registration
    created_by = {r[0]: r[1] for r in cur.execute("SELECT RecordId, CreatedTime FROM NotificationHandler")}

    notes = []  # (ts, handler_idx, type, payload)
    def ts_after(hidx):
        ct = (created_by[hidx + 1] // 10_000_000) - 11644473600
        while True:
            t = rand_ts(rng)
            if t > ct:
                return t
    for hidx, (_, _, w, kind) in enumerate(WPN_HANDLERS):
        n = WPN_FIXED.get(hidx, 0)
        if hidx not in WPN_FIXED:
            n = w * rng.randint(6, 11)
        if hidx == 5:
            n = max(n, 30)
        for _ in range(n):
            ts = ts_after(hidx)
            if hidx == 1 and rng.random() < 0.12:
                notes.append((ts, hidx, "badge", f'<badge value="{rng.randint(1, 30)}"/>'))
            elif kind in ("weather", "news") or (hidx == 5 and rng.random() < 0.4):
                notes.append((ts, hidx, "tile", '<tile><visual><binding template="TileMedium"><text>' +
                              rng.choice(["72° Sunny", "Rain later", "Top stories", "New apps for you"]) + "</text></binding></visual></tile>"))
            else:
                notes.append((ts, hidx, "toast", wpn_toast(rng, kind)))
    # Marcus Webb message notifications (Teams / WhatsApp / Outlook) on 4 distinct days
    for day, hidx in [("2026-03-11", 2), ("2026-03-11", 0), ("2026-05-20", 1), ("2026-08-04", 2), ("2026-08-04", 2), ("2026-10-27", 1)]:
        kind = WPN_HANDLERS[hidx][3]
        notes.append((rand_ts(rng, day), hidx, "toast", wpn_toast(rng, kind, sender="Marcus Webb")))
    notes.sort()
    for order, (ts, hidx, typ, payload) in enumerate(notes, start=1):
        arrival = filetime(ts, rng)
        insert(cur, "Notification", {"Order": order, "Id": rng.randrange(1, 2**31), "HandlerId": hidx + 1,
                                     "ActivityId": bytes(rng.getrandbits(8) for _ in range(16)) if rng.random() < .3 else None,
                                     "Type": typ, "Payload": payload, "Tag": str(rng.randrange(10**8)) if typ == "toast" else "",
                                     "Group": rng.choice(["", "", "Messages", "Default"]) if typ == "toast" else "",
                                     "ExpiryTime": arrival + 3 * 86400 * 10_000_000, "ArrivalTime": arrival,
                                     "DataVersion": 1, "PayloadType": "Xml", "BootId": 1 + order // 120,
                                     "ExpiresOnReboot": "FALSE"})
    con.commit()
    con.close()


BUILDERS = [("chrome_history.db", build_chrome), ("sms.db", build_sms), ("msgstore.db", build_whatsapp),
            ("skype_main.db", build_skype), ("wpndatabase.db", build_wpn)]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "fixtures"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for name, fn in BUILDERS:
        fn(out / name)
        con = sqlite3.connect(out / name)
        ntab = con.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
        ddl = con.execute("SELECT coalesce(sum(length(sql)),0) FROM sqlite_master").fetchone()[0]
        con.close()
        print(f"{name:20s} {ntab:3d} tables  {ddl:6d} DDL chars  {(out / name).stat().st_size / 1e6:6.2f} MB")


if __name__ == "__main__":
    main()
