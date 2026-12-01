#!/usr/bin/env python3
"""
MidWorld Daily — one full calendar-day news brief, as a produced video.

Runs just after local midnight, collects everything @midworldnews posted during
the day that just ended, rewrites it into a topic-by-topic bulletin, narrates it
with an AI voice, and assembles a broadcast-style video: title card, one
animated scene per topic with burned-in captions, and an outro.

All free: Gemini Flash free tier, edge-tts (no key), GitHub Actions.
"""

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import functools
import json
import os
import re
import subprocess
import shutil
import sys
import tempfile
import time
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import edge_tts
import edge_tts.communicate
import requests
from bs4 import BeautifulSoup
from gtts import gTTS

import video

# On 10 October 2026 Microsoft changed the token check on the public Edge
# read-aloud endpoint and every edge-tts release started getting 403s on the
# websocket handshake (rany2/edge-tts#490) — two nights of bulletins died in
# narration. The msedgeservices gateway speaks the same protocol and accepts
# the same trusted client token as a plain subscription key, with no DRM
# token to break, so narration goes through it until a fixed edge-tts ships.
# communicate imported its own copy of WSS_URL at load time, so the override
# must land on that module, not on edge_tts.constants.
edge_tts.communicate.WSS_URL = (
    "wss://api.msedgeservices.com/tts/cognitiveservices/websocket/v1"
    "?Ocp-Apim-Subscription-Key="
    + edge_tts.constants.TRUSTED_CLIENT_TOKEN)

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
SOURCE = os.getenv("SOURCE_CHANNEL", "midworldnews")
TARGET = os.environ["TARGET_CHAT_ID"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
GEMINI_KEY = os.environ["GEMINI_API_KEY"]

TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Beirut"))
MODEL = os.getenv("GEMINI_MODEL", "").strip()      # empty = auto-detect
# Brian is edge's warmest, most conversational voice — the closest the free
# tier gets to a person talking to a person
VOICE = os.getenv("VOICE", "en-US-BrianMultilingualNeural")
GTTS_LANG = os.getenv("GTTS_LANG", "en")
# above neutral for broadcast urgency — a brisk read holds attention where a
# leisurely one drifts; +6% is still comfortably intelligible
RATE = os.getenv("VOICE_RATE", "+6%")
# a hair below the voice's default centre reads warmer and less synthetic; edge
# takes a signed Hz offset like "-2Hz". Neutral is "+0Hz".
PITCH = os.getenv("VOICE_PITCH", "-2Hz")
# "gemini" sounds markedly more human but is capped near ten requests a day on
# the free tier; "edge" is unlimited. Gemini failures fall back to edge.
ENGINE = os.getenv("VOICE_ENGINE", "edge").strip().lower()
TTS_MODEL = os.getenv("TTS_MODEL", "").strip()
TTS_VOICE = os.getenv("TTS_VOICE", "Charon")
PRESENTER = os.getenv("PRESENTER_IMAGE", "presenter.png")
# an AI-animated clip of the same presenter (blinks, subtle movement); when the
# file exists the anchor is alive in every scene instead of a frozen still
ANCHOR_VIDEO = os.getenv("ANCHOR_VIDEO", "anchor.mp4")
# a branded animated opener; when the file exists the title and sign-off cards
# play over it instead of a flat navy plate
INTRO_VIDEO = os.getenv("INTRO_VIDEO", "intro_sting.mp4")
# the anchor ON CAMERA, lip-synced to fixed lines in the narration voice: a
# spoken greeting after the title card and a spoken sign-off before the outro.
# Each needs its clip and the exact mp3 it was synced to.
ANCHOR_OPEN = os.getenv("ANCHOR_OPEN", "anchor_open.mp4")
VOICE_OPEN = os.getenv("VOICE_OPEN", "voice_open.mp3")
ANCHOR_CLOSE = os.getenv("ANCHOR_CLOSE", "anchor_close.mp4")
VOICE_CLOSE = os.getenv("VOICE_CLOSE", "voice_close.mp3")
BRAND = os.getenv("BRAND", "MIDWORLD DAILY")
FORCE_DATE = os.getenv("TARGET_DATE", "").strip()
# preview a full render without posting to Telegram (the workflow uploads the
# resulting preview.mp4 as an artifact instead)
DRY_RUN = os.getenv("DRY_RUN", "").strip() not in ("", "0", "false", "False", "no")

# github.event.schedule, e.g. "0 21 * * *" — empty for manual runs
CRON = os.getenv("CRON_SCHEDULE", "").strip()

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
UA = {"User-Agent": "Mozilla/5.0 (compatible; MidWorldDaily/1.0)"}
DIGEST_MARK = "📅 MidWorld Daily"
GEMINI_ROOT = "https://generativelanguage.googleapis.com/v1beta"
_SKIP = ("embedding", "aqa", "image", "tts", "live", "vision", "learnlm", "gemma")


# ----------------------------------------------------------------------------
# Which day are we covering?
# ----------------------------------------------------------------------------
CRON_HOURS = (21, 22)          # must match the schedule in the workflow
CATCHUP_HOUR = 4               # UTC; publishes yesterday only if midnight failed
MARKER = ".last_published"     # committed by the workflow after each publish
RECENT = ".recent_briefs.json" # what the last few bulletins covered, committed
                               # alongside the marker so a running story can be
                               # told as a follow-up instead of fresh news


def load_recent() -> list[dict]:
    """The last few nights' story lists, oldest first ([] when none yet)."""
    try:
        with open(RECENT) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def remember_brief(day: dt.date, brief: dict) -> None:
    """Record tonight's stories so tomorrow's writer knows what was covered."""
    keep = [r for r in load_recent() if r.get("date") != day.isoformat()]
    keep.append({"date": day.isoformat(),
                 "stories": [{"topic": s.get("topic", ""),
                              "headline": s.get("headline", ""),
                              "tease": s.get("tease", "")}
                             for s in brief.get("segments", [])]})
    keep = sorted(keep, key=lambda r: r.get("date", ""))[-4:]
    with open(RECENT, "w") as f:
        json.dump(keep, f, ensure_ascii=False, indent=1)


def _midnight_cron(now: dt.datetime) -> int:
    """Which scheduled hour is local midnight today.

    Each candidate is converted to local time and scored by how long after the
    local midnight it lands; the smallest wins. Deriving it from the UTC offset
    instead leaves a hole on the spring-forward night: the clock changes between
    the two crons, so the earlier one sees offset +2 and the later one +3, and
    each concludes the other is the right one. Nothing publishes that day.
    """
    best, best_score = CRON_HOURS[0], 1e9
    for hour in CRON_HOURS:
        fired = dt.datetime.combine(now.astimezone(dt.timezone.utc).date(),
                                    dt.time(hour), tzinfo=dt.timezone.utc)
        local = fired.astimezone(TZ)
        midnight = dt.datetime.combine(local.date(), dt.time(0), tzinfo=TZ)
        score = ((local.astimezone(dt.timezone.utc)
                  - midnight.astimezone(dt.timezone.utc)).total_seconds() / 3600)
        if score < 0:
            score += 24
        if score < best_score:
            best, best_score = hour, score
    return best


def resolve_day() -> dt.date | None:
    """The calendar day to cover, or None if this run should do nothing.

    Two UTC crons are scheduled so that one of them is local midnight whether or
    not summer time is in effect, and GitHub tells us which fired via
    github.event.schedule.

    This deliberately does NOT check how close to midnight the job actually
    started. Scheduled runs on GitHub are regularly delayed — often tens of
    minutes, sometimes over an hour — and the previous version required the job
    to begin within 60 minutes of midnight, so a delayed run started, decided it
    was not the midnight run, and quietly published nothing. Matching on the
    cron instead means a late run still delivers the right day, just late.
    """
    if FORCE_DATE:
        return dt.date.fromisoformat(FORCE_DATE)

    now = dt.datetime.now(TZ)
    if CRON:                                   # a scheduled run
        wanted = _midnight_cron(now)
        try:
            fired = int(CRON.split()[1])
        except (IndexError, ValueError):
            fired = wanted                     # unparseable: assume it's ours
        if fired == CATCHUP_HOUR:
            # hours after midnight: publish yesterday ONLY if the midnight run
            # never recorded a publish (e.g. a Gemini outage killed it)
            target = now.date() - dt.timedelta(days=1)
            try:
                done = open(MARKER).read().strip()
            except OSError:
                done = ""
            if done == target.isoformat():
                print(f"catch-up: {target} already published — nothing to do")
                return None
            print(f"catch-up run: {target} missing "
                  f"(last published: {done or 'none'})")
            return target
        if fired != wanted:
            print(f"cron {fired:02d}:00 UTC is the off-season one "
                  f"({wanted:02d}:00 UTC is local midnight today) — exiting")
            return None
        print(f"scheduled run for local midnight, started {now:%H:%M %Z}")
    else:
        print(f"manual run at {now:%H:%M %Z}")

    # The day that has just ended. A midnight run always sits in the early
    # hours of the NEXT local day, so this is simply yesterday — and it stays
    # correct however late GitHub actually started the job. (Subtracting an
    # hour first, as an earlier version did, silently moved the target forward
    # a day once the delay passed 60 minutes.)
    return now.date() - dt.timedelta(days=1)


# ----------------------------------------------------------------------------
# 1. Collect one calendar day from the public channel preview
# ----------------------------------------------------------------------------
def _post_media(block) -> dict:
    """Pull both photos and playable video clips out of one rendered post.

    Photos and video thumbnails live in a CSS background-image. Actual playable
    clips are in a <video src> — those are the gold: a few seconds of the real
    footage the newsroom posted beats any still. Returns both, kept apart so the
    builder can prefer a clip and fall back to a photo.

    LINK PREVIEWS AND VIDEO THUMBNAILS ARE DELIBERATELY EXCLUDED from photos.
    A link preview is the shared page's og:image — for a YouTube link, some
    creator's face-and-flags clickbait collage. A video THUMBNAIL is the tiny
    cover frame of a posted clip — usually a talking head, and low-res, so it
    lands on screen both irrelevant AND blurry (that is exactly the bearded
    commentator who filled the Russia-Ukraine frame twice). Only photographs
    the newsroom actually POSTED count as photos; posted VIDEOS are still
    collected as videos and used as real footage.
    """
    photos, videos = [], []
    for node in block.select(".tgme_widget_message_photo_wrap"):
        m = re.search(r"background-image\s*:\s*url\(['\"]?(.*?)['\"]?\)",
                      node.get("style", ""))
        if m and m.group(1).startswith("http"):
            photos.append(m.group(1))
    for vid in block.select("video.tgme_widget_message_video"):
        src = vid.get("src", "")
        if src.startswith("http"):
            videos.append(src)
    return {"photos": photos, "videos": videos}


def fetch_posts(username: str, day: dt.date, max_pages: int = 12) -> list[dict]:
    posts: dict[int, dict] = {}
    before = None

    for _ in range(max_pages):
        url = f"https://t.me/s/{username}"
        if before:
            url += f"?before={before}"
        r = requests.get(url, headers=UA, timeout=30)
        r.raise_for_status()

        blocks = BeautifulSoup(r.text, "html.parser").select("div.tgme_widget_message")
        if not blocks:
            break

        oldest_id = oldest_day = None
        for b in blocks:
            stamp = b.select_one("time[datetime]")
            attr = b.get("data-post", "")
            if not stamp or "/" not in attr:
                continue
            when = dt.datetime.fromisoformat(stamp["datetime"]).astimezone(TZ)
            mid = int(attr.rsplit("/", 1)[1])
            if oldest_id is None:
                oldest_id, oldest_day = mid, when.date()

            if when.date() != day:
                continue
            body = b.select_one("div.tgme_widget_message_text")
            text = body.get_text("\n").strip() if body else ""
            if len(text) > 20 and DIGEST_MARK not in text:
                media = _post_media(b)
                links = list(dict.fromkeys(
                    anchor["href"].strip()
                    for anchor in (body.select("a[href]") if body else [])
                    if anchor["href"].strip().startswith(("http://", "https://"))
                    and not re.search(
                        r"(^|\.)t\.me$|(^|\.)telegram\.org$",
                        urlparse(anchor["href"].strip()).hostname or "",
                        re.IGNORECASE)))
                posts[mid] = {"time": when.strftime("%H:%M"), "text": text,
                              "images": media["photos"], "videos": media["videos"],
                              "links": links}

        if oldest_day is None or oldest_day < day or oldest_id <= 1:
            break
        before = oldest_id

    ordered = [posts[k] for k in sorted(posts)]
    pics = sum(1 for p in ordered if p["images"])
    clips = sum(1 for p in ordered if p["videos"])
    print(f"{day}: collected {len(ordered)} posts from @{username} "
          f"({pics} with photos, {clips} with video)")
    return ordered


# Public RSS wires the writer may draw CONTEXT from — the who/why/impact
# details and numbers that complete a story the channel covered. The channel
# stays the editor: wire items never decide what the bulletin covers.
WIRE_FEEDS = (
    ("BBC", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ("Google News", "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en"),
    ("DW", "https://rss.dw.com/rdf/rss-en-top"),
    ("France24", "https://www.france24.com/en/rss"),
    ("Sky News World", "https://feeds.skynews.com/feeds/rss/world.xml"),
    ("Politico Europe", "https://www.politico.eu/feed/"),
    ("CNBC", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),
    ("FXStreet", "https://xml.fxstreet.com/news/forex-news/index.xml"),
    ("OilPrice", "https://oilprice.com/rss/main"),
    ("SCMP World", "https://www.scmp.com/rss/5/feed"),
    ("Naharnet Lebanon", "http://www.naharnet.com/tags/lebanon/en/feed.atom"),
)


def _fetch_wire_feed(day: dt.date, name: str, url: str) -> list[str]:
    lines: list[str] = []
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"},
                         timeout=30)
        r.raise_for_status()
        root = ElementTree.fromstring(r.content)
        items = [
            element for element in root.iter()
            if element.tag.rsplit("}", 1)[-1].lower() in ("item", "entry")
        ]
        for item in items:
            title_node = next(
                (child for child in item
                 if child.tag.rsplit("}", 1)[-1].lower() == "title"),
                None,
            )
            title = ("".join(title_node.itertext()).strip()
                     if title_node is not None else "")
            if not title:
                continue
            fields = {
                child.tag.rsplit("}", 1)[-1].lower(): child
                for child in item
            }
            pub_node = next(
                (fields[key] for key in ("pubdate", "published", "updated")
                 if key in fields),
                None,
            )
            pub = "".join(pub_node.itertext()).strip() if pub_node is not None else ""
            link_node = fields.get("link")
            article_url = ""
            if link_node is not None:
                link_attrs = {
                    key.rsplit("}", 1)[-1].lower(): value
                    for key, value in link_node.attrib.items()
                }
                article_url = (link_attrs.get("href")
                               or link_attrs.get("resource")
                               or link_node.text or "").strip()
            if pub:
                try:
                    try:
                        when = parsedate_to_datetime(pub).astimezone(TZ).date()
                    except (TypeError, ValueError):
                        when = dt.datetime.fromisoformat(
                            pub.strip().replace("Z", "+00:00")
                        ).astimezone(TZ).date()
                    if when > day or (day - when).days > 1:
                        continue
                except (TypeError, ValueError, OverflowError):
                    pass
            description_node = next(
                (fields[key] for key in ("description", "summary", "content")
                 if key in fields),
                None,
            )
            description = ("".join(description_node.itertext())
                           if description_node is not None else "")
            desc = re.sub(r"<[^>]+>", " ", description)
            desc = re.sub(r"\s+", " ", desc).strip()
            line = f"- [{name}] {title}"
            if desc and desc[:60].lower() not in title.lower():
                line += f" — {desc[:240]}"
            if article_url.startswith(("http://", "https://")):
                line += f" [URL: {article_url}]"
            lines.append(line)
            if len(lines) >= 25:
                break
    except Exception as e:
        print(f"wire feed {name} failed: {str(e)[:70]}", file=sys.stderr)
    print(f"wire: {len(lines)} items from {name}")
    return lines


def fetch_wire(day: dt.date) -> str:
    """Fetch same-day wire context concurrently; feed failures are best-effort."""
    with ThreadPoolExecutor(max_workers=len(WIRE_FEEDS)) as executor:
        results = executor.map(
            lambda feed: _fetch_wire_feed(day, *feed), WIRE_FEEDS)
        lines = [line for feed_lines in results for line in feed_lines]
    return "\n".join(lines)[:60_000]


# ----------------------------------------------------------------------------
# 2. Script — Gemini returns topic segments, not one wall of text
# ----------------------------------------------------------------------------
@functools.lru_cache(maxsize=1)
def candidate_models() -> tuple[str, ...]:
    """Every Flash model this key can use, best first.

    Model names get retired on their own schedule — hardcoding one means the
    bot breaks silently months later with a 404. This asks the API instead.
    """
    r = requests.get(f"{GEMINI_ROOT}/models",
                     headers={"x-goog-api-key": GEMINI_KEY}, timeout=60)
    r.raise_for_status()
    usable = [m["name"].removeprefix("models/") for m in r.json().get("models", [])
              if "generateContent" in m.get("supportedGenerationMethods", [])]
    flash = [n for n in usable if "flash" in n and not any(s in n for s in _SKIP)]
    if not flash:
        raise RuntimeError(f"no usable Flash model on this key; saw: {usable}")

    def rank(n: str) -> tuple:
        m = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
        return ("lite" in n, "preview" in n or "exp" in n,
                -(float(m.group(1)) if m else 0.0), len(n))

    return tuple(sorted(flash, key=rank))


@functools.lru_cache(maxsize=1)
def tts_models() -> tuple[str, ...]:
    """Text-to-speech models this key can use, newest first.

    candidate_models() deliberately filters TTS models out (they cannot write
    the script), so the human-voice path needs its own lookup. Without this the
    "gemini" engine could never find a voice model and silently fell back to the
    robotic edge voice every time.
    """
    try:
        r = requests.get(f"{GEMINI_ROOT}/models",
                         headers={"x-goog-api-key": GEMINI_KEY}, timeout=60)
        r.raise_for_status()
    except Exception as e:
        print(f"    could not list TTS models: {str(e)[:100]}")
        return ()
    names = [m["name"].removeprefix("models/") for m in r.json().get("models", [])
             if "tts" in m["name"].lower()
             and "generateContent" in m.get("supportedGenerationMethods", [])]

    def rank(n: str) -> tuple:
        m = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
        return ("preview" in n or "exp" in n,
                -(float(m.group(1)) if m else 0.0), len(n))

    return tuple(sorted(names, key=rank))


PROMPT = """You are the writer and anchor of a daily news bulletin called
MidWorld Daily.

Below is everything a news channel published on {date}, midnight to midnight
local time, with the time of each post. This is one complete day.

Write the spoken bulletin as a series of topic segments.

Return ONLY a JSON object, no markdown fences, in exactly this shape:
{{"headline": "one sentence summing up the whole day",
  "segments": [{{"topic": "Middle East",
                "headline": "four to eight words naming this topic's main story",
                "sources": [3, 17, 42],
                "images": [17, 3],
                "tease": "one spoken headline of six to twelve words",
                "search": "3 to 6 words to search a photo archive",
                "photo": "2 to 4 words naming a real place to photograph",
                "script": "the spoken words..."}}]}}

Rules for the segments:
- One segment per topic. Use topics that fit the day, for example: Middle East,
  Russia and Ukraine, China and Asia, Europe, United States, Markets, Football,
  MMA. Choose like a great editor, not a cataloguer: the day's five to eight
  stories that genuinely MATTER or fascinate, each told properly — depth beats
  box-ticking. When several minor items remain that don't deserve their own
  segment, fold them into ONE quick segment called "Also Today": one crisp
  sentence per item, 40 to 70 words total, images list empty. Never stretch a
  thin story into a full segment. Between 4 and 9 segments including it and
  the "What to Watch" closer described below.
- "topic" is a screen label: 1 to 3 words, no punctuation.
- each segment's "headline" is an on-screen caption for that topic: 4 to 8
  words, no final full stop. It is read by the viewer, not spoken.
- "sources" lists the numbers of the posts this segment is built from, most
  important first. Every post is numbered below. This is how the channel's own
  photograph of the event gets attached to the right topic, so put the post
  that best represents the story first. Between 1 and 6 numbers.
- "images" lists posts marked [has photo] whose photograph actually SHOWS a
  story this segment tells — in the order the script reaches those stories, up
  to three. The photographs themselves are ATTACHED after the posts, each
  labelled "PHOTO attached to POST n" — LOOK at them and judge by what each
  picture visibly contains, never by the caption or by what the post's text is
  about. These pictures appear FULL SCREEN behind the narration, so a wrong
  picture is worse than no picture: include a post ONLY when you can see that
  its photo depicts the specific event, place or people the script is
  describing at that moment. A logo, a screenshot of text, a talking-head
  portrait of someone unrelated, a meme or a promotional graphic NEVER
  qualifies. Never pad the list with a photo of some other story just because
  it exists. If no post's photo genuinely fits, return an empty list [] and
  the "photo" place fallback is used instead — an empty list is a good answer.
- "tease" is the segment's OPENING HEADLINE, spoken by the anchor over the
  story's pictures in the bulletin's first seconds ("Tonight: ..."): six to
  twelve words, present tense, punchy, a complete readable sentence that makes
  the viewer need the full story — "Moscow issues new warnings as frontline
  strikes continue", "Oil slides as ceasefire talk builds". No hedging words,
  no "reportedly", and never the same phrasing as the script's first line.
- "search" is a photo-archive query for this segment's LEAD story, used when
  "images" is empty: 3 to 6 concrete words naming what a real press photograph
  of this story would show — a named institution, place or event type
  ("Kremlin press conference", "Gaza aid convoy", "European Central Bank
  headquarters"). Every word should be one you would expect IN THE FILENAME of
  the right photograph: distinctive proper nouns and photographable objects,
  never abstract concepts ("tensions", "diplomacy", "economy") and never
  generic filler ("news", "report", "situation").
- each segment's "photo" is a LAST-RESORT fallback behind "search". It
  names a REAL, PHOTOGRAPHABLE PLACE connected to the
  story, which will be looked up in a photo archive. Use a city, country,
  landmark, building or institution: "Beirut", "Kyiv Ukraine", "Tokyo Stock
  Exchange", "Santiago Bernabeu stadium". Never a person's name, never an event,
  never a description of a scene, never anything violent or distressing.
- "script" is what the anchor says out loud for that topic: 70 to 170 words —
  and VARY the lengths. A couple of quick-hit segments between the big ones
  change the bulletin's pulse; seven segments all the same length is a march.
- Cover the whole day. Where a story developed over several hours, tell it in
  order — what was first reported, how it changed, where it stood by the end.
- Explain what happened and why it matters. Do not just read headlines.
- ANALYSIS is the product. The viewer watches to understand what happens
  NEXT — politically, geopolitically, in markets, in sport — not to hear a
  list of events. For every major story, mine the posts for and deliver,
  wherever the material allows:
  * WHO is behind it — the actor, named, and on whose behalf.
  * WHY now — the motive, trigger or pressure that made it happen today.
  * WHAT IT CHANGES — the concrete consequence: a trade route, a price, an
    election, a negotiation, an alliance, a deal, a title race. "A vessel
    was seized" is a headline; "a vessel was seized in a strait a fifth of
    the region's oil moves through, so freight costs are already climbing"
    is a story.
  * WHAT TO WATCH — the forward edge: the vote, deadline, meeting, ruling
    or response expected in the coming days or weeks. Close each major
    story on it, so the viewer knows what tomorrow's bulletin will pick up.
  The channel's posts carry this detail — names, motives, numbers,
  consequences, connections. Use it. Never flatten a detailed post into a
  bare headline, and never invent an impact the material doesn't support.
- This bulletin is many viewers' ONLY news source. Every story must be fully
  understandable on first hearing with no outside knowledge:
  * Within a story's first two sentences the listener must know WHO did WHAT,
    WHERE. Anchor it before you develop it.
  * Give one short clause of context for any person, body or term that isn't
    a household name — "Pakistan's foreign minister, Ishaq Dar", "the IAEA,
    the UN's nuclear watchdog" — the first time it is spoken.
  * If the day's posts don't carry enough for a CLEAR telling — you cannot
    say plainly who did what and why it matters — do not stretch it into a
    vague segment. Give it one clear sentence in "Also Today", or leave it
    out. A story half-told is worse than a story held for tomorrow.
- CONTINUING STORIES: the viewer watches every night. When a story listed
  under STORIES ALREADY COVERED continues today, tell it as a FOLLOW-UP, never
  as breaking news:
  * Open it as a development — "Day three of...", "An update on the hijacking
    we've been following...", "Back to..." — and lead with what is NEW today.
  * Recap the standing story in one short clause at most; the viewer heard
    the full version already.
  * If today adds nothing genuinely new to a running story, leave it out
    rather than re-telling yesterday's bulletin.
- BACKGROUND posts, when present below, are from the PREVIOUS days and were
  already reported. Use them only to complete or anchor a continuing story —
  a name, a number, how it started — never as today's events. Everything you
  present as happening "today" must come from the posts dated {date}.
- WIRE CONTEXT, when present below, is same-day headlines from international
  news agencies. Use it ONLY to confirm a story, or to supply a missing WHY,
  impact or number for a story the channel covered — and attribute any fact
  that exists only there ("the BBC reports...", "according to Al Jazeera").
  Never build a segment from wire items alone: the channel's posts decide
  what the bulletin covers.
- Use ONLY the information in the posts and the labelled WIRE CONTEXT. Never
  add facts, numbers or names that are not there.
- Merge duplicate reports of one event. If several posts confirm it, you may
  say it was widely reported.
- The source labels single-source or unverified claims. Keep that hedging —
  say "according to a single report" rather than stating it as confirmed.
- RUNNING ORDER matters as much as the words. Order the segments as a real
  broadcast producer would, to build a bulletin people stay with:
  * Lead with the single biggest story of the day — the most consequential or
    most gripping. The opening hook is a promise; the first segment must pay it
    off. Never bury the lead behind a minor item.
  * After the lead, move in a deliberate arc, not a random list. Group stories
    that belong together (all the Middle East beats, then Ukraine, then the
    rest) so the viewer isn't ping-ponged around the map. Ride momentum:
    follow a heavy story with one that carries the energy forward, and break up
    two intense stories with a lighter beat so the bulletin breathes.
  * Put markets in the middle, where it reads as a pause for breath, not as the
    finale.
  * End the stories on the most human or uplifting note available — sport, a
    lighter story, a hopeful turn — so the viewer leaves the day's events on
    a lift. Do not end on the grimmest item. When the day's posts contain a
    genuinely delightful, curious or human story — a record, a rescue, an
    oddity, a triumph — make it the LAST STORY segment, open it with "And
    finally..." and let the writing smile; that minute is the one that
    brings people back tomorrow.
  * After all the stories, EVERY bulletin ends with one fixed closer
    segment: topic exactly "What to Watch", headline naming the week's
    biggest upcoming moment. In 50 to 90 words, pull together the three or
    four most consequential things coming in the next days and week — a
    summit, a vote, a ruling, a deadline, a results date, a match — each
    named concretely, with the day or date when the posts or wire give one,
    and one short clause on why it matters. Draw every item from the posts
    and wire context; never invent a date or an event. Its "images" list is
    empty. It is the viewer's reason to come back, so land the final line
    forward-looking ("...and we'll follow all of it, right here.").
  * The through-line is a producer's judgement of what the viewer most wants to
    hear next, told at a pace that keeps building.
- Write for the EAR, not the page. This is the difference between a bulletin
  people finish and one they close:
  * Vary sentence length. Follow a long sentence with a very short one. A
    run of same-length sentences is what makes a read sound robotic.
  * Use contractions — "isn't", "they've", "that's". Written-out forms sound
    stiff when spoken.
  * Lead each item with the thing that happened, not with scene-setting.
    "Israel struck three villages overnight" beats "In a development that
    came late in the day, it was reported that...".
  * Link items with spoken connectives — "meanwhile", "elsewhere", "that
    matters because", "the other side of this" — so topics flow into each
    other instead of stopping dead.
  * Cut throat-clearing: "it is worth noting", "in terms of", "as far as X is
    concerned", "there were reports suggesting that". Say the thing.
  * Prefer active voice and concrete subjects. Name who did what.
  * Never begin consecutive sentences with the same word.
- Make it engaging, not just correct. A flat, even read is what makes news
  forgettable:
  * Bring warmth and energy, like a real anchor who finds this genuinely
    interesting. The personality is in the phrasing and rhythm — never in
    exaggeration, hype or opinion. Report it straight, but make it alive.
  * Give each story a shape: what happened, why it matters, what to watch next.
    Land the final line of each topic so it resolves instead of trailing off.
  * Tell it as a STORY, not a report card: someone wants something, something
    stands in the way, and today it changed. Name the actor, the stakes, and
    the turn. Chain the sentences by cause and consequence — "because", "so",
    "which means", "and that's why" — never as a flat list of facts joined by
    "also" and "meanwhile".
  * Use a vivid, exact verb over a vague one; a concrete detail over a generic
    phrase — but only details that are actually in the posts.
  * Hand the viewer from one story to the next like a person, not a list. Open
    a new topic with a spoken turn a real anchor uses — "Now, to...", "Staying
    in the region...", "Overseas...", "To the markets...", "And finally
    tonight..." — so segments feel handed over, never abruptly cut.
  * Vary how stories begin. Some open cold on the fact, some on a short framing
    line, some on a number that surprises. If every topic opens the same way,
    the read flattens no matter how good the voice is.
  * Write in the anchor's real speaking voice: the occasional direct aside to
    the viewer ("here's why that matters", "and this is the part to watch") is
    welcome where it earns its place. It must stay report, never opinion.
- Plain spoken language. Every character is read aloud, so no markdown, no
  emojis, no asterisks, no hashtags, no bullets, no links, and no numbers
  written as digits where a reader would say them differently — write "twenty
  thousand", not "20,000".
- The anchor greets the viewer ON CAMERA before your script begins, and speaks
  a fixed sign-off after it ends — so write NO greeting, NO "welcome", and NO
  goodbye anywhere. Open the first segment with a genuine hook: one crisp line
  on the single most striking thing that happened today, concrete and specific,
  impossible to scroll past — then straight into that lead story.
- The "What to Watch" closer is the last thing spoken before the anchor's own
  goodbye, so land its final line with a real sense of completion — resolved
  and forward-looking, never trailing off.

{previous}

POSTS FROM {date}:
{items}

{background}

{wire}
"""


def _extract_json(raw: str) -> dict:
    """Models wrap JSON in fences or prose more often than they should."""
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start >= 0 and end > start:
            return json.loads(raw[start:end + 1])
        raise


def _unescape(s: str) -> str:
    """Undo the JSON string escapes we care about when salvaging by regex."""
    return (s.replace('\\"', '"').replace("\\n", " ").replace("\\t", " ")
             .replace("\\r", " ").replace("\\/", "/").replace("\\\\", "\\")).strip()


def _salvage_segments(raw: str) -> list[dict]:
    """Recover whole segment objects from a reply whose JSON is truncated.

    When the top-level parse fails — a reply cut off mid-object — walk the
    "segments" array and keep every {...} object that IS complete and json-loads
    cleanly, matching braces while respecting strings. Far better than narrating
    the raw reply: the viewer hears finished topics, not half a JSON document.
    """
    out: list[dict] = []
    i = raw.find('"segments"')
    if i < 0:
        return out
    i = raw.find("[", i)
    if i < 0:
        return out

    depth, start, in_str, esc = 0, None, False, False
    for j in range(i, len(raw)):
        c = raw[j]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            if depth == 0:
                start = j
            depth += 1
        elif c == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start is not None:
                    try:
                        obj = json.loads(raw[start:j + 1])
                    except json.JSONDecodeError:
                        obj = None
                    if isinstance(obj, dict) and str(obj.get("script", "")).strip():
                        out.append(obj)
                    start = None
        elif c == "]" and depth == 0:
            break
    return out


def _prose_from_json(raw: str) -> str:
    """Lift only the spoken text out of a reply we could not parse.

    The last line of defence, so a broken reply never gets read out as JSON.
    The "script" fields carry the actual bulletin; pull them with a regex —
    including a final one that was cut off mid-sentence, which has no closing
    quote — and speak only those. Everything else (keys, brackets, the source
    numbers) is left on the floor.
    """
    parts = re.findall(r'"script"\s*:\s*"((?:[^"\\]|\\.)*)', raw)
    return " ".join(_unescape(p) for p in parts if _unescape(p)).strip()


def _plain_text(raw: str) -> str:
    """Strip anything that reads as code, for a reply that was not our JSON."""
    text = re.sub(r'"(?:headline|topic|sources|photo|script|segments)"\s*:',
                  " ", raw)
    text = re.sub(r"[\{\}\[\]\"]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _photo_parts(posts: list[dict], cap: int = 24) -> list[dict]:
    """The posts' photographs as inline images, so the writer can SEE them.

    Picking pictures from post TEXT alone is guessing — the photo attached to
    a post about strikes can just as easily be a portrait, a poster or a chart,
    and blind picks are what put loosely-related pictures on screen. Gemini is
    multimodal: hand it each post's first photo (shrunk to thumbnail size) and
    the "images" choices become grounded in what the pictures actually show.
    Every failure is quietly skipped — a text-only pick beats a dead run.
    """
    parts: list[dict] = []
    tmp = tempfile.mkdtemp(prefix="ph")
    n = 0
    for i, p in enumerate(posts, 1):
        if n >= cap or not p.get("images"):
            continue
        raw = os.path.join(tmp, f"{i}.img")
        small = os.path.join(tmp, f"{i}.jpg")
        try:
            if not _download(p["images"][0], raw, UA, min_size=(120, 90)):
                continue
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", raw,
                            "-vf", "scale='min(480,iw)':-2", "-q:v", "6",
                            small], check=True, capture_output=True)
            with open(small, "rb") as f:
                blob = base64.b64encode(f.read()).decode()
            parts.append({"text": f"PHOTO attached to POST {i}:"})
            parts.append({"inline_data": {"mime_type": "image/jpeg",
                                          "data": blob}})
            n += 1
        except Exception:
            continue
    return parts


