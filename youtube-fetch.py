import asyncio
import base64
import math
import re
import threading
import time
import webbrowser
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse


# ============================================================
# CONFIGURATION
# ============================================================

# Edit your topics here, e.g. ["minecraft", "speedrun"].
TOPIC_TAGS = []

# Target number of MATCHING videos per fetch (grows on every scroll).
INITIAL_BATCH_SIZE = 60
BATCH_INCREMENT = 40
MAX_BATCH_SIZE = 300

# Safety limits for one video fetch.
MAX_PAGES_PER_FETCH = 40
TIME_BUDGET_SECONDS = 25
LOOKUP_CONCURRENCY = 12
CACHE_LIMIT = 5000

# Topic discovery scans only titles and is intentionally cheaper than
# fetching full video details. Increase TOPIC_SCAN_PAGES for a wider sample.
TOPIC_SCAN_PAGES = 3
TOPIC_SCAN_MAX_PAGES = 6
TOPIC_TERM_LIMIT = 24
TOPIC_MIN_OCCURRENCES = 2
TOPIC_SINGLETON_LIMIT = 5  # Keep a few one-off, long-tail subtopics at the edge.

YOUTUBE_FIRST_YEAR = 2005
SHORTS_MAX_SECONDS = 180

# "Hide AI slop" matches these words in titles/channel names only.
AI_SLOP = re.compile(
    "|".join(
        [
            r"\bai[\s-]?generated\b",
            r"\bai[\s-](voice|voiceover|story|stories|art|video|slop|music|cover|song)s?\b",
            r"#ai\w*",
            r"\b(midjourney|chatgpt|stable diffusion|elevenlabs|text[\s-]to[\s-]speech)\b",
            r"\b(sora|veo ?3)\b",
        ]
    ),
    re.IGNORECASE,
)

HOST, PORT = "127.0.0.1", 8000

API = "https://www.youtube.com/youtubei/v1"
PRETTY = {"prettyPrint": "false"}

WEB = {
    "client": {
        "clientName": "WEB",
        "clientVersion": "2.20261218.01.00",
        "hl": "en",
        "gl": "US",
    }
}
ANDROID = {
    "client": {
        "clientName": "ANDROID",
        "clientVersion": "19.09.37",
        "androidSdkVersion": 30,
        "hl": "en",
        "gl": "US",
    }
}

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ANDROID_UA = "com.google.android.youtube/19.09.37 (Linux; U; Android 11) gzip"

PLAYER_CLIENTS = [(ANDROID, ANDROID_UA), (WEB, BROWSER_UA)]

HEADERS = {
    "User-Agent": BROWSER_UA,
    "Content-Type": "application/json",
    "Origin": "https://www.youtube.com",
    "Referer": "https://www.youtube.com/",
}


# ============================================================
# APPLICATION LIFESPAN
# ============================================================

http: httpx.AsyncClient
lookups: asyncio.Semaphore
player_cache: dict = {}
next_cache: dict = {}


@asynccontextmanager
async def lifespan(_app):
    global http, lookups

    http = httpx.AsyncClient(
        timeout=20,
        follow_redirects=True,
        headers=HEADERS,
        limits=httpx.Limits(max_connections=40, max_keepalive_connections=20),
    )
    lookups = asyncio.Semaphore(LOOKUP_CONCURRENCY)

    yield

    await http.aclose()


app = FastAPI(title="YouTube Scroller", lifespan=lifespan)


def remember(cache, key, value):
    if key in cache:
        cache[key] = value
        return

    if len(cache) >= CACHE_LIMIT:
        cache.pop(next(iter(cache)))

    cache[key] = value


# ============================================================
# PARSING HELPERS
# ============================================================


def walk(obj):
    """Yield every dict in a nested JSON structure, in document order."""
    stack = [obj]

    while stack:
        node = stack.pop()

        if isinstance(node, dict):
            yield node
            stack.extend(reversed(list(node.values())))
        elif isinstance(node, list):
            stack.extend(reversed(node))


def find(obj, *keys):
    """Value of the first matching key anywhere inside obj."""
    for node in walk(obj):
        for key in keys:
            if key in node:
                return node[key]

    return None


def get_text(data):
    if isinstance(data, str):
        return data

    if not isinstance(data, dict):
        return ""

    if "simpleText" in data:
        return data["simpleText"]

    if "content" in data:
        return get_text(data["content"])

    return "".join(run.get("text", "") for run in data.get("runs", []))


def first_text(node, keys):
    return next((t for t in (get_text(node.get(k, {})) for k in keys) if t), "")


def to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


TIME_RE = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})")
AGO_RE = re.compile(r"(\d+)\s+(second|minute|hour|day|week|month|year)s?\s+ago", re.I)
UNIT_SECONDS = {
    "second": 1,
    "minute": 60,
    "hour": 3600,
    "day": 86400,
    "week": 604800,
    "month": 2592000,
    "year": 31536000,
}


