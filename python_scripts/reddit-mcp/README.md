# Reddit MCP Server

Read-only Reddit MCP server for Claude Code, backed by the [Arctic Shift](https://github.com/ArthurHeitmann/arctic_shift) public archive.

Reddit now blocks unapproved API clients and anonymous access at the network edge (HTTP 403, "blocked by network security"), so this server no longer talks to Reddit and needs **no credentials or client ID**. It reads public posts and comments from Arctic Shift, a third-party archive that ingests Reddit continuously (new posts appear within minutes to hours).

## Setup

```bash
pip3 install -r requirements.txt
claude mcp add --scope user reddit-read -- python3 /path/to/python_scripts/reddit-mcp/server.py
```

Optional environment variables (`~/.claude/settings.json`, under `env`):

- `REDDIT_USER_AGENT`: override the User-Agent sent to the archive.
- `ARCTIC_SHIFT_BASE`: override the API base URL (default `https://arctic-shift.photon-reddit.com/api`).

The old `REDDIT_CLIENT_ID` setting is no longer used and can be removed.

## Tools

| Tool | Description |
|---|---|
| `get_subreddit_posts` | Newest posts in a subreddit (`sort="top"` = highest score among the 100 newest; `hot`/`rising` fall back to new) |
| `get_post` | A post (full text) and its top-level comments by ID |
| `search_subreddit` | Keyword search over post titles within a subreddit (Arctic Shift). Times out on very active subreddits |
| `search_reddit` | Full-text search over posts or comments (PullPush). Works on big subreddits; see "Searching with PullPush" |

## Searching with PullPush

`search_subreddit` cannot search big subreddits (the Arctic Shift archive's title search times out on them, which its docs say to expect). `search_reddit` searches a second public archive, [PullPush](https://pullpush.io), instead. The usual flow is: search with `search_reddit`, then read the full thread with `get_post(ID)`, which stays on Arctic Shift.

- `kind="posts"` (default) searches title and text. `kind="comments"` searches comment bodies, and defaults to the last 31 days because PullPush refuses wide comment searches ("query too complex"). Pass `after`/`before` (YYYY-MM-DD) to look elsewhere, a month or so at a time.
- Words match anywhere, so put exact phrases in double quotes (`"jack road"`) and prefer specific names. Each result shows the part of the text around the match, plus the thread ID.
- Limits, kept conservative because it is a volunteer service: at least 4 s between requests, at most 8 requests per 60 s, 25 results per search. It is never retried. A 429, or 2 failures in a row, makes the server leave PullPush alone for 2 minutes. These numbers are cautious guesses; PullPush's own limits were not verified.
- Data lags live Reddit (the newest r/JapanTravel post seen was from mid-October 2026) and some items are missing.
- `PULLPUSH_BASE` overrides the API base URL.

## Limits

- It is an archive snapshot: scores and comment counts can lag the live site.
- The service is volunteer-run with no uptime guarantees. Requests are spaced and retried on 429 and 5xx (at most 3 tries); if it is down, the tools raise an error.
- A "Timeout. Maybe slow down a bit" answer (HTTP 422) is the archive's own query being too slow, not rate limiting. It is **never retried** (retrying only adds load), and after 2 in a row the server leaves the archive alone for 60 s.
- Local budget: at most 20 requests to the archive in any 60 s window, and `search_subreddit` is capped at 15 results. Title searches on very large subreddits (r/selfhosted, r/homelab) time out often; reading threads by ID with `get_post` is reliable.
- Search covers titles only (the archive's full-text `query` parameter times out).
- **Usage rules (the maintainer's guidance for this free service):** a couple of requests per second at most (the server spaces calls 0.6s apart), wait for `X-RateLimit-Reset` after a 429 (the server does), and never bulk-scrape through the API. For large jobs use the project's monthly dumps instead. Keep each run to a handful of calls (list posts, read one or two posts).

## Primary use case

Monitoring `r/GrowthStockInvesting` for wpr101's (u/GrowthInvestingWPR) latest portfolio commentary.
