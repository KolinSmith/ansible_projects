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


for _tool in (get_subreddit_posts, get_post, search_subreddit):
    mcp.tool()(_tool)


if __name__ == "__main__":
    mcp.run()