def clock_to_seconds(text):
    """Convert '12:34' or '1:02:03' to seconds; otherwise return None."""
    match = TIME_RE.fullmatch((text or "").strip())

    if not match:
        return None

    hours, minutes, seconds = (int(group or 0) for group in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def parse_count(text):
    """Convert e.g. '1.2M views' to 1200000 or '345K subs' to 345000."""
    lowered = (text or "").lower().strip()

    if lowered.startswith("no "):
        return 0

    # Accept both decimal and thousands punctuation in YouTube's English UI.
    match = re.search(r"(\d[\d.,]*)\s*([kmb])?", lowered)

    if not match:
        return None

    number_text = match.group(1).replace(",", "")

    try:
        number = float(number_text)
    except ValueError:
        return None

    multiplier = {"k": 1e3, "m": 1e6, "b": 1e9}.get(match.group(2), 1)
    return int(number * multiplier)


def year_span(published_text):
    """
    '5 years ago' -> (first possible year, last possible year).
    YouTube rounds down, so it means between 5 and 6 years ago.
    """
    match = AGO_RE.search(published_text or "")

    if not match:
        return None

    amount, unit = int(match.group(1)), match.group(2).lower()
    step = UNIT_SECONDS[unit]
    now = datetime.now(timezone.utc)

    latest = now - timedelta(seconds=amount * step)
    earliest = now - timedelta(seconds=(amount + 1) * step)

    # Months and years are approximate, so allow some slack.
    if unit in ("month", "year"):
        latest += timedelta(days=14)
        earliest -= timedelta(days=14)

    return earliest.year, latest.year


def duration_seconds(renderer):
    """Length from a search result, or None when no duration is present."""
    candidates = [get_text(find(renderer, "lengthText") or {})]

    for overlay in find(renderer, "thumbnailOverlays") or []:
        status = find(overlay, "thumbnailOverlayTimeStatusRenderer")

        if status:
            candidates.append(get_text(status.get("text", {})))

    return next((seconds for seconds in map(clock_to_seconds, candidates) if seconds is not None), None)


def topic_title_from_renderer(renderer):
    """Return the actual title field, never Shorts accessibility metadata."""
    # Standard search results and many Shorts renderers expose one of these.
    for key in ("title", "headline"):
        value = get_text(renderer.get(key, {})).strip()
        if value:
            return value

    # shortsLockupViewModel commonly stores its visible title here. Its
    # accessibilityText often combines title, views, upload age and UI labels.
    overlay = renderer.get("overlayMetadata") or {}
    if isinstance(overlay, dict):
        for key in ("primaryText", "headline", "title"):
            value = get_text(overlay.get(key, {})).strip()
            if value:
                return value

    return ""


RENDERERS = ("videoRenderer", "reelItemRenderer", "shortsLockupViewModel")


def extract_videos(data):
    results, seen = [], set()

    for node in walk(data):
        kind = next((key for key in RENDERERS if key in node), None)
        renderer = node.get(kind) if kind else None

        if not isinstance(renderer, dict):
            continue

        video_id = find(renderer, "videoId")

        if not video_id or video_id in seen:
            continue

        seen.add(video_id)

        thumbs = find(renderer, "thumbnails")
        thumbnail = (
            thumbs[-1].get("url", "")
            if isinstance(thumbs, list) and thumbs
            else ""
        ) or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"

        badges = find(renderer, "badges")
        is_short = (
            kind != "videoRenderer"
            or any(
                "/shorts/" in ((item.get("webCommandMetadata") or {}).get("url") or "")
                for item in walk(renderer)
            )
            or (
                isinstance(badges, list)
                and any(get_text(find(badge, "label") or "").lower() == "shorts" for badge in badges)
            )
        )

        views_text = (
            get_text(find(renderer, "viewCountText") or {})
            or get_text(find(renderer, "secondaryText") or {})
        )

        published = get_text(find(renderer, "publishedTimeText") or {})
        span = year_span(published)
        year = span[0] if span and span[0] == span[1] else None

        clean_topic_title = topic_title_from_renderer(renderer)
        display_title = (
            clean_topic_title
            or first_text(renderer, ("accessibilityText",))
            or "Untitled video"
        )

        results.append(
            {
                "id": video_id,
                "title": display_title,
                "topicTitle": clean_topic_title,
                "channel": first_text(renderer, ("ownerText", "shortBylineText", "longBylineText")),
                "thumbnail": thumbnail,
                "seconds": duration_seconds(renderer),
                "views": parse_count(views_text),
                "year": year,
                "yearSpan": span,
                "when": str(year) if year else published,
                "subs": None,
                "likes": None,
                "isShort": is_short,
                "url": (
                    f"https://www.youtube.com/shorts/{video_id}"
                    if is_short
                    else f"https://www.youtube.com/watch?v={video_id}"
                ),
            }
        )

    return results


def extract_continuation(data):
    for node in walk(data):
        token = (node.get("continuationCommand") or {}).get("token")

        if token:
            return token

    return None


# ============================================================
# FILTER CRITERIA
# ============================================================


@dataclass(frozen=True)
class Criteria:
    min_seconds: int = 0
    max_seconds: int = 0       # 0 = no upper limit
    min_year: int = 0
    max_year: int = 0          # 0 = no upper limit
    min_views: int = 0
    min_subs: int = 0
    min_likes: int = 0
    shorts: bool = True
    videos: bool = True
    hide_slop: bool = False

    @property
    def length_on(self):
        return self.min_seconds > 0 or self.max_seconds > 0

    @property
    def year_on(self):
        return self.min_year > 0 or self.max_year > 0

    def length_ok(self, seconds):
        return seconds >= self.min_seconds and (not self.max_seconds or seconds <= self.max_seconds)

    def year_ok(self, year):
        return (not self.min_year or year >= self.min_year) and (not self.max_year or year <= self.max_year)

    def native_params(self):
        """Use YouTube's native duration filter when the requested range fits a bucket."""
        low, high = self.min_seconds, self.max_seconds

        if low >= 1200:
            bucket = 2                  # over 20 minutes
        elif low >= 240 and 0 < high <= 1200:
            bucket = 3                  # 4-20 minutes
        elif 0 < high <= 240:
            bucket = 1                  # under 4 minutes
        else:
            return None

        filters = bytes([0x18, bucket])
        return base64.b64encode(bytes([0x12, len(filters)]) + filters).decode()

    def prefilter(self, video):
        """Cheap checks using only data already present in search results."""
        if video["isShort"] and not self.shorts:
            return False

        if not video["isShort"] and not self.videos:
            return False

        if self.hide_slop and AI_SLOP.search(f"{video['title']} {video['channel']}"):
            return False

        if video["seconds"] is not None:
            if not self.length_ok(video["seconds"]):
                return False
        elif video["isShort"] and self.min_seconds > SHORTS_MAX_SECONDS:
            return False

        if self.min_views and video["views"] is not None and video["views"] < self.min_views:
            return False

        span = video["yearSpan"]

        if span and (
            (self.min_year and span[1] < self.min_year)
            or (self.max_year and span[0] > self.max_year)
        ):
            return False

        return True

    def core_ok(self, video):
        """Exact checks. Unknown values fail when their filter is active."""
        if self.length_on and (
            video["seconds"] is None or not self.length_ok(video["seconds"])
        ):
            return False

        if self.year_on and (
            video["year"] is None or not self.year_ok(video["year"])
        ):
            return False

        return not self.min_views or (
            video["views"] is not None and video["views"] >= self.min_views
        )

    def social_ok(self, video):
        for required, key in ((self.min_subs, "subs"), (self.min_likes, "likes")):
            if required and (video[key] is None or video[key] < required):
                return False

        return True


# ============================================================
# YOUTUBE REQUESTS
# ============================================================


async def youtube_search(query, continuation, native):
    payload = {"context": WEB}

    if continuation:
        payload["continuation"] = continuation
    else:
        payload["query"] = query

        if native:
            payload["params"] = native

    try:
        response = await http.post(f"{API}/search", params=PRETTY, json=payload)
        response.raise_for_status()
        return response.json()

    except httpx.HTTPStatusError as error:
        # If YouTube rejects the native duration filter, retry without it.
        if native and not continuation:
            return await youtube_search(query, None, None)

        raise HTTPException(502, f"YouTube HTTP error: {error.response.status_code}")

    except httpx.RequestError:
        raise HTTPException(502, "Could not connect to YouTube.")


async def player_info(video_id, stats, want_date):
    """Fetch duration, exact publish year and view count for one video."""
    info = dict(player_cache.get(video_id, {}))

    def complete():
        return bool(info.get("seconds")) and (info.get("year") or not want_date)

    if not complete():
        async with lookups:
            for context, user_agent in PLAYER_CLIENTS:
                try:
                    response = await http.post(
                        f"{API}/player",
                        params=PRETTY,
                        json={
                            "context": context,
                            "videoId": video_id,
                            "contentCheckOk": True,
                            "racyCheckOk": True,
                        },
                        headers={"User-Agent": user_agent},
                        timeout=10,
                    )
                    response.raise_for_status()
                    data = response.json()
                except (httpx.HTTPError, ValueError):
                    continue

                details = data.get("videoDetails") or {}
                micro = (data.get("microformat") or {}).get("playerMicroformatRenderer") or {}
                published = str(micro.get("publishDate") or micro.get("uploadDate") or "")

                for key, value in (
                    ("seconds", to_int(details.get("lengthSeconds"))),
                    ("year", to_int(published[:4])),
                    ("views", to_int(details.get("viewCount"))),
                ):
                    if value is not None:
                        info[key] = value

                if complete():
                    break

    if info:
        remember(player_cache, video_id, info)
        stats["ok"] += 1
        return info

    stats["failed"] += 1
    return None


LIKE_PATTERNS = [
    re.compile(pattern)
    for pattern in (
        r'"likeCountIfIndifferentNumber":"?([\d,]+)',
        r'"likeCountIfLikedNumber":"?([\d,]+)',
        r"like this video along with ([\d,]+) other",
        r'"likeCount":"?([\d,]+)',
    )
]


async def next_info(video_id, stats):
    """Best-effort subscriber and like count extraction from the next endpoint."""
    if video_id in next_cache:
        stats["ok"] += 1
        return next_cache[video_id]

    async with lookups:
        try:
            response = await http.post(
                f"{API}/next",
                params=PRETTY,
                json={"context": WEB, "videoId": video_id},
                timeout=10,
            )
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError):
            stats["failed"] += 1
            return None

    likes = next(
        (
            to_int(match.group(1).replace(",", ""))
            for match in (pattern.search(response.text) for pattern in LIKE_PATTERNS)
            if match
        ),
        None,
    )
    subs = parse_count(get_text(find(data, "subscriberCountText") or {}))

    if subs is None and likes is None:
        stats["failed"] += 1
        return None

    info = {"subs": subs, "likes": likes}
    remember(next_cache, video_id, info)
    stats["ok"] += 1
    return info


async def evaluate(video, criteria, stats):
    """Fetch details required by active filters, then decide whether video matches."""
    want_date = criteria.year_on and video["year"] is None

    if (
        video["seconds"] is None
        or want_date
        or (criteria.min_views and video["views"] is None)
    ):
        info = await player_info(video["id"], stats, want_date)

        if info:
            if video["seconds"] is None:
                video["seconds"] = info.get("seconds")

            if video["views"] is None:
                video["views"] = info.get("views")

            if info.get("year"):
                video["year"], video["when"] = info["year"], str(info["year"])

    if not criteria.core_ok(video):
        return False

    if criteria.min_subs or criteria.min_likes:
        info = await next_info(video["id"], stats)

        if info:
            video["subs"], video["likes"] = info["subs"], info["likes"]

        return criteria.social_ok(video)

    return True


# ============================================================
# VIDEO API: SCAN UNTIL ENOUGH VIDEOS MATCH THE FILTERS
# ============================================================


@app.get("/api/videos")
async def list_videos(
    request: Request,
    q: str = "",
    continuation: str = "",
    limit: int = Query(INITIAL_BATCH_SIZE, ge=1, le=MAX_BATCH_SIZE),
    min_seconds: int = Query(0, ge=0),
    max_seconds: int = Query(0, ge=0),
    min_year: int = Query(0, ge=0),
    max_year: int = Query(0, ge=0),
    min_views: int = Query(0, ge=0),
    min_subs: int = Query(0, ge=0),
    min_likes: int = Query(0, ge=0),
    shorts: bool = True,
    videos: bool = True,
    hide_slop: bool = False,
):
    criteria = Criteria(
        min_seconds,
        max_seconds,
        min_year,
        max_year,
        min_views,
        min_subs,
        min_likes,
        shorts,
        videos,
        hide_slop,
    )

    query = " ".join([*TOPIC_TAGS, q.strip()]).strip()
    native = criteria.native_params()

    stats = {"scanned": 0, "pages": 0, "ok": 0, "failed": 0}
    started = time.monotonic()
    matches, seen = [], set()
    token = continuation or None

    def fetch(continuation_token):
        return asyncio.create_task(
            youtube_search(query, continuation_token, None if continuation_token else native)
        )

    pending = fetch(token)

    try:
        while True:
            try:
                data = await pending
            except HTTPException:
                if matches:
                    break
                raise

            stats["pages"] += 1
            token = extract_continuation(data)

            # Start the next page while the current page is being evaluated.
            room = len(matches) < limit and stats["pages"] < MAX_PAGES_PER_FETCH
            pending = fetch(token) if token and room else None

            fresh = [video for video in extract_videos(data) if video["id"] not in seen]
            seen.update(video["id"] for video in fresh)
            stats["scanned"] += len(fresh)

            survivors = [video for video in fresh if criteria.prefilter(video)]

            if survivors:
                verdicts = await asyncio.gather(
                    *(evaluate(video, criteria, stats) for video in survivors)
                )
                matches += [video for video, ok in zip(survivors, verdicts) if ok]

            if (
                pending is None
                or len(matches) >= limit
                or time.monotonic() - started > TIME_BUDGET_SECONDS
                or await request.is_disconnected()
            ):
                break

    finally:
        if pending:
            if not pending.done():
                pending.cancel()
            else:
                # Retrieve a possible exception to avoid an unobserved-task warning.
                try:
                    pending.exception()
                except asyncio.CancelledError:
                    pass

    for video in matches:
        video.pop("yearSpan", None)

    stats["matched"] = len(matches)
    stats["seconds"] = round(time.monotonic() - started, 2)

    return {"videos": matches, "continuation": token, "stats": stats}


