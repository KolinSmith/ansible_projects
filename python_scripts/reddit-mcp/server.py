#!/usr/bin/env python3
"""
Reddit MCP server backed by the Arctic Shift public archive.

Reddit now blocks unapproved API clients and anonymous access at the network
edge, so this server no longer talks to Reddit. It reads public posts and
comments from Arctic Shift (https://github.com/ArthurHeitmann/arctic_shift), a
third-party archive that ingests Reddit continuously. No credentials needed.

Read-only. Data is an archive snapshot: scores and comment counts may lag the
live site, and the service has no uptime guarantees.
"""

import collections
import datetime
import html
import os
import re
import threading
import time

import httpx
from fastmcp import FastMCP

BASE_URL = os.environ.get("ARCTIC_SHIFT_BASE", "https://arctic-shift.photon-reddit.com/api")
USER_AGENT = os.environ.get(
    "REDDIT_USER_AGENT",
    "claude-code-reddit-mcp/2.0 (personal read-only client of the Arctic Shift archive)",
)
MAX_LIMIT = 100          # Arctic Shift's per-request cap
SEARCH_MAX_LIMIT = 15    # title searches are expensive on big subreddits; keep them small
MIN_INTERVAL = 0.6       # seconds between requests, be polite to a volunteer service
RETRIES = 3              # for 429, 5xx and network errors only; never for query timeouts
MAX_RATE_LIMIT_WAIT = 30  # seconds; if the reset is longer than this, give up and report it
BUDGET_REQUESTS = 20     # at most this many requests to the archive ...
BUDGET_WINDOW = 60       # ... in any rolling window of this many seconds
TIMEOUT_STRIKES = 2      # consecutive query timeouts before we back off
TIMEOUT_COOLDOWN = 60    # seconds to leave the archive alone after those strikes

mcp = FastMCP("reddit")
_lock = threading.Lock()
_last_request = 0.0
_request_times: collections.deque = collections.deque()
_timeout_strikes = 0
_cooldown_until = 0.0
_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,50}$")
_ID_RE = re.compile(r"^[a-z0-9]{1,12}$")
FOOTER = "\n\n(Source: Arctic Shift archive, not live Reddit. Scores and counts are snapshots.)"

# --- PullPush: full-text search over posts and comments -------------------------------------
# Arctic Shift cannot search the text of big subreddits (it times out), so searching goes through
# PullPush (https://pullpush.io), a second public Reddit archive. Reading a whole thread still goes
# through Arctic Shift (get_post), which is reliable. PullPush is a volunteer service too, so it
# gets its own conservative limits and is never retried.
PP_BASE = os.environ.get("PULLPUSH_BASE", "https://api.pullpush.io/reddit/search")
PP_MAX_LIMIT = 25          # results per search
PP_MIN_INTERVAL = 4.0      # seconds between PullPush requests
PP_BUDGET_REQUESTS = 8     # at most this many PullPush requests ...
PP_BUDGET_WINDOW = 60      # ... in any rolling window of this many seconds
PP_STRIKES = 2             # consecutive timeouts/errors before backing off
PP_COOLDOWN = 120          # seconds to leave PullPush alone after those strikes or a 429
PP_COMMENT_DAYS = 31       # default time window for comment search (PullPush rejects wide ones)
_pp_lock = threading.Lock()
_pp_last = 0.0
_pp_times: collections.deque = collections.deque()
_pp_strikes = 0
_pp_cooldown_until = 0.0
PP_FOOTER = "\n\n(Source: PullPush archive, not live Reddit. Use get_post with a thread ID to read the full thread.)"


