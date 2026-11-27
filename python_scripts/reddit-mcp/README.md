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
| `search_subreddit` | Keyword search over post titles within a subreddit |

## Limits

- It is an archive snapshot: scores and comment counts can lag the live site.
- The service is volunteer-run with no uptime guarantees. Requests are spaced and retried on 429 and 5xx (at most 3 tries); if it is down, the tools raise an error.
- A "Timeout. Maybe slow down a bit" answer (HTTP 422) is the archive's own query being too slow, not rate limiting. It is **never retried** (retrying only adds load), and after 2 in a row the server leaves the archive alone for 60 s.
- Local budget: at most 20 requests to the archive in any 60 s window, and `search_subreddit` is capped at 15 results. Title searches on very large subreddits (r/selfhosted, r/homelab) time out often; reading threads by ID with `get_post` is reliable.
- Search covers titles only (the archive's full-text `query` parameter times out).
- **Usage rules (the maintainer's guidance for this free service):** a couple of requests per second at most (the server spaces calls 0.6s apart), wait for `X-RateLimit-Reset` after a 429 (the server does), and never bulk-scrape through the API. For large jobs use the project's monthly dumps instead. Keep each run to a handful of calls (list posts, read one or two posts).

## Primary use case

Monitoring `r/GrowthStockInvesting` for wpr101's (u/GrowthInvestingWPR) latest portfolio commentary.