# ============================================================
# TOPIC DISCOVERY: 2D CO-OCCURRENCE MAP
# ============================================================

# Words are counted once per video title. The map uses two signals:
#   1. Angular position: terms with similar title co-occurrence patterns
#      are placed in related directions using classical multidimensional scaling.
#   2. Distance from the centre: frequent topics sit closer to the centre;
#      niche topics sit toward the edge.
# The two axes are latent co-occurrence dimensions, not named categories.

TOPIC_TOKEN_RE = re.compile(r"[^\W\d_]{2,}", re.UNICODE)
TOPIC_STOPWORDS = set(
    """
    a an the and or but for from with without into onto on in at by to of as is are
    was were be been being this that these those it its i you your we our they their
    he she them me my vs how what why when where who which all any more most new
    latest best top official video videos watch channel shorts short episode
    episodes part full trailer live gameplay game games gaming reaction reacts
    review explained guide tutorial compilation

    ago play played playing view views viewed thousand thousands million millions
    billion billions second seconds minute minutes hour hours day days week weeks
    month months year years today yesterday premiere premiered uploaded upload
    published stream streamed watching
    """.split()
)


def _stable_angle(term):
    """Stable fallback direction for a term with a zero-length embedding."""
    value = sum((index + 1) * ord(char) for index, char in enumerate(term))
    return (value % 3600) * math.tau / 3600


def _jacobi_eigen(matrix):
    """Eigenpairs of a small real symmetric matrix; pure Python, no NumPy."""
    size = len(matrix)
    if size == 0:
        return [], []

    a = [row[:] for row in matrix]
    vectors = [[1.0 if row == col else 0.0 for col in range(size)] for row in range(size)]

    # Jacobi rotations are robust for the small (normally <= 24) topic matrix.
    max_iterations = max(1, 60 * size * size)
    for _ in range(max_iterations):
        p, q, largest = 0, 0, 0.0
        for row in range(size):
            for col in range(row + 1, size):
                value = abs(a[row][col])
                if value > largest:
                    p, q, largest = row, col, value

        if largest < 1e-10:
            break

        apq = a[p][q]
        if abs(apq) < 1e-15:
            continue

        tau = (a[q][q] - a[p][p]) / (2.0 * apq)
        sign = 1.0 if tau >= 0 else -1.0
        tangent = sign / (abs(tau) + math.sqrt(1.0 + tau * tau))
        cosine = 1.0 / math.sqrt(1.0 + tangent * tangent)
        sine = tangent * cosine

        app, aqq = a[p][p], a[q][q]
        a[p][p] = app - tangent * apq
        a[q][q] = aqq + tangent * apq
        a[p][q] = a[q][p] = 0.0

        for index in range(size):
            if index in (p, q):
                continue
            aip, aiq = a[index][p], a[index][q]
            a[index][p] = a[p][index] = cosine * aip - sine * aiq
            a[index][q] = a[q][index] = sine * aip + cosine * aiq

        for index in range(size):
            vip, viq = vectors[index][p], vectors[index][q]
            vectors[index][p] = cosine * vip - sine * viq
            vectors[index][q] = sine * vip + cosine * viq

    eigenpairs = sorted(
        ((a[index][index], [vectors[row][index] for row in range(size)])
         for index in range(size)),
        key=lambda pair: pair[0],
        reverse=True,
    )
    values = [pair[0] for pair in eigenpairs]
    columns = [pair[1] for pair in eigenpairs]
    return values, columns


def _mds_directions(terms, documents, counts):
    """Project term/document incidence vectors into two co-occurrence axes."""
    size = len(terms)
    if size <= 1:
        return [(0.0, 0.0) for _ in terms], [[0.0 for _ in terms] for _ in terms]

    vectors = [
        [1.0 if term in document else 0.0 for document in documents]
        for term in terms
    ]

    similarities = [[0.0] * size for _ in range(size)]
    distances_squared = [[0.0] * size for _ in range(size)]

    for left in range(size):
        similarities[left][left] = 1.0
        for right in range(left + 1, size):
            shared = sum(
                1 for a, b in zip(vectors[left], vectors[right]) if a and b
            )
            denominator = math.sqrt(max(1, counts[terms[left]]) * max(1, counts[terms[right]]))
            similarity = shared / denominator if denominator else 0.0
            similarity = min(1.0, max(0.0, similarity))
            similarities[left][right] = similarities[right][left] = similarity
            # Cosine distance. Squared distance is also 1 - cosine similarity.
            distance_squared = 1.0 - similarity
            distances_squared[left][right] = distances_squared[right][left] = distance_squared

    row_means = [sum(row) / size for row in distances_squared]
    grand_mean = sum(row_means) / size
    gram = [
        [
            -0.5 * (distances_squared[row][col] - row_means[row] - row_means[col] + grand_mean)
            for col in range(size)
        ]
        for row in range(size)
    ]

    eigenvalues, eigenvectors = _jacobi_eigen(gram)
    raw_x = [0.0] * size
    raw_y = [0.0] * size

    if eigenvalues and eigenvalues[0] > 1e-12:
        scale = math.sqrt(max(0.0, eigenvalues[0]))
        raw_x = [value * scale for value in eigenvectors[0]]
    if len(eigenvalues) > 1 and eigenvalues[1] > 1e-12:
        scale = math.sqrt(max(0.0, eigenvalues[1]))
        raw_y = [value * scale for value in eigenvectors[1]]

    # Eigenvector signs are arbitrary. Canonicalizing them makes the map stable
    # between refreshes for an unchanged result set.
    for axis in (raw_x, raw_y):
        if axis:
            pivot = max(range(size), key=lambda index: abs(axis[index]))
            if axis[pivot] < 0:
                for index in range(size):
                    axis[index] *= -1

    points = list(zip(raw_x, raw_y))
    return points, similarities


def build_topic_map(titles, query):
    """Return ranked topics, 2D map positions and strongest co-occurrence links."""
    query_words = set(TOPIC_TOKEN_RE.findall(query.casefold()))
    word_counts = Counter()
    phrase_counts = Counter()
    documents = []

    for title in titles:
        tokens = TOPIC_TOKEN_RE.findall(title.casefold())
        words = {
            token for token in tokens
            if token not in TOPIC_STOPWORDS and token not in query_words
        }
        phrases = {
            f"{first} {second}"
            for first, second in zip(tokens, tokens[1:])
            if first not in TOPIC_STOPWORDS
            and second not in TOPIC_STOPWORDS
            and first not in query_words
            and second not in query_words
        }
        word_counts.update(words)
        phrase_counts.update(phrases)
        documents.append(words | phrases)

    combined = word_counts + phrase_counts
    ranked = [
        (term, count)
        for term, count in combined.items()
        if count >= TOPIC_MIN_OCCURRENCES
    ]
    ranked.sort(key=lambda item: (-item[1], " " in item[0], item[0]))

    # Keep a small long-tail sample too. These one-off terms naturally land
    # toward the outside of the map, but are capped to avoid flooding it with noise.
    singletons = [
        (term, count) for term, count in combined.items()
        if count < TOPIC_MIN_OCCURRENCES
    ]
    singletons.sort(key=lambda item: (" " not in item[0], -len(item[0]), item[0]))

    if not ranked:
        ranked = singletons[:TOPIC_TERM_LIMIT]
    else:
        keep_singletons = singletons[:TOPIC_SINGLETON_LIMIT]
        ranked = ranked[:max(0, TOPIC_TERM_LIMIT - len(keep_singletons))] + keep_singletons

    ranked.sort(key=lambda item: (-item[1], " " in item[0], item[0]))
    ranked = ranked[:TOPIC_TERM_LIMIT]

    if not ranked:
        return {"topics": [], "links": []}

    terms = [term for term, _ in ranked]
    counts = dict(ranked)
    directions, similarities = _mds_directions(terms, documents, counts)

    min_count = min(counts.values())
    max_count = max(counts.values())
    logarithmic_range = math.log(max_count) - math.log(min_count) if max_count > min_count else 0.0

    layout = []
    peak_count = max(counts.values())
    for index, (term, count) in enumerate(ranked):
        raw_x, raw_y = directions[index]
        magnitude = math.hypot(raw_x, raw_y)
        angle = math.atan2(raw_y, raw_x) if magnitude > 1e-10 else _stable_angle(term)

        if logarithmic_range > 1e-10:
            popularity = (math.log(count) - math.log(min_count)) / logarithmic_range
            radius = 0.09 + 0.83 * ((1.0 - popularity) ** 0.82)
        else:
            # When every term is equally common, keep them in a shared middle band.
            radius = 0.53

        font_size = 10 + 8 * math.sqrt(count / peak_count)
        estimated_width = min(155.0, max(42.0, len(term) * font_size * 0.48 + 18.0))
        layout.append({
            "term": term,
            "count": count,
            "rank": index + 1,
            "angle": angle,
            "target_radius": radius,
            "radius": radius,
            "x": radius * math.cos(angle),
            "y": radius * math.sin(angle),
            "width": estimated_width,
        })

    # Separate labels that would otherwise sit on top of one another. The
    # layout remains approximately concentric: labels may move only a little
    # inside their frequency band while their MDS-derived direction is retained.
    for _ in range(110):
        forces = [[0.0, 0.0] for _ in layout]
        for left in range(len(layout)):
            a = layout[left]
            for right in range(left + 1, len(layout)):
                b = layout[right]
                dx = b["x"] - a["x"]
                dy = b["y"] - a["y"]
                distance = math.hypot(dx, dy)
                required = ((a["width"] + b["width"]) * 0.5 + 9.0) / 284.0
                if distance >= required:
                    continue

                if distance < 1e-8:
                    angle = _stable_angle(a["term"] + b["term"])
                    ux, uy = math.cos(angle), math.sin(angle)
                    distance = 1e-8
                else:
                    ux, uy = dx / distance, dy / distance

                push = (required - distance) * 0.16
                forces[left][0] -= ux * push
                forces[left][1] -= uy * push
                forces[right][0] += ux * push
                forces[right][1] += uy * push

        for index, node in enumerate(layout):
            node["x"] += forces[index][0]
            node["y"] += forces[index][1]
            current_radius = math.hypot(node["x"], node["y"])
            if current_radius < 1e-8:
                angle = _stable_angle(node["term"])
                node["x"], node["y"] = math.cos(angle) * 0.1, math.sin(angle) * 0.1
                current_radius = 0.1

            # A modest radial allowance resolves collisions without destroying
            # the frequency rings. The outer boundary remains inside the map.
            slack = min(0.08, max(0.055, node["width"] / 284.0 * 0.18))
            low = max(0.035, node["target_radius"] - slack)
            high = min(0.95, node["target_radius"] + slack)
            new_radius = min(high, max(low, current_radius))
            node["x"] *= new_radius / current_radius
            node["y"] *= new_radius / current_radius

    topics = [
        {
            "term": node["term"],
            "count": node["count"],
            "x": round(node["x"], 5),
            "y": round(node["y"], 5),
            "radius": round(math.hypot(node["x"], node["y"]), 4),
            "rank": node["rank"],
        }
        for node in layout
    ]

    # Draw only the strongest relationships. A link means the terms appeared
    # together in one or more sampled titles; it is not a causal relationship.
    links = []
    best_for_node = {}
    for left in range(len(terms)):
        candidates = []
        for right in range(len(terms)):
            if left == right:
                continue
            shared_similarity = similarities[left][right]
            if shared_similarity >= 0.22:
                candidates.append((shared_similarity, right))
        candidates.sort(reverse=True)
        best_for_node[left] = candidates[:2]

    used_links = set()
    for left, candidates in best_for_node.items():
        for weight, right in candidates:
            key = tuple(sorted((left, right)))
            if key in used_links:
                continue
            used_links.add(key)
            links.append({
                "source": key[0],
                "target": key[1],
                "weight": round(weight, 3),
            })

    return {"topics": topics, "links": links}


