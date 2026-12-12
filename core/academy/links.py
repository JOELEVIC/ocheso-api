"""
Reading public rating sites for linked ratings (spec §3.4).

- Lichess: lichess.org/api/user/{u}; the proof code goes in the bio or the
  location. Single FIDE players come from lichess.org/api/fide/player/{id}.
- Chess.com: api.chess.com/pub/player/{u} (location, name) and /stats.

One request at a time, never in parallel; a User-Agent that names the app and
nobody else. Accounts closed for fair play or terms violations are refused.

Ratings come back in the database's shape, per pool:
    {"rapid": {"r": 1712, "games": 34}, "blitz": {...}}
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

USER_AGENT = "Ocheso Academy (+https://www.ocheso.com/academy)"
TIMEOUT = httpx.Timeout(8.0, connect=4.0)

USERNAME = re.compile(r"^[a-z0-9_-]{2,30}$")


class LinkError(Exception):
    """Something to tell the player, with a stable code."""

    def __init__(self, status: int, code: str, detail: str):
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail


@dataclass
class Profile:
    found_proof: bool
    ratings: dict[str, dict[str, int]] = field(default_factory=dict)
    title: Optional[str] = None


def _client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})


def _get(client: httpx.Client, url: str, site: str) -> Optional[dict[str, Any]]:
    try:
        resp = client.get(url)
    except httpx.HTTPError:
        raise LinkError(502, "site_unreachable", f"We couldn't reach {site}. Try again in a minute.")
    if resp.status_code == 404:
        return None
    if resp.status_code == 429:
        raise LinkError(503, "site_busy", f"{site} asked us to slow down. Try again in a few minutes.")
    if resp.status_code >= 400:
        raise LinkError(502, "site_unreachable", f"{site} didn't answer properly. Try again in a minute.")
    try:
        data = resp.json()
    except ValueError:
        raise LinkError(502, "site_unreachable", f"{site} didn't answer properly. Try again in a minute.")
    return data if isinstance(data, dict) else None


def _has(code: Optional[str], *texts: Any) -> bool:
    if not code:
        return False
    return any(isinstance(t, str) and code.lower() in t.lower() for t in texts)


def lichess(username: str, proof_code: Optional[str], client: Optional[httpx.Client] = None) -> Profile:
    if not USERNAME.match(username):
        raise LinkError(400, "invalid_username", "Enter your username exactly as it is on the site.")
    own = client is None
    client = client or _client()
    try:
        data = _get(client, f"https://lichess.org/api/user/{username}", "Lichess")
    finally:
        if own:
            client.close()
    if data is None:
        raise LinkError(404, "account_not_found", "There's no Lichess account with that username.")
    if data.get("disabled") or data.get("tosViolation"):
        raise LinkError(409, "account_closed", "That Lichess account is closed, so it can't be linked.")
    profile = data.get("profile") or {}
    ratings: dict[str, dict[str, int]] = {}
    for pool in ("classical", "rapid", "blitz"):
        perf = (data.get("perfs") or {}).get(pool) or {}
        r, games = perf.get("rating"), perf.get("games")
        if isinstance(r, int) and isinstance(games, int) and games > 0 and not perf.get("prov"):
            ratings[pool] = {"r": r, "games": games}
    return Profile(
        found_proof=_has(proof_code, profile.get("bio"), profile.get("location"), profile.get("realName")),
        ratings=ratings,
        title=data.get("title") if isinstance(data.get("title"), str) else None,
    )


def chesscom(username: str, proof_code: Optional[str], client: Optional[httpx.Client] = None) -> Profile:
    if not USERNAME.match(username):
        raise LinkError(400, "invalid_username", "Enter your username exactly as it is on the site.")
    own = client is None
    client = client or _client()
    try:
        player = _get(client, f"https://api.chess.com/pub/player/{username}", "Chess.com")
        if player is None:
            raise LinkError(404, "account_not_found", "There's no Chess.com account with that username.")
        if str(player.get("status", "")).startswith("closed"):
            raise LinkError(409, "account_closed", "That Chess.com account is closed, so it can't be linked.")
        stats = _get(client, f"https://api.chess.com/pub/player/{username}/stats", "Chess.com") or {}
    finally:
        if own:
            client.close()
    ratings: dict[str, dict[str, int]] = {}
    for pool, key in (("rapid", "chess_rapid"), ("blitz", "chess_blitz")):
        block = stats.get(key) or {}
        r = (block.get("last") or {}).get("rating")
        rec = block.get("record") or {}
        games = sum(v for k, v in rec.items() if k in ("win", "loss", "draw") and isinstance(v, int))
        if isinstance(r, int) and games > 0:
            ratings[pool] = {"r": r, "games": games}
    return Profile(
        found_proof=_has(proof_code, player.get("location"), player.get("name")),
        ratings=ratings,
        title=player.get("title") if isinstance(player.get("title"), str) else None,
    )


def fide_player(fide_id: str, client: Optional[httpx.Client] = None) -> Optional[dict[str, Any]]:
    """One player from Lichess's FIDE mirror, in private.fide_players' shape,
    or None when there's no such player."""
    if not re.fullmatch(r"[0-9]{3,10}", fide_id):
        return None
    own = client is None
    client = client or _client()
    try:
        data = _get(client, f"https://lichess.org/api/fide/player/{fide_id}", "Lichess's FIDE list")
    finally:
        if own:
            client.close()
    if not data or not data.get("name"):
        return None
    title = data.get("title") if isinstance(data.get("title"), str) else None
    women = title in ("WGM", "WIM", "WFM", "WCM")
    return {
        "fide_id": str(data.get("id", fide_id)),
        "name": data["name"],
        "fed": data.get("federation"),
        "title": None if women else title,
        "w_title": title if women else None,
        "b_year": data.get("year"),
        "standard": data.get("standard"),
        "rapid": data.get("rapid"),
        "blitz": data.get("blitz"),
    }


def read(system: str, username: str, proof_code: Optional[str]) -> Profile:
    if system == "lichess":
        return lichess(username, proof_code)
    if system == "chesscom":
        return chesscom(username, proof_code)
    raise LinkError(409, "not_checkable", "A FIDE ID is checked by our reviewers, not automatically.")
