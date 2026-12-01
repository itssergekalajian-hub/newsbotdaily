"""Render and publish a branded 4:5 MidWorld Daily Instagram carousel.

Two entry points, run as separate workflow steps so the slides are committed
(and publicly addressable) before Instagram is asked to fetch them:

    python insta_slides.py render    — write slides/latest/*.jpg + deck.json
    python insta_slides.py publish   — post the carousel via the IG Graph API
    python insta_slides.py render-reel — build a vertical story highlight Reel
    python insta_slides.py publish-reel — publish the optional Reel
    python insta_slides.py check-auth — print the connected Instagram username

Publishing needs two repo secrets — IG_USER_ID (the Instagram Business
account's numeric id) and IG_ACCESS_TOKEN (a long-lived Graph API token with
instagram_content_publish) — and quietly explains what's missing when they
aren't set, so the render keeps working before the account exists.
"""

import base64
import asyncio
import concurrent.futures
import datetime as dt
import email.utils
import functools
import html
import io
import json
import os
import re
import shutil
import sys
import subprocess
import tempfile
import time
import textwrap
import xml.etree.ElementTree as ET
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

import daily_news as dn

W, H = 1080, 1350                 # Instagram portrait
OUT_DIR = "slides/latest"
RECENT_HEADLINES_PATH = os.path.join("slides", "recent_headlines.json")
TEMPLATES = "templates/ig"
IG_MARKER = ".last_ig"            # last day actually POSTED to Instagram
MAX_STORIES = 10                  # Instagram Graph API caps a carousel at 12 items
MAX_SLIDES = MAX_STORIES + 2      # cover + stories + closing follow slide
CAPTION_HEADER = "Here's What Happened in the World in the Last 24 Hours:"
CAPTION_FOOTER = (
    "Follow @midworlddaily — join our live 24/7 Telegram channels via the link in bio.")
CAPTION_VARIANTS = (
    (
        CAPTION_HEADER,
        CAPTION_FOOTER,
    ),
    (
        "Your 24-Hour World News Brief:",
        "Follow @midworlddaily for updates. Find our live 24/7 Telegram channels via the link in bio.",
    ),
    (
        "The World in the Last 24 Hours: The Stories That Matter",
        "Follow @midworlddaily — find our live 24/7 Telegram channels through the link in bio.",
    ),
    (
        "Today's Global News: A 24-Hour Brief",
        "Follow @midworlddaily. Get live 24/7 Telegram updates through the link in bio.",
    ),
)
BRAND = "MIDWORLD DAILY"
IG_HANDLE = os.getenv("IG_HANDLE", "@midworlddaily").strip() or "@midworlddaily"
if not IG_HANDLE.startswith("@"):
    IG_HANDLE = f"@{IG_HANDLE}"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(BASE_DIR, "fonts")