@app.get("/api/topics")
async def discover_topics(
    q: str = "",
    pages: int = Query(TOPIC_SCAN_PAGES, ge=1, le=TOPIC_SCAN_MAX_PAGES),
):
    """Scan a few result pages and build a frequency-weighted topic map."""
    query = " ".join([*TOPIC_TAGS, q.strip()]).strip()

    if not query:
        return {"query": "", "topics": [], "links": [], "scanned": 0, "pages": 0}

    titles = []
    seen = set()
    token = None
    pages_scanned = 0

    for _ in range(pages):
        data = await youtube_search(query, token, None)
        pages_scanned += 1

        for video in extract_videos(data):
            if video["id"] not in seen:
                seen.add(video["id"])
                title = video.get("topicTitle", "").strip()
                if title:
                    titles.append(title)

        token = extract_continuation(data)
        if not token:
            break

    topic_map = build_topic_map(titles, query)
    return {
        "query": query,
        "scanned": len(titles),
        "pages": pages_scanned,
        **topic_map,
    }


# ============================================================
# FRONTEND
# ============================================================

HTML = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="https://www.youtube.com/favicon.ico">
<link rel="shortcut icon" href="https://www.youtube.com/favicon.ico">
<title>YouTube Scroller</title>
<style>
:root {
    --bg: #111;
    --fg: #eee;
    --accent: #e66;
    --panel: color-mix(in srgb, var(--bg), var(--fg) 6%);
    --field: color-mix(in srgb, var(--bg), var(--fg) 11%);
    --line: color-mix(in srgb, var(--bg), var(--fg) 26%);
    --muted: color-mix(in srgb, var(--bg), var(--fg) 55%);
}

* { box-sizing: border-box; }

body {
    margin: 0;
    padding: 20px;
    background: var(--bg);
    color: var(--fg);
    font-family: Arial, sans-serif;
}

header { width: 100%; max-width: none; margin: 0 auto 18px; }
form { display: flex; gap: 8px; }

input[type="search"] {
    flex: 1;
    min-width: 0;
    padding: 12px;
    font-size: 15px;
}

input[type="search"], button, .toggle {
    background: var(--field);
    border: 1px solid var(--line);
    border-radius: 4px;
    color: var(--fg);
}

button { padding: 12px 20px; cursor: pointer; }
button:hover { filter: brightness(1.25); }
#topicToggle { white-space: nowrap; }
#topicToggle[aria-expanded="true"] { border-color: var(--accent); }

/* Panels */
#controls, #dashboard, #topicPanel {
    margin-top: 14px;
    padding: 16px;
    background: var(--panel);
    border: 1px solid var(--line);
    border-radius: 6px;
}

#controls {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(250px, 1fr));
    gap: 22px;
}

.block, .stack { display: flex; flex-direction: column; min-width: 0; }
.block { gap: 10px; }
.stack { gap: 6px; }

.block-title, .tile-label {
    color: var(--muted);
    font-size: 11px;
    letter-spacing: 0.08em;
    text-transform: uppercase;
}

.row-head, .labels { display: flex; justify-content: space-between; }
.row-head { font-size: 13px; }
.row-head strong { color: #e88; font-variant-numeric: tabular-nums; }
.labels { color: var(--muted); font-size: 11px; }
.toggles { display: flex; flex-wrap: wrap; gap: 8px; }

.toggle {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 8px 11px;
    font-size: 13px;
    cursor: pointer;
    user-select: none;
}

.toggle:has(input:checked) {
    border-color: #a54b4b;
    box-shadow: inset 0 0 0 1px #a54b4b;
}

input[type="checkbox"], input[type="range"].single, input[type="color"] {
    accent-color: var(--accent);
    cursor: pointer;
}

input[type="checkbox"] { width: 15px; height: 15px; margin: 0; }
input[type="range"].single { display: block; width: 100%; margin: 0; }

input[type="color"] {
    width: 46px;
    height: 32px;
    padding: 0;
    border: 1px solid var(--line);
    border-radius: 4px;
    background: none;
}

/* Two-handle slider */
.dual-range { position: relative; height: 22px; }
.range-track, .range-fill {
    position: absolute;
    top: 50%;
    height: 4px;
    margin-top: -2px;
    border-radius: 2px;
}
.range-track { left: 8px; right: 8px; background: var(--line); }
.range-fill { background: var(--accent); }

.dual-range input {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 22px;
    margin: 0;
    background: none;
    pointer-events: none;
    -webkit-appearance: none;
    appearance: none;
}

.dual-range input::-webkit-slider-runnable-track { height: 22px; background: none; }
.dual-range input::-moz-range-track { background: none; }
.dual-range input::-webkit-slider-thumb {
    -webkit-appearance: none;
    width: 12px;
    height: 12px;
    margin-top: 3px;
    border-radius: 50%;
    background: #fff;
    border: 2px solid var(--accent);
    pointer-events: auto;
    cursor: grab;
}
.dual-range input::-moz-range-thumb {
    width: 12px;
    height: 12px;
    border-radius: 50%;
    background: #fff;
    border: 2px solid var(--accent);
    pointer-events: auto;
    cursor: grab;
}

/* Two-dimensional topic map dock + an obvious, mouse-draggable splitter.
   The splitter is a real grid column, not a decorative border. */
.content-layout {
    --topic-dock-width: 340px;
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    align-items: start;
    gap: 0;
    width: 100%;
}
.content-layout.topics-open {
    grid-template-columns:
        minmax(300px, 1fr)
        24px
        minmax(260px, var(--topic-dock-width));
}
.video-column {
    min-width: 0;
    padding-right: 10px;
}
#topicSplitter {
    display: none;
    align-self: stretch;
    position: sticky;
    top: 12px;
    height: calc(100vh - 24px);
    min-height: 240px;
    width: 24px;
    margin: 0;
    padding: 0;
    border: 0;
    border-radius: 8px;
    background: transparent;
    cursor: col-resize;
    touch-action: none;
    user-select: none;
    -webkit-user-select: none;
    z-index: 4;
    outline: none;
}
.content-layout.topics-open #topicSplitter { display: block; }
/* Full-height rail makes the draggable area easy to find. */
#topicSplitter::before {
    content: "";
    position: absolute;
    top: 0;
    bottom: 0;
    left: 11px;
    width: 2px;
    border-radius: 2px;
    background: var(--line);
    transition: background .12s, width .12s, left .12s;
}
/* Raised grip in the middle communicates that this divider can be dragged. */
#topicSplitter::after {
    content: "";
    position: absolute;
    left: 50%;
    top: 50%;
    width: 12px;
    height: 54px;
    transform: translate(-50%, -50%);
    border: 1px solid var(--muted);
    border-radius: 8px;
    background-color: var(--field);
    background-image: radial-gradient(circle, var(--muted) 1.15px, transparent 1.3px);
    background-size: 5px 7px;
    background-position: center;
    box-shadow: 0 1px 5px rgba(0, 0, 0, .35);
    pointer-events: none;
    transition: border-color .12s, background-color .12s;
}
#topicSplitter:hover::before,
#topicSplitter:focus-visible::before,
#topicSplitter.dragging::before {
    left: 10px;
    width: 4px;
    background: var(--accent);
}
#topicSplitter:hover::after,
#topicSplitter:focus-visible::after,
#topicSplitter.dragging::after {
    border-color: var(--accent);
    background-color: var(--panel);
}
#topicSplitter:focus-visible { box-shadow: 0 0 0 2px var(--accent); }
#topicSplitter.dragging { cursor: grabbing; }
#topicPanel {
    position: sticky;
    top: 12px;
    display: flex;
    flex-direction: column;
    gap: 10px;
    width: 100%;
    min-width: 0;
    margin-top: 0;
    max-height: calc(100vh - 24px);
    overflow: auto;
}
#topicPanel[hidden] { display: none !important; }
.topic-side-header {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 8px;
}
.topic-side-header .topic-head { flex: 1; min-width: 0; }
.topic-close { padding: 3px 9px; font-size: 18px; line-height: 1.2; }
.topic-head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 8px;
    font-size: 13px;
}
.topic-head span { color: var(--muted); font-size: 12px; }
.topic-map-stage {
    position: relative;
    width: 100%;
    aspect-ratio: 1 / 1;
    overflow: hidden;
    border: 1px solid var(--line);
    border-radius: 6px;
    background:
        radial-gradient(ellipse at center, color-mix(in srgb, var(--accent), transparent 94%), transparent 58%),
        color-mix(in srgb, var(--bg), var(--fg) 2%);
}
.topic-map-svg { position: absolute; inset: 0; width: 100%; height: 100%; }
.topic-ring { fill: none; stroke: var(--line); stroke-width: 1.2; stroke-dasharray: 3 7; opacity: .8; }
.topic-axis { stroke: var(--line); stroke-width: 1; opacity: .65; }
.topic-axis-label { fill: var(--muted); font: 11px Arial, sans-serif; letter-spacing: .04em; }
.topic-link { stroke: var(--accent); stroke-linecap: round; }
.topic-node {
    position: absolute;
    z-index: 2;
    display: inline-flex;
    align-items: baseline;
    gap: 4px;
    max-width: 22%;
    padding: 4px 7px;
    transform: translate(-50%, -50%);
    border: 1px solid transparent;
    border-radius: 18px;
    background: color-mix(in srgb, var(--bg), transparent 12%);
    color: var(--fg);
    font-family: Arial, sans-serif;
    font-weight: 600;
    line-height: 1.1;
    white-space: normal;
    text-align: center;
    cursor: pointer;
    text-shadow: 0 1px 3px var(--bg);
    transition: color .12s, background .12s, border-color .12s, transform .12s;
}
.topic-node:hover, .topic-node:focus-visible {
    z-index: 5;
    border-color: var(--accent);
    background: var(--field);
    color: var(--accent);
    transform: translate(-50%, -50%) scale(1.06);
    outline: none;
}
.topic-node.core { border-color: color-mix(in srgb, var(--accent), transparent 55%); }
.topic-node small { color: var(--muted); font-size: .62em; font-weight: 500; }
.topic-map-legend {
    display: flex;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 8px 18px;
    color: var(--muted);
    font-size: 11px;
}
.topic-map-legend strong { color: var(--fg); font-weight: 600; }
.topic-empty { color: var(--muted); font-size: 12px; }

