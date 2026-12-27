"""
Telugu-only playlist builder: checks /category/telugu-movies-2026 on each run.
Adds new Telugu entries to playlist_telugu.m3u and keeps existing Telugu entries.
Never scans page 2 or later or restores older cached catalogue entries.
Movies with an explicit Telugu label are included, including multilingual listings.

Usage:
    python playlist_builder.py
    python playlist_builder.py --output playlist_telugu.m3u --append
    python playlist_builder.py --base-url https://YOUR-CURRENT-DOMAIN
    python playlist_builder.py --dry-run

Requires requests. Website extraction and the original external proxy depend on
third-party availability. Dry run does not write playlist or cache files.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

HEADERS = {"User-Agent": USER_AGENT}

PROXY_TEMPLATE = os.environ.get(
    "PROXY_TEMPLATE",
    "https://damp-hat-3629.gamenewin.workers.dev/proxy?url={url}",
)

MAX_LIST_PAGES = int(os.environ.get("MAX_LIST_PAGES", "500"))
POLITE_DELAY = float(os.environ.get("POLITE_DELAY", "0.5"))

# Concurrent workers for page discovery (fast, read-only)
DISCOVERY_WORKERS = int(os.environ.get("DISCOVERY_WORKERS", "4"))
MAX_DISCOVERY_PAGES = int(os.environ.get("MAX_DISCOVERY_PAGES", "10"))  # Cap page discovery to prevent unbounded scraping

# Max movies to extract streams for per run (to stay within timeout).
# The playlist grows incrementally over multiple runs.
MAX_STREAMS_PER_RUN = int(os.environ.get("MAX_STREAMS_PER_RUN", "100"))

MOVIERULZ_DOMAINS = [
    "https://www.5movierulz.equipment",
    "https://www.5movierulz.diamonds",
    "https://www.5movierulz.cfd",
    "https://www.5movierulz.watch",
    "https://www.5movierulz.lat",
    "https://www.5movierulz.pe",
    "https://www.5movierulz.vc",
    "https://www.5movierulz.ms",
    "https://www.5movierulz.plumbing",
    "https://www.5movierulz.st",
    "https://www.5movierulz.mx",
    "https://www.5movierulz.ch",
    "https://www.5movierulz.to",
    "https://www.5movierulz.gd",
    "https://www.5movierulz.green",
    "https://www.4movierulz.tv",
    "https://www.3movierulz.in",
    "https://ww1.5movierulz.to",
]

DEFAULT_CACHE_FILE = ".telugu_playlist_cache.json"
DEFAULT_PAGE_CACHE_FILE = ".telugu_page_cache.json"


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _get(session, url, **kwargs):
    """GET with standard User-Agent and error handling."""
    try:
        resp = session.get(url, headers=HEADERS, timeout=15, **kwargs)
        return resp
    except requests.RequestException as exc:
        print(f"  [warn] Request failed: {url} ({exc})")
        return None


# ---------------------------------------------------------------------------
# Step 1: Discover movie listing pages
# ---------------------------------------------------------------------------

def _fetch_page(session, url):
    """Fetch a single page, return (url, html_or_None)."""
    try:
        resp = session.get(url, headers=HEADERS, timeout=10)
        if resp.status_code == 200:
            return url, resp.text
    except Exception:
        pass
    return url, None


def _fetch_pages_concurrent(session, urls, max_workers=50):
    """Fetch multiple pages concurrently using thread pool."""
    results = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_fetch_page, session, url): url for url in urls}
        for future in as_completed(futures):
            try:
                url, html = future.result(timeout=15)
                if html:
                    results[url] = html
            except Exception:
                pass
    return results


def _page_has_movies(html):
    """Check if a listing page HTML has movie entries."""
    titles = re.findall(r'<a[^>]+title="([^"]+)"[^>]+href="(https?://[^"]+\.html)"', html)
    return any(MOVIE_URL_RE.match(u) for _, u in titles)


def _extract_movie_urls(html):
    """Extract unique movie URLs from a listing page HTML."""
    titles = re.findall(r'<a[^>]+title="([^"]+)"[^>]+href="(https?://[^"]+\.html)"', html)
    return list(set(u for _, u in titles if MOVIE_URL_RE.match(u)))



# AUTO_DOMAIN_MEMORY_V1
DOMAIN_STATE = Path(__file__).resolve().parent / ".miniflix-domain.json"

def _domain_origin(value):
    from urllib.parse import urlsplit
    parts = urlsplit(str(value or "").strip())
    host = (parts.hostname or "").lower()
    if (
        parts.scheme not in ("http", "https")
        or parts.username or parts.password
        or parts.port not in (None, 80, 443)
        or not re.fullmatch(r"(?:www\.|ww\d+\.)?[345]movierulz\.[a-z]+(?:\.[a-z]+)*", host)
    ):
        raise ValueError("Unexpected movie website domain")
    return parts.scheme + "://" + host

def _domain_candidates(base_url):
    saved = None
    try:
        state = json.loads(DOMAIN_STATE.read_text(encoding="utf-8"))
        saved = state.get("origin")
    except (OSError, ValueError, AttributeError):
        pass
    candidates = []
    for value in [base_url, saved, "https://www.5movierulz.services", *MOVIERULZ_DOMAINS]:
        if not value:
            continue
        try:
            origin = _domain_origin(value)
        except ValueError:
            continue
        if origin not in candidates:
            candidates.append(origin)
    return candidates


def discover_listing_pages(session, base_url, page_cache=None):
    """Refresh the Telugu 2026 category first page only. Never resume or reuse historical listing pages."""
    url = base_url.rstrip("/") + "/category/telugu-movies-2026"
    response = _get(session, url)
    if response is None or response.status_code != 200:
        return [], {}
    from urllib.parse import urlsplit
    category = "/category/telugu-movies-2026"
    try:
        origin = _domain_origin(response.url)
        if urlsplit(response.url).path.rstrip("/") != category:
            response = _get(session, origin + category)
            if response is None or response.status_code != 200:
                return [], {}
            origin = _domain_origin(response.url)
        if urlsplit(response.url).path.rstrip("/") != category:
            print("[domain] Redirect did not reach the requested category")
            return [], {}
    except ValueError:
        print("[domain] Unexpected redirect destination; trying fallback")
        return [], {}
    url = response.url
    # Pass fresh HTML through the existing listing parser without another GET.
    class FetchedPage:
        def get(self, requested_url, **kwargs):
            if requested_url != url:
                raise ValueError("Only the Telugu 2026 category first page is available")
            return response
    movies, fresh_cache = extract_movie_links(FetchedPage(), [url], {})
    if not movies:
        return [], {}
    # Retain parsed metadata for this run; page history never drives discovery.
    fresh_cache["_current_movies"] = movies
    fresh_cache["_resolved_origin"] = origin
    print(f"[scraper] Telugu 2026 category, first page only: {len(movies)} listings")
    return [url], fresh_cache

# ---------------------------------------------------------------------------
# Step 2: Extract movie page links from listing pages
# ---------------------------------------------------------------------------

# Current URL pattern: /title-year-quality-language-ID.html or /title/movie-watch-online-free-ID.html
MOVIE_URL_RE = re.compile(
    r'^https?://[^/]+/[a-z0-9-]+(?:/[a-z0-9-]+)*\.html$'
)


GENERIC_TITLES = {
    "movie watch online free",
    "watch online free",
    "full movie watch online",
    "watch online",
    "movierulz",
    "home",
    "featured movies free",
}


def _clean_title(title, url):
    """Sanitize generic title strings and fall back to url/slug parsing if necessary."""
    if not title:
        return _guess_title_from_url(url)
    cleaned = re.sub(
        r'(?i)\b(movie watch online free|watch online free|full movie watch online|watch online)\b',
        '',
        title
    ).strip()
    if not cleaned or cleaned.lower() in GENERIC_TITLES:
        return _guess_title_from_url(url)
    return cleaned


def extract_movie_links(session, listing_urls, page_cache=None):
    """
    Scrape each listing page and collect movie entries.
    Uses page_cache to skip already-scraped pages.
    """
    if page_cache is None:
        page_cache = {}

    movies = []
    seen_urls = set()

    for listing_url in listing_urls:
        # If this page is already cached, use cached URLs (no HTTP request)
        cached_urls = page_cache.get(listing_url)
        if cached_urls is not None:
            print(f"[scraper]   {listing_url} -> {len(cached_urls)} movies (from cache)")
            for url in cached_urls:
                if url not in seen_urls:
                    seen_urls.add(url)
                    title = _guess_title_from_url(url)
                    year = _guess_year_from_url(url)
                    language = _guess_language(title, url)
                    quality = _guess_quality(title)
                    movies.append({
                        "title": title,
                        "url": url,
                        "year": year,
                        "language": language,
                        "quality": quality,
                    })
            continue

        # Not cached — fetch and scrape
        resp = _get(session, listing_url)
        if not resp or resp.status_code != 200:
            continue

        html = resp.text
        found = {}

        # Strategy 1: Extract from <div class="boxed film"> <p><b>title</b></p> (most reliable)
        for block in re.findall(
            r'<div class="boxed film">(.*?)</div>\s*</li>', html, re.DOTALL
        ):
            title_match = re.search(r'<p><b>([^<]+)</b></p>', block)
            link_match = re.search(r'<a[^>]+href="(https?://[^"]+\.html)"', block)
            if title_match and link_match:
                url = link_match.group(1)
                title = _clean_title(title_match.group(1), url)
                if MOVIE_URL_RE.match(url) and url not in seen_urls:
                    found[url] = title

        # Strategy 2: Extract from <a title="..." href="movie-url.html"> (fallback)
        for title, url in re.findall(
            r'<a[^>]+title="([^"]+)"[^>]+href="(https?://[^"]+\.html)"',
            html,
        ):
            if MOVIE_URL_RE.match(url) and url not in seen_urls and url not in found:
                cleaned_title = _clean_title(title, url)
                if cleaned_title and cleaned_title.lower() not in GENERIC_TITLES:
                    found[url] = cleaned_title

        for url, raw_title in found.items():
            seen_urls.add(url)
            title = _clean_title(raw_title, url)
            year = _guess_year(title) or _guess_year_from_url(url)
            language = _guess_language(title, url)
            quality = _guess_quality(title)
            movies.append({
                "title": title,
                "url": url,
                "year": year,
                "language": language,
                "quality": quality,
            })

        # Cache this page's results
        page_cache[listing_url] = list(found.keys())
        print(f"[scraper]   {listing_url} -> {len(found)} movies (fetched + cached)")
        time.sleep(POLITE_DELAY)

    return movies, page_cache



def _guess_title_from_url(url):
    """Guess a title from a movie URL when no title is available."""
    try:
        parts = [p for p in url.split("/") if p]
        slug = parts[-1].replace(".html", "")
        if "movie-watch-online" in slug or "watch-online" in slug or slug.isdigit():
            if len(parts) >= 2 and not parts[-2].startswith("http") and "movierulz" not in parts[-2]:
                slug = parts[-2]

        subparts = slug.split("-")
        title_parts = []
        for p in subparts:
            if re.match(r"^\d{4}$", p):
                val = int(p)
                if 1920 <= val <= 2030:
                    break
            title_parts.append(p)
        title = " ".join(title_parts).replace("-", " ").strip().title()
        if not title or title.lower() in GENERIC_TITLES:
            return slug.replace("-", " ").title()
        return title
    except Exception:
        return "Unknown"



def _guess_year_from_url(url):
    """Extract 4-digit year from URL pattern."""
    if not url:
        return None
    match = re.search(r'[-_\s/](20[0-2][0-9])[-_\s/.]', url)
    if match:
        return int(match.group(1))
    return None


def _guess_year(title):
    """Extract year from title string."""
    if not title:
        return None
    match = re.search(r'\b(20[0-2][0-9])\b', title)
    return int(match.group(1)) if match else None



def _guess_language(title, url):
    """Detect language from title brackets or URL."""
    combined = (title + " " + url).lower()
    languages = {
        "telugu": "Telugu",
        "tamil": "Tamil",
        "malayalam": "Malayalam",
        "hindi": "Hindi",
        "kannada": "Kannada",
        "bengali": "Bengali",
        "punjabi": "Punjabi",
        "english": "English",
        "hollywood": "English",
    }
    for key, label in languages.items():
        if key in combined:
            return label
    return "Other"


def _guess_quality(title):
    """Extract quality from title like 'DVDScr', 'HDRip', 'CAM', etc."""
    match = re.search(r'\((\d{4})\)\s+([^\s\[]+)', title)
    if match:
        return match.group(2)
    return ""


# ---------------------------------------------------------------------------
# Step 3: Extract stream URLs from movie pages
# ---------------------------------------------------------------------------


# SKIP_KNOWN_PLACEHOLDER_V1
def _known_placeholder(url):
    from urllib.parse import unquote
    value = unquote(str(url or ""))
    return "U3lHaVRuSE5ETFIyRzg4QlJKVU5uQT09" in value


def extract_streams(session, movies):
    """
    For each movie page, extract the raw HLS stream URL.
    """
    results = []
    total = len(movies)

    for idx, movie in enumerate(movies, 1):
        print(f"[extractor] ({idx}/{total}) {movie['title']}")

        resp = _get(session, movie["url"])
        if not resp or resp.status_code != 200:
            print(f"  [skip] could not fetch page")
            continue

        html = resp.text

        # Extract poster image for tvg-logo
        img_match = re.search(r'<img[^>]+src=["\'](https?://[^"\']+/uploads/[^"\']+)["\']', html)
        if img_match:
            movie["logo"] = img_match.group(1)

        # Find embedded player iframes: var locations = ["url1", "url2"];
        # Also check for: var players = [...]
        iframe_urls = []

        # Pattern 1: var locations = [...]
        match = re.search(r'var\s+locations\s*=\s*\[(.*?)\];', resp.text, re.DOTALL)
        if match:
            for raw_url in re.findall(r'"([^"]+)"', match.group(1)):
                iframe_urls.append(raw_url.replace('\\/', '/'))

        # Pattern 2: var players = [...]
        if not iframe_urls:
            match = re.search(r'var\s+players\s*=\s*\[(.*?)\];', resp.text, re.DOTALL)
            if match:
                for raw_url in re.findall(r'"([^"]+)"', match.group(1)):
                    iframe_urls.append(raw_url.replace('\\/', '/'))

        # Pattern 3: var file = "..." (single URL)
        if not iframe_urls:
            match = re.search(r'var\s+file\s*=\s*["\']([^"\']+)["\']', resp.text)
            if match:
                iframe_urls.append(match.group(1))

        if not iframe_urls:
            # Also try to find any iframe/src on the page
            iframe_urls = re.findall(r'(?:iframe|src)\s*[=:]\s*["\']([^"\']*(?:player|embed|stream|video)[^"\']*)["\']', html, re.IGNORECASE)

        if not iframe_urls:
            print(f"  [skip] no player iframes found")
            continue


        # STREAMLARE_ANCHORS_V1
        from html import unescape
        from html.parser import HTMLParser
        from urllib.parse import urlsplit

        class StreamButtons(HTMLParser):
            def __init__(self):
                super().__init__()
                self.urls = []

            def handle_starttag(self, tag, attrs):
                if tag != "a":
                    return
                attrs = dict(attrs)
                if "stream-link-btn" not in attrs.get("class", "").split():
                    return
                href = re.sub(r"\s+", "", unescape(attrs.get("href", "")))
                try:
                    parts = urlsplit(href)
                    host = (parts.hostname or "").lower()
                    if (
                        parts.scheme in ("http", "https")
                        and (host == "vcdnlare.com" or host.endswith(".vcdnlare.com"))
                        and parts.path.startswith("/v/")
                    ):
                        self.urls.append(href)
                except ValueError:
                    pass

        buttons = StreamButtons()
        buttons.feed(html)
        iframe_urls = list(dict.fromkeys(buttons.urls + iframe_urls))

        stream_url = None
        for iframe_url in iframe_urls:
            if _known_placeholder(iframe_url):
                print("  [pending] known placeholder; trying next mirror")
                continue
            if '.m3u8' in iframe_url or '.mp4' in iframe_url or '.mkv' in iframe_url:
                candidate = iframe_url
            else:
                candidate = _extract_from_iframe(session, iframe_url, movie["url"])
            if candidate and _known_placeholder(candidate):
                print("  [pending] known placeholder; trying next mirror")
            elif candidate:
                stream_url = candidate
                break
            time.sleep(POLITE_DELAY)

        if stream_url:
            movie["stream_url"] = stream_url
            movie["added_at"] = datetime.now(timezone.utc).isoformat()
            movie["entry_id"] = _make_entry_id(movie["url"])
            results.append(movie)
            print(f"  [ok] stream found")
        else:
            print(f"  [skip] could not extract stream from any mirror")

    return results



def _extract_from_iframe(session, iframe_url, referer):
    """Extract media from the player; never return player HTML or hls.js."""
    from html import unescape
    from urllib.parse import urljoin, urlsplit

    try:
        player_url = urljoin(
            referer,
            re.sub(r"\s+", "", unescape(iframe_url)).replace("\\/", "/"),
        )
        resp = session.get(
            player_url,
            headers={"User-Agent": USER_AGENT, "Referer": referer},
            timeout=20,
        )
        resp.raise_for_status()

        html_text = unescape(resp.text).replace("\\/", "/")

        # Streamlare's extensionless HLS URL: same extraction tested live.
        patterns = (
            r"""["']((?:https?:)?//[^"'<>\s]+/hls/[^"'<>\s]+)["']""",
            r"""<source\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""",
            r"""(?:const|var|let)\s+(?:file|source)\s*=\s*["']([^"']+)["']""",
            r"""["'](?:file|source)["']\s*:\s*["']([^"']+)["']""",
            r"""["']([^"'<>\s]+\.(?:m3u8|mp4|mkv|webm|mpd)(?:\?[^"'<>\s]*)?)["']""",
        )

        for pattern in patterns:
            for match in re.finditer(pattern, html_text, re.IGNORECASE):
                candidate = urljoin(resp.url, match.group(1).strip())
                parts = urlsplit(candidate)
                path = parts.path.lower()
                host = (parts.hostname or "").lower()

                if parts.scheme not in ("http", "https") or not host:
                    continue
                if host == "cdn.jsdelivr.net" or "hls.js" in path:
                    continue
                if path.endswith((
                    ".js", ".mjs", ".css", ".html", ".htm",
                    ".json", ".jpg", ".jpeg", ".png", ".gif", ".webp",
                )):
                    continue
                if _known_placeholder(candidate):
                    continue

                if "/hls/" in path or path.endswith((
                    ".m3u8", ".mp4", ".mkv", ".webm", ".mpd",
                )):
                    print("    [extract] media URL found")
                    return candidate

        if html_text.lstrip("\ufeff \r\n").startswith("#EXTM3U"):
            return resp.url

        print("    [skip] no media URL found in player")

    except Exception as exc:
        print(f"    [warn] player extraction failed: {exc}")

    return None



