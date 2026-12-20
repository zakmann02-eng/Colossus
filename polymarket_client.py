"""
Polymarket API client — market data + trade execution.
Uses polymarket-us SDK for authenticated trading on Polymarket.US.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import aiohttp

logger = logging.getLogger(__name__)

GAMMA_API = "https://gamma-api.polymarket.com"

# Per-scan block counters — reset before each scan, logged at end
_block_counts: dict[str, int] = {}

def _block(reason: str) -> None:
    _block_counts[reason] = _block_counts.get(reason, 0) + 1
CLOB_API  = "https://clob.polymarket.com"

_BLOCKED = {
    # Non-sports / politics
    "politics", "election", "president", "congress", "senate",
    "trump", "harris", "biden", "democrat", "republican",
    "war", "conflict", "invasion", "missile", "nato",
    "fed rate", "interest rate", "inflation", "gdp",
    "oscar", "grammy", "emmy", "celebrity", "reality tv",
    # Esports — not tradeable on Polymarket.US CLOB
    "counter-strike", "cs2", "csgo", "dota", "league of legends", "valorant",
    "esport", "e-sport", "overwatch", "fortnite", "pubg", "apex legends",
    "map 1", "map 2", "map 3", "map 4", "map 5",
    # Spread / handicap / prop markets — CLOB rejects these
    # Note: "(-" and "(+" removed — too broad, catches legitimate market title formats.
    # Use explicit spread phrases instead.
    "spread:", "point spread", "handicap", "cover the spread", "ats ",
    "pts handicap", "run line", "puck line",
    # Game segments — only trade full-game markets
    "first half", "second half", "1st half", "2nd half", "halftime", "half time",
    "first quarter", "second quarter", "third quarter", "fourth quarter",
    "1st quarter", "2nd quarter", "3rd quarter", "4th quarter",
    "first period", "second period", "third period",
    # Player props — individual stat lines, not game outcomes
    "rushing yards", "passing yards", "receiving yards",
    "total yards", "passing tds", "receiving tds", "rushing tds",
    "total tackles", "sacks ", "interceptions",
    "total rebounds", "total assists",
    "strikeouts", "home runs", "hits and runs",
    "anytime scorer", "first scorer", "last scorer",
    "to score 2+", "to score 3+", "to record",
    "to throw for", "to rush for",
    # Over/under totals — block decimal line markets (e.g. "Under 2.5", "Over 1.5 goals", "O/U 3.5")
    "over 0.", "over 1.", "over 2.", "over 3.", "over 4.", "over 5.",
    "under 0.", "under 1.", "under 2.", "under 3.", "under 4.", "under 5.",
    "o/u", " ou ", "total goals", "total runs", "total sets", "total games",
    # Season-long / championship futures — trade individual games only.
    # Block the championship name directly: year insertions ("2026 World Series")
    # defeat phrase-matching, so block the core noun. Safe until each series starts.
    "world series",
    "super bowl",
    "stanley cup",
    "nba finals",
    "cfp championship", "national championship game",
    "win the national championship",
    "al pennant", "nl pennant",
    "alcs", "nlcs", "alds", "nlds",
    # League champion futures ("National League Champion", "American League Champion")
    "national league champion", "american league champion",
    "league champion",
    "nfc championship", "afc championship",
    "make the playoffs", "reach the playoffs", "win the division",
    "regular season wins", "season wins",
    "to win the al", "to win the nl",
    "to win the nfc", "to win the afc",
    "to win the nba", "to win the nhl",
    "to win the cfp",
    # Award / multi-outcome markets — no binary YES/NO CLOB pricing
    "mvp", "most valuable", "award", "golden boot", "ballon d'or",
    # Exact score markets — specific scoreline props, not binary outcomes
    "exact score", "correct score", "scoreline",
    # Crypto / financial markets
    "bitcoin", "ethereum", "btc", "eth", "crypto", "stock", "nasdaq",
    "s&p", "fed funds", "treasury",
}

# At least one sport keyword OR one weather keyword must appear for a market to be tradeable.
# Blocks geopolitical, tech, entertainment, and other non-target markets.
_SPORT_REQUIRED = {
    # Strong match/contest signals
    "vs", "v.", " vs.", "match", "fight", "bout",
    "tournament", "championship", "playoff", "series",
    # Sports by name
    "soccer", "football", "nfl", "nba", "nhl", "mlb",
    "ncaa", "cfb", "ncaaf", "college football",
    "sec ", "big ten", "big 12", "acc ", "pac-12", "pac 12",
    # CFB team nicknames (already in)
    "hawkeyes", "buckeyes", "crimson tide", "longhorns", "bulldogs",
    "sooners", "wolverines", "fighting irish", "seminoles", "tar heels",
    # CFB school names — appear in Polymarket market titles
    "alabama", "georgia", "ohio state", "michigan", "clemson",
    "notre dame", "penn state", "florida", "lsu", "auburn",
    "oklahoma", "oregon", "washington", "usc trojans", "ucla",
    "texas a&m", "tennessee", "miami hurricanes", "north carolina",
    "virginia tech", "iowa", "nebraska",
    "boise state", "utah utes", "colorado buffaloes", "arkansas",
    "ole miss", "mississippi state", "kentucky wildcats",
    "northwestern", "purdue", "indiana hoosiers", "illinois fighting",
    "wisconsin badgers", "minnesota gophers", "rutgers",
    "air force", "army black", "navy midshipmen",
    "appalachian state", "byu cougars", "tulane green",
    "ufc", "mma", "boxing", "wrestling",
    "tennis", "golf", "f1", "formula 1", "indycar",
    "rugby", "cricket", "hockey", "baseball", "basketball",
    "afl", "aussie rules",
    # Competitions / leagues
    "world cup", "champions league", "europa league", "premier league",
    "la liga", "serie a", "bundesliga", "ligue 1", "mls",
    "copa america", "grand slam", "wimbledon", "french open", "australian open",
    "grand prix", "open championship",
    "gold cup", "nations league",
    # Sport-specific outcome terms
    "goal", "inning", "knockout", "ko", "tko", "submission", "decision",
}

# Weather / temperature market keywords — daily high/low temp, forecasts, etc.
_WEATHER_REQUIRED = {
    "temperature", "temp ", "°f", "°c",
    "daily high", "daily low", "high temp", "low temp",
    "tc-temp", "weather", "rainfall", "precipitation",
    "heat index", "wind speed", "snowfall", "humidity",
    "forecast", "degrees",
}


class PolymarketClient:
    def __init__(self, session, key_id: str, secret_key: str) -> None:
        self._s          = session
        self._session    = session
        self._key_id     = key_id.strip()
        self._secret_key = secret_key.strip()
        self._us_client  = self._init_us_client()
        self._market_cache: dict = {}
        self._slug_map: dict[str, str] = {}
        self._upcoming_offset: int = self._load_offset_cache()
        logger.info("PolymarketClient ready — key_id %s…", self._key_id[:8])

    def _init_us_client(self):
        try:
            from polymarket_us import PolymarketUS
            client = PolymarketUS(
                key_id=self._key_id,
                secret_key=self._secret_key,
            )
            logger.info("Polymarket.US client initialised — key_id %s…", self._key_id[:8])
            return client
        except Exception as exc:
            logger.error("Failed to init Polymarket.US client: %s", exc)
            return None

    _OFFSET_CACHE_FILE = "upcoming_offset.json"

    def _load_offset_cache(self) -> int:
        try:
            import json, pathlib, time as _time
            p = pathlib.Path(self._OFFSET_CACHE_FILE)
            if p.exists():
                data = json.loads(p.read_text())
                val = data.get("upcoming_offset", 0)
                saved_date = data.get("saved_date", "")
                if saved_date:
                    now_ts = _time.time()
                    try:
                        import calendar
                        saved_ts = calendar.timegm(_time.strptime(saved_date, "%Y-%m-%d"))
                        age_days = (now_ts - saved_ts) / 86400
                        if age_days > 3:
                            logger.info("Offset cache too old (%.0fd, saved %s) — resetting for full scan",
                                        age_days, saved_date)
                            return 0
                    except Exception:
                        return 0
                logger.info("Loaded cached upcoming_offset=%d (saved %s)", val, saved_date)
                return int(val)
        except Exception:
            pass
        return 0

    def _save_offset_cache(self, offset: int) -> None:
        try:
            import json, pathlib, time as _time
            today = _time.strftime("%Y-%m-%d", _time.gmtime())
            pathlib.Path(self._OFFSET_CACHE_FILE).write_text(
                json.dumps({"upcoming_offset": offset, "saved_date": today})
            )
        except Exception:
            pass


    async def _get(self, url, params=None):
        try:
            async with self._s.get(url, params=params, timeout=aiohttp.ClientTimeout(total=15)) as r:
                r.raise_for_status()
                return await r.json()
        except Exception as exc:
            logger.debug("GET %s failed: %s", url, exc)
            return None

    # ---------------------------------------------------------------- #
    # Market scanning — Polymarket.US SDK only (no Gamma/COM fallback) #
    # ---------------------------------------------------------------- #

    async def get_sports_markets(self, limit=200):
        allowed, total = await self._get_us_sdk_markets(limit)
        logger.info("Polymarket.US SDK: %d markets scanned, %d allowed", total, len(allowed))

        def _merge(new_markets: list[dict]) -> None:
            seen = {m.get("id") or m.get("conditionId") or m.get("slug") for m in allowed}
            added = [m for m in new_markets
                     if (m.get("id") or m.get("conditionId") or m.get("slug")) not in seen]
            if added:
                logger.info("Supplemental scan added %d new market(s)", len(added))
                allowed.extend(added)

        # Supplemental live-game scan: no active=True filter, tight today-only date window.
        # Surfaces in-progress games that flip to active=False once underway.
        live_markets = await self._get_live_game_markets()
        if live_markets:
            _merge(live_markets)

        # Third path: /v1/markets endpoint (different from /v1/events, may surface markets
        # not visible through the events API).
        try:
            direct_markets, direct_total = await self._get_us_markets_direct()
            if direct_total > 0:
                _merge(direct_markets)
        except Exception as _exc:
            logger.debug("Markets-direct scan error: %s", _exc)

        return allowed

    async def _get_live_game_markets(self) -> list[dict]:
        """Scan today's events WITHOUT active=True to capture live in-progress games."""
        if not self._us_client:
            return []
        loop = asyncio.get_event_loop()
        today_str    = time.strftime("%Y-%m-%d", time.gmtime())
        # 7-day window: catches tonight's games (UTC end dates vary) and this week's schedule
        week_str     = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 7 * 86400))

        _KEEP = (
            "id", "conditionId", "question", "title",
            "slug", "marketSlug", "eventSlug",
            "active", "closed", "eventState",
            "gameStartTime", "startTime", "startDate",
            "resolutionTime", "closeTime", "closedTime", "endDate",
            "volume", "volumeNum", "volume24hr", "volume24Hour", "daysAgo",
            "teams", "sportradarGameId", "sportradarEventId",
            "category", "tags",
            "outcomes", "outcomePrices", "marketSides", "clobTokenIds", "tokens",
        )

        def _extract(data):
            return (
                data if isinstance(data, list)
                else (data or {}).get("data") or (data or {}).get("events") or []
            ) if data else []

        allowed: list[dict] = []
        total = 0
        # Snapshot _block_counts before this scan to compute supplemental-only delta
        _pre_scan_counts = dict(_block_counts)

        try:
            for offset in range(0, 5000, 200):
                data = await loop.run_in_executor(
                    None,
                    lambda o=offset: self._us_client.events.list({
                        "limit": 200,
                        "end_date_min": today_str,
                        "end_date_max": week_str,
                        "offset": o,
                    }),
                )
                events = _extract(data)
                if not events:
                    break
                diag_sample: list[str] = []  # log first few events for diagnosis
                for event in events:
                    event_slug = event.get("slug") or event.get("eventSlug") or ""
                    if total < 5:  # log first 5 raw events to diagnose filtering
                        diag_sample.append(
                            f"slug={event_slug[:30]} active={event.get('active')} "
                            f"endDate={event.get('endDate','?')[:10]} "
                            f"title={str(event.get('title') or event.get('question') or '')[:40]}"
                        )
                    sub = event.get("markets") or []
                    items = sub if sub else [event]
                    for m in items:
                        row: dict = {}
                        for k in _KEEP:
                            v = m.get(k)
                            if v is None:
                                v = event.get(k)
                            if v is not None:
                                row[k] = v
                        # API already filtered end_date_min=today, so trust the date filter.
                        # Forcing active=True avoids false inactive-closed blocks for in-progress games.
                        row["active"]         = True
                        row["closed"]         = False
                        row["slug"]           = m.get("slug") or event_slug
                        row["eventSlug"]      = event_slug
                        row["question"]       = m.get("question") or m.get("title") or event.get("title") or ""
                        row["volume24hr"]     = event.get("volume24hr") or m.get("volume24hr") or 0
                        # Populate endDate so _is_allowed's past-date check has a value
                        end_date = (event.get("endDate") or m.get("endDate") or "")
                        if end_date:
                            row["endDate"] = end_date
                        row["resolutionTime"] = (
                            m.get("resolutionTime") or m.get("closeTime") or m.get("closedTime") or
                            event.get("resolutionTime") or end_date or ""
                        )
                        row["eventState"]     = event.get("eventState") or ""
                        total += 1
                        before = len(allowed)
                        if self._is_allowed(row):
                            allowed.append(row)
                        elif total <= 10:
                            # Log why the first 10 markets were blocked
                            q = row.get("question", "")[:60]
                            reason = next(
                                (f"kw:{kw}" for kw in _BLOCKED if kw in (q + " " + row.get("slug", "")).lower()),
                                "non-sport-weather" if not any(kw in (q + " " + str(row.get("category",""))).lower() for kw in _SPORT_REQUIRED) else "other"
                            )
                            logger.info("LIVE-SKIP[%d]: %s | reason≈%s active=%s endDate=%s",
                                        total, q[:50], reason,
                                        event.get("active"), (end_date or "?")[:10])
                if offset == 0 and diag_sample:
                    for s in diag_sample:
                        logger.info("LIVE-SCAN-DIAG: %s", s)
                    # Extra: log full date fields of first event for API filter diagnostics
                    if events:
                        e0 = events[0]
                        logger.info("LIVE-DATE-FIELDS[0]: endDate=%s resolutionTime=%s gameStartTime=%s startDate=%s closeTime=%s",
                                    (e0.get("endDate") or "?")[:20],
                                    (e0.get("resolutionTime") or "?")[:20],
                                    (e0.get("gameStartTime") or "?")[:20],
                                    (e0.get("startDate") or "?")[:20],
                                    (e0.get("closeTime") or "?")[:20])
                if len(events) < 200:
                    break
        except Exception as exc:
            logger.warning("Live-game scan error: %s", exc)
        if total:
            logger.info("Live-game scan: %d scanned, %d allowed (today=%s to %s)", total, len(allowed), today_str, week_str)
            # Compute delta: what this supplemental scan blocked (not the main scan)
            supp_blocks = {k: _block_counts.get(k, 0) - _pre_scan_counts.get(k, 0)
                           for k in _block_counts if _block_counts.get(k, 0) > _pre_scan_counts.get(k, 0)}
            logger.info("Live-scan block delta: %s",
                        " | ".join(f"{k}={v}" for k, v in sorted(supp_blocks.items(), key=lambda x: -x[1])[:10])
                        if supp_blocks else "none")
        return allowed

    async def _get_us_markets_direct(self) -> tuple[list[dict], int]:
        """Scan /v1/markets for live/near-term game markets that may not appear in /v1/events."""
        today_str = time.strftime("%Y-%m-%d", time.gmtime())
        week_str  = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 7 * 86400))

        allowed: list[dict] = []
        total = 0
        prev_allowed = 0
        _first_page = True

        for offset in range(0, 10000, 200):
            data = await self._get(
                "https://gateway.polymarket.us/v1/markets",
                params={
                    "limit": 200,
                    "active": "true",
                    "end_date_min": today_str,
                    "end_date_max": week_str,
                    "offset": offset,
                },
            )
            if data is None:
                logger.info("Markets endpoint: no response at offset=%d — endpoint may not exist or no markets", offset)
                break

            items = (
                data if isinstance(data, list)
                else (data or {}).get("data") or (data or {}).get("markets") or []
            )

            if _first_page:
                _first_page = False
                # Log raw structure on first page to diagnose field names
                logger.info("Markets endpoint response type=%s, items=%d, keys=%s",
                            type(data).__name__, len(items),
                            list(data.keys()) if isinstance(data, dict) else "list")
                if items:
                    sample = items[0]
                    logger.info("Markets endpoint sample item keys: %s", list(sample.keys())[:20])
                    logger.info("Markets endpoint sample: q=%s endDate=%s resTime=%s active=%s slug=%s",
                                (sample.get("question") or sample.get("title") or "")[:60],
                                sample.get("endDate", ""), sample.get("resolutionTime", ""),
                                sample.get("active"), sample.get("slug") or sample.get("marketSlug"))

            if not items:
                logger.info("Markets endpoint: 0 items at offset=%d — done", offset)
                break

            for m in items:
                total += 1
                row: dict = {}
                for k in (
                    "id", "conditionId", "question", "title", "slug", "marketSlug",
                    "eventSlug", "active", "closed", "eventState",
                    "gameStartTime", "startTime", "startDate",
                    "resolutionTime", "closeTime", "endDate",
                    "volume", "volume24hr", "volume24Hour", "daysAgo",
                    "outcomePrices", "marketSides", "clobTokenIds", "tokens",
                    "outcomes", "category", "tags",
                ):
                    v = m.get(k)
                    if v is not None:
                        row[k] = v
                row["question"]   = m.get("question") or m.get("title") or ""
                row["slug"]       = m.get("slug") or m.get("marketSlug") or ""
                row["eventSlug"]  = m.get("eventSlug") or row["slug"]
                row["active"]     = m.get("active", True)
                row["closed"]     = m.get("closed", False)
                row["resolutionTime"] = (
                    m.get("resolutionTime") or m.get("closeTime") or
                    m.get("endDate") or ""
                )
                if self._is_allowed(row):
                    allowed.append(row)

            new_this_page = len(allowed) - prev_allowed
            logger.info("Markets scan offset=%d: %d scanned, %d allowed (%d new)",
                        offset, total, len(allowed), new_this_page)
            prev_allowed = len(allowed)

            if len(items) < 200:
                break

        if total == 0:
            logger.info("Markets endpoint returned 0 items total — live game markets not found via this path")
        else:
            logger.info("Markets endpoint total: %d scanned, %d allowed", total, len(allowed))
            for m in allowed[:5]:
                logger.info("  MARKET-ALLOWED: q=%s endDate=%s slug=%s",
                            m.get("question", "")[:60], m.get("resolutionTime", "")[:10], m.get("slug", "")[:40])

        return allowed, total

    async def _get_us_sdk_markets(self, limit=200) -> tuple[list[dict], int]:
        """Stream-filter markets page by page.

        Returns (allowed_markets, total_scanned).
        Only allowed markets are kept in memory — rejected markets are never
        accumulated, avoiding the ~100 MB spike from holding all 48k dicts.
        """
        if not self._us_client:
            return [], 0
        loop = asyncio.get_event_loop()

        # Only the fields downstream code actually reads.
        _KEEP = (
            "id", "conditionId",
            "question", "title",
            "slug", "marketSlug", "eventSlug",
            "active", "closed",
            "eventState",
            "gameStartTime", "startTime", "startDate",
            "resolutionTime", "closeTime", "closedTime", "endDate",
            "volume", "volumeNum", "volume24hr", "volume24Hour",
            "daysAgo",
            "teams", "sportradarGameId", "sportradarEventId",
            "category", "tags",
            "outcomes", "outcomePrices", "marketSides", "clobTokenIds", "tokens",
        )

        def _slim_row(event: dict, m: dict) -> dict:
            event_slug = event.get("slug") or event.get("eventSlug") or ""
            row: dict = {}
            for k in _KEEP:
                v = m.get(k)
                if v is None:
                    v = event.get(k)
                if v is not None:
                    row[k] = v
            row["active"]        = event.get("active", True)
            row["closed"]        = False
            row["slug"]          = m.get("slug") or event_slug
            row["eventSlug"]     = event_slug
            row["question"]      = m.get("question") or m.get("title") or event.get("title") or ""
            row["volume24hr"]    = event.get("volume24hr") or m.get("volume24hr") or 0
            row["resolutionTime"] = (
                m.get("resolutionTime") or m.get("closeTime") or m.get("closedTime") or
                event.get("resolutionTime") or event.get("closeTime") or event.get("closedTime") or
                event.get("endDate") or m.get("endDate") or ""
            )
            row["eventState"]    = event.get("eventState") or ""
            return row

        def _extract_events(data):
            return (
                data if isinstance(data, list)
                else (data or {}).get("data") or (data or {}).get("events") or (data or {}).get("results") or []
            ) if data else []

        # Filter to events whose end date is today or later so we never scan
        # the large backlog of unresolved past-season markets.
        today_str = time.strftime("%Y-%m-%d", time.gmtime())

        async def _fetch_page(off: int) -> list:
            o = off
            try:
                data = await loop.run_in_executor(
                    None,
                    lambda: self._us_client.events.list({
                        "limit": 200,
                        "active": True,
                        "end_date_min": today_str,
                        "offset": o,
                    }),
                )
                return _extract_events(data)
            except Exception as exc:
                logger.debug("_fetch_page offset=%d failed: %.120s", o, str(exc))
                return []

        try:
            allowed: list[dict] = []
            total_scanned = 0
            _block_counts.clear()
            max_events = int(os.getenv("MAX_EVENTS_SCAN", "10000"))

            # --- Probe: fetch the 20 most recently-ending events (no date filter)
            # to determine if any current sports markets exist on the platform.
            # If the newest endDate is >7 days in the past, the platform has
            # no current markets and the full scan would be pointless. ---
            _platform_has_current = True
            try:
                probe_data = await loop.run_in_executor(
                    None,
                    lambda: self._us_client.events.list({
                        "limit": 20,
                        "order_by": "endDate",
                        "order_direction": "desc",
                        "offset": 0,
                    }),
                )
                probe_events = _extract_events(probe_data)
                if probe_events:
                    probe_dates = [str(e.get("endDate",""))[:10] for e in probe_events if e.get("endDate")]
                    max_end_date = max(probe_dates) if probe_dates else ""
                    week_ago = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 7 * 86400))
                    logger.info("PROBE-NEWEST: max endDate on platform=%s (week_ago=%s)", max_end_date, week_ago)
                    logger.info("PROBE-NEWEST titles: %s",
                                [str(e.get("title") or e.get("question") or "?")[:30] for e in probe_events[:5]])
                    if max_end_date and max_end_date < week_ago:
                        logger.warning(
                            "PLATFORM-STALE: most recent sports market endDate=%s is >7 days ago. "
                            "Polymarket.US has not listed new sports markets since ~%s. "
                            "Skipping full scan — only checking cached/futures markets.",
                            max_end_date, max_end_date)
                        _platform_has_current = False
                else:
                    logger.info("PROBE-NEWEST: empty response (order_by param may not be supported)")
            except Exception as _probe_exc:
                logger.info("PROBE-NEWEST failed: %s", _probe_exc)
            # Stop after this many consecutive pages with zero new allowed markets.
            # Must be > 32 — the catalog has ~32 pages of stale Nov-2025 markets
            # before the live/future markets appear at offset ~6400.
            _dry_page_limit = int(os.getenv("SCAN_DRY_PAGE_LIMIT", "60"))
            _dry_pages = 0

            # When the platform probe found no current markets, skip the expensive
            # full catalog scan.  Jump directly to the cached offset where futures
            # (e.g. MLS champion) live so we can still evaluate them.
            if not _platform_has_current:
                cached_off = max(0, self._upcoming_offset - 400)
                scan_range = range(cached_off, min(cached_off + 1200, max_events), 200)
                logger.info("STALE-PLATFORM: limiting scan to %d pages around cached offset=%d",
                            len(scan_range), cached_off)
            else:
                # Start from the last known offset where live markets appeared,
                # with a 2-page buffer in case new markets appear before that point.
                # On first run (or after cache miss) this is 0 and we scan everything.
                cached_off = max(0, self._upcoming_offset - 400)
                scan_range = range(cached_off, max_events, 200)
                if cached_off > 0:
                    logger.info("Events scan starting at cached offset=%d (saves ~%.0fs)",
                                cached_off, cached_off / 200 * 1.2)
            _first_allowed_offset_seen = False

            for offset in scan_range:
                prev_allowed = len(allowed)
                page_events = await _fetch_page(offset)
                if not page_events:
                    logger.info("Scan stopped at offset %d — %d scanned, %d allowed",
                                offset, total_scanned, len(allowed))
                    break

                for event in page_events:
                    sub = event.get("markets") or []
                    if sub:
                        for m in sub:
                            row = _slim_row(event, m)
                            total_scanned += 1
                            if self._is_allowed(row):
                                allowed.append(row)
                    else:
                        event_slug = event.get("slug") or ""
                        row = {k: event[k] for k in _KEEP if k in event}
                        row["slug"]     = event_slug
                        row["eventSlug"] = event_slug
                        row["question"] = event.get("question") or event.get("title") or ""
                        total_scanned += 1
                        if self._is_allowed(row):
                            allowed.append(row)

                new_this_page = len(allowed) - prev_allowed
                if new_this_page == 0:
                    _dry_pages += 1
                    if _dry_pages >= _dry_page_limit:
                        logger.info("Scan early-exit: %d consecutive dry pages — %d scanned, %d allowed",
                                    _dry_pages, total_scanned, len(allowed))
                        break
                else:
                    _dry_pages = 0
                    if not _first_allowed_offset_seen:
                        _first_allowed_offset_seen = True
                        if offset != self._upcoming_offset:
                            self._upcoming_offset = offset
                            self._save_offset_cache(offset)
                            logger.info("Saved upcoming_offset=%d for faster future scans", offset)

                logger.info("Scan offset=%d: %d scanned, %d allowed so far",
                            offset, total_scanned, len(allowed))

            # Log upcoming gameStartTime dates that made it through the filter,
            # and sample questions so we can see what's actually in the allowed pool.
            now_ts = time.time()
            upcoming = [
                m for m in allowed
                if (gst := m.get("gameStartTime")) and
                   isinstance(gst, str) and
                   time.mktime(time.strptime(gst[:10], "%Y-%m-%d")) > now_ts - 86400
            ]
            upcoming_dates = sorted({m.get("gameStartTime", "")[:10] for m in upcoming if m.get("gameStartTime")})
            block_summary = " | ".join(f"{k}={v}" for k, v in sorted(_block_counts.items(), key=lambda x: -x[1])[:10])
            logger.info("Block summary: %s", block_summary or "none")
            logger.info("Allowed upcoming gameStartTimes: %s (count=%d)", upcoming_dates[-10:], len(upcoming))
            if upcoming:
                for m in upcoming[:5]:
                    logger.info("UPCOMING-ALLOWED: q=%s gst=%s", m.get("question", "")[:80], m.get("gameStartTime", "")[:10])
            else:
                # Sample a few allowed market questions so we can see what's in the pool
                for m in allowed[:3]:
                    logger.info("ALLOWED-SAMPLE: q=%s gst=%s", m.get("question", "")[:80], m.get("gameStartTime", "")[:10])

            return allowed, total_scanned
        except Exception as exc:
            logger.warning("US SDK events.list failed: %s", exc)
            return [], 0

    def _is_allowed(self, market):
        # Helper: is this market's game within the next 14 days?
        def _is_near_future():
            raw = market.get("gameStartTime")
            if not raw:
                return False
            try:
                ts = float(raw) if isinstance(raw, (int, float)) else datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
                secs = ts - time.time()
                return -6 * 3600 <= secs <= 14 * 86400  # live or upcoming next 14 days
            except Exception:
                return False

        # Fast date pre-filter: reject markets whose resolution/end date is clearly in
        # the past. Use yesterday as the cutoff (not today) so that live US evening
        # games (endDate = yesterday in UTC terms) still pass through.
        # evaluate_market handles the precise 6-hour live window.
        yesterday_utc = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))
        for field in ("endDate", "resolutionTime", "closeTime"):
            val = market.get(field)
            if val and isinstance(val, str) and len(val) >= 10:
                if val[:10] < yesterday_utc:
                    _block("past-date")
                    return False
                break  # date is recent enough — allow through

        near = _is_near_future()

        if market.get("closed", False):
            _block("inactive-closed")
            logger.debug("BLOCKED closed: %s", (market.get("question") or market.get("title") or "")[:60])
            return False
        if not market.get("active", True):
            # Allow if end date is today or later — market may be live in-progress
            end_val = (market.get("endDate") or market.get("resolutionTime") or
                       market.get("closeTime") or "")
            today_str_local = time.strftime("%Y-%m-%d", time.gmtime())
            if not (end_val and isinstance(end_val, str) and end_val[:10] >= today_str_local):
                _block("inactive-closed")
                logger.debug("BLOCKED inactive (old): %s", (market.get("question") or "")[:60])
                return False
            logger.info(
                "ACTIVE=False allowed (live?): active=%s endDate=%s gameStartTime=%s q=%s",
                market.get("active"), end_val[:10],
                market.get("gameStartTime"), (market.get("question") or market.get("title") or "")[:60],
            )

        event_state_raw = market.get("eventState")
        if event_state_raw and not isinstance(event_state_raw, str):
            event_state = str(event_state_raw.get("status") or event_state_raw.get("state") or "").upper()
        else:
            event_state = str(event_state_raw or "").upper()
        if event_state in ("FINAL", "COMPLETED", "POST_GAME", "POSTGAME", "ENDED", "RESOLVED"):
            if near:
                logger.info("NEAR-GAME BLOCKED eventState=%s q=%s", event_state,
                            (market.get("question") or "")[:60])
            _block(f"eventState={event_state or 'FINAL'}")
            return False

        game_raw = market.get("gameStartTime")
        if game_raw:
            try:
                if isinstance(game_raw, (int, float)):
                    game_ts = float(game_raw)
                else:
                    game_ts = datetime.fromisoformat(str(game_raw).replace("Z", "+00:00")).timestamp()
                now_ts = time.time()
                if game_ts > now_ts + 14 * 86400:
                    _block("gst-far-future")
                    logger.debug("BLOCKED far-future: %s", (market.get("question") or "")[:60])
                    return False
            except Exception:
                pass

        text = " ".join([
            (market.get("question") or "").lower(),
            (market.get("title") or "").lower(),
            (market.get("category") or "").lower(),
            (market.get("slug") or "").lower(),
            (market.get("eventSlug") or "").lower(),
            " ".join(
                t.lower() if isinstance(t, str)
                else (t.get("label") or t.get("name") or "").lower()
                for t in (market.get("tags") or [])
            ),
        ])
        for kw in _BLOCKED:
            if kw in text:
                if near:
                    logger.info("NEAR-GAME BLOCKED keyword='%s' q=%s", kw,
                                (market.get("question") or "")[:80])
                _block(f"kw:{kw}")
                logger.debug("BLOCKED keyword '%s': %s", kw, text[:80])
                return False

        # Require a sports signal OR a weather signal — blocks politics/tech/entertainment
        has_game_data = bool(
            market.get("gameStartTime") or
            market.get("teams") or
            market.get("sportradarGameId") or
            market.get("sportradarEventId")
        )
        is_sport   = has_game_data or any(kw in text for kw in _SPORT_REQUIRED)
        is_weather = any(kw in text for kw in _WEATHER_REQUIRED)
        if not is_sport and not is_weather:
            if near:
                logger.info("NEAR-GAME BLOCKED non-sport/weather q=%s text=%s",
                            (market.get("question") or "")[:60], text[:80])
            _block("non-sport-weather")
            logger.debug("BLOCKED non-sport/weather: %s", text[:80])
            return False
        return True

    # ---------------------------------------------------------------- #
    # Price data                                                        #
    # ---------------------------------------------------------------- #

    async def get_price_15min_ago(self, market, token_id):
        now   = int(time.time())
        start = now - 20 * 60
        # Try main CLOB first, then US gateway (US tokens may not have CLOB history)
        for base_url in (CLOB_API, "https://gateway.polymarket.us/v1"):
            if base_url == CLOB_API:
                data = await self._get(
                    f"{CLOB_API}/prices-history",
                    params={"tokenId": token_id, "startTs": start, "endTs": now, "fidelity": 1},
                )
                if not data:
                    data = await self._get(
                        f"{CLOB_API}/prices-history",
                        params={"market": market.get("id", ""), "startTs": start, "endTs": now, "fidelity": 1},
                    )
            else:
                # US gateway — try both token and market slug
                slug = market.get("slug") or market.get("marketSlug") or market.get("eventSlug") or ""
                data = await self._get(
                    f"{base_url}/prices-history",
                    params={"tokenId": token_id, "startTs": start, "endTs": now},
                )
                if not data and slug:
                    data = await self._get(
                        f"{base_url}/prices-history",
                        params={"slug": slug, "startTs": start, "endTs": now},
                    )
            history = (data or {}).get("history") or (data if isinstance(data, list) else [])
            if history:
                try:
                    return float(history[0].get("p") or history[0].get("price") or 0)
                except Exception:
                    pass
        return None

    async def get_current_price(self, token_id):
        if not token_id or len(str(token_id)) < 32:
            return None
        # Reject slugs (contain letters+dashes) — only real hex/numeric token IDs are valid
        tok = str(token_id)
        if not tok.replace("-", "").isdigit() and not (len(tok) >= 60 and tok.replace("0x", "").replace("-", "").isalnum()):
            # Accept only long hex-like IDs (real CLOB token IDs are 64+ char hex)
            if len(tok) < 60 or "-" in tok:
                return None
        data = await self._get(f"{CLOB_API}/last-trade-price", params={"token_id": token_id})
        if data:
            try:
                p = float(data.get("price") or 0)
                if 0.01 < p < 0.99:
                    return p
            except Exception:
                pass
        return None

    async def get_price_by_slug(self, market_slug: str) -> float | None:
        """Fetch live YES-side price by market slug — tries US SDK, gateway, then Gamma."""
        # Use cached token ID if we already resolved it
        cached = self._slug_map.get(market_slug)
        if cached and len(cached) >= 60:
            price = await self.get_current_price(cached)
            if price:
                return price

        # Try US SDK first — same authenticated source as market scanning
        if self._us_client:
            try:
                loop = asyncio.get_event_loop()
                data = await loop.run_in_executor(
                    None,
                    lambda: self._us_client.events.list({"slug": market_slug, "limit": 5})
                )
                events = (
                    data if isinstance(data, list)
                    else (data or {}).get("data") or (data or {}).get("events") or []
                ) if data else []
                for event in events:
                    event_slug = event.get("slug") or event.get("eventSlug") or ""
                    sub = event.get("markets") or []
                    for m in ([event] + sub):
                        m_slug = m.get("slug") or ""
                        if m_slug != market_slug and event_slug != market_slug:
                            continue
                        token_id = self.resolve_token_id(m, "YES")
                        if token_id and len(str(token_id)) >= 60:
                            self._slug_map[market_slug] = str(token_id)
                            clob = await self.get_current_price(token_id)
                            if clob:
                                logger.info("get_price_by_slug %s [US SDK CLOB]: %.3f", market_slug, clob)
                                return clob
                        price = await self.get_market_price(m, token_id)
                        if price and abs(price - 0.5) > 0.01:
                            logger.info("get_price_by_slug %s [US SDK]: YES=%.3f", market_slug, price)
                            return price
            except Exception as exc:
                logger.debug("get_price_by_slug US SDK failed for %s: %s", market_slug, exc)

        # HTTP fallback: US gateway events, US gateway markets, Gamma
        candidates = [
            ("https://gateway.polymarket.us/v1/events", {"slug": market_slug, "limit": 1}),
            ("https://gateway.polymarket.us/v1/markets", {"slug": market_slug, "limit": 1}),
            (f"{GAMMA_API}/markets", {"slug": market_slug, "limit": 1}),
        ]
        for url, params in candidates:
            data = await self._get(url, params=params)
            if not data:
                continue
            items = (
                data if isinstance(data, list)
                else data.get("data") or data.get("events") or data.get("markets") or []
            )
            if not items:
                continue
            item = items[0]
            # Events embed sub-markets; check both the event itself and its markets array
            sub = item.get("markets") or []
            for m in ([item] + sub):
                slug_match = m.get("slug") == market_slug or not sub
                if not slug_match:
                    continue
                token_id = self.resolve_token_id(m, "YES")
                if token_id and len(str(token_id)) >= 60:
                    self._slug_map[market_slug] = str(token_id)
                    clob = await self.get_current_price(token_id)
                    if clob:
                        logger.info("get_price_by_slug %s [%s]: CLOB YES=%.3f", market_slug, url, clob)
                        return clob
                price = await self.get_market_price(m, token_id)
                if price and abs(price - 0.5) > 0.02:
                    logger.info("get_price_by_slug %s [%s]: market_price YES=%.3f", market_slug, url, price)
                    return price

        return None

    # ---------------------------------------------------------------- #
    # Account                                                           #
    # ---------------------------------------------------------------- #

    async def get_balance(self) -> float:
        if not self._us_client:
            logger.warning("get_balance: no Polymarket.US client — returning 0")
            return 0.0
        loop = asyncio.get_event_loop()
        try:
            data = await loop.run_in_executor(None, self._us_client.account.balances)
            logger.info("Balance response: %s", data)
            if isinstance(data, dict):
                balances = data.get("balances")
                if balances and isinstance(balances, list):
                    b = balances[0]
                    val = b.get("buyingPower") or b.get("currentBalance") or 0
                    return float(val)
                val = data.get("cash") or data.get("balance") or data.get("availableBalance") or 0
                return float(val)
            return 0.0
        except Exception as exc:
            logger.warning("get_balance failed: %s — returning 0 to prevent unsafe trades", exc)
            return 0.0

    async def get_open_positions(self):
        if not self._us_client:
            return []
        loop = asyncio.get_event_loop()
        try:
            data = await loop.run_in_executor(None, self._us_client.portfolio.positions)
            if not data:
                return []
            if isinstance(data, list):
                return data
            positions = data.get("positions", {})
            if isinstance(positions, dict):
                result = []
                for slug, pos in positions.items():
                    if isinstance(pos, dict):
                        pos.setdefault("marketSlug", slug)
                        result.append(pos)
                logger.info("get_open_positions: %d positions from portfolio", len(result))
                return result
            return positions if isinstance(positions, list) else []
        except Exception as exc:
            logger.debug("get_open_positions failed: %s", exc)
            return []

    # ---------------------------------------------------------------- #
    # Order placement                                                   #
    # ---------------------------------------------------------------- #

    async def place_market_order(
        self, market_slug: str, side: str, price: float, amount_usd: float
    ) -> dict | None:
        if not self._us_client:
            logger.error("Polymarket.US client not initialised — cannot place order")
            return None
        if not market_slug:
            logger.error("No market slug — cannot place order")
            return None
        loop = asyncio.get_event_loop()
        try:
            return await loop.run_in_executor(
                None, self._sync_place_order, market_slug, side, price, amount_usd
            )
        except Exception as exc:
            logger.error("Order placement failed: %s", exc)
            return None

    def _sync_place_order(
        self, market_slug: str, side: str, price: float, amount_usd: float
    ) -> dict | None:
        from polymarket_us import AuthenticationError, BadRequestError, NotFoundError
        intent = "ORDER_INTENT_BUY_LONG" if side == "YES" else "ORDER_INTENT_BUY_SHORT"
        order_price = round(price, 4) if side == "YES" else round(1.0 - price, 4)
        order_price = max(0.01, min(0.99, order_price))
        quantity = max(1, round(amount_usd / order_price))
        order = {
            "marketSlug": market_slug,
            "intent":     intent,
            "type":       "ORDER_TYPE_LIMIT",
            "price":      {"value": str(order_price), "currency": "USD"},
            "quantity":   quantity,
            "tif":        "TIME_IN_FORCE_GOOD_TILL_CANCEL",
        }
        logger.info("Placing order: %s", order)
        try:
            resp = self._us_client.orders.create(order)
            logger.info("Order response: %s", resp)
            return resp
        except AuthenticationError as exc:
            logger.error("Auth error placing order for %s: %s", market_slug, exc)
        except BadRequestError as exc:
            logger.error("Bad request placing order for %s: %s | payload=%s", market_slug, exc, order)
        except NotFoundError as exc:
            logger.error("Market not found (%s): %s", market_slug, exc)
        except Exception as exc:
            logger.error("Order error (%s) for %s: %s | payload=%s", type(exc).__name__, market_slug, exc, order)
        return None

    async def close_position(
        self, market_slug: str, side: str, price: float, size_usd: float
    ) -> dict | None:
        close_side = "NO" if side == "YES" else "YES"
        if close_side == "YES":
            yes_equiv = 1.0 - price
            aggressive_price = min(round(yes_equiv + 0.10, 4), 0.95)
        else:
            aggressive_price = max(round(price - 0.10, 4), 0.05)
        logger.info(
            "close_position: side=%s price=%.3f close_side=%s aggressive=%.3f",
            side, price, close_side, aggressive_price,
        )
        return await self.place_market_order(market_slug, close_side, aggressive_price, size_usd)

    # ---------------------------------------------------------------- #
    # Helpers                                                           #
    # ---------------------------------------------------------------- #

    def resolve_token_id(self, market, side):
        tokens = market.get("clobTokenIds") or market.get("tokens") or []
        if isinstance(tokens, str):
            try:
                tokens = json.loads(tokens)
            except Exception:
                tokens = []
        if tokens:
            idx = 0 if side == "YES" else 1
            tok = tokens[idx] if idx < len(tokens) else tokens[0]
            if isinstance(tok, dict):
                return tok.get("token_id") or tok.get("id")
            return str(tok)
        return (
            market.get("conditionId") or market.get("id")
            or market.get("slug") or market.get("eventSlug") or None
        )

    async def get_market_price(self, market: dict, token_id: str) -> float | None:
        question = (market.get("question") or "")[:40]

        op = market.get("outcomePrices")
        if op:
            try:
                prices = json.loads(op) if isinstance(op, str) else op
                p = float(prices[0])
                if 0 < p < 1:
                    return p
            except Exception:
                pass

        sides = market.get("marketSides") or []
        logger.debug("marketSides for '%s': %r", question, sides)
        if sides:
            try:
                if isinstance(sides, str):
                    sides = json.loads(sides)
                for s in sides:
                    if isinstance(s, dict):
                        if str(s.get("side") or s.get("outcome") or "").upper() in ("YES", "LONG", "0"):
                            for k in ("price", "probability", "lastPrice", "bestAsk", "bestBid"):
                                raw = s.get(k)
                                if raw is not None:
                                    p = float(raw)
                                    if 0 < p < 1:
                                        return p
                for s in sides:
                    if isinstance(s, dict):
                        for k in ("price", "probability", "lastPrice", "bestAsk", "bestBid"):
                            raw = s.get(k)
                            if raw is not None:
                                try:
                                    p = float(raw)
                                    if 0 < p < 1:
                                        return p
                                except Exception:
                                    pass
            except Exception as exc:
                logger.info("marketSides parse error: %s", exc)

        outcomes = market.get("outcomes") or []
        logger.debug("outcomes for '%s': %r", question, outcomes)
        if outcomes:
            try:
                if isinstance(outcomes, str):
                    outcomes = json.loads(outcomes)
                items = outcomes if isinstance(outcomes, list) else list(outcomes.values())
                for item in items:
                    if isinstance(item, dict):
                        for k in ("price", "probability", "lastPrice"):
                            raw = item.get(k)
                            if raw is not None:
                                try:
                                    p = float(raw)
                                    if 0 < p < 1:
                                        return p
                                except Exception:
                                    pass
            except Exception as exc:
                logger.info("outcomes parse error: %s", exc)

        for field in ("lastTradePrice", "price", "bestBid"):
            raw = market.get(field)
            if raw:
                try:
                    p = float(raw)
                    if 0 < p < 1:
                        return p
                except Exception:
                    pass

        if token_id and len(str(token_id)) >= 32 and str(token_id).replace("-", "").isalnum():
            return await self.get_current_price(token_id)

        logger.debug("no-price fields for '%s': marketSides=%r outcomes=%r op=%r", question, sides, outcomes, op)
        return None

    def get_market_slug(self, market: dict) -> str:
        return (
            market.get("slug")
            or market.get("marketSlug")
            or market.get("eventSlug")
            or ""
        )

    def get_event_date(self, market):
        raw = (
            market.get("resolutionTime") or market.get("endDate")
            or market.get("startDate") or market.get("endDateIso") or ""
        )
        if not raw:
            return "N/A"
        try:
            if isinstance(raw, (int, float)):
                dt = datetime.fromtimestamp(float(raw), tz=timezone.utc)
            else:
                dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            return dt.strftime("%b %d, %Y")
        except Exception:
            return str(raw)[:10] or "N/A"

    def seconds_to_resolution(self, market):
        raw = (
            market.get("resolutionTime") or market.get("closeTime") or market.get("closedTime") or
            market.get("endDate")
        )

        # Compute game start time — used to prefer it over endDate when earlier.
        # A market for an Aug 4 game may have endDate=Aug 9 (settlement), but the
        # meaningful deadline for the trading window is the game start, not settlement.
        game_secs = None
        for gst_key in ("gameStartTime", "startTime"):
            game_raw = market.get(gst_key)
            if not game_raw:
                continue
            try:
                if isinstance(game_raw, (int, float)):
                    game_ts = float(game_raw)
                else:
                    game_ts = datetime.fromisoformat(str(game_raw).replace("Z", "+00:00")).timestamp()
                game_secs = game_ts - time.time()
                break
            except Exception:
                pass

        if not raw:
            if game_secs is not None:
                # No end date at all — use game start + 4h grace for live detection
                return game_secs + 4 * 3600
            raw = market.get("startDate")
            if not raw:
                return None

        try:
            end_ts = (
                float(raw) if isinstance(raw, (int, float))
                else datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
            )
            end_secs = end_ts - time.time()
            # Prefer game start when it's sooner than the settlement date.
            # This lets markets with endDate beyond 7 days still trade when the
            # Prefer game start over settlement date ONLY when they're close together
            # (< 14 days apart), indicating this is a single-game market where endDate
            # is the settlement window after the game.
            # For season-long markets (e.g. "EPL Champion" with startTime=next matchweek
            # and resolutionTime=May 2027), the gap is months — use resolutionTime so
            # they're correctly identified as far-future and filtered out.
            if game_secs is not None and game_secs < end_secs:
                if end_secs - game_secs < 14 * 86400:
                    return game_secs
            return end_secs
        except Exception:
            return None

    def market_url(self, market):
        slug = market.get("slug") or market.get("marketSlug") or ""
        if slug:
            return f"https://polymarket.us/event/{slug}"
        mid = market.get("id") or ""
        return f"https://polymarket.us/event/{mid}" if mid else "https://polymarket.us"