/* Dashboard */
#dashboard {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-end;
    gap: 22px;
}

#tiles {
    flex: 1 1 520px;
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(105px, 1fr));
    gap: 14px;
}

.tile { display: flex; flex-direction: column; gap: 3px; }
.tile-label { font-size: 10px; letter-spacing: 0.07em; }
.tile-value { font-size: 18px; font-weight: bold; font-variant-numeric: tabular-nums; }
.chart-wrap { flex: 1 1 280px; min-width: 0; }
#yearChart { height: 52px; display: flex; align-items: flex-end; gap: 2px; }
.bar { flex: 1; min-height: 2px; background: var(--accent); opacity: 0.75; border-radius: 1px 1px 0 0; }
.bar.empty { background: var(--line); opacity: 0.6; }
.chart-axis { margin-top: 4px; display: flex; justify-content: space-between; color: var(--muted); font-size: 10px; }

/* Video grid */
#videos { position: relative; max-width: none; width: 100%; margin: 0; }
.video { position: absolute; top: 0; left: 0; min-width: 0; will-change: transform; }
.thumbnail {
    display: block;
    position: relative;
    width: 100%;
    aspect-ratio: 16 / 9;
    overflow: hidden;
    background: var(--field);
    border-radius: 4px;
}
.thumbnail.short { aspect-ratio: 9 / 16; }
.thumbnail img { display: block; width: 100%; height: 100%; object-fit: cover; }
.thumbnail:hover img { opacity: 0.8; }
.duration {
    position: absolute;
    right: 7px;
    bottom: 7px;
    padding: 3px 6px;
    background: rgba(0, 0, 0, 0.85);
    border-radius: 3px;
    color: #fff;
    font-size: 12px;
    font-weight: bold;
}
.title {
    display: block;
    margin-top: 8px;
    color: var(--fg);
    font-size: 14px;
    font-weight: bold;
    line-height: 1.4;
    text-decoration: none;
}
.title:hover { text-decoration: underline; }
.meta { margin-top: 5px; color: var(--muted); font-size: 12px; line-height: 1.4; }
#status { margin: 25px auto 10px; text-align: center; color: var(--muted); font-size: 13px; }
#moreBtn { display: block; margin: 0 auto 20px; }
#moreBtn[hidden] { display: none; }
#sentinel { height: 50px; }

@media (max-width: 700px) {
    .content-layout, .content-layout.topics-open { grid-template-columns: minmax(0, 1fr); }
    .video-column { padding-right: 0; }
    #topicSplitter { display: none !important; }
    #topicPanel {
        position: fixed;
        z-index: 20;
        top: 12px;
        right: 12px;
        width: min(360px, calc(100vw - 24px));
        max-height: calc(100vh - 24px);
        box-shadow: 0 12px 40px rgba(0, 0, 0, .45);
    }
}
@media (max-width: 600px) {
    body { padding: 12px; }
    #controls, #dashboard, #topicPanel { padding: 12px; }
    .topic-head { align-items: flex-start; flex-direction: column; }
}
@media (min-width: 901px) {
    body { padding-left: clamp(12px, 1.2vw, 24px); padding-right: clamp(12px, 1.2vw, 24px); }
} 
</style>
</head>
<body>
<header>
    <form id="searchForm">
        <input id="searchInput" type="search" placeholder="Search videos..." autocomplete="off">
        <button type="submit">Search</button>
        <button type="button" id="topicToggle" aria-controls="topicPanel" aria-expanded="false">Subtopics</button>
    </form>

    <section id="controls" aria-label="Filters">
        <div class="block">
            <div class="block-title">Format</div>
            <div class="toggles">
                <label class="toggle"><input type="checkbox" id="shortsToggle" checked><span>Shorts</span></label>
                <label class="toggle"><input type="checkbox" id="videosToggle" checked><span>Traditional videos</span></label>
            </div>
            <div class="stack">
                <div class="row-head">
                    <label for="varietySlider">Mix</label>
                    <strong id="varietyValue">50%</strong>
                </div>
                <input class="single" type="range" id="varietySlider" min="0" max="100" value="50" step="5">
                <div class="labels"><span>Traditional</span><span>Shorts</span></div>
            </div>
        </div>

        <div class="block" id="lengthBlock"></div>
        <div class="block" id="yearBlock"></div>

        <div class="block" id="qualityBlock">
            <div class="block-title">Quality</div>
        </div>

        <div class="block">
            <div class="block-title">Background</div>
            <input type="color" id="bgPicker" value="#111111" aria-label="Background color">
        </div>
    </section>

    <section id="dashboard" aria-label="Fetch metrics">
        <div id="tiles"></div>
        <div class="chart-wrap">
            <div id="yearChart"></div>
            <div class="chart-axis">
                <span id="chartFrom"></span>
                <span>Matched by year</span>
                <span id="chartTo"></span>
            </div>
        </div>
    </section>
</header>

<div class="content-layout" id="contentLayout">
    <div class="video-column" id="videoColumn">
        <main id="videos"></main>
        <div id="status">Loading videos...</div>
        <button type="button" id="moreBtn" hidden>Keep searching</button>
        <div id="sentinel"></div>
    </div>
    <div
        id="topicSplitter"
        role="separator"
        aria-label="Resize subtopics dock"
        aria-orientation="vertical"
        aria-valuemin="260"
        aria-valuemax="900"
        aria-valuenow="340"
        tabindex="0"
        title="Drag this wide handle left or right to resize the subtopics dock. Double-click to reset; arrow keys also resize."
    ></div>
    <aside id="topicPanel" aria-label="Related topics" hidden>
        <div class="topic-side-header">
            <div class="topic-head">
                <strong>Explore subtopics</strong>
                <span id="topicStatus">Search for something to discover related topics.</span>
            </div>
            <button type="button" class="topic-close" id="topicClose" aria-label="Close subtopics">×</button>
        </div>
        <div id="topicCloud" aria-live="polite"></div>
    </aside>
</div>

<script>
// ============================================================
// SETUP
// ============================================================

const $ = id => document.getElementById(id);
const container = $("videos");
const statusEl = $("status");
const sentinel = $("sentinel");
const moreBtn = $("moreBtn");
const shortsToggle = $("shortsToggle");
const videosToggle = $("videosToggle");
const varietySlider = $("varietySlider");
const topicPanel = $("topicPanel");
const topicToggle = $("topicToggle");
const topicClose = $("topicClose");
const topicSplitter = $("topicSplitter");
const contentLayout = $("contentLayout");
const videoColumn = $("videoColumn");
let topicsForQuery = "";