# ---------------------------------------------------------------------------
# Step 4: Build M3U playlist
# ---------------------------------------------------------------------------

def build_m3u(movies, proxy_template):
    """Generate an IPTV-compatible M3U playlist string."""
    lines = ["#EXTM3U", ""]

    for movie in movies:
        raw_url = movie.get("stream_url", "")
        if not raw_url or _known_placeholder(raw_url):
            continue

        proxy_url = proxy_template.replace("{url}", requests.utils.quote(raw_url, safe=""))

        title = movie["title"]
        year = movie.get("year")
        group = _guess_group(movie)
        logo = movie.get("logo", "")

        display_name = title

        lines.append(
            f'#EXTINF:-1 tvg-name="{title}" tvg-logo="{logo}" '
            f'group-title="{group}",{display_name}'
        )
        lines.append(proxy_url)

    return "\n".join(lines) + "\n"


def _guess_group(movie):
    """Determine a category group with language and year subcategories from the movie data."""
    lang = movie.get("language")
    if not lang or lang == "Other":
        combined = (movie.get("url", "") + " " + movie.get("title", "")).lower()
        languages = {
            "telugu": "Telugu",
            "tamil": "Tamil",
            "malayalam": "Malayalam",
            "hindi": "Hindi",
            "kannada": "Kannada",
            "bengali": "Bengali",
            "punjabi": "Punjabi",
            "english": "English",
            "hollywood": "English",
        }
        for key, label in languages.items():
            if key in combined:
                lang = label
                break
        else:
            lang = "Other"

    year = movie.get("year")
    if not year:
        year = _guess_year(movie.get("title", "")) or _guess_year_from_url(movie.get("url", ""))

    if year:
        return f"Movies / {lang} / {year}"
    return f"Movies / {lang}"