ANTON = os.path.join(FONT_DIR, "Anton-Regular.ttf")
OBSIDIAN = "#070A0F"
CYAN = "#00E5FF"
SIGNAL_GOLD = "#FFC400"
YELLOW = SIGNAL_GOLD
IG_EMOTION_FEEDS = (
    "https://nypost.com/news/feed/",
    "https://www.dailymail.co.uk/news/index.rss",
    "https://www.dailymail.co.uk/sciencetech/index.rss",
    "https://www.theguardian.com/world/rss",
    "https://www.space.com/feeds/all",
    "https://phys.org/rss-feed/breaking/",
    "https://www.goodnewsnetwork.org/feed/",
    "https://www.cbsnews.com/latest/rss/world",
    "https://www.independent.co.uk/news/world/rss",
    "https://www.upi.com/rss/Odd_News/",
    "http://feeds.bbci.co.uk/news/science_and_environment/rss.xml",
)
_CHROME_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
IG_FEED_HEADERS = {
    "User-Agent": _CHROME_USER_AGENT,
    "Accept": "application/rss+xml, application/atom+xml, application/xml, "
              "text/xml, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
IG_ARTICLE_HEADERS = {
    "User-Agent": _CHROME_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
IG_IMAGE_HEADERS = {
    "User-Agent": _CHROME_USER_AGENT,
    "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
TEXT_MODELS = (
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-4-hydrogen",
)
DEPRECATED_TEXT_MODELS = frozenset({
    "gemini-2.0-flash",
    "gemini-2.0-flash-001",
    "gemini-2.0-flash-lite",
    "gemini-2.0-flash-lite-001",
    "gemini-2.5-flash",
    "gemini-2.5-flash-preview-05-20",
    "gemini-2.5-flash-preview-09-2025",
    "gemini-2.5-flash-lite-preview-09-2025",
    "gemini-3.1-flash-lite-preview",
})
IMAGE_MODELS = (
    "gemini-nano-banana-2.1",
    "gemini-3.1-flash-lite-image",
    "gemini-3.1-flash-image",
    "gemini-2.5-flash-image",
)
MODEL_BACKOFFS = (5, 15, 25)

REGION_ART = (
    (("sport", "football", "mma", "tennis", "basket", "olymp", "formula"),
     "sports.png"),
    (("middle east", "gulf", "israel", "iran", "gaza", "lebanon", "syria",
      "saudi", "qatar", "yemen", "iraq", "turkey"), "mideast.png"),
    (("europe", "ukraine", "russia", "britain", "france", "german", "spain",
      "italy", "poland", "balkan"), "europe.png"),
    (("asia", "china", "japan", "korea", "india", "taiwan", "pacific",
      "indonesia", "pakistan", "afghan"), "asia.png"),
    (("america", "united states", "washington", "canada", "brazil", "mexico",
      "argentin", "venezuel", "latin"), "americas.png"),
    (("africa", "nigeria", "kenya", "egypt", "ethiop", "sudan", "sahel",
      "congo", "maghreb"), "africa.png"),
)


def art_for(region: str) -> str:
    low = region.lower()
    for keys, name in REGION_ART:
        if any(k in low for k in keys):
            return os.path.join(TEMPLATES, name)
    return os.path.join(TEMPLATES, "global.png")


# The context-scene library provides branded fallbacks when image generation
# and a story-specific press photo are both unavailable.
SCENES = {
    "missile_strike": "missiles streak across a night sky over a burning city",
    "fighter_jets": "fighter jets bank over desert terrain, smoke below",
    "drones_refinery": "drones circle a burning oil refinery at night",
    "naval_strait": "warships escort an oil tanker through a narrow strait",
    "tank_column": "a column of tanks on a muddy winter road",
    "soldiers_trench": "soldiers in a trench at dusk, flares on the horizon",
    "city_ruins": "a rubble-strewn city street in smoke after a strike",
    "summit_hall": "a grand negotiation hall, long table, rows of flags",
    "handshake": "a handshake between suited figures before flags",
    "assembly_podium": "a podium in a vast international assembly hall",
    "election": "a ballot box in a dark polling hall",
    "protest_night": "a huge night protest crowd with banners and flares",
    "riot_police": "a line of riot police with shields in smoke",
    "courtroom": "a gavel and scales in a dark courtroom",
    "markets_up": "a trading floor glowing green, screens rising",
    "markets_down": "a trading floor glowing red, screens falling",
    "oil_energy": "pumpjacks and a refinery against a sunset",
    "pipeline": "a gas pipeline crossing a snowy landscape",
    "tech_ai": "a glowing data centre corridor, circuit-board light",
    "rocket_launch": "a rocket lifting off at night",
    "city_fire": "firefighters silhouetted against a burning building",
    "flood_rescue": "a rescue boat on a flooded city street",
    "earthquake": "rescue workers on a collapsed building at dawn",
    "aviation": "an airliner on a rain-slick tarmac under storm light",
    "football_night": "a packed football stadium, players celebrating",
    "mma_cage": "an octagon cage under a single spotlight",
}


def scene_art(art: str | None) -> str | None:
    if isinstance(art, str) and art.strip().lower() in SCENES:
        path = os.path.join(TEMPLATES, "scenes",
                            f"{art.strip().lower()}.png")
        if os.path.exists(path):
            return path
    return None


SLIDES_PROMPT = """You are the editor of MidWorld Daily, a global news carousel
covering the last 24 hours ending {date}. Select exactly ten distinct,
emotionally powerful stories grounded entirely in the supplied channel posts,
human-interest feeds, and agency headlines. Never add, infer, or embellish a
fact that those sources do not support. Use precise details and vivid human
stakes so readers immediately feel joy, heartbreak, anger, excitement, awe, or
fear without sensationalizing or overstating what happened.

Build a varied emotional mix across all ten stories, choosing only categories
supported by the actual reporting: heartwarming medical or rescue miracles;
injustice, scams, or laws with a concrete impact on ordinary people's wallets
or rights; alarming escalations, disasters, or immediate dangers; astonishing
science, AI, or space breakthroughs; and genuinely wild real-world events.
Prefer stories with clear people, consequences, and meaningful change. Skip
routine arrivals, diplomatic meetings, dry corporate filings, and
administrative announcements unless the reporting contains a specific,
dramatic development that matters to people. Do not repeat the same event.
Put the most compelling story first. Ten story slides plus a cover and closing
slide make a 12-item Instagram carousel.

Return ONLY JSON, no markdown fences:
{{"cover_scene_prompt":"A bold, high-impact global-news centerpiece collage:
a dramatic Earth horizon behind two or three expressive chest-up people, plus
the single most striking visual prop grounded in today's stories. Layer the
subjects into one cohesive, cinematic vertical 4:5 composition; do not use
split landscape boxes. No text, letters, logos, or watermarks.",
 "comment_question":"One natural, engaging sentence ending with a question mark.",
 "slides":[{{"region":"World, Markets, or another concise category",
 "headline":"One complete, self-contained, natural everyday-English sentence
of 8-15 words, in uppercase, with no trailing period. Make the full event and
why it matters immediately understandable on this slide alone; avoid clipped
newspaper fragments or jargon such as ICC KILLING TRIAL or AFTER HOSPITAL
STUDY. Wrap 1-2 key phrases in **double asterisks**.",
 "caption":"Exactly two complete factual sentences, 130-165 characters total
including spaces. Sentence one clearly says what happened; sentence two
states the human impact, a supported number, or the consequence. No emoji,
numbering, bullets, headline, source list, or social handles.",
 "scene_prompt":"A specific photorealistic 4:5 editorial scene for this story,
clear, vivid, beautiful and tailored to the exact topic and subject. No text.",
 "badge":"A concise 2-3 word metric or status, or empty string.",
 "photo":17,
 "source_post":17,
 "source_url":"Exact article URL from the provided post links or wire context,
 otherwise an empty string."}}]}}

Rules:
- Return exactly ten stories and preserve their emotional/conversation value
and importance order.
- Avoid repeating any story from the recent published headlines below unless
  today's reporting contains a major new factual development. For an update,
  state the genuinely new facts and distinguish them from the prior coverage.
- Every headline MUST be one complete, self-contained natural sentence in
everyday English, 8-15 words, uppercase, with no period at the end. Name what
happened and its meaningful consequence so the slide makes sense by itself.
Never use clipped fragments or newspaper shorthand. Emphasize 1-2 key phrases
with **double asterisks**; use no other markdown.
- Every caption MUST be exactly two complete, understandable sentences and
130-165 characters including spaces. Sentence one states what happened;
sentence two gives the human impact, supported number, or consequence. Keep
the exact facts grounded in the supplied sources. This length lets all 20
sentences fit the final Instagram caption without chopping sentences. Include
one natural one-line comment_question inviting a response.
- Scene prompts are clear, vivid, beautiful photorealistic 4:5 editorial
images directly depicting each story's exact topic and subject. Badges are
short 2-3 word metric/status labels or empty. Avoid unrelated decoration.
- "photo" is the one-based number of a channel POST whose attached photo visibly
depicts this exact story; otherwise use null. "source_post" is the one-based
channel POST most directly reporting this story, preferably one with an article link. "source_url"
must exactly match an article URL provided in the context. Never choose a logo,
screenshot, meme or unrelated photo. Never include social-media handles.
- Let emotion and human stakes come through; factual accuracy is absolute.
No emojis in any returned field.

POSTS FROM {date} (the available reporting window):
{items}

AGENCY HEADLINES (context only):
{wire}

HUMAN-INTEREST AND VIRAL FEEDS:
{emotion_items}

RECENTLY PUBLISHED HEADLINES (last 3 days; do not repeat without a major new
factual development):
{recent_headlines}
"""


class DeckGenerationError(RuntimeError):
    def __init__(self, message: str, retryable_http_failure: bool = False):
        super().__init__(message)
        self.retryable_http_failure = retryable_http_failure


def _text_model_attempts() -> tuple[str, ...]:
    models = list(TEXT_MODELS)
    get_candidates = getattr(dn, "candidate_models", None)
    if not callable(get_candidates):
        return tuple(models)
    try:
        candidates = get_candidates()
    except (requests.exceptions.RequestException, RuntimeError, ValueError,
            KeyError, TypeError) as exc:
        print(f"could not load additional Gemini models: {exc}",
              file=sys.stderr)
        return tuple(models)

    added = 0
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        model = candidate.removeprefix("models/").strip()
        if ("flash" not in model or model in models
                or model in DEPRECATED_TEXT_MODELS):
            continue
        models.append(model)
        added += 1
        if added == 2:
            break
    return tuple(models)


def _validate_generated_deck(deck: dict, posts: list[dict], day: dt.date,
                             wire: str,
                             emotion_items: list[dict] | None = None) -> dict:
    slides = [slide for slide in deck.get("slides", [])
              if isinstance(slide, dict) and slide.get("headline")
              and slide.get("caption") and slide.get("scene_prompt")]
    slides = slides[:MAX_STORIES]
    if len(slides) != MAX_STORIES:
        raise RuntimeError(
            f"Gemini returned {len(slides)} valid stories; expected {MAX_STORIES}")
    for slide in slides:
        slide["headline"] = re.sub(
            r"\s+", " ", _safe_instagram_copy(
                slide["headline"])).strip()
        slide["headline"] = _strip_headline_period(slide["headline"]).upper()
        emphasis = re.findall(r"\*\*(.+?)\*\*", slide["headline"])
        words = re.findall(r"\b[\w'-]+\b", slide["headline"].replace("**", ""))
        plain_headline = slide["headline"].replace("**", "")
        if (not 8 <= len(words) <= 15
                or slide["headline"].endswith(".")
                or re.search(r"[.!?]\s", plain_headline)
                or not 1 <= len(emphasis) <= 2
                or slide["headline"].count("**") != len(emphasis) * 2):
            raise RuntimeError(
                "Gemini returned a headline outside the complete 8-15 word / "
                "1-2 highlighted-span requirements")
        paragraph = re.sub(
            r"^\s*(?:[-*•]|\d+[.)])\s*", "", slide["caption"]).strip()
        sentences = re.split(r"(?<=[.!?])\s+", paragraph)
        if (len(sentences) != 2 or any(not sentence for sentence in sentences)
                or not paragraph.endswith((".", "!", "?"))
                or not 130 <= len(paragraph) <= 165):
            raise RuntimeError(
                "Gemini returned a caption outside the two-sentence, "
                "130-165 character requirements")
        slide["caption"] = _safe_instagram_copy(" ".join(sentences)).strip()
        badge = re.sub(
            r"\s+", " ", _safe_instagram_copy(
                str(slide.get("badge", "")))).strip()
        slide["badge"] = " ".join(badge.split()[:3]).upper()
        slide["scene_prompt"] = _safe_instagram_copy(
            str(slide["scene_prompt"])).strip()
    question = re.sub(
        r"\s+", " ", _safe_instagram_copy(
            str(deck.get("comment_question", ""))).strip())
    if (not question or not question.endswith("?") or question.count("?") != 1
            or len(re.split(r"(?<=[.!?])\s+", question)) != 1):
        raise RuntimeError(
            "Gemini did not return a one-line comment_question")
    deck["comment_question"] = question
    deck["cover_scene_prompt"] = _safe_instagram_copy(
        deck.get("cover_scene_prompt", "")).strip()
    if not deck["cover_scene_prompt"]:
        raise RuntimeError("Gemini did not return a cover scene prompt")
    allowed_urls = {
        url.rstrip(".,;:]}")
        for url in re.findall(r"https?://[^\s<>()\"']+", wire)
    }
    allowed_urls.update(
        link for post in posts for link in (post.get("links") or [])
        if isinstance(link, str))
    allowed_urls.update(
        item["url"] for item in (emotion_items or [])
        if isinstance(item.get("url"), str))
    for slide in slides:
        source_url = slide.get("source_url", "")
        slide["source_url"] = (
            source_url.strip()
            if isinstance(source_url, str) and source_url.strip() in allowed_urls
            else "")
    deck["slides"] = slides
    deck["date"] = day.isoformat()
    deck["caption"] = (
        "Here's What Happened in the World in the Last 24 Hours:\n\n"
        + "\n\n".join(slide["caption"] for slide in slides)
    )
    return deck


def write_deck(posts: list[dict], day: dt.date, wire: str | None = None,
               emotion_items: list[dict] | None = None,
               recent_headlines: list[str] | None = None) -> dict:
    items = "\n\n---\n\n".join(
        f"POST {i} [{p['time']}]{' [has photo]' if p.get('images') else ''}\n"
        f"{'ARTICLE LINKS: ' + ', '.join(p.get('links', [])) + chr(10) if p.get('links') else ''}"
        f"{p['text']}"
        for i, p in enumerate(posts, 1))
    if wire is None:
        wire = dn.fetch_wire(day)
    emotion_context = "\n\n---\n\n".join(
        f"{item.get('title', '')}\n"
        f"{item.get('summary', '')}\n"
        f"SOURCE: {item.get('url', '')}"
        for item in (emotion_items or []))
    prompt = SLIDES_PROMPT.format(date=f"{day:%A, %d %B %Y}",
                                  items=items[:300_000],
                                  wire=wire[:30_000],
                                  emotion_items=emotion_context[:60_000],
                                  recent_headlines="\n".join(
                                      f"- {headline}"
                                      for headline in (recent_headlines or []))
                                  or "(none)")
    # the writer SEES the photos, so its "photo" picks are judged by what
    # each picture shows — the same grounding the video bulletin uses
    photos = dn._photo_parts(posts)
    print(f"slide deck: {len(photos) // 2} photos attached")
    body = {"contents": [{"parts": [{"text": prompt}] + photos}],
            "generationConfig": {"temperature": 0.5, "maxOutputTokens": 16384,
                                 "responseMimeType": "application/json"}}
    headers = {"x-goog-api-key": dn.GEMINI_KEY,
               "Content-Type": "application/json"}
    last_error = "no Gemini models were available"
    backoff_index = 0
    models = _text_model_attempts()
    for model_index, model in enumerate(models):
        try:
            response = requests.post(
                f"{dn.GEMINI_ROOT}/models/{model}:generateContent",
                headers=headers, json=body, timeout=180)
        except requests.exceptions.RequestException as exc:
            print(f"text model {model} failed ({exc.__class__.__name__}): {exc}",
                  file=sys.stderr)
            last_error = f"{model}: {exc}"
            continue

        if not response.ok:
            last_error = (f"{model}: HTTP {response.status_code}: "
                          f"{response.text[:600]}")
            print(f"text model {model} returned {response.status_code}: "
                  f"{response.text[:400]}", file=sys.stderr)
            if (response.status_code == 429
                    or 500 <= response.status_code <= 599):
                if (model_index < len(models) - 1
                        and backoff_index < len(MODEL_BACKOFFS)):
                    wait = MODEL_BACKOFFS[backoff_index]
                    backoff_index += 1
                    print(f"trying next text model in {wait}s", file=sys.stderr)
                    time.sleep(wait)
            continue

        finish_reason = "unknown"
        try:
            payload = response.json()
            candidates = payload.get("candidates") or []
            candidate = candidates[0] if candidates else {}
            finish_reason = candidate.get("finishReason", "unknown")
            if finish_reason == "MAX_TOKENS":
                raise ValueError("generation finished with MAX_TOKENS")
            parts = (candidate.get("content") or {}).get("parts") or []
            text_parts = [
                part["text"] for part in parts
                if isinstance(part.get("text"), str) and part["text"].strip()
            ]
            raw = "\n".join(
                part["text"] for part in parts
                if not part.get("thought")
                and isinstance(part.get("text"), str)
                and part["text"].strip()
            )
            if not raw:
                raw = "\n".join(text_parts)
            if not raw:
                raise ValueError("model returned no non-empty text parts")
            deck = _validate_generated_deck(
                dn._extract_json(raw), posts, day, wire, emotion_items)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError,
                RuntimeError) as exc:
            last_error = f"{model} (finishReason={finish_reason}): {exc}"
            print(f"text model {model} failed (finishReason={finish_reason}): "
                  f"{exc}", file=sys.stderr)
            continue
        return deck

    raise DeckGenerationError(last_error, retryable_http_failure=True)


def _safe_instagram_copy(text: str) -> str:
    protected_handle = "\0IG_HANDLE\0"
    text = text.replace(IG_HANDLE, protected_handle)
    text = re.sub(r"(?<![\w])@[A-Za-z0-9._]+", "", text,
                  flags=re.IGNORECASE)
    return text.replace(protected_handle, IG_HANDLE)


def _caption_boilerplate(day: dt.date | str | None = None) -> tuple[str, str]:
    if isinstance(day, str):
        try:
            day = dt.date.fromisoformat(day)
        except ValueError:
            day = None
    index = day.toordinal() % len(CAPTION_VARIANTS) if day else 0
    return CAPTION_VARIANTS[index]


def _fit_caption(caption: str, limit: int = 2180,
                 comment_question: str = "",
                 day: dt.date | str | None = None) -> str:
    """Keep the ordered story copy, question, header, and footer within limit."""
    header, footer = _caption_boilerplate(day)
    limit = max(limit, len(header) + len(footer) + 4)
    text = str(caption or "").strip()
    for existing_header, _ in CAPTION_VARIANTS:
        if text.startswith(existing_header):
            text = text[len(existing_header):].strip()
            break
    body = text
    for _, existing_footer in CAPTION_VARIANTS:
        if body.endswith(existing_footer):
            body = body[:-len(existing_footer)].rstrip()
            break
    existing_paragraphs = re.split(r"\n\s*\n", body)
    if (existing_paragraphs
            and re.search(r"24/7 live breaking wire & market alerts",
                          existing_paragraphs[-1], re.IGNORECASE)):
        existing_paragraphs.pop()
    body = "\n\n".join(existing_paragraphs)
    paragraphs = [_safe_instagram_copy(part.strip()) for part in
                  re.split(r"\n\s*\n", body)
                  if part.strip()]
    question = re.sub(r"\s+", " ", _safe_instagram_copy(
        str(comment_question or "").strip()))
    if question and paragraphs and paragraphs[-1] == question:
        paragraphs.pop()

    def assemble(stories: list[str], prompt: str) -> str:
        parts = [header, *stories]
        if prompt:
            parts.append(prompt)
        parts.append(footer)
        return "\n\n".join(parts)

    for index in sorted(range(len(paragraphs)),
                        key=lambda item: len(paragraphs[item]), reverse=True):
        if len(assemble(paragraphs, question)) <= limit:
            break
        sentences = re.split(r"(?<=[.!?])\s+", paragraphs[index], maxsplit=1)
        if len(sentences) > 1:
            paragraphs[index] = sentences[0].strip()

    result = assemble(paragraphs, question)
    if len(result) <= limit:
        return result

    stories = "\n\n".join(paragraphs)
    fixed_length = (len(header) + 2 + 2 + len(footer)
                    + (len(question) + 2 if question else 0))
    available = max(0, limit - fixed_length - 3)
    truncated = stories[:available]
    if len(stories) > len(truncated):
        truncated = truncated.rsplit(" ", 1)[0].rstrip()
    if truncated:
        paragraphs = [truncated + "..."]
    else:
        paragraphs = []

    result = assemble(paragraphs, question)
    if len(result) <= limit:
        return result
    question_space = max(
        0, limit - len(header) - len(footer) - 4)
    question = question[:max(0, question_space - 3)].rsplit(" ", 1)[0].rstrip()
    if question:
        question += "..."
    result = assemble([], question)
    return result[:limit]


# Anton: the tall condensed display face the poster format is built on —
# committed to the repo (OFL licence) so every runner renders identically
ANTON = os.path.join(FONT_DIR, "Anton-Regular.ttf")


def _font(size: int) -> ImageFont.FreeTypeFont:
    path = ANTON
    try:
        return ImageFont.truetype(path, size=size)
    except OSError:
        fallback = (r"C:\Windows\Fonts\arialbd.ttf" if os.name == "nt"
                    else "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
        return ImageFont.truetype(fallback, size=size)


def _ui_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    weight = "Bold" if bold else "Regular"
    for family in ("Inter", "Montserrat"):
        path = os.path.join(FONT_DIR, f"{family}-{weight}.ttf")
        if os.path.isfile(path):
            return ImageFont.truetype(path, size=size)
    if os.name == "nt":
        fallback = (r"C:\Windows\Fonts\segoeuib.ttf" if bold
                    else r"C:\Windows\Fonts\segoeui.ttf")
    else:
        fallback = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
                    if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    if os.path.isfile(fallback):
        return ImageFont.truetype(fallback, size=size)
    return ImageFont.load_default()


def _tracked_width(text: str, font: ImageFont.FreeTypeFont,
                   tracking: int) -> float:
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    return sum(probe.textlength(character, font=font) for character in text) + (
        max(0, len(text) - 1) * tracking)


def _draw_tracked_text(draw: ImageDraw.ImageDraw, x: float, y: float,
                       text: str, font: ImageFont.FreeTypeFont, fill: str,
                       tracking: int = 2) -> None:
    for character in text:
        draw.text((round(x), y), character, font=font, fill=fill, anchor="lm")
        x += draw.textlength(character, font=font) + tracking


def _fit_artwork(path: str | None) -> Image.Image:
    if path and os.path.exists(path):
        with Image.open(path) as source:
            source = ImageOps.exif_transpose(source)
            return ImageOps.fit(source.convert("RGB"), (W, H),
                                method=Image.Resampling.LANCZOS)
    return Image.new("RGB", (W, H), "#101116")


def _lower_scrim_overlay() -> Image.Image:
    start = int(H * 0.58)
    height = H - start
    ramp = Image.new("RGBA", (1, height))
    ramp.putdata([
        (0, 0, 0, round(232 * t * t * (3 - 2 * t)))
        for t in (row / max(height - 1, 1) for row in range(height))
    ])
    gradient = ramp.resize((W, height), Image.Resampling.BILINEAR)
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    overlay.alpha_composite(gradient, (0, start))
    return overlay


def _apply_lower_scrim(image: Image.Image) -> Image.Image:
    return Image.alpha_composite(
        image.convert("RGBA"), _lower_scrim_overlay()).convert("RGB")


def _draw_shadow_text(draw: ImageDraw.ImageDraw, xy: tuple[int, int],
                      text: str, font: ImageFont.FreeTypeFont,
                      fill: str, anchor: str = "mm",
                      stroke_width: int = 2) -> None:
    x, y = xy
    draw.text((x + 2, y + 4), text, font=font, fill="#000000",
              anchor=anchor, stroke_width=stroke_width + 1,
              stroke_fill="#000000")
    draw.text(xy, text, font=font, fill=fill, anchor=anchor,
              stroke_width=stroke_width, stroke_fill="#000000")


def _draw_brand(image: Image.Image, y: int) -> None:
    scale, strip_width, strip_height = 3, 940, 54
    layer = Image.new("RGBA", (strip_width * scale, strip_height * scale),
                      (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    center_x, center_y = layer.width / 2, layer.height / 2
    font = _ui_font(26 * scale)
    tracking, gap, diamond = 2 * scale, 12 * scale, 12 * scale
    left, right = "MIDWORLD", "DAILY"
    left_width = _tracked_width(left, font, tracking)
    right_width = _tracked_width(right, font, tracking)
    total_width = left_width + right_width + diamond + gap * 2
    left_x = center_x - total_width / 2
    diamond_x = left_x + left_width + gap
    right_x = diamond_x + diamond + gap
    rule_gap = 24 * scale
    draw.line((0, center_y, left_x - rule_gap, center_y),
              fill=SIGNAL_GOLD, width=2 * scale)
    draw.line((right_x + right_width + rule_gap, center_y,
               layer.width, center_y), fill=CYAN, width=2 * scale)
    _draw_tracked_text(draw, left_x, center_y, left, font, "#FFFFFF", tracking)
    draw.polygon(
        [(diamond_x + diamond / 2, center_y - diamond / 2),
         (diamond_x + diamond, center_y),
         (diamond_x + diamond / 2, center_y + diamond / 2),
         (diamond_x, center_y)],
        fill=SIGNAL_GOLD,
    )
    _draw_tracked_text(draw, right_x, center_y, right, font, CYAN, tracking)
    strip = layer.resize((strip_width, strip_height), Image.Resampling.LANCZOS)
    image.paste(strip, (70, y), strip)


def _fit_font(text: str, max_width: int, max_size: int,
              min_size: int = 24) -> ImageFont.FreeTypeFont:
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    for size in range(max_size, min_size - 1, -2):
        font = _font(size)
        if probe.textlength(text, font=font) <= max_width:
            return font
    return _font(min_size)


def _draw_pill_button(image: Image.Image, box: tuple[int, int, int, int],
                      label: str, icon: str) -> None:
    scale = 3
    x0, y0, x1, y1 = box
    width, height = (x1 - x0) * scale, (y1 - y0) * scale
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.rounded_rectangle(
        (1, 1, width - 2, height - 2),
        radius=height // 2,
        fill=SIGNAL_GOLD,
    )
    left_padding = 30 * scale
    right_padding = (96 if icon else 30) * scale
    text_region = width - left_padding - right_padding
    font_size = 30 * scale
    tracking = 2 * scale
    font = _ui_font(font_size)
    while (_tracked_width(label, font, tracking) > text_region
           and font_size > 18 * scale):
        font_size -= 2 * scale
        font = _ui_font(font_size)
    text_width = _tracked_width(label, font, tracking)
    _draw_tracked_text(draw, left_padding + (text_region - text_width) / 2,
                       height / 2,
                       label, font, "#0B0D12", tracking)
    if icon:
        mid_y = height // 2
        start_x = width - 48 * scale
        if icon == "chevrons":
            for index in range(2):
                x = start_x + index * 17 * scale
                draw.line(
                    [(x - 6 * scale, mid_y - 10 * scale),
                     (x + 5 * scale, mid_y),
                     (x - 6 * scale, mid_y + 10 * scale)],
                    fill="#0B0D12", width=4 * scale, joint="curve")
        else:
            draw.line((start_x - 8 * scale, mid_y,
                       start_x + 12 * scale, mid_y),
                      fill="#0B0D12", width=4 * scale)
            draw.line(
                [(start_x + 4 * scale, mid_y - 9 * scale),
                 (start_x + 13 * scale, mid_y),
                 (start_x + 4 * scale, mid_y + 9 * scale)],
                fill="#0B0D12", width=4 * scale, joint="curve")
    button = layer.resize((x1 - x0, y1 - y0), Image.Resampling.LANCZOS)
    image.paste(button, (x0, y0), button)


def _draw_story_badge(image: Image.Image, badge: str) -> None:
    badge = re.sub(r"(?:>{2}|[\u25c6\u26a1\u2022])", " ", badge)
    badge = _safe_instagram_copy(re.sub(r"\s+", " ", badge)).strip().upper()
    if not badge:
        return
    scale, height = 3, 68
    font = _ui_font(25 * scale)
    width = min(420, round(_tracked_width(badge, font, 1 * scale) / scale) + 116)
    x, y = W - width - 38, 42
    accent = SIGNAL_GOLD if any(token in badge for token in ("%", "$", "BREAKING")) else CYAN
    layer = Image.new("RGBA", (width * scale, height * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.rounded_rectangle(
        (2, 2, layer.width - 3, layer.height - 3), radius=22 * scale,
        fill=(7, 10, 15, 205), outline=(0, 229, 255, 170), width=2 * scale)
    mid_y = layer.height // 2
    draw.ellipse((18 * scale, mid_y - 7 * scale, 32 * scale, mid_y + 7 * scale),
                 fill=accent)
    _draw_tracked_text(draw, 60 * scale, mid_y, badge, font, "#FFFFFF",
                       1 * scale)
    badge_layer = layer.resize((width, height), Image.Resampling.LANCZOS)
    image.paste(badge_layer, (x, y), badge_layer)


def _save_slide(image: Image.Image, out: str) -> None:
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    image.convert("RGB").save(out, format="JPEG", quality=94, optimize=True)


def _wrap_pixels(words: list[tuple[str, bool]], font: ImageFont.FreeTypeFont,
                 max_width: int) -> list[list[tuple[str, bool]]]:
    draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    lines: list[list[tuple[str, bool]]] = []
    current: list[tuple[str, bool]] = []
    current_width = 0.0
    space = draw.textlength(" ", font=font)
    for word, highlighted in words:
        word_width = draw.textlength(word, font=font)
        next_width = current_width + (space if current else 0) + word_width
        if current and next_width > max_width:
            lines.append(current)
            current, current_width = [], 0.0
        current.append((word, highlighted))
        current_width += (space if len(current) > 1 else 0) + word_width
    if current:
        lines.append(current)
    return lines


def _strip_headline_period(headline: str) -> str:
    return re.sub(r"\.+(\*\*)?\s*$", lambda match: match.group(1) or "",
                  headline).rstrip()


def _headline_words(headline: str) -> list[tuple[str, bool]]:
    headline = _safe_instagram_copy(headline)
    headline = re.sub(r"(?:>{2}|[\u25c6\u26a1\u2022])", " ", headline)
    headline = _strip_headline_period(headline)
    words = []
    for match in re.finditer(r"\*\*(.+?)\*\*|([^*]+)", headline.upper()):
        highlighted = match.group(1) is not None
        content = match.group(1) if highlighted else match.group(2)
        for token in content.split():
            if re.fullmatch(r"[!?,:'%.\u2026;]+", token) and words:
                previous, was_highlighted = words[-1]
                words[-1] = (previous + token, was_highlighted)
            else:
                words.append((token, highlighted))
    return words


def _draw_story_headline(draw: ImageDraw.ImageDraw, headline: str) -> None:
    words = _headline_words(headline)
    chosen_font = _font(50)
    lines = []
    for size in range(86, 49, -2):
        font = _font(size)
        lines = _wrap_pixels(words, font, W - 112)
        line_height = int(size * 1.12)
        if len(lines) <= 4 and len(lines) * line_height <= 390:
            chosen_font = font
            break
    line_height = int(chosen_font.size * 1.12)
    top = 806 + max(0, (396 - len(lines) * line_height) // 2)
    metrics = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    for line_index, line in enumerate(lines):
        widths = [metrics.textlength(word, font=chosen_font)
                  for word, _ in line]
        space = metrics.textlength(" ", font=chosen_font)
        x = (W - sum(widths) - space * max(len(line) - 1, 0)) / 2
        y = top + line_index * line_height
        for (word, highlighted), word_width in zip(line, widths):
            fill = YELLOW if highlighted else "#FFFFFF"
            draw.text((round(x + 2), y + 4), word, font=chosen_font,
                      fill="#000000", stroke_width=3, stroke_fill="#000000")
            draw.text((round(x), y), word, font=chosen_font,
                      fill=fill, stroke_width=2, stroke_fill="#000000")
            x += word_width + space


# the fixed house look every generated illustration is asked for — ONE style
# across every slide, every day, is what makes the feed read as a brand
SCENE_STYLE = (
    ". Create a photorealistic, emotionally expressive editorial scene in a "
    "close-up or medium shot, not a distant landscape. Show authentic human "
    "expressions such as relief, shock, determination, grief, or celebration "
    "when people are relevant to this exact story. Include a dramatic "
    "foreground prop or action that directly depicts the headline, with rich, "
    "high-contrast cinematic lighting and a crisp focal subject in the upper "
    "62% of the vertical 4:5 frame. Keep the lower third smooth, dark, and "
    "uncluttered for headline readability. This is illustrative editorial "
    "artwork, not documentary evidence. Include absolutely no text, letters, "
    "numbers, labels, logos, or watermarks.")


# set once per run when the key proves to have no image-generation quota
_GEN_DEAD = False


@functools.lru_cache(maxsize=1)
def image_models() -> tuple[str, ...]:
    return IMAGE_MODELS


_LOCATION_NAMES = {
    "United States", "United Kingdom", "New York", "South Korea",
    "North Korea", "Middle East", "White House", "European Union",
    "United Nations", "World Bank", "Red Sea", "Arab League",
}
_TITLED_PERSON_RE = re.compile(
    r"\b(?:President|Prime Minister|Foreign Minister|Finance Minister|"
    r"Secretary of State|Chancellor|Governor|CEO|Chairman|Secretary)"
    r"\s+[A-Z][a-z]+(?:[-'][A-Za-z]+)?(?:\s+[A-Z][a-z]+(?:[-'][A-Za-z]+)?){0,2}\b")
_PROPER_NAME_RE = re.compile(
    r"\b[A-Z][a-z]+(?:[-'][A-Za-z]+)?"
    r"(?:\s+[A-Z][a-z]+(?:[-'][A-Za-z]+)?){1,2}\b")


def _deidentify_scene_prompt(prompt: str) -> str:
    role = "a senior public official in a tailored dark suit"
    safe = _TITLED_PERSON_RE.sub(role, prompt)
    safe = _PROPER_NAME_RE.sub(
        lambda match: match.group(0) if match.group(0) in _LOCATION_NAMES else role,
        safe)
    if safe == prompt:
        safe += (" Depict any public figures only as unnamed, vivid descriptive "
                 "roles, never as identifiable people.")
    return safe


def _reference_image_part(path: str | None) -> dict | None:
    if not path or not os.path.isfile(path):
        return None
    with Image.open(path) as image:
        image = ImageOps.exif_transpose(image).convert("RGB")
        image.thumbnail((1200, 1500), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=88, optimize=True)
    return {"inline_data": {
        "mime_type": "image/jpeg",
        "data": base64.b64encode(buffer.getvalue()).decode("ascii"),
    }}


def _scene_request(model: str, prompt: str, reference: dict | None) -> requests.Response:
    text = prompt
    if reference:
        text += (" Use the attached press photo as visual grounding for the "
                 "story's real-world details; create a cinematic editorial "
                 "composition without copying text or adding logos.")
    parts = [{"text": text + SCENE_STYLE}]
    if reference:
        parts.append(reference)
    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "responseModalities": ["TEXT", "IMAGE"],
            "imageConfig": {"aspectRatio": "4:5"},
        },
    }
    return requests.post(
        f"{dn.GEMINI_ROOT}/models/{model}:generateContent",
        headers={"x-goog-api-key": dn.GEMINI_KEY,
                 "Content-Type": "application/json"},
        json=body,
        timeout=180,
    )


def _save_generated_scene(response: requests.Response, out: str) -> str:
    """Return 'saved', 'blocked', or 'empty' for an image-generation reply."""
    try:
        payload = response.json()
    except ValueError:
        return "empty"
    candidate = (payload.get("candidates") or [{}])[0]
    if candidate.get("finishReason") == "IMAGE_OTHER":
        return "blocked"
    for part in candidate.get("content", {}).get("parts", []):
        blob = (part.get("inlineData") or part.get("inline_data") or {}).get("data")
        if not blob:
            continue
        try:
            data = base64.b64decode(blob, validate=True)
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                ImageOps.fit(
                    image.convert("RGB"), (W, H),
                    method=Image.Resampling.LANCZOS,
                ).save(out, format="PNG")
            return "saved"
        except (OSError, ValueError) as exc:
            print(f"  generated scene was not a valid image: {exc}",
                  file=sys.stderr)
    return "empty"


def gen_scene(scene_prompt: str, out: str,
              reference_photo: str | None = None) -> bool:
    """Generate signature 4:5 artwork, grounded by an optional press photo."""
    global _GEN_DEAD
    if _GEN_DEAD:
        return False
    reference = _reference_image_part(reference_photo)
    safe_prompt = None
    models = image_models()
    for model in models:
        prompt = safe_prompt or scene_prompt
        for prompt_attempt in range(2):
            try:
                response = _scene_request(model, prompt, reference)
            except requests.exceptions.RequestException as exc:
                print(f"  scene gen {model}: {str(exc)[:120]}", file=sys.stderr)
                break
            blocked = response.status_code == 400
            if response.ok:
                result = _save_generated_scene(response, out)
                if result == "saved":
                    return True
                blocked = result == "blocked"
                if not blocked:
                    print(f"  scene gen {model}: no usable image in reply",
                          file=sys.stderr)
                    break
            else:
                print(f"  scene gen {model}: HTTP {response.status_code} "
                      f"{response.text[:220]}", file=sys.stderr)
                if response.status_code == 429 and (
                        "billing" in response.text.lower()
                        or "check your plan" in response.text.lower()):
                    _GEN_DEAD = True
                    return False
            if blocked and safe_prompt is None:
                safe_prompt = _deidentify_scene_prompt(scene_prompt)
                prompt = safe_prompt
                continue
            break
    return False


def probe() -> None:
    """One honest end-to-end test of the scene generator, for a quick run."""
    print("image models:", list(image_models()))
    out = os.path.join(tempfile.mkdtemp(), "probe.png")
    ok = gen_scene("A damaged oil tanker escorted through a narrow strait "
                   "at dawn, warships silhouetted on the horizon", out)
    print("generated:", ok and f"{os.path.getsize(out)} bytes")


def render_story(work: str, idx: int, total: int, slide: dict,
                 date_text: str, bg: str, out: str,
                 is_photo: bool = False) -> None:
    """Compose the story artwork and highlighted headline with Pillow."""
    image = _apply_lower_scrim(_fit_artwork(bg)).convert("RGBA")
    _draw_story_badge(image, str(slide.get("badge", "")))
    draw = ImageDraw.Draw(image)
    _draw_story_headline(draw, slide["headline"])
    _draw_brand(image, 1255)
    _save_slide(image, out)


def render_cover(work: str, cover_line: str, date_text: str, total: int,
                 out: str, bg: str | None = None) -> None:
    background = _fit_artwork(bg or os.path.join(TEMPLATES, "cover.png"))
    overlay = _lower_scrim_overlay()
    draw = ImageDraw.Draw(overlay)
    title_lines = (
        ("WHAT HAPPENED", "#FFFFFF", 88),
        ("IN THE WORLD", SIGNAL_GOLD, 91),
        ("IN THE LAST 24 HOURS", SIGNAL_GOLD, 64),
    )
    for (text, color, size), y in zip(title_lines, (850, 945, 1042)):
        _draw_shadow_text(draw, (W // 2, y), text,
                          _fit_font(text, W - 112, size), color)
    _draw_brand(overlay, 1112)
    _draw_pill_button(overlay, (300, 1204, 780, 1294),
                      "SWIPE LEFT", "chevrons")
    composite = Image.alpha_composite(background.convert("RGBA"), overlay)
    _save_slide(composite, out)


def _rotated_card(image: Image.Image, angle: float) -> Image.Image:
    card = Image.new("RGB", (350, 440), OBSIDIAN)
    card.paste(ImageOps.fit(image.convert("RGB"), (334, 424),
                            method=Image.Resampling.LANCZOS), (8, 8))
    ImageDraw.Draw(card).rectangle((2, 2, 347, 437), outline=CYAN, width=3)
    return card.rotate(angle, resample=Image.Resampling.BICUBIC,
                       expand=True, fillcolor=OBSIDIAN)


def render_outro(work: str, date_text: str, out: str) -> None:
    image = Image.new("RGB", (W, H), OBSIDIAN)
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow)
    glow_draw.ellipse((-260, 20, 520, 800), fill=(0, 229, 255, 24))
    glow_draw.ellipse((660, 100, 1330, 850), fill=(255, 196, 0, 15))
    image = Image.alpha_composite(image.convert("RGBA"), glow).convert("RGB")
    cover_path = os.path.join(OUT_DIR, "01.jpg")
    cover = _fit_artwork(cover_path if os.path.exists(cover_path) else None)
    left = _rotated_card(cover, 8)

    promo = Image.new("RGB", (350, 440), "#0B1520")
    promo_draw = ImageDraw.Draw(promo)
    promo_draw.rectangle((2, 2, 347, 437), outline=CYAN, width=3)
    promo_draw.text((175, 82), "MIDWORLD", font=_ui_font(38),
                    fill="#FFFFFF", anchor="mm")
    promo_draw.text((175, 136), "DAILY", font=_ui_font(34),
                    fill=CYAN, anchor="mm")
    promo_draw.line((38, 182, 312, 182), fill=SIGNAL_GOLD, width=3)
    for y, line in zip((240, 296, 352),
                       ("GLOBAL NEWS", "HUMAN STORIES", "EVERY DAY")):
        promo_draw.text((175, y), line, font=_ui_font(26),
                        fill=SIGNAL_GOLD if y == 352 else "#FFFFFF",
                        anchor="mm")
    right = promo.rotate(-8, resample=Image.Resampling.BICUBIC,
                         expand=True, fillcolor=OBSIDIAN)
    image.paste(left, (75, 120))
    image.paste(right, (655, 120))
    draw = ImageDraw.Draw(image)

    _draw_shadow_text(draw, (W // 2, 690), "REAL-TIME NEWS",
                      _fit_font("REAL-TIME NEWS", W - 90, 88), "#FFFFFF")
    _draw_shadow_text(draw, (W // 2, 790), "BEFORE IT TRENDS",
                      _fit_font("BEFORE IT TRENDS", W - 90, 78),
                      SIGNAL_GOLD)
    subline_font = _ui_font(29)
    draw.text((W // 2, 890), f"Follow {IG_HANDLE} & tap the link in bio",
              font=subline_font, fill="#FFFFFF", anchor="mm")
    draw.text((W // 2, 934), "for our 24/7 Telegram channels",
              font=subline_font, fill="#FFFFFF", anchor="mm")
    _draw_pill_button(image, (320, 1000, 760, 1092), "LINK IN BIO", "arrow")
    _draw_brand(image, 1236)
    _save_slide(image, out)


def target_day() -> dt.date:
    env = os.getenv("TARGET_DATE", "").strip()
    if env:
        return dt.date.fromisoformat(env)
    # just after local midnight this is the day that just ended; by afternoon
    # it is today-so-far — either way, the most recent full stretch of news
    return (dt.datetime.now(dn.TZ) - dt.timedelta(hours=12)).date()


def _feed_text(element: ET.Element, wanted: set[str]) -> str:
    for child in list(element):
        name = child.tag.rsplit("}", 1)[-1].lower()
        if name in wanted:
            if name == "link":
                link_attrs = {
                    key.rsplit("}", 1)[-1].lower(): value
                    for key, value in child.attrib.items()
                }
                value = (link_attrs.get("href")
                         or link_attrs.get("resource")
                         or child.text or "")
                return html.unescape(value).strip()
            value = "".join(child.itertext())
            text = BeautifulSoup(html.unescape(value), "html.parser").get_text(
                " ", strip=True)
            if text:
                return text
    return ""


def _fetch_emotion_feed(feed_url: str) -> list[dict]:
    try:
        response = requests.get(
            feed_url, headers=IG_FEED_HEADERS, timeout=10)
        response.raise_for_status()
        root = ET.fromstring(response.content)
    except (requests.exceptions.RequestException, ET.ParseError, OSError) as exc:
        print(f"  human-interest feed unavailable ({feed_url}): {exc}",
              file=sys.stderr)
        return []

    entries = [
        element for element in root.iter()
        if element.tag.rsplit("}", 1)[-1].lower() in ("item", "entry")
    ]
    results = []
    for entry in entries:
        if len(results) >= 12:
            break
        title = _feed_text(entry, {"title"})
        if not title:
            continue
        published_text = _feed_text(
            entry, {"pubdate", "published", "updated", "date"})
        if published_text:
            published_at = _parse_feed_datetime(published_text)
            if published_at is None:
                print(
                    f"  skipping feed item with unreadable publication date: "
                    f"{feed_url}",
                    file=sys.stderr,
                )
                continue
            age = dt.datetime.now(dt.timezone.utc) - published_at
            if age > dt.timedelta(hours=36):
                continue
        url = _feed_text(entry, {"link"})
        summary = _feed_text(entry, {"description", "summary", "content", "encoded"})
        results.append({
            "title": title[:400],
            "summary": summary[:1000],
            "url": url,
            "feed": feed_url,
        })
    return results


def _parse_feed_datetime(value: str) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def fetch_emotion_feeds() -> list[dict]:
    """Fetch viral and human-interest RSS/Atom entries concurrently."""
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=len(IG_EMOTION_FEEDS)) as executor:
        return [
            item
            for feed_items in executor.map(_fetch_emotion_feed, IG_EMOTION_FEEDS)
            for item in feed_items
        ]


def _posts_last_24h(end: dt.datetime) -> list[dict]:
    start = end - dt.timedelta(hours=24)
    last_day = (end - dt.timedelta(microseconds=1)).date()
    posts_with_times = []
    current_day = start.date()
    while current_day <= last_day:
        for post in dn.fetch_posts(dn.SOURCE, current_day):
            try:
                post_time = dt.datetime.strptime(post["time"], "%H:%M").time()
            except (KeyError, ValueError) as exc:
                print(f"  skipping post with invalid time: {exc}", file=sys.stderr)
                continue
            created = dt.datetime.combine(current_day, post_time).replace(
                tzinfo=dn.TZ)
            if start <= created < end:
                posts_with_times.append((created, post))
        current_day += dt.timedelta(days=1)
    posts_with_times.sort(key=lambda item: item[0])
    return [post for _, post in posts_with_times]


def _download_story_photo(slide: dict, posts: list[dict], work: str,
                          index: int) -> tuple[str, int, str] | None:
    """Prefer a high-resolution source image, retaining valid Telegram photos."""
    photo_pick = slide.get("photo")
    if not isinstance(photo_pick, int) or not 1 <= photo_pick <= len(posts):
        photo_pick = None
    source_pick = slide.get("source_post")
    if not isinstance(source_pick, int) or not 1 <= source_pick <= len(posts):
        source_pick = photo_pick
    source_url = slide.get("source_url")
    if source_pick is None and not (
            isinstance(source_url, str)
            and source_url.startswith(("http://", "https://"))):
        return None
    source_post = posts[source_pick - 1] if source_pick is not None else {}
    fallback = None
    image_post = (posts[photo_pick - 1] if photo_pick is not None
                  else source_post)
    urls = image_post.get("images") or []
    for candidate, url in enumerate(urls):
        raw = os.path.join(work, f"photo{index}-{candidate}.img")
        try:
            if dn._download(url, raw, IG_IMAGE_HEADERS, min_size=(500, 300)):
                with Image.open(raw) as image:
                    width, height = image.size
                fallback = (raw, photo_pick or source_pick,
                            f"post {photo_pick or source_pick} photo")
                if width >= 1000 and height >= 340:
                    return fallback
        except (requests.exceptions.RequestException, OSError, ValueError) as e:
            print(f"    story photo unavailable ({str(e)[:80]}); "
                  "trying next candidate", file=sys.stderr)

    article_urls = []
    if isinstance(source_url, str) and source_url:
        article_urls.append(source_url)
    for key in ("article_url", "source_url", "url"):
        value = source_post.get(key)
        if isinstance(value, str):
            article_urls.append(value)
    links = source_post.get("links") or []
    if isinstance(links, str):
        links = [links]
    for link in links:
        if isinstance(link, str):
            article_urls.append(link)
        elif isinstance(link, dict):
            article_urls.extend(value for key, value in link.items()
                                if key in ("url", "href")
                                and isinstance(value, str))
    article_urls.extend(
        re.findall(r"https?://[^\s<>()\"']+", source_post.get("text", "")))

    for article_index, article_url in enumerate(
            list(dict.fromkeys(article_urls))[:2]):
        if not article_url.startswith(("http://", "https://")):
            continue
        try:
            response = requests.get(
                article_url, headers=IG_ARTICLE_HEADERS, timeout=8)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            image_urls = []
            for selector in (
                    'meta[property="og:image"]',
                    'meta[name="twitter:image"]',
                    'meta[name="twitter:image:src"]'):
                tag = soup.select_one(selector)
                if tag and tag.get("content"):
                    image_urls.append(urljoin(response.url, tag["content"].strip()))
            for image_index, image_url in enumerate(
                    list(dict.fromkeys(image_urls))[:2]):
                image_response = requests.get(
                    image_url, headers=IG_IMAGE_HEADERS, timeout=8)
                image_response.raise_for_status()
                if (not image_response.headers.get("content-type", "")
                        .startswith("image/")
                        or len(image_response.content) < 8000):
                    continue
                with Image.open(io.BytesIO(image_response.content)) as image:
                    image.load()
                    width, height = image.size
                if width < 500 or height < 300:
                    continue
                raw = os.path.join(
                    work, f"article{index}-{article_index}-{image_index}.img")
                with open(raw, "wb") as image_file:
                    image_file.write(image_response.content)
                article_photo = (raw, source_pick or 0, "article photo")
                if width >= 1000:
                    return article_photo
                if fallback is None:
                    fallback = article_photo
        except (requests.exceptions.RequestException, OSError, ValueError) as e:
            print(f"    article photo unavailable ({str(e)[:80]})",
                  file=sys.stderr)
    return fallback


def _grade_press_photo(source_path: str, output_path: str) -> str:
    image = _fit_artwork(source_path)
    image = ImageEnhance.Contrast(image).enhance(1.14)
    image = ImageEnhance.Color(image).enhance(0.82)
    image = Image.blend(image, Image.new("RGB", (W, H), OBSIDIAN), 0.18)
    ramp = Image.new("RGBA", (W, 1))
    ramp.putdata([
        (0, 229, 255, round(40 * max(0.0, 1.0 - x / (W * 0.72))))
        for x in range(W)
    ])
    tint = ramp.resize((W, H), Image.Resampling.BILINEAR)
    image = Image.alpha_composite(image.convert("RGBA"), tint).convert("RGB")
    image.save(output_path, format="PNG")
    return output_path


def _load_cached_deck(deck_path: str, day: dt.date) -> dict:
    try:
        with open(deck_path, encoding="utf-8") as deck_file:
            deck = json.load(deck_file)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"could not load cached deck {deck_path}: {exc}") from exc
    if not isinstance(deck, dict) or deck.get("date") != day.isoformat():
        raise RuntimeError(f"cached deck {deck_path} is not for {day.isoformat()}")
    slides = deck.get("slides")
    if not isinstance(slides, list) or len(slides) != MAX_STORIES:
        raise RuntimeError(
            f"cached deck {deck_path} must contain exactly {MAX_STORIES} stories")
    for slide in slides:
        if not isinstance(slide, dict) or not slide.get("headline"):
            raise RuntimeError(f"cached deck {deck_path} has an invalid story")
        headline = re.sub(r"\*{2}", "", str(slide["headline"])).strip()
        caption = str(slide.get("caption", "")).strip()
        scene_prompt = slide.get("scene_prompt")
        if not isinstance(scene_prompt, str) or not scene_prompt.strip():
            slide["scene_prompt"] = (
                f"Photorealistic 4:5 editorial scene about {headline}. "
                f"Story context: {caption}. No text or logos.")
        else:
            slide["scene_prompt"] = _safe_instagram_copy(scene_prompt).strip()
        slide["headline"] = _safe_instagram_copy(
            str(slide["headline"])).strip()
        slide["caption"] = _safe_instagram_copy(caption)
        slide["badge"] = _safe_instagram_copy(str(slide.get("badge", "")))
    if not isinstance(deck.get("cover_scene_prompt"), str) or not (
            deck["cover_scene_prompt"].strip()):
        top_stories = "; ".join(
            f"{str(slide['headline']).replace('**', '').strip()}: "
            f"{str(slide.get('caption', '')).strip()}"
            for slide in slides[:3])
        deck["cover_scene_prompt"] = (
            "Bold global-news centerpiece collage: a dramatic Earth horizon "
            "behind two or three expressive chest-up foreground subjects, "
            "plus the single most striking prop from these stories: "
            f"{top_stories}. One cohesive cinematic vertical 4:5 image, not "
            "split landscape boxes. No text, letters, logos, or watermarks.")
    else:
        deck["cover_scene_prompt"] = _safe_instagram_copy(
            deck["cover_scene_prompt"])
    question = deck.get("comment_question")
    if not isinstance(question, str) or not question.strip():
        deck["comment_question"] = (
            "Which of these stories do you think will matter most next?")
    else:
        deck["comment_question"] = _safe_instagram_copy(question).strip()
    return deck


def _recent_headline_records(day: dt.date) -> list[dict]:
    try:
        with open(RECENT_HEADLINES_PATH, encoding="utf-8") as file:
            records = json.load(file)
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ignoring unreadable recent-headlines file: {exc}",
              file=sys.stderr)
        return []
    if not isinstance(records, list):
        return []

    kept = []
    for record in records:
        if not isinstance(record, dict):
            continue
        try:
            published = dt.date.fromisoformat(record.get("date", ""))
        except (TypeError, ValueError):
            continue
        headline = record.get("headline")
        age = (day - published).days
        if isinstance(headline, str) and headline.strip() and 0 <= age < 3:
            kept.append({"date": published.isoformat(),
                         "headline": headline.strip()})
    return kept[-40:]


def _load_recent_headlines(day: dt.date) -> list[str]:
    return [record["headline"] for record in _recent_headline_records(day)]


def _record_recent_headlines(deck: dict, day: dt.date) -> None:
    records = _recent_headline_records(day)
    seen = {record["headline"].casefold() for record in records}
    for slide in deck.get("slides", []):
        headline = slide.get("headline")
        if not isinstance(headline, str) or not headline.strip():
            continue
        normalized = re.sub(r"\s+", " ", headline.replace("**", "")).strip()
        if normalized.casefold() in seen:
            continue
        records.append({"date": day.isoformat(), "headline": normalized})
        seen.add(normalized.casefold())
    records.sort(key=lambda record: record["date"])
    records = records[-40:]
    os.makedirs(os.path.dirname(RECENT_HEADLINES_PATH), exist_ok=True)
    temporary_path = RECENT_HEADLINES_PATH + ".tmp"
    with open(temporary_path, "w", encoding="utf-8") as file:
        json.dump(records, file, ensure_ascii=False, indent=1)
    os.replace(temporary_path, RECENT_HEADLINES_PATH)


def render() -> None:
    target = os.getenv("TARGET_DATE", "").strip()
    if target:
        day = dt.date.fromisoformat(target)
        end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time()).replace(
            tzinfo=dn.TZ)
    else:
        end = dt.datetime.now(dn.TZ)
        day = end.date()
    deck_path = os.path.join(OUT_DIR, "deck.json")
    if not os.getenv("FORCE_SLIDES") and os.path.exists(deck_path):
        try:
            with open(deck_path, encoding="utf-8") as deck_file:
                cached_deck = json.load(deck_file)
            cached_date = cached_deck.get("date")
            expected_jpegs = {
                f"{index:02d}.jpg" for index in range(1, MAX_SLIDES + 1)}
            existing_jpegs = {
                name for name in os.listdir(OUT_DIR)
                if name.lower().endswith(".jpg")}
            has_stale_mp4 = any(name.lower().endswith(".mp4")
                                 and name.lower() != "reel.mp4"
                                 for name in os.listdir(OUT_DIR))
            if (cached_date == day.isoformat()
                    and existing_jpegs == expected_jpegs
                    and not has_stale_mp4
                    and os.path.isfile(os.path.join(OUT_DIR, "caption.txt"))):
                _record_recent_headlines(cached_deck, day)
                print(f"slides for {day} already rendered — nothing to do")
                return
        except (OSError, json.JSONDecodeError, AttributeError) as exc:
            print(f"  ignoring unreadable cached deck: {exc}", file=sys.stderr)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        posts_future = executor.submit(_posts_last_24h, end)
        wire_future = executor.submit(dn.fetch_wire, day)
        emotion_future = executor.submit(fetch_emotion_feeds)
        posts = posts_future.result()
        wire = wire_future.result()
        emotion_items = emotion_future.result()
    if len(posts) + len(emotion_items) < 2 and not wire.strip():
        print("not enough posts for a carousel")
        return
    try:
        recent_headlines = _load_recent_headlines(day)
        deck = write_deck(posts, day, wire=wire,
                          emotion_items=emotion_items,
                          recent_headlines=recent_headlines)
    except DeckGenerationError as exc:
        if not exc.retryable_http_failure or not os.path.exists(deck_path):
            raise
        print(f"Gemini text generation failed; reusing cached deck: {exc}",
              file=sys.stderr)
        deck = _load_cached_deck(deck_path, day)
    if len(deck.get("slides", [])) != MAX_STORIES:
        raise RuntimeError(
            f"carousel has {len(deck.get('slides', []))} stories; "
            f"expected {MAX_STORIES}")
    deck["comment_question"] = str(deck.get("comment_question", "")).strip()
    deck["caption"] = _fit_caption(
        deck.get("caption", ""),
        comment_question=deck["comment_question"], day=day)
    total = MAX_SLIDES
    date_text = f"{day:%d %B %Y}"
    os.makedirs(OUT_DIR, exist_ok=True)
    reel_scenes_dir = os.path.join(OUT_DIR, "reel_scenes")
    if os.path.isdir(reel_scenes_dir):
        shutil.rmtree(reel_scenes_dir)
    os.makedirs(reel_scenes_dir, exist_ok=True)
    for old in os.listdir(OUT_DIR):
        old_path = os.path.join(OUT_DIR, old)
        if (os.path.isfile(old_path)
                and (old.lower().endswith(".jpg")
                     or (old.lower().endswith(".mp4")
                         and old.lower() != "reel.mp4"))):
            os.remove(old_path)
    work = tempfile.mkdtemp(prefix="ig-")
    cover_bg = None
    gen = os.path.join(work, "cover_gen.png")
    if gen_scene(deck["cover_scene_prompt"], gen):
        cover_bg = gen
    render_cover(work, deck.get("cover", "The day around the globe"),
                 date_text, total, os.path.join(OUT_DIR, "01.jpg"),
                 bg=cover_bg)
    print(f"  slide 1: cover ({'generated' if cover_bg else 'backdrop'})")
    for i, slide in enumerate(deck["slides"]):
        bg, label, graded = art_for(slide.get("region", "World")), "backdrop", False
        photo = _download_story_photo(slide, posts, work, i)
        reference_photo = photo[0] if photo else None
        if photo:
            bg, _, label = photo
        generated = False
        if slide.get("scene_prompt"):
            gen = os.path.join(work, f"gen{i}.png")
            if gen_scene(slide["scene_prompt"], gen,
                         reference_photo=reference_photo):
                bg, label, graded = gen, "generated scene", True
                generated = True
        if photo and not generated:
            bg = _grade_press_photo(
                photo[0], os.path.join(work, f"graded{i}.png"))
            label, graded = "cyan-graded press photo", True
        render_story(work, i + 1, total, slide, date_text, bg,
                     os.path.join(OUT_DIR, f"{i + 2:02d}.jpg"),
                     is_photo=graded)
        if i < 3:
            scene_image = Image.open(bg)
            try:
                scene_image = ImageOps.fit(
                    scene_image.convert("RGB"), (1080, 1920),
                    method=Image.Resampling.LANCZOS)
                scene_image.save(
                    os.path.join(reel_scenes_dir, f"{i + 1:02d}.jpg"),
                    "JPEG", quality=92, optimize=True)
            finally:
                scene_image.close()
        print(f"  slide {i + 2}: {slide['headline']} ({label})")
    render_outro(work, date_text, os.path.join(OUT_DIR, f"{total:02d}.jpg"))
    caption_path = os.path.join(OUT_DIR, "caption.txt")
    with open(caption_path, "w", encoding="utf-8") as f:
        f.write(deck["caption"])
    with open(deck_path, "w", encoding="utf-8") as f:
        json.dump(deck, f, ensure_ascii=False, indent=1)
    _record_recent_headlines(deck, day)
    shutil.rmtree(work)
    print(f"rendered {total} slides for {day}")


GRAPH_FACEBOOK = "https://graph.facebook.com/v21.0"
GRAPH_INSTAGRAM = "https://graph.instagram.com/v21.0"


def graph_base(token: str) -> str:
    return GRAPH_INSTAGRAM if token.strip().startswith("IGAA") else GRAPH_FACEBOOK


def _meta_response_json(response: requests.Response, operation: str) -> dict:
    try:
        payload = response.json()
    except ValueError:
        payload = {"raw_response": response.text}
    if not response.ok:
        print(
            f"Meta API {operation} returned HTTP {response.status_code}: "
            f"{json.dumps(payload, ensure_ascii=False)}",
            file=sys.stderr,
            flush=True,
        )
    return payload


def _instagram_error_summary(exc: Exception, token: str) -> str:
    response = getattr(exc, "response", None)
    payload = {}
    if response is not None:
        try:
            payload = response.json()
        except ValueError:
            pass
    if not payload:
        message = str(exc)
        json_start = message.find("{")
        if json_start >= 0:
            try:
                payload = json.loads(message[json_start:])
            except ValueError:
                pass

    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        parts = [str(error[key]) for key in ("type", "code", "error_subcode")
                 if error.get(key) is not None]
        if error.get("message"):
            parts.append(str(error["message"]))
        return " ".join(parts)[:300] or "Meta Graph API error"
    if response is not None:
        return f"Meta Graph API HTTP {response.status_code}"[:300]
    return str(exc).replace(token, "[redacted]")[:300] or "Meta Graph API error"


def _alert_instagram_publish_failure(exc: Exception, token: str) -> None:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    target = os.getenv("TARGET_CHAT_ID", "").strip()
    if not bot_token or not target:
        print("  could not alert Telegram: BOT_TOKEN or TARGET_CHAT_ID is unset",
              file=sys.stderr)
        return
    text = ("⚠️ @midworlddaily Instagram publish failed: "
            f"{_instagram_error_summary(exc, token)}")
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            data={"chat_id": target, "text": text},
            timeout=10,
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as alert_error:
        status = getattr(getattr(alert_error, "response", None),
                         "status_code", None)
        detail = f"HTTP {status}" if status else type(alert_error).__name__
        print(f"  Telegram publish-failure alert failed ({detail})",
              file=sys.stderr)


def _wait_for_container(container_id: str, token: str, graph: str,
                        attempts: int = 12, sleep_seconds: int = 3) -> None:
    url = f"{graph}/{container_id}"
    params = {"fields": "status_code,status", "access_token": token}
    for attempt in range(attempts):
        response = requests.get(url, params=params, timeout=30)
        payload = _meta_response_json(response, "container status")
        error = payload.get("error")
        if (response.status_code == 400 and isinstance(error, dict)
                and str(error.get("code")) == "100"
                and str(error.get("error_subcode", error.get("subcode"))) == "33"):
            time.sleep(sleep_seconds)
            return
        response.raise_for_status()
        status = payload.get("status_code")
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(
                f"Instagram container {container_id} reached {status}: "
                f"{json.dumps(payload, ensure_ascii=False)}")
        if attempt < attempts - 1:
            time.sleep(sleep_seconds)
    raise RuntimeError(
        f"Instagram container {container_id} did not finish after {attempts} polls: "
        f"{json.dumps(payload, ensure_ascii=False)}")


def _meta_error_payload(exc: Exception) -> dict:
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if isinstance(payload, dict) and payload:
            return payload
    message = str(exc)
    json_start = message.find("{")
    if json_start >= 0:
        try:
            payload = json.loads(message[json_start:])
        except ValueError:
            payload = {}
        if isinstance(payload, dict):
            return payload
    return {}


def _is_transient_ingestion_error(
        exc: Exception, allow_container_error_status: bool = False) -> bool:
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None) == 403:
        return False
    if re.search(r"\bHTTP(?:Error)?\s+403\b", str(exc), re.IGNORECASE):
        return False

    payload = _meta_error_payload(exc)
    error = payload.get("error")
    if not isinstance(error, dict):
        error = {}
    code = str(error.get("code", payload.get("code", "")))
    error_codes = {
        code,
        str(error.get("error_subcode", "")),
        str(error.get("subcode", "")),
        str(payload.get("error_subcode", "")),
        str(payload.get("subcode", "")),
    }
    if "4" in error_codes or error_codes.intersection(
            {"2207051", "2207042", "2207050"}):
        return False
    if code in {"2207032", "2207001", "2207003", "2207053"}:
        return True
    return (
        allow_container_error_status
        and str(payload.get("status_code", "")).upper() == "ERROR"
    )


def _ambiguous_media_publish_error(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    if isinstance(exc, requests.exceptions.Timeout):
        return True
    if response is not None:
        status = getattr(response, "status_code", None)
        if status is not None and 500 <= status < 600:
            return True
    payload = _meta_error_payload(exc)
    error = payload.get("error")
    if not isinstance(error, dict):
        error = {}
    error_codes = {
        str(error.get("code", "")),
        str(error.get("error_subcode", "")),
        str(error.get("subcode", "")),
        str(payload.get("code", "")),
        str(payload.get("error_subcode", "")),
        str(payload.get("subcode", "")),
    }
    return "2207051" in error_codes


def _verify_published_recently(
        uid: str, tok: str, graph: str, caption: str) -> str | None:
    time.sleep(15)
    response = requests.get(
        f"{graph}/{uid}/media",
        params={
            "fields": "id,caption,timestamp,media_type",
            "limit": 5,
            "access_token": tok,
        },
        timeout=30,
    )
    response.raise_for_status()
    payload = _meta_response_json(response, "verify recent media")
    expected_prefix = "".join(caption.split())[:60]
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(minutes=15)
    for item in payload.get("data", []):
        if item.get("media_type") != "CAROUSEL_ALBUM" or not item.get("id"):
            continue
        actual_prefix = "".join(str(item.get("caption", "")).split())[:60]
        caption_matches = bool(expected_prefix) and actual_prefix.startswith(
            expected_prefix)
        try:
            timestamp = dt.datetime.fromisoformat(
                str(item.get("timestamp", "")).replace("Z", "+00:00"))
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=dt.timezone.utc)
            timestamp = timestamp.astimezone(dt.timezone.utc)
        except ValueError:
            timestamp = None
        is_recent = timestamp is not None and cutoff <= timestamp <= now
        if is_recent or caption_matches:
            return str(item["id"])
    return None


def check_auth() -> None:
    token = os.getenv("IG_ACCESS_TOKEN", "").strip()
    user_id = os.getenv("IG_USER_ID", "").strip()
    if not token or not user_id:
        raise RuntimeError("IG_ACCESS_TOKEN and IG_USER_ID must be set")
    graph = graph_base(token)
    response = requests.get(
        f"{graph}/{user_id}",
        params={"fields": "id,username", "access_token": token},
        timeout=15,
    )
    payload = _meta_response_json(response, "auth check")
    response.raise_for_status()
    print(f"Connected Instagram account: {payload['username']}")


def publish() -> None:
    uid = os.getenv("IG_USER_ID", "").strip()
    tok = os.getenv("IG_ACCESS_TOKEN", "").strip()
    deck_path = os.path.join(OUT_DIR, "deck.json")
    if not os.path.exists(deck_path):
        print("no deck rendered — nothing to publish")
        return
    with open(deck_path, encoding="utf-8") as deck_file:
        deck = json.load(deck_file)
    day = deck.get("date", "")
    if not uid or not tok:
        print("IG_USER_ID / IG_ACCESS_TOKEN not set — slides rendered and "
              "committed, not posted.\nTo enable auto-posting: make the "
              "Instagram account a Business account, link it to a Facebook "
              "Page, create a long-lived Graph API token with "
              "instagram_basic + instagram_content_publish, and add both "
              "as repo secrets.")
        return
    try:
        force_publish = os.getenv("FORCE_SLIDES", "").strip().lower() not in (
            "", "0", "false")
        if not force_publish and open(IG_MARKER).read().strip() == day:
            print(f"{day} already posted to Instagram — skipping")
            return
    except FileNotFoundError:
        pass

    caption = _fit_caption(
        deck.get("caption", ""),
        comment_question=deck.get("comment_question", ""), day=day)
    if not any(caption.startswith(header)
               for header, _ in CAPTION_VARIANTS):
        raise RuntimeError("deck is missing its formatted 24-hour caption")
    if len(caption) > 2200:
        raise RuntimeError(
            "carousel caption exceeds Instagram's 2,200-character limit")
    repo = os.getenv("GITHUB_REPOSITORY", "itssergekalajian-hub/newsbotdaily")
    try:
        commit_sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True).strip()
    except (OSError, subprocess.SubprocessError):
        commit_sha = ""
    raw = (f"https://raw.githubusercontent.com/{repo}/"
           f"{commit_sha or 'main'}/{OUT_DIR}")
    graph = graph_base(tok)
    files = [f"{index:02d}.jpg" for index in range(1, MAX_SLIDES + 1)]
    actual_images = {
        name for name in os.listdir(OUT_DIR) if name.lower().endswith(".jpg")}
    if (actual_images != set(files)
            or any(not os.path.isfile(os.path.join(OUT_DIR, filename))
                   for filename in files)):
        raise RuntimeError(
            f"carousel must contain exactly {MAX_SLIDES} numbered JPEG images")
    published_id = None
    verified_after_2207051 = False
    child_creation_count = 0
    try:
        for carousel_attempt in range(1, 4):
            parent_waiting = False
            try:
                children = []
                for f in files:
                    child = None
                    for child_attempt in range(1, 4):
                        attempt_number = max(carousel_attempt, child_attempt)
                        image_url = f"{raw}/{f}"
                        if attempt_number > 1:
                            image_url += f"?attempt={attempt_number}"
                        waiting_for_child = False
                        try:
                            if child_creation_count:
                                time.sleep(2.5)
                            child_creation_count += 1
                            response = requests.post(
                                f"{graph}/{uid}/media",
                                data={"image_url": image_url,
                                      "is_carousel_item": "true",
                                      "access_token": tok}, timeout=60)
                            payload = _meta_response_json(
                                response, f"create child {f}")
                            if isinstance(payload.get("error"), dict):
                                raise RuntimeError(
                                    json.dumps(payload, ensure_ascii=False))
                            if str(payload.get("status_code", "")).upper() == "ERROR":
                                raise RuntimeError(
                                    json.dumps(payload, ensure_ascii=False))
                            response.raise_for_status()
                            child = payload["id"]
                            print(f"  container for {f}: {child}")
                            waiting_for_child = True
                            _wait_for_container(child, tok, graph)
                            waiting_for_child = False
                            break
                        except Exception as exc:
                            retryable = _is_transient_ingestion_error(exc)
                            if waiting_for_child:
                                retryable = retryable or (
                                    _is_transient_ingestion_error(
                                        exc, allow_container_error_status=True))
                            if not retryable or child_attempt == 3:
                                raise
                            waiting_for_child = False
                            time.sleep(6 * child_attempt)
                    if child is None:
                        raise RuntimeError(
                            f"could not create Instagram container for {f}")
                    children.append(child)

                time.sleep(4.0)
                response = requests.post(
                    f"{graph}/{uid}/media",
                    data={"media_type": "CAROUSEL",
                          "children": ",".join(children),
                          "caption": caption,
                          "is_ai_generated": "true",
                          "access_token": tok}, timeout=60)
                payload = _meta_response_json(response, "create carousel")
                if isinstance(payload.get("error"), dict):
                    raise RuntimeError(json.dumps(payload, ensure_ascii=False))
                if str(payload.get("status_code", "")).upper() == "ERROR":
                    raise RuntimeError(json.dumps(payload, ensure_ascii=False))
                response.raise_for_status()
                carousel = payload["id"]
                parent_waiting = True
                _wait_for_container(carousel, tok, graph)
                parent_waiting = False

                for publish_attempt in range(10):
                    try:
                        response = requests.post(
                            f"{graph}/{uid}/media_publish",
                            data={"creation_id": carousel,
                                  "access_token": tok}, timeout=60)
                    except requests.exceptions.RequestException as exc:
                        if not _ambiguous_media_publish_error(exc):
                            raise
                        published_id = _verify_published_recently(
                            uid, tok, graph, caption)
                        if published_id is None:
                            raise
                        verified_after_2207051 = True
                        break
                    payload = _meta_response_json(response, "publish carousel")
                    if payload.get("config_issue"):
                        print(f"::warning::Instagram media_publish config_issue: "
                              f"{json.dumps(payload['config_issue'], ensure_ascii=False)}",
                              flush=True)
                    if not response.ok:
                        try:
                            response.raise_for_status()
                        except requests.exceptions.HTTPError as exc:
                            if not _ambiguous_media_publish_error(exc):
                                raise
                            published_id = _verify_published_recently(
                                uid, tok, graph, caption)
                            if published_id is None:
                                raise
                            verified_after_2207051 = True
                            break
                    if str(payload.get("status_code", "")).upper() == "ERROR":
                        error = RuntimeError(
                            json.dumps(payload, ensure_ascii=False))
                        if not _ambiguous_media_publish_error(error):
                            raise error
                        published_id = _verify_published_recently(
                            uid, tok, graph, caption)
                        if published_id is None:
                            raise error
                        verified_after_2207051 = True
                        break
                    if response.ok and not isinstance(
                            payload.get("error"), dict):
                        print(f"published to Instagram: media {payload.get('id')}")
                        published_id = payload.get("id")
                        break
                    if isinstance(payload.get("error"), dict):
                        error = RuntimeError(
                            json.dumps(payload, ensure_ascii=False))
                        if not _ambiguous_media_publish_error(error):
                            raise error
                        published_id = _verify_published_recently(
                            uid, tok, graph, caption)
                        if published_id is None:
                            raise error
                        verified_after_2207051 = True
                        break
                    time.sleep(15)
                if published_id is None:
                    raise RuntimeError(
                        f"carousel publish failed after 10 attempts: "
                        f"{json.dumps(payload, ensure_ascii=False)}")
                if verified_after_2207051:
                    print("published to Instagram (verified after 2207051): "
                          f"media {published_id}")
                break
            except Exception as exc:
                if (not _is_transient_ingestion_error(
                        exc, allow_container_error_status=parent_waiting)
                        or carousel_attempt == 3):
                    raise
                time.sleep(10)
    except Exception as exc:
        _alert_instagram_publish_failure(exc, tok)
        raise
    with open(IG_MARKER, "w") as f:
        f.write(day)


def _reel_font_path() -> str:
    for path in (
            ANTON,
            "C:/Windows/Fonts/arialbd.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        if os.path.isfile(path):
            return path
    raise RuntimeError("no font available for Reel captions")


def _ffmpeg_filter_path(path: str) -> str:
    return path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def _reel_script(slide: dict) -> str:
    headline = re.sub(r"\*\*(.+?)\*\*", r"\1", str(slide.get("headline", "")))
    caption = str(slide.get("caption", "")).strip()
    return _safe_instagram_copy(f"{headline}. {caption}").strip()


def _reel_scene_path(slide: dict, index: int, work: str) -> str:
    scene_dir = os.path.join(OUT_DIR, "reel_scenes")
    os.makedirs(scene_dir, exist_ok=True)
    target = os.path.join(scene_dir, f"{index:02d}.jpg")
    if os.path.isfile(target):
        return target

    generated = os.path.join(work, f"reel_scene_{index}.png")
    if not gen_scene(str(slide.get("scene_prompt", "")), generated):
        raise RuntimeError(
            f"missing rendered Reel scene {index} and Nano Banana fallback failed")
    with Image.open(generated) as image:
        ImageOps.fit(
            image.convert("RGB"), (1080, 1920),
            method=Image.Resampling.LANCZOS,
        ).save(target, "JPEG", quality=92, optimize=True)
    return target


def _caption_filters(work: str, slide: dict, duration: float) -> str:
    font = _ffmpeg_filter_path(_reel_font_path())
    headline = re.sub(
        r"\*\*(.+?)\*\*", r"\1",
        str(slide.get("headline", ""))).upper()
    headline_path = dn.video._textfile(
        work, "reel_headline.txt", textwrap.fill(headline, width=24))
    expressions = [
        "drawtext="
        f"fontfile='{font}':textfile='{_ffmpeg_filter_path(headline_path)}':"
        "fontcolor=white:fontsize=66:borderw=4:bordercolor=black:"
        "box=1:boxcolor=black@0.50:boxborderw=20:"
        "x=(w-text_w)/2:y=190"
    ]
    sentences = [
        sentence.strip()
        for sentence in re.split(r"(?<=[.!?])\s+", str(slide.get("caption", "")))
        if sentence.strip()
    ]
    if not sentences:
        sentences = [str(slide.get("headline", "")).replace("**", "")]
    weights = [max(len(sentence), 1) for sentence in sentences]
    total_weight = sum(weights)
    cursor = 0.0
    for index, (sentence, weight) in enumerate(zip(sentences, weights)):
        start = duration * cursor / total_weight
        cursor += weight
        end = duration if index == len(sentences) - 1 else (
            duration * cursor / total_weight)
        path = dn.video._textfile(
            work, f"reel_caption_{index}.txt",
            textwrap.fill(sentence, width=32))
        expressions.append(
            "drawtext="
            f"fontfile='{font}':textfile='{_ffmpeg_filter_path(path)}':"
            "fontcolor=white:fontsize=56:borderw=3:bordercolor=black:"
            "box=1:boxcolor=black@0.72:boxborderw=26:"
            "x=(w-text_w)/2:y=h-520:"
            f"enable='between(t,{start:.2f},{end:.2f})'"
        )
    return ",".join(expressions)


def _render_reel_outro(work: str, output: str) -> None:
    image_path = os.path.join(work, "reel_outro.jpg")
    image = Image.new("RGB", (1080, 1920), "#070A0F")
    draw = ImageDraw.Draw(image)
    draw.ellipse((140, 180, 940, 980), fill="#071C2A", outline=CYAN, width=5)
    draw.text((540, 540), "MW", font=_font(250), fill=SIGNAL_GOLD,
              anchor="mm", stroke_width=3, stroke_fill="#000000")
    draw.text((540, 1120), "FOLLOW", font=_font(120), fill="#FFFFFF",
              anchor="mm", stroke_width=3, stroke_fill="#000000")
    draw.text((540, 1290), "@midworlddaily", font=_ui_font(64),
              fill=CYAN, anchor="mm")
    draw.rounded_rectangle((190, 1450, 890, 1580), radius=42,
                           fill=SIGNAL_GOLD)
    draw.text((540, 1515), "LINK IN BIO", font=_ui_font(56),
              fill="#0B0D12", anchor="mm")
    draw.text((540, 1740), "THE WORLD, EVERY DAY", font=_ui_font(36),
              fill="#FFFFFF", anchor="mm")
    image.save(image_path, "JPEG", quality=92)
    dn.video.run([
        "ffmpeg", "-y", "-loglevel", "error", "-loop", "1",
        "-framerate", "30", "-i", image_path,
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-t", "3.5", "-c:v", "libx264", "-preset", "veryfast",
        "-b:v", "2200k", "-maxrate", "2600k", "-bufsize", "4400k",
        "-pix_fmt", "yuv420p", "-r", "30",
        "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart", output,
    ])


def render_reel() -> str:
    deck_path = os.path.join(OUT_DIR, "deck.json")
    if not os.path.isfile(deck_path):
        raise RuntimeError("render the Instagram carousel before the Reel")
    with open(deck_path, encoding="utf-8") as file:
        deck = json.load(file)
    slides = deck.get("slides", [])[:3]
    if len(slides) != 3:
        raise RuntimeError("the Reel requires three story slides")

    os.makedirs(OUT_DIR, exist_ok=True)
    output = os.path.join(OUT_DIR, "reel.mp4")
    marker = os.path.join(OUT_DIR, ".last_ig_reel")
    if os.path.isfile(output) and os.path.isfile(marker):
        with open(marker, encoding="utf-8") as file:
            if file.read().strip() == str(deck.get("date", "")):
                print(f"Reel for {deck.get('date')} already rendered and "
                      "published — reusing asset")
                return output
    work = tempfile.mkdtemp(prefix="ig-reel-")
    if os.path.isfile(output):
        os.remove(output)
    parts = []
    try:
        for index, slide in enumerate(slides, 1):
            scene = _reel_scene_path(slide, index, work)
            script = _reel_script(slide)
            if not script:
                raise RuntimeError(f"story {index} has no Reel narration")
            voice = os.path.join(work, f"reel_voice_{index}.mp3")
            asyncio.run(dn._speak(script, voice))
            source_duration = dn.video.probe_duration(voice)
            duration = max(15.0, min(20.0, source_duration))
            tempo = max(1.0, source_duration / duration)
            tempo_filters = []
            while tempo > 2.0:
                tempo_filters.append("atempo=2.0")
                tempo /= 2.0
            if tempo > 1.001:
                tempo_filters.append(f"atempo={tempo:.4f}")
            if source_duration < duration:
                tempo_filters.append(
                    f"apad=pad_dur={duration - source_duration:.3f}")
            audio_filter = ",".join(tempo_filters) if tempo_filters else "anull"
            frame_count = max(round(duration * 30) - 1, 1)
            headline = str(slide.get("headline", "")).replace("**", "").upper()
            visual_filter = (
                "scale=2160:3840:force_original_aspect_ratio=increase:"
                "flags=lanczos,crop=2160:3840,"
                f"zoompan=z='min(1+0.035*on/{frame_count}\\,1.035)'"
                ":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                ":d=1:s=1080x1920:fps=30,setsar=1,"
                + _caption_filters(work, slide, duration)
            )
            clip = os.path.join(work, f"reel_story_{index}.mp4")
            dn.video.run([
                "ffmpeg", "-y", "-loglevel", "error",
                "-loop", "1", "-framerate", "30", "-i", scene,
                "-i", voice, "-vf", visual_filter, "-af", audio_filter,
                "-map", "0:v:0", "-map", "1:a:0", "-t", f"{duration:.2f}",
                "-c:v", "libx264", "-preset", "veryfast",
                "-b:v", "2200k", "-maxrate", "2600k", "-bufsize", "4400k",
                "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac",
                "-b:a", "128k", "-ar", "48000", "-ac", "2",
                "-movflags", "+faststart", clip,
            ])
            parts.append(clip)
            print(f"  Reel story {index}: {headline} ({duration:.0f}s)")

        outro = os.path.join(work, "reel_outro.mp4")
        _render_reel_outro(work, outro)
        parts.append(outro)
        listing = os.path.join(work, "reel_concat.txt")
        with open(listing, "w", encoding="utf-8") as file:
            for part in parts:
                escaped = os.path.abspath(part).replace("'", "'\\''")
                file.write(f"file '{escaped}'\n")
        dn.video.run([
            "ffmpeg", "-y", "-loglevel", "error", "-f", "concat",
            "-safe", "0", "-i", listing,
            "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", "2200k", "-maxrate", "2600k", "-bufsize", "4400k",
            "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac",
            "-b:a", "128k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart", output,
        ])
        duration = dn.video.probe_duration(output)
        size = os.path.getsize(output)
        if not 45 <= duration <= 65:
            raise RuntimeError(f"rendered Reel is {duration:.1f}s, expected 45-65s")
        if size >= 25 * 1024 * 1024:
            raise RuntimeError(
                f"rendered Reel is {size / 1e6:.1f} MB; maximum is 25 MB")
        print(f"rendered vertical Reel: {duration:.1f}s, {size / 1e6:.1f} MB")
        return output
    except Exception:
        if os.path.isfile(output):
            os.remove(output)
        raise
    finally:
        shutil.rmtree(work)


def publish_reel() -> None:
    token = os.getenv("IG_ACCESS_TOKEN", "").strip()
    user_id = os.getenv("IG_USER_ID", "").strip()
    try:
        if not token or not user_id:
            raise RuntimeError("IG_ACCESS_TOKEN and IG_USER_ID must be set")
        deck_path = os.path.join(OUT_DIR, "deck.json")
        with open(deck_path, encoding="utf-8") as file:
            deck = json.load(file)
        day = str(deck.get("date", ""))
        marker = os.path.join(OUT_DIR, ".last_ig_reel")
        if os.path.isfile(marker):
            with open(marker, encoding="utf-8") as file:
                if file.read().strip() == day:
                    print(f"Reel for {day} already published — skipping")
                    return
        reel_path = os.path.join(OUT_DIR, "reel.mp4")
        if not os.path.isfile(reel_path):
            render_reel()

        repository = os.getenv(
            "GITHUB_REPOSITORY", "itssergekalajian-hub/newsbotdaily")
        video_url = (
            f"https://raw.githubusercontent.com/{repository}/main/"
            f"{OUT_DIR}/reel.mp4")
        caption = "\n\n".join(
            str(slide.get("caption", "")).strip()
            for slide in deck.get("slides", [])[:3]
            if slide.get("caption"))
        caption = (caption[:1800]
                   + "\n\nFollow @midworlddaily — link in bio.")
        graph = graph_base(token)
        response = requests.post(
            f"{graph}/{user_id}/media",
            data={"media_type": "REELS", "video_url": video_url,
                  "share_to_feed": "true", "caption": caption,
                  "access_token": token},
            timeout=60,
        )
        payload = _meta_response_json(response, "create Reel")
        response.raise_for_status()
        if isinstance(payload.get("error"), dict) or not payload.get("id"):
            raise RuntimeError(json.dumps(payload, ensure_ascii=False))
        container_id = payload["id"]
        _wait_for_container(
            container_id, token, graph, attempts=25, sleep_seconds=4)
        response = requests.post(
            f"{graph}/{user_id}/media_publish",
            data={"creation_id": container_id, "access_token": token},
            timeout=60,
        )
        payload = _meta_response_json(response, "publish Reel")
        response.raise_for_status()
        if isinstance(payload.get("error"), dict) or not payload.get("id"):
            raise RuntimeError(json.dumps(payload, ensure_ascii=False))
        with open(marker, "w", encoding="utf-8") as file:
            file.write(day)
        print(f"published Instagram Reel: {payload['id']}")
    except Exception as exc:
        print(f"::warning::Instagram Reel failed without affecting carousel: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    {"render": render, "publish": publish, "probe": probe,
     "check-auth": check_auth, "render-reel": render_reel,
     "publish-reel": publish_reel}[sys.argv[1]]()