// Keep the user's preferred dock width between launches when possible.
const TOPIC_DOCK_MIN = 260;
const TOPIC_DOCK_MAX = 900;
let topicDockWidth = 340;
try {
    const savedDockWidth = Number(localStorage.getItem("topicDockWidth"));
    if (Number.isFinite(savedDockWidth) && savedDockWidth >= TOPIC_DOCK_MIN) {
        topicDockWidth = Math.min(TOPIC_DOCK_MAX, savedDockWidth);
    }
} catch (error) {}
contentLayout.style.setProperty("--topic-dock-width", `${topicDockWidth}px`);

const INITIAL = __INITIAL__;
const BATCH_STEP = __INCREMENT__;
const BATCH_MAX = __MAX__;

const LENGTH_CEILING = 120; // Right handle here means no upper limit.
const YEAR_MIN = 2005;
const YEAR_MAX = new Date().getFullYear();
const MAX_EMPTY = 8;

const QUALITY = [
    ["views", "Min views", [0, 100, 500, 1e3, 5e3, 1e4, 5e4, 1e5, 5e5, 1e6, 5e6, 1e7]],
    ["subs", "Min subscribers", [0, 100, 1e3, 5e3, 1e4, 5e4, 1e5, 5e5, 1e6, 5e6, 1e7]],
    ["likes", "Min likes", [0, 10, 50, 100, 500, 1e3, 5e3, 1e4, 5e4, 1e5, 5e5, 1e6]],
];

const TILES = [
    ["matched", "Matched"], ["scanned", "Scanned"], ["rate", "Match rate"],
    ["formats", "Shorts / Videos"], ["length", "Length known"],
    ["lookups", "Lookups ok"], ["fetch", "Fetch time"],
];

// Tiny element builder: h("a", {href}, child, "text", false-to-skip).
function h(tag, props = {}, ...kids) {
    const el = Object.assign(document.createElement(tag), props);
    el.append(...kids.filter(Boolean));
    return el;
}

function fmtCount(n) {
    for (const [limit, suffix] of [[1e9, "B"], [1e6, "M"], [1e3, "K"]]) {
        if (n >= limit) return (n / limit).toFixed(1).replace(/\.0$/, "") + suffix;
    }
    return String(n);
}

function fmtDuration(total) {
    const hours = Math.floor(total / 3600);
    const minutes = String(Math.floor(total % 3600 / 60));
    const seconds = String(total % 60).padStart(2, "0");
    return hours ? `${hours}:${minutes.padStart(2, "0")}:${seconds}` : `${minutes}:${seconds}`;
}


// ============================================================
// TOPIC DISCOVERY: 2D FREQUENCY + CO-OCCURRENCE MAP
// ============================================================

let topicController = null;

const SVG_NS = "http://www.w3.org/2000/svg";

function svgEl(tag, attrs = {}) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [key, value] of Object.entries(attrs)) {
        node.setAttribute(key, String(value));
    }
    return node;
}

function topicSearch(term) {
    const addition = term.includes(" ") ? `"${term}"` : term;
    query = `${query} ${addition}`.trim();
    $("searchInput").value = query;
    clearTimeout(refetchTimer);
    load(true);
    topicsForQuery = "";
    if (!topicPanel.hidden) loadTopics(query);
}

function renderTopicMap(data) {
    const root = $("topicCloud");
    root.replaceChildren();

    if (!data.topics.length) {
        root.append(h("span", {
            className: "topic-empty",
            textContent: "No recurring subtopics found. Try a broader search or scan more pages."
        }));
        return;
    }

    // Square coordinates keep the map legible in a narrow side panel.
    // The outer ring represents niche topics; the centre represents the core.
    const width = 1000;
    const height = 1000;
    const cx = 500;
    const cy = 500;
    const radius = 405;
    const stage = h("div", { className: "topic-map-stage" });
    const svg = svgEl("svg", {
        viewBox: `0 0 ${width} ${height}`,
        class: "topic-map-svg",
        "aria-hidden": "true"
    });

    const background = svgEl("circle", {
        cx, cy, r: radius,
        fill: "var(--accent)", opacity: ".025"
    });
    svg.append(background);

    for (const ring of [101, 202, 304, 405]) {
        svg.append(svgEl("circle", { cx, cy, r: ring, class: "topic-ring" }));
    }

    svg.append(
        svgEl("line", { x1: 90, y1: cy, x2: 910, y2: cy, class: "topic-axis" }),
        svgEl("line", { x1: cx, y1: 90, x2: cx, y2: 910, class: "topic-axis" })
    );

    // Co-occurrence links are deliberately faint: they show shared-title
    // relationships without overpowering the words themselves.
    for (const link of data.links || []) {
        const source = data.topics[link.source];
        const target = data.topics[link.target];
        if (!source || !target) continue;

        const x1 = cx + source.x * radius;
        const y1 = cy - source.y * radius;
        const x2 = cx + target.x * radius;
        const y2 = cy - target.y * radius;
        svg.append(svgEl("line", {
            x1, y1, x2, y2,
            class: "topic-link",
            "stroke-width": 0.8 + link.weight * 2.2,
            opacity: 0.07 + link.weight * 0.20
        }));
    }

    const horizontalLabel = svgEl("text", {
        x: cx, y: 985, class: "topic-axis-label", "text-anchor": "middle"
    });
    horizontalLabel.textContent = "TITLE CO-OCCURRENCE · DIMENSION 1";
    svg.append(horizontalLabel);

    const verticalLabel = svgEl("text", {
        x: 20, y: cy, class: "topic-axis-label",
        transform: `rotate(-90 20 ${cy})`, "text-anchor": "middle"
    });
    verticalLabel.textContent = "TITLE CO-OCCURRENCE · DIMENSION 2";
    svg.append(verticalLabel);

    stage.append(svg);

    const peak = Math.max(1, ...data.topics.map(topic => topic.count));
    for (const topic of data.topics) {
        const x = cx + topic.x * radius;
        const y = cy - topic.y * radius;
        const fontSize = Math.round(10 + 8 * Math.sqrt(topic.count / peak));
        const button = h("button", {
            type: "button",
            className: "topic-node" + (topic.rank === 1 ? " core" : ""),
            title: `${topic.count} of ${data.scanned} video titles · rank ${topic.rank}. Click to search this subtopic.`,
            "aria-label": `Search ${topic.term}, found in ${topic.count} video titles`
        });

        button.style.left = `${x / width * 100}%`;
        button.style.top = `${y / height * 100}%`;
        button.style.fontSize = `${fontSize}px`;
        button.append(
            document.createTextNode(topic.term),
            h("small", { textContent: topic.count })
        );
        button.addEventListener("click", () => topicSearch(topic.term));
        stage.append(button);
    }

    root.append(
        stage,
        h("div", { className: "topic-map-legend" },
            h("span", {}, h("strong", { textContent: "Centre" }), " · most represented"),
            h("span", {}, h("strong", { textContent: "Periphery" }), " · niche topics"),
            h("span", {}, "Proximity · titles containing related terms")
        )
    );
}

async function loadTopics(term) {
    const search = term.trim();
    topicController?.abort();

    const root = $("topicCloud");
    const status = $("topicStatus");
    root.replaceChildren();

    if (!search) {
        status.textContent = "Search for something to map its subtopics.";
        return;
    }

    const own = new AbortController();
    topicController = own;
    status.textContent = "Mapping related subtopics...";

    try {
        const params = new URLSearchParams({ q: search });
        const response = await fetch("/api/topics?" + params, { signal: own.signal });
        const data = await response.json();

        if (!response.ok) throw new Error(data.detail || "Topic scan failed");
        if (topicController !== own) return;

        status.textContent = `${data.scanned} video titles scanned · ${data.pages} pages · click a topic to refine`;
        renderTopicMap(data);
        topicsForQuery = search;
    } catch (error) {
        if (error.name !== "AbortError" && topicController === own) {
            status.textContent = "Topic map failed: " + error.message;
        }
    } finally {
        if (topicController === own) topicController = null;
    }
}

const TOPIC_SPLITTER_WIDTH = 24;
const MIN_VIDEO_COLUMN_WIDTH = 300;
const TOPIC_DOCK_BREAKPOINT = 700;

function topicDockMaximum() {
    // Keep enough room for both panes and the draggable splitter.
    const available = contentLayout.clientWidth;
    return Math.max(
        TOPIC_DOCK_MIN,
        Math.min(TOPIC_DOCK_MAX, available - MIN_VIDEO_COLUMN_WIDTH - TOPIC_SPLITTER_WIDTH)
    );
}

function updateTopicSplitterBounds() {
    const max = topicDockMaximum();
    topicSplitter.setAttribute("aria-valuemin", String(TOPIC_DOCK_MIN));
    topicSplitter.setAttribute("aria-valuemax", String(max));
    topicSplitter.setAttribute("aria-valuenow", String(Math.round(topicDockWidth)));
}

function setTopicDockWidth(width, persist = false) {
    const max = topicDockMaximum();
    topicDockWidth = Math.round(Math.max(TOPIC_DOCK_MIN, Math.min(max, width)));
    contentLayout.style.setProperty("--topic-dock-width", `${topicDockWidth}px`);
    updateTopicSplitterBounds();

    if (persist) {
        try { localStorage.setItem("topicDockWidth", String(topicDockWidth)); } catch (error) {}
    }

    // Reflow masonry continuously while the divider is being dragged.
    scheduleMasonryRelayout();
}

let masonryRelayoutFrame = 0;
function scheduleMasonryRelayout() {
    if (masonryRelayoutFrame) return;
    masonryRelayoutFrame = requestAnimationFrame(() => {
        masonryRelayoutFrame = 0;
        relayout();
    });
}