# ---------------------------------------------------------------------------
# Page listing cache
# ---------------------------------------------------------------------------

def load_page_cache(cache_file):
    """Load cached page→movie URL mappings from disk."""
    path = Path(cache_file)
    if path.exists():
        try:
            return json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_page_cache(cache, cache_file):
    """Persist the page cache to disk."""
    Path(cache_file).write_text(json.dumps(cache, indent=2))


def get_known_page_urls(page_cache):
    """Get set of all movie URLs already seen from page scraping."""
    urls = set()
    for page_url, movie_urls in page_cache.items():
        if isinstance(movie_urls, list):
            urls.update(movie_urls)
    return urls


# ---------------------------------------------------------------------------
# Step 5: Deduplication & caching
# ---------------------------------------------------------------------------

def _make_entry_id(url):
    """Generate a stable hash ID from the movie page URL."""
    return hashlib.sha256(url.encode()).hexdigest()[:16]


def load_cache(cache_file):
    """Load the dedup cache from disk."""
    path = Path(cache_file)
    if path.exists():
        try:
            return json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_cache(cache, cache_file):
    """Persist the dedup cache to disk."""
    Path(cache_file).write_text(json.dumps(cache, indent=2))


def deduplicate(movies, cache):
    """Filter out movies whose entry_id is already in the cache."""
    new_movies = []
    for movie in movies:
        eid = movie.get("entry_id")
        if eid and eid in cache:
            continue
        if eid:
            cache[eid] = movie
        new_movies.append(movie)
    return new_movies, cache