def summarize(posts: list[dict], day: dt.date,
              background: str = "", recent: list[dict] | None = None,
              wire: str = "") -> dict:
    items = "\n\n---\n\n".join(
        f"POST {i} [{p['time']}]{' [has photo]' if p.get('images') else ''}\n"
        f"{p['text']}"
        for i, p in enumerate(posts, 1))

    # what recent bulletins covered, newest first, so running stories are told
    # as follow-ups rather than re-announced as fresh news
    prev_lines = []
    for r in (recent or [])[::-1]:
        heads = "; ".join(f"{s.get('topic')}: {s.get('headline')}"
                          for s in r.get("stories", []) if s.get("headline"))
        if heads:
            prev_lines.append(f"{r.get('date')}: {heads}")
    previous = ("STORIES ALREADY COVERED in this bulletin's previous editions "
                "(newest first):\n" + "\n".join(prev_lines)) if prev_lines else ""

    bg = (f"BACKGROUND — posts from the previous days, already reported in "
          f"earlier bulletins (context only, never today's news):\n"
          f"{background[:150_000]}") if background else ""

    wires = (f"WIRE CONTEXT — same-day headlines from international news "
             f"agencies (confirmation and missing detail only; attribute "
             f"facts that exist only here):\n{wire}") if wire else ""

    prompt = PROMPT.format(date=f"{day:%A, %d %B %Y}", items=items[:450_000],
                           previous=previous, background=bg, wire=wires)
    model = MODEL or candidate_models()[0]
    photos = _photo_parts(posts)
    print(f"using model: {model}  |  prompt: {len(prompt):,} chars"
          f"  |  {len(photos) // 2} photos attached")

    # thinkingBudget=0 is the important line here. Gemini 2.5 Flash turns
    # "thinking" on by default, and those tokens count against maxOutputTokens.
    # Left on, the model can spend almost the whole budget reasoning and return
    # JSON that is cut off mid-segment; that fails to parse and the bulletin
    # falls back to reading the raw reply — keys, braces and source numbers —
    # out loud. Disabling it keeps the budget for the actual script. Older
    # generations (2.0 Flash) reject the field with a generic INVALID_ARGUMENT;
    # the retry loop below drops it, then the cap, on a 400.
    body = {
        "contents": [{"parts": [{"text": prompt}] + photos}],
        "generationConfig": {"temperature": 0.6, "maxOutputTokens": 16384,
                             "responseMimeType": "application/json",
                             "thinkingConfig": {"thinkingBudget": 0}},
    }
    headers = {"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"}
    alternates = [m for m in candidate_models() if m != model]
    tried = 0

    # A midnight Google outage can hold 503 for half an hour; run 158 died
    # after ~7 minutes of retrying and the day went unpublished. Waiting
    # longer costs nothing on a runner — the bulletin arriving late beats
    # not arriving.
    # Run 242 burned through 16 attempts in 18 minutes against a Google
    # evening where EVERY generation was 503 or 429, and the night died.
    # The budget is now ~an hour of patience: a bulletin arriving late beats
    # one not arriving, and the runner's time is free.
    for attempt in range(24):
        try:
            r = requests.post(f"{GEMINI_ROOT}/models/{model}:generateContent",
                              headers={"x-goog-api-key": GEMINI_KEY,
                                       "Content-Type": "application/json"},
                              json=body, timeout=300)
        except requests.exceptions.RequestException as exc:
            wait = min(20 * 2 ** (attempt // 2), 300)
            print(f"connection dropped ({exc.__class__.__name__}) on {model} – waiting {wait}s")
            if alternates and tried < len(alternates) and attempt % 2 == 1:
                model = alternates[tried]
                tried += 1
                print(f"switching to alternate model: {model}")
            time.sleep(wait)
            continue

        if r.ok:
            break
        if r.status_code == 404:
            # A listed model can still be retired at the endpoint — run 241
            # died when the rotation reached gemini-2.5-flash, which the API
            # lists but no longer serves. A dead name is never worth the run:
            # drop it and move to the next candidate.
            print(f"model {model} not found — dropping it from the rotation")
            if tried < len(alternates):
                model = alternates[tried]
                tried += 1
                continue
            raise RuntimeError(f"every candidate model 404s (last: {model})")
        if r.status_code == 400:
            # Degrade one field at a time rather than dropping the whole config
            # (which would also lose responseMimeType JSON). Thinking config and
            # an over-large token cap are the two fields older models reject.
            gc = body.get("generationConfig")
            if gc and "thinkingConfig" in gc:
                gc.pop("thinkingConfig")
                print("400 — model rejects thinkingConfig, dropping it")
                continue
            if gc and gc.get("maxOutputTokens", 0) > 8192:
                gc["maxOutputTokens"] = 8192
                print("400 — capping maxOutputTokens at 8192")
                continue
            if "generationConfig" in body:
                print("400 — retrying with default generation settings")
                body.pop("generationConfig")
                continue
        if r.status_code in (429, 500, 502, 503, 504):
            reason = "rate limited" if r.status_code == 429 else "model busy"
            # Newer generations carry the most traffic; an older Flash is often
            # answering fine while the newest is saturated.
            if alternates and tried < len(alternates) and attempt % 2 == 1:
                model = alternates[tried]
                tried += 1
                print(f"{reason} ({r.status_code}) — switching to {model}")
                continue
            wait = min(20 * 2 ** (attempt // 2), 300)
            # a 429 usually carries the server's own retryDelay — waiting any
            # less than it asks just burns an attempt on a guaranteed 429
            if r.status_code == 429:
                try:
                    for d in r.json()["error"]["details"]:
                        delay = str(d.get("retryDelay", "")).rstrip("s")
                        if delay:
                            wait = max(wait, int(float(delay)) + 2)
                except Exception:
                    pass
            print(f"{reason} ({r.status_code}) — waiting {wait}s")
            time.sleep(wait)
            continue
        print(f"gemini error {r.status_code}: {r.text[:1000]}", file=sys.stderr)
        r.raise_for_status()
    else:
        raise RuntimeError(f"gemini unavailable after 24 attempts (last: {model})")

    data = r.json()
    cands = data.get("candidates") or []
    if not cands:
        raise RuntimeError(f"no candidates returned: {str(data)[:400]}")
    parts = cands[0].get("content", {}).get("parts", [])
    raw = "\n".join(p["text"] for p in parts if "text" in p).strip()
    if not raw:
        raise RuntimeError(
            f"empty response, finishReason={cands[0].get('finishReason')}")

    headline, segments = "", []
    try:
        brief = _extract_json(raw)
        headline = brief.get("headline", "") or ""
        segments = [s for s in brief.get("segments", [])
                    if isinstance(s, dict) and str(s.get("script", "")).strip()]
    except Exception as e:
        print(f"reply was not clean JSON ({e})", file=sys.stderr)

    # A truncated reply (a busy day, or thinking tokens eating the budget) leaves
    # the top-level JSON unparseable. Recover whatever whole segments did arrive
    # rather than narrating the raw reply — braces, keys and source numbers and
    # all, which is exactly the "reading out the JSON" failure this guards.
    if not segments:
        segments = _salvage_segments(raw)
        if segments:
            print(f"recovered {len(segments)} segment(s) from a truncated reply",
                  file=sys.stderr)
        if not headline:
            m = re.search(r'"headline"\s*:\s*"((?:[^"\\]|\\.)*)"', raw)
            if m:
                headline = _unescape(m.group(1))

    # Absolute last resort: speak only the script text, never the JSON scaffolding.
    if not segments:
        prose = _prose_from_json(raw) or _plain_text(raw)
        print("no segments recoverable — narrating cleaned text only",
              file=sys.stderr)
        return {"headline": headline,
                "segments": [{"topic": "Today", "script": prose}]}

    for s in segments:
        label = re.sub(r"[^\w &-]", "", s.get("topic", "News")).strip()
        if len(label) > 24:
            # cut at a word boundary — "ARTIFICIAL INTELLIGENC" on a topic
            # plate reads as a typo, "AI" or "ARTIFICIAL" does not
            label = label[:24].rsplit(" ", 1)[0]
        s["topic"] = label or "News"
        src = s.get("sources") or []
        s["sources"] = [int(n) for n in src
                        if isinstance(n, (int, float, str))
                        and str(n).strip().lstrip("-").isdigit()][:6]
        # "images" absent (a salvaged reply) is different from present-but-empty
        # (the model judged that no photo fits): the first falls back to any
        # source photo, the second deliberately skips them
        if "images" in s:
            imgs = s.get("images") if isinstance(s.get("images"), list) else []
            s["images"] = [int(n) for n in imgs
                           if isinstance(n, (int, float, str))
                           and str(n).strip().lstrip("-").isdigit()][:3]
        head = re.sub(r"\s+", " ", str(s.get("headline", ""))).strip(" .")
        s["headline"] = head[:58]
        s["photo"] = re.sub(r"[^\w\s-]", " ", str(s.get("photo", ""))).strip()[:60]
        s["search"] = re.sub(r"[^\w\s-]", " ", str(s.get("search", ""))).strip()[:70]
        s["tease"] = re.sub(r"\s+", " ", str(s.get("tease", ""))).strip()[:110]
    return {"headline": headline, "segments": segments}


# ----------------------------------------------------------------------------
# 3. Voice + captions
# ----------------------------------------------------------------------------
def _ass_time(seconds: float) -> str:
    cs = max(int(round(seconds * 100)), 0)
    h, cs = divmod(cs, 360_000)
    m, cs = divmod(cs, 6_000)
    sec, cs = divmod(cs, 100)
    return f"{h:d}:{m:02d}:{sec:02d}.{cs:02d}"


# Captions are written as ASS rather than SRT on purpose. ffmpeg's SRT decoder
# lays subtitles out in a fixed 384x288 space and scales the result to the
# frame, so a Fontsize of 18 arrives at ~45px and MarginV=46 lifts the text
# ~115px — which parked the captions on top of the lower third instead of below
# it. An ASS file declares its own PlayResX/PlayResY, so every number here is
# real pixels at 1280x720. (The subtitles filter's original_size option does not
# fix this; it only corrects aspect ratio.)
ASS_HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,DejaVu Sans,22,&H00FFFFFF,&H000000FF,&H00000000,&HB4000000,-1,0,0,0,100,100,0,0,4,1,0,2,80,80,46,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _lines(text: str, width: int = 62) -> list[str]:
    """Split a script into caption-sized lines, preferring sentence ends."""
    out: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        if not sentence:
            continue
        if len(sentence) <= width:
            out.append(sentence)
            continue
        line = ""
        for word in sentence.split():
            if line and len(line) + 1 + len(word) > width:
                out.append(line)
                line = word
            else:
                line = f"{line} {word}".strip()
        if line:
            out.append(line)
    return out


def _sentences(text: str) -> list[str]:
    """Split narration into whole sentences — never mid-sentence.

    An earlier version also broke long sentences at commas so captions would fit.
    Each fragment was synthesised separately, and every speech clip carries its
    own leading and trailing silence, so each comma became an audible stop where
    a speaker would have run straight through. Measured on a real bulletin: 21
    pauses in 40 seconds, one every 1.9 seconds. Long sentences now stay whole
    and it is the caption that gets divided, in _cues_for.
    """
    out: list[str] = []
    for sent in re.split(r"(?<=[.!?])\s+", " ".join(text.split())):
        sent = sent.strip()
        if not sent:
            continue
        # a fragment on its own becomes a caption that flashes past, and a
        # separate speech request; fold it into the sentence before it
        if out and len(sent) < 30:
            out[-1] = f"{out[-1]} {sent}"
        else:
            out.append(sent)
    return out


def _cues_for(sentence: str, start: float, span: float) -> list[tuple]:
    """Caption cues for one spoken sentence, divided if it is long.

    The audio is never cut, so the split is a proportional estimate — but inside
    a single sentence that is accurate to a fraction of a second, because the
    speaking rate barely varies across a few seconds of continuous delivery.
    """
    limit = 84                        # two caption lines of ~42 characters
    if len(sentence) <= limit:
        return [(start, start + span, sentence)]

    words, chunks, cur = sentence.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > limit:
            chunks.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        if len(cur) < 25 and chunks:   # avoid a stray tail cue
            chunks[-1] = f"{chunks[-1]} {cur}"
        else:
            chunks.append(cur)

    total = sum(len(c) for c in chunks) or 1
    cues, clock = [], start
    for c in chunks:
        share = span * len(c) / total
        cues.append((clock, clock + share, c))
        clock += share
    return cues


def _speak_gtts(text: str, mp3_path: str) -> None:
    gTTS(text=text, lang=GTTS_LANG).save(mp3_path)


async def _speak(text: str, mp3_path: str) -> None:
    last_error = None
    for attempt in range(3):
        try:
            await edge_tts.Communicate(
                text, VOICE, rate=RATE, pitch=PITCH).save(mp3_path)
            return
        except Exception as e:
            last_error = e
            if os.path.exists(mp3_path):
                os.remove(mp3_path)
            if attempt < 2:
                print(f"    edge-tts attempt {attempt + 1}/3 failed "
                      f"({str(e)[:100]}) — retrying in 3s",
                      file=sys.stderr)
                await asyncio.sleep(3)

    print(f"    edge-tts failed after 3 attempts "
          f"({str(last_error)[:120]}) — using gTTS",
          file=sys.stderr)
    try:
        await asyncio.to_thread(_speak_gtts, text, mp3_path)
    except Exception:
        if os.path.exists(mp3_path):
            os.remove(mp3_path)
        raise


def _gap_after(sentence: str) -> float:
    """A human-length breath after a sentence, from how it ends and how long
    it is.

    Uniform gaps are the robotic tell in a sentence-by-sentence read: a real
    anchor barely pauses at a comma, holds a beat after a question or a short
    punchy line, and takes a fuller breath at a full stop. The length term adds
    organic variation without randomness — a short landed sentence gets a touch
    more air, a long one a touch less — so no two pauses in a row come out
    mechanically identical.
    """
    s = sentence.rstrip()
    end = s[-1:]
    if end == ",":
        base = 0.16                       # clause continues — barely a breath
    elif end in "?!":
        base = 0.36                       # let the line land
    elif end in ":;—-":
        base = 0.24                       # a held beat, thought still open
    else:
        base = 0.30                       # full stop
    words = len(s.split())
    nudge = 0.05 if words <= 8 else (-0.04 if words >= 22 else 0.0)
    return round(base + nudge, 3)


# Silence trimmed from the head and tail of every clip, then one deliberate gap
# inserted between sentences. Left alone, each clip's own padding stacks with
# the next one's and the delivery turns stop-start.
GAP = float(os.getenv("SENTENCE_GAP", "0.20"))
TRIM = ("silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0"
        ":detection=peak,areverse,"
        "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0"
        ":detection=peak,areverse")


def _silence_splits(wav: str, want: int) -> list[float] | None:
    """Find `want` sentence boundaries in a clip by locating its longest pauses.

    Used when a whole segment is synthesised in one request, so there are no
    per-sentence durations to add up. A newsreader pauses between sentences, so
    the longest silences are the boundaries; taking the `want` longest and
    putting them back in time order recovers the timings. Returns None when the
    audio does not contain enough distinct pauses to be confident.
    """
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", wav, "-af",
         "silencedetect=noise=-38dB:d=0.16", "-f", "null", "-"],
        capture_output=True, text=True).stderr

    starts = [float(m) for m in re.findall(r"silence_start: ([0-9.]+)", out)]
    ends = [float(m) for m in re.findall(r"silence_end: ([0-9.]+)", out)]
    spans = [(b - a, (a + b) / 2) for a, b in zip(starts, ends) if b > a]
    if len(spans) < want:
        return None
    chosen = sorted(spans, reverse=True)[:want]
    return sorted(mid for _, mid in chosen)


def gemini_voice(text: str, wav_path: str) -> bool:
    """Speak a whole segment with Gemini TTS. False if it is not usable.

    Noticeably more natural than edge-tts, and it takes a direction for tone,
    which is the part that makes it sound like a person reading the news rather
    than a machine reading a page. The catch is the free tier: about ten
    requests a day, so this runs once per topic rather than once per sentence,
    and any failure falls straight back to edge-tts.
    """
    model = TTS_MODEL or next(iter(tts_models()), "")
    if not model:
        return False

    direction = ("Read this as a professional television news anchor: warm, "
                 "measured, engaged. Vary your pace and emphasis naturally, "
                 "lift slightly at the start of each new story, and let the "
                 "important words land. Do not sound flat or rushed.\n\n")
    body = {
        "contents": [{"parts": [{"text": direction + text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig":
                                             {"voiceName": TTS_VOICE}}},
        },
    }
    try:
        r = requests.post(f"{GEMINI_ROOT}/models/{model}:generateContent",
                          headers={"x-goog-api-key": GEMINI_KEY,
                                   "Content-Type": "application/json"},
                          json=body, timeout=300)
        if not r.ok:
            print(f"    gemini tts {r.status_code}: {r.text[:160]}")
            return False
        parts = r.json()["candidates"][0]["content"]["parts"]
        blob = next((p["inlineData"]["data"] for p in parts if "inlineData" in p), None)
        if not blob:
            return False
        pcm = base64.b64decode(blob)
        raw = wav_path + ".pcm"
        with open(raw, "wb") as f:
            f.write(pcm)
        # the API returns headerless signed 16-bit little-endian PCM at 24 kHz
        video.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le",
                   "-ar", "24000", "-ac", "1", "-i", raw,
                   "-ar", "48000", wav_path])
        return os.path.getsize(wav_path) > 4000
    except Exception as e:
        print(f"    gemini tts failed: {str(e)[:120]}")
        return False


def voice_segment(text: str, mp3_path: str, srt_path: str, work: str,
                  tag: str, engine: str | None = None) -> tuple[float, str]:
    """Narrate one segment; return (duration, voice actually used).

    The caller passes an explicit engine so the whole bulletin can be held to a
    single voice — the returned voice name lets it notice a mid-bulletin
    fallback and re-read everything consistently.

    Two things are going on here.

    Sync: edge-tts word-boundary events are unreliable, and estimating caption
    times by character count drifts badly. Each sentence is synthesised on its
    own and measured, so every caption start is the exact sum of the audio
    before it.

    Delivery: synthesising separately means each clip arrives padded with
    silence at both ends, and those pads stack at every join — about 0.63s per
    sentence, which is what makes the read sound stop-start. So each clip is
    trimmed hard and a deliberate gap is inserted instead: a short breath after
    a clause, a slightly longer one after a full stop. The result runs
    continuously at a news pace rather than pausing everywhere.
    """
    engine = engine or ENGINE
    sentences = _sentences(text)
    if not sentences:
        raise RuntimeError("nothing to narrate")

    # One Gemini request for the whole segment, when enabled. Captions are then
    # recovered from the pauses in the audio rather than from per-sentence
    # durations, because synthesising sentence by sentence would exhaust the
    # daily quota in a single bulletin.
    if engine == "gemini":
        whole = os.path.join(work, f"{tag}_whole.wav")
        if gemini_voice(" ".join(sentences), whole):
            span = video.probe_duration(whole)
            splits = _silence_splits(whole, len(sentences) - 1)
            if splits is None:
                # no clear pauses: fall back to splitting by text length, which
                # is rough but stays inside one segment so it cannot drift far
                total_chars = sum(len(x) for x in sentences) or 1
                acc, splits = 0, []
                for sent in sentences[:-1]:
                    acc += len(sent)
                    splits.append(span * acc / total_chars)
                print("    (no clear pauses — captions spaced by length)")
            video.run(["ffmpeg", "-y", "-loglevel", "error", "-i", whole,
                       "-af", video.SPEECH,
                       "-c:a", "libmp3lame", "-q:a", "3", mp3_path])
            bounds = [0.0] + splits + [span]
            with open(srt_path, "w", encoding="utf-8") as f:
                f.write(ASS_HEAD)
                for i, sent in enumerate(sentences):
                    # long sentences become several short captions rather than
                    # one that overflows into four lines and swamps the screen
                    for start, end, chunk in _cues_for(sent, bounds[i],
                                                        bounds[i + 1] - bounds[i]):
                        line = _wrap(chunk).replace("\n", "\\N")
                        f.write(f"Dialogue: 0,{_ass_time(start)},"
                                f"{_ass_time(max(end - 0.04, start + 0.3))},"
                                f"Main,,0,0,0,,{line}\n")
            print(f"    {span:5.1f}s audio, {len(sentences)} captions (gemini)")
            return span, "gemini"
        print("    gemini tts unavailable, using edge-tts")

    pieces, cues, clock = [], [], 0.0
    for i, sent in enumerate(sentences):
        raw = os.path.join(work, f"{tag}_{i:03d}_raw.mp3")
        try:
            asyncio.run(_speak(sent, raw))
        except Exception as e:
            print(f"    tts failed on one sentence ({str(e)[:80]}) — skipped",
                  file=sys.stderr)
            continue
        if not os.path.exists(raw) or os.path.getsize(raw) < 200:
            continue                          # skip anything the voice refused
        clip = os.path.join(work, f"{tag}_{i:03d}.wav")
        span = video.trim_silence(raw, clip)
        if span < 0.15:                       # trimmed to nothing
            continue

        pieces.append(clip)
        # split a long sentence into short caption cues over its own span, so
        # no single caption balloons past two lines
        cues.extend(_cues_for(sent, clock, span))
        clock += span

        if i < len(sentences) - 1:
            gap = _gap_after(sent)
            pieces.append(video.silence(work, gap, f"{tag}_{i:03d}_gap.wav"))
            clock += gap

    if not pieces:
        raise RuntimeError("voice synthesis produced no audio")

    video.join_audio(work, pieces, mp3_path)

    with open(srt_path, "w", encoding="utf-8") as f:
        f.write(ASS_HEAD)
        for start, end, line in cues:
            stop = max(end - 0.04, start + 0.3)
            text_line = _wrap(line).replace("\n", "\\N")
            f.write(f"Dialogue: 0,{_ass_time(start)},{_ass_time(stop)},"
                    f"Main,,0,0,0,,{text_line}\n")

    total = video.probe_duration(mp3_path)
    print(f"    {total:5.1f}s audio, {len(cues)} captions (measured, trimmed)")
    return total, "edge"


def _wrap(line: str, width: int = 42) -> str:
    """Two short lines read better on a phone than one long one."""
    if len(line) <= width:
        return line
    words, out, cur = line.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > width:
            out.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        out.append(cur)
    return "\n".join(out[:2]) if len(out) <= 2 else "\n".join(
        [" ".join(out[:len(out)//2]), " ".join(out[len(out)//2:])])


# ----------------------------------------------------------------------------
# Topic imagery
# ----------------------------------------------------------------------------
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
IMAGE_BASE = os.getenv("IMAGE_BASE", "https://image.pollinations.ai/prompt")
WANT_IMAGES = os.getenv("TOPIC_IMAGES", "1") == "1"
# real photographs only by default; set to 1 to allow a generated image when
# the archive has nothing usable
ALLOW_GENERATED = os.getenv("ALLOW_GENERATED_IMAGES", "0") == "1"
CLIPS = os.getenv("SOURCE_CLIPS", "1") == "1"
MUSIC = os.getenv("MUSIC_BED", "1") == "1"
# a held beat after each topic and a dissolve into the next, so the bulletin
# moves between stories the way a broadcast does rather than snapping across
TOPIC_PAUSE = float(os.getenv("TOPIC_PAUSE", "0.25"))
# the dissolve rides this short held beat
SCENE_XFADE = float(os.getenv("SCENE_XFADE", "0.7"))

UA_HEADERS = {"User-Agent": "MidWorldDaily/1.0 (Telegram news digest bot)"}
_BAD_FILE = ("logo", "icon", "map of", "flag of", "coat of arms", "diagram",
             "chart", "seal of", "emblem", ".svg",
             # archival scans read as engravings, not press photographs
             "book", "plate", "engraving", "lithograph", "woodcut", "drawing",
             "illustration", "painting", "stamp")
# uploaders whose collections are scans of old printed matter, not photographs
_BAD_ARTIST = ("internet archive", "british library")


def _commons_search(query: str) -> tuple[str, str] | None:
    """Find a real photograph on Wikimedia Commons. Returns (url, credit).

    Commons is used rather than an image generator because generated pictures of
    news events are invented — they show a plausible-looking place that does not
    correspond to anything that happened. A real photograph of the actual city
    or building is both honest and better looking. The licences require credit,
    so the photographer and licence are carried through and printed on screen.

    Relevance beats resolution. An earlier version kept the LARGEST acceptable
    image, which routinely surfaced a huge but barely-related file from page
    twenty of the results — the "random pictures" failure. Now a result must
    share at least one significant word with the query, results are ranked by
    how many query words their filename shares, and pixel count only breaks
    ties.
    """
    params = {
        "action": "query", "format": "json", "generator": "search",
        "gsrsearch": f"filetype:bitmap {query}", "gsrnamespace": "6",
        "gsrlimit": "20", "prop": "imageinfo",
        "iiprop": "url|size|extmetadata", "iiurlwidth": "1600",
    }
    r = requests.get(COMMONS_API, params=params, headers=UA_HEADERS, timeout=45)
    r.raise_for_status()
    pages = (r.json().get("query") or {}).get("pages") or {}
    words = {w for w in re.findall(r"[a-z]{4,}", query.lower())}

    best = None
    for page in pages.values():
        info = (page.get("imageinfo") or [{}])[0]
        title = page.get("title", "").lower()
        url = info.get("thumburl") or info.get("url")
        if not url or any(bad in title for bad in _BAD_FILE):
            continue
        width, height = info.get("width", 0), info.get("height", 0)
        if width < 800 or height < 500:
            continue
        if width / max(height, 1) < 1.15:        # portraits crop badly to a panel
            continue
        meta = info.get("extmetadata") or {}
        artist = re.sub(r"<[^>]+>", "", str(meta.get("Artist", {}).get("value", "")))
        if any(bad in artist.lower() for bad in _BAD_ARTIST):
            continue
        overlap = sum(1 for w in words if w in title)
        if words and overlap == 0:
            continue                             # shares nothing with the story
        licence = str(meta.get("LicenseShortName", {}).get("value", "")).strip()
        credit = " / ".join(x for x in
                            (re.sub(r"\s+", " ", artist).strip()[:40], licence) if x)
        score = (overlap, width * height)
        if best is None or score > best[0]:
            best = (score, url, f"{credit} — Wikimedia Commons" if credit
                    else "Wikimedia Commons")
    return (best[1], best[2]) if best else None


OPENVERSE_API = "https://api.openverse.org/v1/images/"


def _openverse_search(query: str) -> tuple[str, str] | None:
    """A real, openly-licensed photograph from Openverse (CC search).

    Openverse indexes hundreds of millions of CC-licensed photos (Flickr and
    others), so it often has a genuine press-style photograph of a story that
    Wikimedia Commons lacks. Same honesty rule as Commons: real photographs
    only, with the photographer and licence carried through on screen.

    Openverse already ranks by relevance, so the FIRST acceptable result wins —
    re-sorting by pixel count (as an earlier version did) traded the on-topic
    photo for the biggest vaguely-nearby one.
    """
    r = requests.get(OPENVERSE_API,
                     params={"q": query, "page_size": "20", "mature": "false",
                             "license_type": "all-cc"},
                     headers=UA_HEADERS, timeout=45)
    r.raise_for_status()
    for res in r.json().get("results", []):
        url = res.get("url")
        w, h = res.get("width") or 0, res.get("height") or 0
        if not url or w < 800 or h < 500:
            continue
        if w / max(h, 1) < 1.15:             # portraits crop badly full-frame
            continue
        creator = re.sub(r"\s+", " ", str(res.get("creator") or "")).strip()[:40]
        licence = str(res.get("license") or "").upper()
        credit = " / ".join(x for x in (creator, f"CC {licence}" if licence
                                        else "") if x)
        return url, f"{credit} — Openverse" if credit else "Openverse"
    return None


def _download(url: str, path: str, headers: dict,
              min_size: tuple[int, int] = (480, 270)) -> bool:
    r = requests.get(url, timeout=60, headers=headers)
    if not r.ok or len(r.content) < 8000:
        print(f"    image unavailable ({r.status_code}, {len(r.content)} bytes)")
        return False
    if not r.headers.get("content-type", "").startswith("image/"):
        print("    response was not an image")
        return False
    with open(path, "wb") as f:
        f.write(r.content)
    # ffprobe exits 0 on a non-image and reports 0x0, so check the dimensions.
    # The floor is high because these fill a 1920-wide frame: a small thumbnail
    # upscaled that far reads as a smear.
    w, h = video.probe_size(path)
    if w < min_size[0] or h < min_size[1]:
        print(f"    image did not decode or too small ({w}x{h})")
        return False
    return True


def segment_media(seg: dict, posts: list[dict], work: str,
                  tag: str, seconds: float) -> tuple[list[str], str, bool] | None:
    """The pictures for one topic. Returns (raw_paths, credit, is_video) or None.

    Returns RAW assets — full-resolution photos or an untrimmed clip — so the
    renderer can fill the whole frame with them and give them motion. Order of
    preference:
      1. a VIDEO clip from one of the posts this segment came from — the actual
         footage the newsroom published, which is far more alive than a still
      2. the photos the writer PICKED for this segment ("images") — the posts
         whose pictures actually show the stories being told, in story order,
         so what is on screen follows what is being said
      3. only when the writer made no pick at all (a salvaged reply): any photo
         from the source posts. A deliberate empty pick means no source photo
         fits, so that step is skipped rather than attaching a wrong picture.
      4. a real photograph of the named place from Wikimedia Commons
      5. a generated illustration, only if explicitly enabled

    Everything degrades quietly: a scene with no picture is fine (the anchor
    holds the frame); a build that dies over one missing clip is not.
    """
    if not WANT_IMAGES:
        return None

    # 1. the channel's own video footage, in Gemini's ranked post order
    if CLIPS:
        for n in seg.get("sources", []):
            if not 1 <= n <= len(posts):
                continue
            for url in posts[n - 1].get("videos", []):
                raw = os.path.join(work, f"{tag}_clip.mp4")
                try:
                    if (_download(url, raw, UA, min_size=(200, 200))
                            and video.probe_duration(raw) >= 1.0):
                        return [raw], f"@{SOURCE}", True
                except Exception as e:
                    print(f"    post {n} clip failed: {str(e)[:70]}")

    # 2. the writer's own picks, in the order the script tells those stories
    picked = seg.get("images")          # None = no pick made; [] = "none fit"
    if picked:
        paths: list[str] = []
        for n in picked:
            if not 1 <= n <= len(posts):
                continue
            for url in posts[n - 1].get("images", []):
                p = os.path.join(work, f"{tag}_p{n}.jpg")
                try:
                    if _download(url, p, UA):
                        paths.append(p)
                        break
                except Exception as e:
                    print(f"    post {n} image failed: {str(e)[:70]}")
        if paths:
            return paths, f"@{SOURCE}", False

    # 3-5. fall back to a single still
    raw = os.path.join(work, f"{tag}.jpg")
    hit = segment_image(seg, posts, raw, use_post_photos=picked is None)
    if hit:
        return [hit[0]], hit[1], False
    return None


def segment_image(seg: dict, posts: list[dict], path: str,
                  use_post_photos: bool = True) -> tuple[str, str] | None:
    """A single fallback picture for one topic.

    Order of preference:
      1. a photograph attached to one of the posts this segment was written
         from — skipped when the writer deliberately judged that none of them
         shows the story (use_post_photos=False), because a full-screen wrong
         picture is worse than a generic one of the right place
      2. a real photograph MATCHING THE STORY, searched by the writer's own
         archive query across Wikimedia Commons and Openverse
      3. a real photograph of the named place from Wikimedia Commons
      4. a generated illustration, only if explicitly enabled

    Everything degrades quietly: a scene with no picture is fine, a build that
    dies over a missing picture is not.
    """
    if not WANT_IMAGES:
        return None

    # 1. the channel's own photographs, in the order Gemini ranked the posts
    if use_post_photos:
        for n in seg.get("sources", []):
            if not 1 <= n <= len(posts):
                continue
            for url in posts[n - 1].get("images", []):
                try:
                    if _download(url, path, UA):
                        return path, f"@{SOURCE}"
                except Exception as e:
                    print(f"    post {n} image failed: {str(e)[:70]}")

    # 2. a real photograph of the story itself, then 3. of the place
    story_q = seg.get("search", "")
    place_q = seg.get("photo", "")
    for query, source in ((story_q, "commons"), (story_q, "openverse"),
                          (place_q, "commons")):
        if not query:
            continue
        try:
            hit = (_commons_search(query) if source == "commons"
                   else _openverse_search(query))
            if hit and _download(hit[0], path, UA_HEADERS):
                return path, hit[1]
        except Exception as e:
            print(f"    {source} lookup failed: {str(e)[:80]}")
    query = place_q or story_q

    # 3. generated, off by default and always labelled as an illustration
    if ALLOW_GENERATED and query:
        styled = f"{query}, editorial news photograph, muted colours, no text"
        url = (f"{IMAGE_BASE}/{requests.utils.quote(styled)}"
               f"?width=768&height=432&nologo=true&seed={abs(hash(query)) % 9999}")
        try:
            if _download(url, path, UA_HEADERS):
                return path, "illustration"
        except Exception as e:
            print(f"    generated image failed: {str(e)[:80]}")

    return None


# ----------------------------------------------------------------------------
# 4. Publish
# ----------------------------------------------------------------------------
def send(method: str, data: dict, files: dict | None = None) -> None:
    r = requests.post(f"{API}/{method}", data=data, files=files, timeout=900)
    if not r.ok:
        print(f"{method} failed: HTTP {r.status_code}: {r.text}",
              file=sys.stderr)
        r.raise_for_status()


def publish_video(day: dt.date, headline: str, mp4_path: str) -> None:
    caption = f"{DIGEST_MARK} — {day:%A, %d %B %Y}"
    if headline:
        caption += f"\n\n{headline[:900]}"
    upload_path = mp4_path
    safe_path = None
    try:
        if os.path.getsize(mp4_path) >= 48 * 1024 * 1024:
            descriptor, safe_path = tempfile.mkstemp(
                prefix="midworld-telegram-safe-", suffix=".mp4",
                dir=os.path.dirname(os.path.abspath(mp4_path)))
            os.close(descriptor)
            print("video is at least 48 MiB; running fast Telegram safety re-encode")
            video.reencode_for_telegram(mp4_path, safe_path, target_mib=42)
            safe_size = os.path.getsize(safe_path)
            if safe_size >= 48 * 1024 * 1024:
                raise RuntimeError(
                    f"Telegram safety re-encode remains over 48 MiB "
                    f"({safe_size / 1024 / 1024:.1f} MiB); refusing upload")
            upload_path = safe_path
        with open(upload_path, "rb") as f:
            send("sendVideo", {"chat_id": TARGET, "supports_streaming": True,
                               "caption": caption, "width": video.W,
                               "height": video.H}, {"video": f})
    finally:
        if safe_path and os.path.exists(safe_path):
            os.remove(safe_path)


def target_video_bitrate(duration_sec: float) -> int:
    return min(
        2200,
        max(100, int((40 * 8192) / max(duration_sec, 1)) - 136),
    )


# ----------------------------------------------------------------------------
def build(brief: dict, day: dt.date, work: str,
          posts: list[dict]) -> str:
    """Narrate every segment, render a scene for each, join them up."""
    segments = brief["segments"]
    date_text = f"{day:%d %B %Y}"

    def narrate(engine: str):
        audio, srts, spans, used = [], [], [], []
        for i, seg in enumerate(segments):
            raw_mp3 = os.path.join(work, f"seg{i}.mp3")
            srt = os.path.join(work, f"seg{i}.ass")
            print(f"  {i + 1}. {seg['topic']}")
            span, eng = voice_segment(seg["script"], raw_mp3, srt, work, f"v{i}",
                                      engine=engine)
            # hold the anchor for a beat after each story; captions end before
            # the pad, so their timing is untouched
            mp3 = raw_mp3
            if TOPIC_PAUSE > 0:
                mp3 = os.path.join(work, f"seg{i}_held.mp3")
                video.pad_audio_tail(raw_mp3, mp3, TOPIC_PAUSE)
                span += TOPIC_PAUSE
            spans.append(span); audio.append(mp3); srts.append(srt); used.append(eng)
        return audio, srts, spans, used

    print("narrating:")
    audio, srts, spans, used = narrate(ENGINE)
    # One voice for the whole bulletin. The Gemini free tier often runs out of
    # TTS quota partway through, which would leave the first topics in the human
    # voice and the rest in the robotic one — more jarring than either alone. If
    # that happens, re-read everything in the fallback voice so it stays uniform.
    if ENGINE == "gemini" and "gemini" in used and "edge" in used:
        print("gemini quota ran out mid-bulletin — re-narrating in one voice (edge)",
              file=sys.stderr)
        audio, srts, spans, used = narrate("edge")

    total = sum(spans)
    print(f"bulletin: {len(segments)} segments, {total / 60:.1f} minutes")
    target_kbps = target_video_bitrate(total)
    video.set_video_bitrate(target_kbps)
    print(f"target video bitrate: {target_kbps} kbps")

    sting = INTRO_VIDEO if os.path.exists(INTRO_VIDEO) else None
    if sting:
        print("animated intro sting in use")
    intro = os.path.join(work, "intro.mp4")
    video.render_card(work, 3.5,
                      [(BRAND, 81, "white"),
                       (f"{day:%A, %d %B %Y}", 39, video.PALE),
                       ("The full day in review", 33, video.PALE)],
                      intro, bg_video=sting)

    open_talk = None
    if os.path.exists(ANCHOR_OPEN) and os.path.exists(VOICE_OPEN):
        talk = os.path.join(work, "open_talk.mp4")
        try:
            video.render_anchor_talk(work, ANCHOR_OPEN, VOICE_OPEN,
                                     BRAND, date_text, talk)
            open_talk = talk
            print("anchor speaks the open on camera")
        except Exception as e:
            print(f"spoken open skipped ({str(e)[:80]})", file=sys.stderr)

    # the ticker carries the day's topics so the strip always has content
    ticker = "     •     ".join(
        f"{s['topic'].upper()}: {s.get('headline') or 'latest'}"
        for s in segments)
    ticker = f"{ticker}     •     "

    print("finding footage:")
    backdrops: list[str | None] = []
    still_backdrops: list[bool] = []
    credits: list[str] = []
    for i, seg in enumerate(segments):
        got = segment_media(seg, posts, work, f"m{i}", spans[i])
        backdrop = None
        is_still = False
        if got:
            raws, credit, isvid = got
            # Turn the raw assets into a full-frame backdrop: real footage filled
            # to the frame, stills given a slow judder-free move — dissolving
            # through them in story order when the writer picked several. A
            # failure here (a corrupt image, an odd codec) just drops back to the
            # anchor frame for this one topic rather than losing the whole build.
            try:
                if isvid:
                    backdrop = video.make_video_backdrop(
                        work, raws[0], f"bd{i}.mp4", spans[i])
                    kind = "video"
                else:
                    backdrop = video.make_backdrop_multi(
                        work, raws, f"bd{i}.mp4", spans[i], i)
                    is_still = True
                    kind = "photo" if len(raws) == 1 else f"{len(raws)} photos"
                print(f"  {i + 1}. {seg['topic']} <- {credit} ({kind})")
            except Exception as e:
                credit = ""
                print(f"  {i + 1}. {seg['topic']} <- backdrop failed "
                      f"({str(e)[:70]}), anchor frame")
        else:
            credit = ""
        backdrops.append(backdrop)
        still_backdrops.append(is_still)
        credits.append(credit)

    anchor = ANCHOR_VIDEO if os.path.exists(ANCHOR_VIDEO) else None
    if anchor:
        print("animated anchor in use")

    # the COLD OPEN: before any titles, the anchor's voice over each story's
    # pictures — "Tonight: ..." — every shot held for exactly its spoken line.
    # That's how real broadcasts start: hook first, then the title sting, then
    # the greeting. Silent pictures read as a glitch, so a line whose
    # narration fails is dropped rather than shown mute.
    head_items = []
    for i, seg in enumerate(segments):
        if len(head_items) >= 4 or not backdrops[i]:
            continue
        line = seg.get("tease", "") or (seg.get("headline") or "").strip()
        if not line:
            continue
        if not line.endswith((".", "!", "?")):
            line += "."
        spoken = f"Tonight: {line}" if not head_items else line
        raw = os.path.join(work, f"tease{i}_raw.mp3")
        try:
            asyncio.run(_speak(spoken, raw))
        except Exception as e:
            print(f"    cold-open tts failed ({str(e)[:80]}) — skipped",
                  file=sys.stderr)
            continue
        if not os.path.exists(raw) or os.path.getsize(raw) < 200:
            continue
        wav = os.path.join(work, f"tease{i}.wav")
        dur = video.trim_silence(raw, wav)
        if dur < 0.5:
            continue
        # same broadcast chain as the segments, so the cold open hits at the
        # same level as everything after it
        wav = video.master_speech(wav, os.path.join(work, f"tease{i}_m.wav"))
        head_items.append((backdrops[i], line.rstrip("."), wav, dur))
    cold_open = None
    if len(head_items) >= 2:
        headlines = os.path.join(work, "headlines.mp4")
        try:
            video.render_headlines(work, head_items, headlines)
            cold_open = headlines
            print(f"cold open: {len(head_items)} stories, voiced")
        except Exception as e:
            print(f"headlines skipped ({str(e)[:80]})", file=sys.stderr)

    # broadcast running order: cold open -> title sting -> greeting -> stories
    parts = [p for p in (cold_open, intro, open_talk) if p]

    print("rendering scenes:")
    elapsed = 0.0
    for i, seg in enumerate(segments):
        out = os.path.join(work, f"scene{i}.mp4")
        print(f"  {i + 1}/{len(segments)} {seg['topic']} ({spans[i]:.0f}s)")
        video.render_scene(work, PRESENTER, audio[i], srts[i], seg["topic"],
                           seg.get("headline", ""), BRAND, date_text, ticker,
                           i, elapsed, total, out, backdrop=backdrops[i],
                           credit=credits[i], anchor_video=anchor,
                           backdrop_is_image=still_backdrops[i],
                           badge="TOP STORY" if i == 0 else "")
        elapsed += spans[i]
        parts.append(out)

    if os.path.exists(ANCHOR_CLOSE) and os.path.exists(VOICE_CLOSE):
        talk = os.path.join(work, "close_talk.mp4")
        try:
            video.render_anchor_talk(work, ANCHOR_CLOSE, VOICE_CLOSE,
                                     BRAND, date_text, talk)
            parts.append(talk)
            print("anchor speaks the sign-off on camera")
        except Exception as e:
            print(f"spoken sign-off skipped ({str(e)[:80]})", file=sys.stderr)

    outro = os.path.join(work, "outro.mp4")
    video.render_card(work, 3.5,
                      [(BRAND, 66, "white"),
                       (f"@{TARGET.lstrip('@')}", 36, video.PALE)],
                      outro, wipe=False, bg_video=sting, fade_out=True)
    parts.append(outro)

    joined = os.path.join(work, "joined.mp4")
    video.crossfade_concat(parts, joined, SCENE_XFADE)

    final = joined
    if MUSIC:
        try:
            bed = video.build_bed(work, video.probe_duration(joined))
            scored = os.path.join(work, "brief.mp4")
            video.add_music(joined, bed, scored)
            final = scored
            print("music bed mixed under the narration")
        except Exception as e:
            # the bulletin is finished either way; music is the optional layer
            print(f"music step skipped: {str(e)[:150]}", file=sys.stderr)
    size = os.path.getsize(final)
    dur = video.probe_duration(final)
    print(f"final video: {size / 1e6:.1f} MB, {dur:.0f}s")

    # The bitrate was sized from narration duration before rendering, so this
    # should be the only full-resolution encode.
    limit = 49 * 1024 * 1024
    if size > limit:
        raise RuntimeError(
            f"first-pass bitrate encode exceeded Telegram's 49 MiB safety "
            f"limit ({size / 1e6:.1f} MB at {target_kbps} kbps)")
    return final


def main() -> None:
    day = resolve_day()
    if day is None:
        return

    posts = fetch_posts(SOURCE, day)
    print(f"{day}: collected {len(posts)} posts from @{SOURCE}")
    if len(posts) < 2:
        print("not enough for a brief, nothing published")
        return

    # the previous two days' posts, as background the writer may draw on to
    # complete a continuing story — a failure here costs context, not the run
    background = []
    for back in (1, 2):
        prev = day - dt.timedelta(days=back)
        try:
            for p in fetch_posts(SOURCE, prev):
                background.append(f"[{prev} {p['time']}] {p['text']}")
        except Exception as e:
            print(f"background fetch for {prev} failed: {str(e)[:80]}",
                  file=sys.stderr)

    brief = summarize(posts, day, "\n\n".join(background), load_recent(),
                      fetch_wire(day))
    words = sum(len(s["script"].split()) for s in brief["segments"])
    print(f"script: {words} words across {len(brief['segments'])} segments")

    if not os.path.exists(PRESENTER):
        raise RuntimeError(f"{PRESENTER} is missing — the video needs it")

    work = tempfile.mkdtemp(prefix="midworld-")
    try:
        # Video only, by request. If the render fails the run fails loudly (and
        # can be re-run) rather than quietly sending a separate voice note —
        # the channel gets the video bulletin or nothing.
        final = build(brief, day, work, posts)
        if DRY_RUN:
            # preview mode: keep the finished file for inspection (the workflow
            # uploads it as an artifact) and do NOT post anything to Telegram
            preview = os.path.join(os.getcwd(), "preview.mp4")
            shutil.copyfile(final, preview)
            print(f"dry run — wrote {preview} ({os.path.getsize(preview)/1e6:.1f} MB), "
                  f"nothing published")
            return
        publish_video(day, brief.get("headline", ""), final)
        print("published video")
        # the workflow commits this marker so the catch-up cron can tell a
        # published day from a missed one
        with open(MARKER, "w") as f:
            f.write(day.isoformat())
        # ...and tonight's story list, so tomorrow's writer treats running
        # stories as follow-ups
        remember_brief(day, brief)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