let splitterDrag = null;
topicSplitter.addEventListener("pointerdown", event => {
    // At very narrow widths the topic panel is an overlay, not a split pane.
    if (window.innerWidth <= TOPIC_DOCK_BREAKPOINT || topicPanel.hidden || event.button !== 0) return;
    event.preventDefault();
    const splitterBounds = topicSplitter.getBoundingClientRect();
    splitterDrag = {
        pointerId: event.pointerId,
        // Preserve the exact point where the user grabbed the divider.
        grabOffset: event.clientX - splitterBounds.left,
    };
    topicSplitter.classList.add("dragging");
    try { topicSplitter.setPointerCapture(event.pointerId); } catch (error) {}
});

topicSplitter.addEventListener("pointermove", event => {
    if (!splitterDrag || splitterDrag.pointerId !== event.pointerId) return;

    const bounds = contentLayout.getBoundingClientRect();
    const splitterWidth = topicSplitter.getBoundingClientRect().width || TOPIC_SPLITTER_WIDTH;
    const intendedSplitterLeft = event.clientX - splitterDrag.grabOffset;
    const intendedDockWidth = bounds.right - intendedSplitterLeft - splitterWidth;
    setTopicDockWidth(intendedDockWidth);
});

function finishSplitterDrag(event) {
    if (!splitterDrag || (event && splitterDrag.pointerId !== event.pointerId)) return;
    const pointerId = splitterDrag.pointerId;
    splitterDrag = null;
    topicSplitter.classList.remove("dragging");
    try {
        if (topicSplitter.hasPointerCapture(pointerId)) {
            topicSplitter.releasePointerCapture(pointerId);
        }
    } catch (error) {}
    try { localStorage.setItem("topicDockWidth", String(topicDockWidth)); } catch (error) {}
    scheduleMasonryRelayout();
}

topicSplitter.addEventListener("pointerup", finishSplitterDrag);
topicSplitter.addEventListener("pointercancel", finishSplitterDrag);
topicSplitter.addEventListener("lostpointercapture", () => {
    if (splitterDrag) finishSplitterDrag();
});
topicSplitter.addEventListener("dblclick", () => setTopicDockWidth(340, true));

// Keyboard resizing: arrow keys move the divider; Home/End select limits.
topicSplitter.addEventListener("keydown", event => {
    if (topicPanel.hidden) return;
    if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
        event.preventDefault();
        setTopicDockWidth(topicDockWidth + (event.key === "ArrowLeft" ? 20 : -20), true);
    } else if (event.key === "Home") {
        event.preventDefault();
        setTopicDockWidth(TOPIC_DOCK_MIN, true);
    } else if (event.key === "End") {
        event.preventDefault();
        setTopicDockWidth(TOPIC_DOCK_MAX, true);
    }
});

function setTopicPanel(open) {
    if (!open) topicController?.abort();
    topicPanel.hidden = !open;
    contentLayout.classList.toggle("topics-open", open);
    topicToggle.setAttribute("aria-expanded", String(open));
    topicToggle.textContent = open ? "Hide topics" : "Subtopics";

    if (open && query.trim() && topicsForQuery !== query.trim()) {
        loadTopics(query);
    }

    if (open && window.innerWidth > TOPIC_DOCK_BREAKPOINT) {
        // Clamp a previously saved width to the current viewport.
        setTopicDockWidth(topicDockWidth);
    } else {
        updateTopicSplitterBounds();
    }
    // Recompute masonry width after the dock enters or leaves the grid.
    scheduleMasonryRelayout();
}

topicToggle.addEventListener("click", () => setTopicPanel(topicPanel.hidden));
topicClose.addEventListener("click", () => setTopicPanel(false));

// ============================================================
// FILTER CONTROLS
// ============================================================

let refetchTimer = null;

function scheduleRefetch() {
    clearTimeout(refetchTimer);
    refetchTimer = setTimeout(() => load(true), 450);
}

function createDualRange(root, { min, max, minHigh = min, label, onChange }) {
    const fill = h("div", { className: "range-fill" });

    const make = (value, name) => h("input", {
        type: "range", min, max, step: 1, value,
        ariaLabel: `${name} ${label}`,
    });

    const lowInput = make(min, "Minimum");
    const highInput = make(max, "Maximum");
    root.append(h("div", { className: "range-track" }), fill, lowInput, highInput);

    function refresh(active) {
        let lo = +lowInput.value;
        let hi = +highInput.value;

        if (active === lowInput && lo > hi) lo = hi;
        if (active === highInput && hi < lo) hi = lo;

        hi = Math.max(hi, minHigh);
        lo = Math.min(lo, hi);
        lowInput.value = lo;
        highInput.value = hi;

        lowInput.style.zIndex = active === lowInput ? 3 : 2;
        highInput.style.zIndex = active === highInput ? 3 : 2;
        if (lo === hi && lo === min) highInput.style.zIndex = 4;
        if (lo === hi && lo === max) lowInput.style.zIndex = 4;

        fill.style.left = `calc(8px + (100% - 16px) * ${(lo - min) / (max - min)})`;
        fill.style.width = `calc((100% - 16px) * ${(hi - lo) / (max - min)})`;
    }

    const handle = event => {
        refresh(event.target);
        onChange(+lowInput.value, +highInput.value);
    };

    lowInput.addEventListener("input", handle);
    highInput.addEventListener("input", handle);
    refresh(null);

    return {
        get lo() { return +lowInput.value; },
        get hi() { return +highInput.value; },
    };
}

function rangeControl(root, { title, label, loText, hiText, describe, ...options }) {
    const value = h("strong");
    const track = h("div", { className: "dual-range" });

    root.append(
        h("div", { className: "block-title", textContent: title }),
        h("div", { className: "row-head" }, h("span", { textContent: label }), value),
        track,
        h("div", { className: "labels" }, h("span", { textContent: loText }), h("span", { textContent: hiText }))
    );

    const range = createDualRange(track, {
        ...options,
        label,
        onChange: () => { update(); scheduleRefetch(); },
    });

    function update() { value.textContent = describe(range.lo, range.hi); }
    update();
    return range;
}

const lengthRange = rangeControl($("lengthBlock"), {
    title: "Length", label: "Duration",
    loText: "0 min", hiText: `${LENGTH_CEILING}+ min`,
    min: 0, max: LENGTH_CEILING, minHigh: 1,
    describe: (lo, hi) =>
        lo === 0 && hi >= LENGTH_CEILING ? "Any length"
        : lo === 0 ? `Under ${hi} min`
        : hi >= LENGTH_CEILING ? `Over ${lo} min`
        : lo === hi ? `${lo} min`
        : `${lo}–${hi} min`,
});

const yearRange = rangeControl($("yearBlock"), {
    title: "Year", label: "Published",
    loText: YEAR_MIN, hiText: `${YEAR_MAX}+`,
    min: YEAR_MIN, max: YEAR_MAX,
    describe: (lo, hi) =>
        lo === YEAR_MIN && hi === YEAR_MAX ? "Any year"
        : lo === YEAR_MIN ? `Up to ${hi}`
        : hi === YEAR_MAX ? `${lo} onward`
        : lo === hi ? String(lo)
        : `${lo}–${hi}`,
});

const quality = {};

for (const [id, label, stops] of QUALITY) {
    const value = h("strong", { textContent: "Any" });
    const slider = h("input", {
        className: "single", type: "range", id: `${id}Slider`,
        min: 0, max: stops.length - 1, step: 1, value: 0,
    });

    slider.addEventListener("input", () => {
        const stop = stops[slider.value];
        value.textContent = stop ? fmtCount(stop) + "+" : "Any";
        scheduleRefetch();
    });

    quality[id] = () => stops[slider.value];

    $("qualityBlock").append(
        h("div", { className: "stack" },
            h("div", { className: "row-head" }, h("label", { htmlFor: slider.id, textContent: label }), value),
            slider
        )
    );
}

const slopToggle = h("input", { type: "checkbox", id: "slopToggle" });
$("qualityBlock").append(
    h("label", {
        className: "toggle",
        title: "Hides videos whose title or channel name mentions AI generation. It matches keywords only and cannot judge thumbnails.",
    }, slopToggle, h("span", { textContent: "Hide AI-labelled slop" }))
);

for (const toggle of [shortsToggle, videosToggle, slopToggle]) {
    toggle.addEventListener("change", scheduleRefetch);
}

function requestParams() {
    const params = new URLSearchParams({
        q: query,
        limit: batch,
        shorts: +shortsToggle.checked,
        videos: +videosToggle.checked,
        hide_slop: +slopToggle.checked,
    });

    const set = (key, value) => value && params.set(key, value);
    set("min_seconds", lengthRange.lo * 60);
    set("max_seconds", lengthRange.hi < LENGTH_CEILING && lengthRange.hi * 60);
    set("min_year", yearRange.lo > YEAR_MIN && yearRange.lo);
    set("max_year", yearRange.hi < YEAR_MAX && yearRange.hi);

    for (const id in quality) set(`min_${id}`, quality[id]());
    set("continuation", token);
    return params;
}


// ============================================================
// DASHBOARD
// ============================================================

const tiles = {};

for (const [id, label] of TILES) {
    tiles[id] = h("span", { className: "tile-value", textContent: "-" });
    $("tiles").append(
        h("div", { className: "tile" }, tiles[id], h("span", { className: "tile-label", textContent: label }))
    );
}

const bars = Array.from(
    { length: YEAR_MAX - YEAR_MIN + 1 },
    () => h("div", { className: "bar empty" })
);

$("yearChart").append(...bars);
$("chartFrom").textContent = YEAR_MIN;
$("chartTo").textContent = YEAR_MAX;