def normalize_m3u(content):
    """Ensure a single leading M3U header without altering entry URLs."""
    lines = content.lstrip("\ufeff").splitlines()
    body = [line for line in lines if line.strip() != "#EXTM3U"]
    return "#EXTM3U\n" + "\n".join(body).strip("\n") + "\n"


def validate_m3u(content):
    """Validate a nonempty HTTP(S) playlist before publishing; return its entry count."""
    lines = content.splitlines()
    if not lines or lines[0] != "#EXTM3U" or sum(line.strip() == "#EXTM3U" for line in lines) != 1:
        raise ValueError("Expected exactly one leading #EXTM3U header")
    count = 0
    pending = False
    for line in lines[1:]:
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            if pending:
                raise ValueError("Playlist entry has no stream URL")
            pending = True
        elif line.startswith("#"):
            continue
        else:
            if not pending or not re.match(r"^https?://[^\s]+$", line):
                raise ValueError("Playlist has an invalid or unpaired stream URL")
            pending = False
            count += 1
    if pending or not count:
        raise ValueError("Playlist is empty or has an incomplete final entry")
    return count


def merge_with_existing(new_content, existing_file):
    """
    Append new movie entries to the existing playlist.
    Skips entries whose stream URL or (name, group) already exists in the playlist.
    Preserves all existing entries and their URLs intact.
    """
    existing_path = Path(existing_file)
    if not existing_path.exists() or existing_path.stat().st_size == 0:
        return normalize_m3u(new_content)

    existing = normalize_m3u(existing_path.read_text(encoding="utf-8"))

    # Collect existing stream URLs and (tvg-name, group-title) keys for dedup
    existing_urls = set()
    existing_keys = set()
    lines = existing.split("\n")
    current_hdr = None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#EXTINF"):
            current_hdr = stripped
        elif stripped and not stripped.startswith("#"):
            existing_urls.add(stripped)
            if current_hdr:
                name_m = re.search(r'tvg-name="([^"]+)"', current_hdr)
                grp_m = re.search(r'group-title="([^"]+)"', current_hdr)
                if name_m and grp_m:
                    existing_keys.add((name_m.group(1), grp_m.group(1)))
            current_hdr = None

    # Parse new entries into (header, url) pairs
    new_entries = []
    current_header = None
    for line in new_content.strip().split("\n"):
        stripped = line.strip()
        if stripped == "#EXTM3U" or stripped == "":
            continue
        if stripped.startswith("#EXTINF"):
            current_header = stripped
        elif not stripped.startswith("#"):
            current_url = stripped
            if current_header:
                new_entries.append((current_header, current_url))
                current_header = None

    # Filter: only keep entries whose URL and key aren't already present
    unique_new = []
    for header, url in new_entries:
        if url in existing_urls:
            continue
        name_m = re.search(r'tvg-name="([^"]+)"', header)
        grp_m = re.search(r'group-title="([^"]+)"', header)
        if name_m and grp_m:
            key = (name_m.group(1), grp_m.group(1))
            if key in existing_keys:
                continue
            existing_keys.add(key)
        existing_urls.add(url)
        unique_new.append((header, url))

    if not unique_new:
        return existing

    # Build the appended content
    appended_lines = ["", ""]
    for header, url in unique_new:
        appended_lines.append(header)
        appended_lines.append(url)
    appended_lines.append("")

    return normalize_m3u(existing.rstrip("\n") + "\n" + "\n".join(appended_lines) + "\n")



# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _get_existing_keys(existing_file):
    """Read the existing M3U file and return a set of (tvg-name, group-title)."""
    existing_keys = set()
    existing_path = Path(existing_file)
    if not existing_path.exists() or existing_path.stat().st_size == 0:
        return existing_keys

    try:
        existing = existing_path.read_text(encoding="utf-8")
        lines = existing.split("\n")
        current_hdr = None
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("#EXTINF"):
                current_hdr = stripped
            elif stripped and not stripped.startswith("#"):
                if current_hdr:
                    name_m = re.search(r'tvg-name="([^"]+)"', current_hdr)
                    grp_m = re.search(r'group-title="([^"]+)"', current_hdr)
                    if name_m and grp_m:
                        existing_keys.add((name_m.group(1), grp_m.group(1)))
                current_hdr = None
    except Exception as exc:
        print(f"[warn] Failed to read existing keys: {exc}")
    return existing_keys


def is_telugu(movie):
    """Require an explicit Telugu label; unknown languages are excluded.

    Multi-language listings explicitly mentioning Telugu are included.
    This checks metadata, not the actual audio tracks.
    """
    text = " ".join(str(movie.get(k) or "") for k in ("language", "title", "url"))
    return bool(re.search(r"(?i)(?<![a-z])telugu(?![a-z])", text))