def _reserve_slot() -> None:
    """Take one request slot: refuse during a cooldown or over budget, else space it out."""
    global _last_request
    with _lock:
        now = time.monotonic()
        if now < _cooldown_until:
            raise RuntimeError(
                f"The archive timed out {TIMEOUT_STRIKES} times in a row; leaving it alone for "
                f"{int(_cooldown_until - now) + 1}s. Read threads by ID (get_post) or try a smaller search."
            )
        while _request_times and now - _request_times[0] > BUDGET_WINDOW:
            _request_times.popleft()
        if len(_request_times) >= BUDGET_REQUESTS:
            retry_in = int(BUDGET_WINDOW - (now - _request_times[0])) + 1
            raise RuntimeError(
                f"Local request budget reached ({BUDGET_REQUESTS} requests per {BUDGET_WINDOW}s); "
                f"try again in {retry_in}s."
            )
        wait = MIN_INTERVAL - (now - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        _request_times.append(_last_request)


def _note_timeout() -> None:
    """Count a query timeout; after enough in a row, back off from the archive."""
    global _timeout_strikes, _cooldown_until
    with _lock:
        _timeout_strikes += 1
        if _timeout_strikes >= TIMEOUT_STRIKES:
            _cooldown_until = time.monotonic() + TIMEOUT_COOLDOWN
            _timeout_strikes = 0


def _get(path: str, params: dict) -> list:
    """GET an Arctic Shift endpoint, with spacing, a request budget and retry on 429/5xx.

    A "Timeout" answer (HTTP 422) means the archive's own query was too slow. Retrying
    the same expensive query only adds load, so it is never retried.
    """
    global _timeout_strikes
    last_error = "unknown error"
    for attempt in range(RETRIES):
        _reserve_slot()
        try:
            resp = httpx.get(
                f"{BASE_URL}/{path}",
                params=params,
                headers={"User-Agent": USER_AGENT},
                timeout=30,
            )
        except httpx.HTTPError as exc:
            last_error = f"network error: {exc}"
        else:
            try:
                body = resp.json()
            except ValueError:
                body = {}
            error = str(body.get("error") or "")
            if resp.status_code == 200 and body.get("data") is not None:
                with _lock:
                    _timeout_strikes = 0
                return body["data"]
            last_error = error or f"HTTP {resp.status_code}"
            if "timeout" in error.lower():
                _note_timeout()
                raise RuntimeError(
                    "The archive's query timed out (this search is too expensive for it). Not retrying. "
                    "Try a smaller limit or a shorter query, or read a thread by ID with get_post."
                )
            # Retry rate limits and server errors; fail fast on anything else.
            retryable = resp.status_code == 429 or resp.status_code >= 500
            if not retryable:
                break
            if resp.status_code == 429:
                # The archive says to wait until X-RateLimit-Reset (seconds) before retrying.
                try:
                    reset = float(resp.headers.get("X-RateLimit-Reset", ""))
                except ValueError:
                    reset = 0.0
                if reset > MAX_RATE_LIMIT_WAIT:
                    last_error = f"rate limited; resets in {int(reset)}s"
                    break
                time.sleep(max(reset, 1.0) + 1)
                continue
        if attempt < RETRIES - 1:
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Arctic Shift request failed after retries: {last_error}")


def _date(created_utc) -> str:
    try:
        return datetime.datetime.fromtimestamp(int(created_utc), datetime.timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return "?"


def _clean_sub(subreddit: str) -> str:
    name = subreddit.strip().removeprefix("r/")
    if not _NAME_RE.match(name):
        raise ValueError(f"Invalid subreddit name: {subreddit!r}")
    return name


def _post_line(post: dict) -> str:
    return (
        f"[Score: {post.get('score', 0)}] {post.get('title', '(no title)')}\n"
        f"  Author: u/{post.get('author')}  |  Comments: {post.get('num_comments', 0)}  |  "
        f"Date: {_date(post.get('created_utc'))}  |  ID: {post.get('id')}\n"
        f"  URL: {post.get('url') or ('https://www.reddit.com' + str(post.get('permalink', '')))}"
    )


def get_subreddit_posts(subreddit: str, sort: str = "new", limit: int = 25) -> str:
    """
    Fetch posts from a subreddit.

    Args:
        subreddit: Subreddit name without r/ prefix (e.g. 'GrowthStockInvesting')
        sort: 'new' (default) or 'top' (highest score among the 100 newest posts).
            'hot' and 'rising' are not available in the archive and fall back to 'new'.
        limit: Number of posts to return (default: 25, max: 100)
    """
    name = _clean_sub(subreddit)
    limit = max(1, min(limit, MAX_LIMIT))
    fetch = MAX_LIMIT if sort == "top" else limit
    posts = _get("posts/search", {"subreddit": name, "limit": fetch, "sort": "desc"})
    note = ""
    if sort == "top":
        posts = sorted(posts, key=lambda p: p.get("score", 0), reverse=True)
    elif sort != "new":
        note = f"(sort '{sort}' is not available in the archive; showing newest posts)\n\n"
    posts = posts[:limit]
    if not posts:
        return "No posts found." + FOOTER
    return note + "\n\n".join(_post_line(p) for p in posts) + FOOTER


def get_post(post_id: str, comment_limit: int = 20) -> str:
    """
    Fetch a Reddit post and its top comments by post ID.

    Args:
        post_id: Reddit post ID (e.g. '1abc123' - the part after /comments/)
        comment_limit: Max top-level comments to return (default: 20)
    """
    pid = post_id.strip().removeprefix("t3_")
    if not _ID_RE.match(pid):
        raise ValueError(f"Invalid post ID: {post_id!r}")
    posts = _get("posts/ids", {"ids": pid})
    if not posts:
        return f"Post {pid} not found in the archive (it may be too new or removed)." + FOOTER
    post = posts[0]
    body = (post.get("selftext") or "").strip() or "[link post]"
    result = (
        f"Title: {post.get('title')}\n"
        f"Author: u/{post.get('author')}  |  Score: {post.get('score', 0)}  |  "
        f"Comments: {post.get('num_comments', 0)}  |  Date: {_date(post.get('created_utc'))}\n"
        f"Subreddit: r/{post.get('subreddit')}\n\n"
        f"{body}\n\n"
        f"--- Top Comments ---"
    )
    comments = _get("comments/search", {"link_id": f"t3_{pid}", "limit": MAX_LIMIT})
    top_level = [c for c in comments if c.get("parent_id") == f"t3_{pid}"]
    top_level.sort(key=lambda c: c.get("score", 0), reverse=True)
    for comment in top_level[: max(0, comment_limit)]:
        result += f"\n\n[{comment.get('score', 0)}] u/{comment.get('author')}:\n{(comment.get('body') or '')[:800]}"
    if not top_level:
        result += "\n\n(no comments found in the archive)"
    return result + FOOTER


def search_subreddit(subreddit: str, query: str, limit: int = 15) -> str:
    """
    Search post titles within a subreddit (keyword match; the archive's full-text search is
    unreliable). Supports "exact phrase", Word1 OR Word2, and -ExcludedWord.

    Args:
        subreddit: Subreddit name without r/ prefix
        query: Search query string
        limit: Max results to return (default: 15)
    """
    name = _clean_sub(subreddit)
    limit = max(1, min(limit, SEARCH_MAX_LIMIT))
    # The archive's full-text 'query' parameter times out; 'title' keyword search (scoped by
    # subreddit) is fast, so searches match post titles only.
    posts = _get("posts/search", {"subreddit": name, "title": query, "limit": limit, "sort": "desc"})
    if not posts:
        return "No results found." + FOOTER
    return "\n\n".join(_post_line(p) for p in posts) + FOOTER


def _pp_reserve_slot() -> None:
    """Take one PullPush request slot: refuse during a cooldown or over budget, else space it out."""
    global _pp_last
    with _pp_lock:
        now = time.monotonic()
        if now < _pp_cooldown_until:
            raise RuntimeError(
                f"PullPush is being left alone for {int(_pp_cooldown_until - now) + 1}s after errors "
                "or a rate limit. Try again then, or read a thread by ID with get_post."
            )
        while _pp_times and now - _pp_times[0] > PP_BUDGET_WINDOW:
            _pp_times.popleft()
        if len(_pp_times) >= PP_BUDGET_REQUESTS:
            retry_in = int(PP_BUDGET_WINDOW - (now - _pp_times[0])) + 1
            raise RuntimeError(
                f"Local PullPush budget reached ({PP_BUDGET_REQUESTS} requests per {PP_BUDGET_WINDOW}s); "
                f"try again in {retry_in}s."
            )
        wait = PP_MIN_INTERVAL - (now - _pp_last)
        if wait > 0:
            time.sleep(wait)
        _pp_last = time.monotonic()
        _pp_times.append(_pp_last)


def _pp_failure(cooldown: bool) -> None:
    """Count a PullPush failure; a 429 or enough failures in a row start a cooldown."""
    global _pp_strikes, _pp_cooldown_until
    with _pp_lock:
        _pp_strikes += 1
        if cooldown or _pp_strikes >= PP_STRIKES:
            _pp_cooldown_until = time.monotonic() + PP_COOLDOWN
            _pp_strikes = 0


def _pp_get(kind: str, params: dict) -> list:
    """One PullPush request ('submission' or 'comment'). Never retried."""
    global _pp_strikes
    _pp_reserve_slot()
    try:
        resp = httpx.get(
            f"{PP_BASE}/{kind}/",
            params=params,
            headers={"User-Agent": USER_AGENT},
            timeout=40,
        )
    except httpx.HTTPError as exc:
        _pp_failure(cooldown=False)
        raise RuntimeError(f"PullPush request failed ({type(exc).__name__}). Not retrying.") from exc
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code == 200 and isinstance(body.get("data"), list):
        with _pp_lock:
            _pp_strikes = 0
        return body["data"]
    error = str(body.get("error") or "")
    if resp.status_code == 429:
        _pp_failure(cooldown=True)
        raise RuntimeError("PullPush rate limited us. Leaving it alone for a couple of minutes.")
    if resp.status_code == 400 and "too complex" in error.lower():
        # A query problem, not an outage, so it does not count as a failure.
        raise RuntimeError(
            "PullPush says the query is too complex. Narrow it: use a smaller date range with "
            "after/before (about a month for comments), name a subreddit, or use a more specific phrase."
        )
    _pp_failure(cooldown=False)
    raise RuntimeError(f"PullPush returned HTTP {resp.status_code}: {error or 'no detail'}. Not retrying.")


def _to_epoch(value: str, name: str) -> int:
    try:
        day = datetime.datetime.strptime(value.strip(), "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"{name} must be a date like 2026-10-31, got {value!r}") from exc
    return int(day.replace(tzinfo=datetime.timezone.utc).timestamp())


def _clip(text: str, n: int) -> str:
    text = html.unescape(text or "").replace("\r", " ").replace("\n", " ").strip()
    return text if len(text) <= n else text[: n - 1] + "..."


def _context(text: str, query: str, n: int = 260) -> str:
    """The part of `text` around the first search word, so a result shows why it matched."""
    text = html.unescape(text or "").replace("\r", " ").replace("\n", " ").strip()
    terms = [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', query)]
    low = text.lower()
    hits = [low.find(t.lower()) for t in terms if len(t) >= 3 and low.find(t.lower()) >= 0]
    if not hits:
        return text if len(text) <= n else text[: n - 3] + "..."
    start = max(0, min(hits) - 80)
    chunk = text[start : start + n]
    return ("..." if start else "") + chunk + ("..." if start + n < len(text) else "")


def search_reddit(
    query: str,
    subreddit: str = "",
    kind: str = "posts",
    sort: str = "score",
    after: str = "",
    before: str = "",
    limit: int = 10,
) -> str:
    """
    Full-text search over Reddit posts or comments (PullPush archive). Works on big
    subreddits where search_subreddit times out, but it is a different archive, so results
    can lag or miss recent items. Then read a full thread with get_post(thread ID).

    Args:
        query: Words to find (matches title and text for posts, body for comments). Words
            match anywhere, so put an exact phrase in double quotes, e.g. '"jack road"', and
            prefer specific names over common words.
        subreddit: Optional subreddit name without r/ prefix
        kind: 'posts' (default) or 'comments'
        sort: 'score' (best first, default) or 'new'
        after: Optional start date, YYYY-MM-DD
        before: Optional end date, YYYY-MM-DD
        limit: Results to return (default 10, max 25). Comment searches default to the last
            31 days unless you give after/before, because PullPush refuses wide comment searches.
    """
    query = query.strip()
    if not query or len(query) > 200:
        raise ValueError("query must be 1 to 200 characters")
    if kind not in ("posts", "comments"):
        raise ValueError("kind must be 'posts' or 'comments'")
    if sort not in ("score", "new"):
        raise ValueError("sort must be 'score' or 'new'")
    limit = max(1, min(limit, PP_MAX_LIMIT))
    params: dict = {
        "q": query,
        "size": limit,
        "sort": "desc",
        "sort_type": "score" if sort == "score" else "created_utc",
    }
    if subreddit.strip():
        params["subreddit"] = _clean_sub(subreddit)
    if after.strip():
        params["after"] = _to_epoch(after, "after")
    if before.strip():
        params["before"] = _to_epoch(before, "before")
    if kind == "comments" and "after" not in params:
        params["after"] = int(time.time()) - PP_COMMENT_DAYS * 86400
    rows = _pp_get("submission" if kind == "posts" else "comment", params)
    lines = []
    for row in rows:
        when = _date(row.get("created_utc"))
        sub = row.get("subreddit") or "?"
        if kind == "posts":
            snippet = _context(row.get("selftext", ""), query)
            if snippet in ("[removed]", "[deleted]"):
                snippet = ""
            lines.append(
                f"[Score: {row.get('score', 0)}] {_clip(row.get('title', '(no title)'), 140)}\n"
                f"  r/{sub}  |  Comments: {row.get('num_comments', 0)}  |  Date: {when}  |  ID: {row.get('id')}"
                + (f"\n  {snippet}" if snippet else "")
            )
        else:
            body = _context(row.get("body", ""), query, 400)
            if body in ("[removed]", "[deleted]", ""):
                continue
            thread = str(row.get("link_id") or "").removeprefix("t3_")
            lines.append(f"[Score: {row.get('score', 0)}] r/{sub}  |  Date: {when}  |  Thread ID: {thread}\n  {body}")
    if not lines:
        return "No results found." + PP_FOOTER
    return "\n\n".join(lines) + PP_FOOTER


for _tool in (get_subreddit_posts, get_post, search_subreddit, search_reddit):
    mcp.tool()(_tool)


if __name__ == "__main__":
    mcp.run()