function renderStats() {
    const matched = videos.length;
    const lookups = totals.ok + totals.failed;
    const pct = (part, whole) => whole ? Math.round(part / whole * 100) + "%" : "-";

    const values = {
        matched,
        scanned: totals.scanned,
        rate: pct(matched, totals.scanned),
        formats: matched ? `${counts.shorts} / ${matched - counts.shorts}` : "-",
        length: pct(counts.known, matched),
        lookups: lookups ? `${totals.ok}/${lookups}` : "-",
        fetch: totals.pages ? `${totals.seconds.toFixed(1)}s · ${totals.pages}p` : "-",
    };

    for (const id in values) tiles[id].textContent = values[id];

    const peak = Math.max(1, ...yearCounts);
    bars.forEach((bar, index) => {
        const count = yearCounts[index];
        bar.className = count ? "bar" : "bar empty";
        bar.style.height = count ? Math.max(6, count / peak * 100) + "%" : "2px";
        bar.title = `${YEAR_MIN + index}: ${count}`;
    });
}


// ============================================================
// GRID: CARDS ARE PLACED ONCE AND RE-PLACED ON RESIZE
// ============================================================

let grid;
const cardCache = new Map();

function measureGrid() {
    const narrow = window.innerWidth <= 600;
    const gap = narrow ? 10 : 16;
    const width = container.clientWidth;
    // Use CSS viewport width, which naturally increases when browser zoom is reduced.
    // Removing the old 1400px cap lets 50% zoom reveal many more masonry columns.
    const minCardWidth = narrow ? 150 : 200;
    const columns = Math.max(1, Math.floor((width + gap) / (minCardWidth + gap)));

    grid = {
        gap,
        cardWidth: (width - gap * (columns - 1)) / columns,
        heights: Array(columns).fill(0),
    };
}

function placeCards(cards) {
    if (!cards.length) return;

    const width = grid.cardWidth + "px";
    cards.forEach(card => card.style.width = width);
    const heights = cards.map(card => card.offsetHeight);

    cards.forEach((card, index) => {
        const column = grid.heights.indexOf(Math.min(...grid.heights));
        const x = column * (grid.cardWidth + grid.gap);
        card.style.transform = `translate(${x}px, ${grid.heights[column]}px)`;
        grid.heights[column] += heights[index] + grid.gap;
    });

    container.style.height = Math.max(0, Math.max(...grid.heights) - grid.gap) + "px";
}

function relayout() {
    measureGrid();
    placeCards([...container.children]);
}

let resizeTimer;
addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
        if (!topicPanel.hidden && window.innerWidth > TOPIC_DOCK_BREAKPOINT) {
            setTopicDockWidth(topicDockWidth);
        } else {
            updateTopicSplitterBounds();
            relayout();
        }
    }, 120);
});

function createCard(video) {
    let card = cardCache.get(video.id);
    if (card) return card;

    const link = { href: video.url, target: "_blank", rel: "noopener noreferrer" };
    const meta = [
        video.channel,
        video.views != null && `${fmtCount(video.views)} views`,
        video.when,
        video.subs != null && `${fmtCount(video.subs)} subs`,
        video.likes != null && `${fmtCount(video.likes)} likes`,
    ].filter(Boolean).join(" · ");

    card = h("article", { className: "video" },
        h("a", { ...link, className: "thumbnail" + (video.isShort ? " short" : "") },
            h("img", { src: video.thumbnail, alt: video.title, loading: "lazy", decoding: "async" }),
            video.seconds != null && h("span", { className: "duration", textContent: fmtDuration(video.seconds) })
        ),
        h("a", { ...link, className: "title", textContent: video.title }),
        h("div", { className: "meta", textContent: meta })
    );

    cardCache.set(video.id, card);
    return card;
}

function mixCards(list) {
    const ratio = +varietySlider.value / 100;
    const shorts = shortsToggle.checked && ratio > 0 ? list.filter(video => video.isShort) : [];
    const regular = videosToggle.checked && ratio < 1 ? list.filter(video => !video.isShort) : [];
    const cards = [];
    let shortIndex = 0;
    let regularIndex = 0;

    while (shortIndex < shorts.length || regularIndex < regular.length) {
        const pickShort = shortIndex < shorts.length && (
            regularIndex >= regular.length || shown.shorts < (shown.total + 1) * ratio
        );

        cards.push(createCard(pickShort ? shorts[shortIndex++] : regular[regularIndex++]));
        shown.total++;
        if (pickShort) shown.shorts++;
    }

    return cards;
}

function appendVideos(list) {
    const cards = mixCards(list);
    container.append(...cards);
    placeCards(cards);
}

let remixFrame = 0;
varietySlider.addEventListener("input", () => {
    $("varietyValue").textContent = varietySlider.value + "%";
    cancelAnimationFrame(remixFrame);

    remixFrame = requestAnimationFrame(() => {
        shown = { total: 0, shorts: 0 };
        measureGrid();
        const cards = mixCards(videos);
        container.replaceChildren(...cards);
        placeCards(cards);
    });
});


// ============================================================
// LOADING AND PAGINATION
// ============================================================

let query = "";
let token = null;
let loading = false;
let exhausted = false;
let empty = 0;
let batch = INITIAL;
let controller = null;

let videos;
let totals;
let counts;
let yearCounts;
let shown;
const seen = new Set();

function resetState() {
    videos = [];
    seen.clear();
    cardCache.clear();

    token = null;
    exhausted = false;
    empty = 0;
    batch = INITIAL;

    totals = { scanned: 0, pages: 0, ok: 0, failed: 0, seconds: 0 };
    counts = { shorts: 0, known: 0 };
    yearCounts = new Array(YEAR_MAX - YEAR_MIN + 1).fill(0);
    shown = { total: 0, shorts: 0 };

    container.replaceChildren();
    container.style.height = "0px";
    measureGrid();
    renderStats();
}

function statusText() {
    if (!shortsToggle.checked && !videosToggle.checked) return "Enable at least one format.";
    if (shown.total) return exhausted ? "No more videos." : "";
    if (exhausted) return "Nothing matches these filters.";
    return empty >= MAX_EMPTY
        ? "Nothing matched yet. Keep searching or loosen the filters."
        : "Nothing matched yet. Searching deeper...";
}

async function load(reset = false) {
    if (reset) {
        controller?.abort();
        resetState();
    } else if (loading || exhausted) {
        return;
    }

    loading = true;
    statusEl.textContent = "Loading...";
    moreBtn.hidden = true;

    const own = controller = new AbortController();
    let ok = false;

    try {
        const response = await fetch("/api/videos?" + requestParams(), { signal: own.signal });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Request failed");

        const fresh = data.videos.filter(video => !seen.has(video.id) && seen.add(video.id));

        for (const video of fresh) {
            videos.push(video);
            counts.shorts += Number(video.isShort);
            counts.known += Number(video.seconds != null);
            if (video.year && video.year >= YEAR_MIN && video.year <= YEAR_MAX) {
                yearCounts[video.year - YEAR_MIN]++;
            }
        }

        const stats = data.stats;
        totals.scanned += stats.scanned;
        totals.pages += stats.pages;
        totals.ok += stats.ok;
        totals.failed += stats.failed;
        totals.seconds += stats.seconds;

        empty = fresh.length ? 0 : empty + 1;
        token = data.continuation;
        exhausted = !token;
        batch = Math.min(batch + BATCH_STEP, BATCH_MAX);

        appendVideos(fresh);
        renderStats();
        statusEl.textContent = statusText();
        ok = true;
    } catch (error) {
        if (error.name !== "AbortError") {
            statusEl.textContent = "Error: " + error.message;
            console.error(error);
        }
    } finally {
        if (controller === own) {
            loading = false;
            controller = null;
        }
    }

    if (ok) {
        moreBtn.hidden = !(empty >= MAX_EMPTY && token);
        observer.unobserve(sentinel);
        observer.observe(sentinel);
    }
}

const observer = new IntersectionObserver(
    entries => {
        if (entries[0].isIntersecting && empty < MAX_EMPTY) load();
    },
    { rootMargin: "700px" }
);

moreBtn.addEventListener("click", () => {
    empty = 0;
    load();
});

$("searchForm").addEventListener("submit", event => {
    event.preventDefault();
    query = $("searchInput").value.trim();
    clearTimeout(refetchTimer);
    load(true);
    topicsForQuery = "";
    if (!topicPanel.hidden) loadTopics(query);
});


// ============================================================
// BACKGROUND COLOR
// ============================================================

function applyBackground(hex) {
    const [r, g, b] = [1, 3, 5].map(index => parseInt(hex.slice(index, index + 2), 16));
    const light = (0.299 * r + 0.587 * g + 0.114 * b) / 255 > 0.55;
    const root = document.documentElement.style;

    root.setProperty("--bg", hex);
    root.setProperty("--fg", light ? "#111" : "#eee");
    $("bgPicker").value = hex;

    try { localStorage.setItem("scrollerBg", hex); } catch (error) {}
}

$("bgPicker").addEventListener("input", event => applyBackground(event.target.value));

try {
    applyBackground(localStorage.getItem("scrollerBg") || "#111111");
} catch (error) {
    applyBackground("#111111");
}


// ============================================================
// START
// ============================================================

load(true);
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def home():
    return (
        HTML
        .replace("__INITIAL__", str(INITIAL_BATCH_SIZE))
        .replace("__INCREMENT__", str(BATCH_INCREMENT))
        .replace("__MAX__", str(MAX_BATCH_SIZE))
    )


# ============================================================
# LAUNCHER
# ============================================================

if __name__ == "__main__":
    url = f"http://{HOST}:{PORT}"
    print(
        f"\nYouTube Scroller | topics: {TOPIC_TAGS or 'all'} | {url} | CTRL+C to stop\n"
    )
    threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")