def telugu_playlist(content):
    """Filter complete M3U entry blocks, preserving per-entry player options."""
    out = ["#EXTM3U"]
    block = []

    def flush():
        if not block:
            return
        # Inspect metadata only: stream tokens/hostnames do not identify language.
        group = re.search(r'group-title="([^"\n]*)"', block[0])
        name = re.search(r'tvg-name="([^"\n]*)"', block[0])
        display = re.split(r',(?=(?:[^"]*"[^"]*")*[^"]*$)', block[0], maxsplit=1)
        metadata = " ".join([group.group(1) if group else "",
                             name.group(1) if name else "",
                             display[1] if len(display) > 1 else ""])
        if is_telugu({"title": metadata}) and any(
                line and not line.startswith("#") for line in block):
            out.extend(block)

    for raw in content.splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF:"):
            flush()
            block = [line]
        elif block and line and not line.startswith("#EXTM3U"):
            block.append(line)
    flush()
    return "\n".join(out) + "\n"


def atomic_write(path, content):
    """Replace a file only after all new bytes have been written successfully."""
    import tempfile
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                dir=target.parent, delete=False) as handle:
            temp = handle.name
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    finally:
        if temp and os.path.exists(temp):
            os.unlink(temp)


def run(output="playlist_telugu.m3u", append=True,
        cache_file=DEFAULT_CACHE_FILE, dry_run=False, base_url=None, include_pending=False,
        preserve_existing_languages=False):
    """Check only the Telugu 2026 category first page and append new entries."""
    cache = load_cache(cache_file)
    page_cache = {}  # Historical discovery state is intentionally ignored.
    with requests.Session() as session:
        session.headers.update(HEADERS)
        listing_urls = []
        for domain in _domain_candidates(base_url):
            print(f"[scraper] Checking {domain}")
            listing_urls, page_cache = discover_listing_pages(session, domain, page_cache)
            if listing_urls:
                resolved = page_cache.pop("_resolved_origin", None)
                if resolved and not dry_run:
                    atomic_write(DOMAIN_STATE, json.dumps({"origin": resolved}, indent=2))
                print(f"[domain] Successful website: {resolved or domain}")
                break  # Mirrors contain the same catalogue.
        if not listing_urls:
            raise RuntimeError("No listing pages found; existing playlist left untouched. "
                               "Try --base-url with the current website address.")
        movies = page_cache.pop("_current_movies", [])
        movies = [m for m in movies if is_telugu(m)]
        for movie in movies:
            movie["language"] = "Telugu"
        print(f"[filter] {len(movies)} explicitly labelled Telugu listings")
        if not movies:
            raise RuntimeError("No explicitly labelled Telugu listings; existing playlist left untouched.")
        now = time.time()
        # REFRESH_EVERY_SCAN_V1: retry every movie on the first page.
        batch = movies
        print(f"[refresh] Extracting fresh links for {len(batch)} movies")
        enriched = extract_streams(session, batch)
        if not enriched:
            print("[warn] No newly extracted stream links; checking cached current listings")
        successes = {_make_entry_id(m["url"]): m for m in enriched}
        cache.update(successes)
        for movie in batch:
            eid = _make_entry_id(movie["url"])
            if eid not in successes:
                previous = cache.get(eid, {})
                if not (isinstance(previous, dict) and previous.get("stream_url")):
                    cache[eid] = {"url": movie["url"], "failed": True, "failed_at": now}

    # Walk the fresh category listing, not cache insertion or alphabetical order.
    successful = []
    for listing in movies:
        cached = cache.get(_make_entry_id(listing["url"]), {})
        if isinstance(cached, dict) and cached.get("stream_url") and is_telugu(cached):
            successful.append(dict(cached, language="Telugu"))
    content = telugu_playlist(build_m3u(successful, PROXY_TEMPLATE))
    if not successful and not include_pending:
        raise RuntimeError("No usable streams for current listings; existing playlist left untouched.")
    if append:
        content = merge_with_existing(content, output)
    if not preserve_existing_languages:
        content = telugu_playlist(content)
    content = normalize_m3u(content)
    if not dry_run:
        # Refuse an empty overwrite, including after a website layout change.
        if "#EXTINF:" not in content and not (include_pending and movies):
            atomic_write(cache_file, json.dumps(cache, indent=2))
            atomic_write(DEFAULT_PAGE_CACHE_FILE, json.dumps(page_cache, indent=2))
            raise RuntimeError("No Telugu streams available; existing output left untouched.")
        if not include_pending or "#EXTINF:" in content:
            validate_m3u(content)
        atomic_write(output, content)
        atomic_write(cache_file, json.dumps(cache, indent=2))
        atomic_write(DEFAULT_PAGE_CACHE_FILE, json.dumps(page_cache, indent=2))
    return (content, movies) if include_pending else content


def main():
    parser = argparse.ArgumentParser(
        description="Build an IPTV M3U playlist from Movierulz"
    )
    parser.add_argument(
        "--output", "-o", default="playlist_telugu.m3u",
        help="Output M3U file path (default: playlist_telugu.m3u)",
    )
    parser.add_argument(
        "--append", "-a", action="store_true", default=True,
        help="Append new movies to existing playlist (default)",
    )
    parser.add_argument(
        "--cache", "-c", default=DEFAULT_CACHE_FILE,
        help=f"Cache file for dedup (default: {DEFAULT_CACHE_FILE})",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Generate M3U but don't write to file",
    )
    parser.add_argument("--base-url", help="Current website base URL (optional)")
    parser.add_argument("--preserve-existing-languages", action="store_true",
                        help="Keep existing non-Telugu entries while adding new Telugu entries")
    args = parser.parse_args()

    try:
        content = run(output=args.output, append=args.append, cache_file=args.cache,
                      dry_run=args.dry_run, base_url=args.base_url,
                      preserve_existing_languages=args.preserve_existing_languages)
    except (RuntimeError, OSError, ValueError) as exc:
        parser.exit(1, f"[error] {exc}\n")

    if args.dry_run:
        print(content)
    else:
        entry_count = len([l for l in content.split("\n") if l.startswith("#EXTINF")])
        print(f"[done] Wrote {entry_count} entries to {args.output}")


# MINIFLIX_CUSTOM_URLS_SCANNER_V1
from miniflix_custom_urls import install_scanner as _install_custom_scan
_install_custom_scan(globals())

if __name__ == "__main__":
    main()
# PENDING_MOVIES_V1
