# update_standings.py
# ====================
# El7amla 2v2 Fantasy League — Standings Calculator
# Fetches FPL data and generates current_standings.json
#
# SPEED-UP VERSION:
#   - Picks of all managers for a GW are fetched IN PARALLEL.
#   - Finished gameweeks (older than current_gw - 1) are NOT re-fetched
#     from FPL if their gw_history / gw_lineups files already exist; their
#     points are loaded from data/gw_history instead.
#     Set env FULL_RECOMPUTE=1 to force a full re-fetch of every GW
#     (needed if a chip/transfer config changed for an old GW).
#   - current_standings.json is NOT rewritten if nothing changed except
#     `last_updated` (no empty commits).
#
# Features kept:
#   - Match results in current_standings.json (gw, home, away, homePts,
#     awayPts, result, winner, type)
#   - Team standings / player standings
#   - Chips system (1v1, bonus3, double_player)
#   - GW history + GW lineups files
#   - Mid-season FPL account migration via player_transfers.json
#     (old id before effective_gw, new id after; transfer cost applied
#     once, on effective_gw)
#
# Rules:
#   - Player points counted only on gameweeks their team PLAYED (not BYE)
#   - Team match points: 3 = win, 1 = draw, 0 = loss
#   - NO regular GW bonus.
#
# Chips System:
#   - one_v_one: once per half (GW1-19, GW20-35)
#   - bonus3: once per season, +3 league points if the team wins
#   - double_player: once per half
#
# Final Team Total:
#     total = matchPts + chipBonus


import json
import os
import time
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import requests


# ─────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────

BASE_DIR = Path(__file__).parent
REPO_ROOT = BASE_DIR.parent

LEAGUE_FILE = REPO_ROOT / "league.json"
FIXTURES_FILE = REPO_ROOT / "fixtures.json"
CHIPS_FILE = REPO_ROOT / "data" / "chips.json"
OUTPUT_FILE = REPO_ROOT / "data" / "current_standings.json"
LINEUPS_DIR = REPO_ROOT / "data" / "gw_lineups"
GW_HISTORY_DIR = REPO_ROOT / "data" / "gw_history"

FPL_BASE = "https://fantasy.premierleague.com/api"
FPL_BOOTSTRAP = f"{FPL_BASE}/bootstrap-static/"
FPL_PICKS = f"{FPL_BASE}/entry/{{entry_id}}/event/{{gw}}/picks/"
FPL_EVENT_LIVE = f"{FPL_BASE}/event/{{gw}}/live/"

# Requests are parallel now, so no per-request sleep is needed.
API_DELAY = 0.0
MAX_WORKERS = 6

# Force re-fetching every gameweek (ignore saved gw_history/gw_lineups).
FULL_RECOMPUTE = os.environ.get("FULL_RECOMPUTE") == "1"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; El7amla-Bot/1.0)",
}

_fpl_players: dict[int, dict] = {}
_entry_gw_cache: dict[tuple[int, int], dict | None] = {}


# ─────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────

def fpl_get(url: str, retries: int = 3) -> dict | None:
    """
    GET an FPL endpoint with retries.
    Returns parsed JSON or None.
    """

    for attempt in range(1, retries + 1):

        try:
            response = requests.get(
                url,
                headers=HEADERS,
                timeout=15,
            )

            if response.status_code == 200:
                return response.json()

            if response.status_code == 404:
                return None

            log.warning(
                f"HTTP {response.status_code} — "
                f"{url} "
                f"(attempt {attempt})"
            )

        except requests.RequestException as exc:

            log.warning(
                f"Request error — "
                f"{url} "
                f"(attempt {attempt}): {exc}"
            )

        if attempt < retries:
            time.sleep(2 ** attempt)

    return None


def get_current_gw() -> int:
    """
    Return the latest gameweek whose deadline has passed.

    This intentionally does NOT wait for FPL's `finished` flag.
    As soon as a GW deadline passes and the new GW starts,
    that GW becomes current so live points can be displayed.
    """
    data = fpl_get(FPL_BOOTSTRAP)

    if not data:
        raise RuntimeError(
            "Cannot fetch FPL bootstrap — check connectivity"
        )

    global _fpl_players

    _fpl_players = {}

    for player in data.get("elements", []):
        try:
            element_id = int(player["id"])
        except (KeyError, TypeError, ValueError):
            continue

        _fpl_players[element_id] = {
            "id": element_id,
            "web_name": player.get("web_name", ""),
            "first_name": player.get("first_name", ""),
            "second_name": player.get("second_name", ""),
            "position": player.get("element_type"),
        }

    now = datetime.now(timezone.utc)

    eligible_events = []

    for event in data.get("events", []):
        try:
            gw_id = int(event["id"])
        except (KeyError, TypeError, ValueError):
            continue

        deadline_str = event.get("deadline_time")

        if not deadline_str:
            continue

        try:
            deadline = datetime.fromisoformat(
                deadline_str.replace("Z", "+00:00")
            )
        except ValueError:
            continue

        if deadline <= now:
            eligible_events.append(gw_id)

    if eligible_events:
        return max(eligible_events)

    return 1


def get_gw_live_points(gw: int) -> dict[int, int]:
    """Return FPL player total points for a GW (live or completed)."""
    data = fpl_get(FPL_EVENT_LIVE.format(gw=gw))
    if not data:
        return {}
    result = {}
    for item in data.get("elements", []):
        try:
            element_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        stats = item.get("stats") or {}
        result[element_id] = int(stats.get("total_points", 0) or 0)
    return result


def get_player_gw_picks(
    entry_id: int,
    gw: int,
    live_points: dict[int, int] | None = None,
) -> dict | None:
    """Fetch complete FPL lineup, captain/vice-captain and player points."""
    key = (entry_id, gw)
    if key not in _entry_gw_cache:
        _entry_gw_cache[key] = fpl_get(
            FPL_PICKS.format(entry_id=entry_id, gw=gw)
        )

    data = _entry_gw_cache[key]
    if data is None:
        return None

    picks = []
    for pick in data.get("picks", []):
        try:
            element_id = int(pick.get("element"))
        except (TypeError, ValueError):
            continue
        meta = _fpl_players.get(element_id, {})
        picks.append({
            "element": element_id,
            "position": pick.get("position"),
            "multiplier": pick.get("multiplier", 1),
            "is_captain": bool(pick.get("is_captain")),
            "is_vice_captain": bool(pick.get("is_vice_captain")),
            "player": meta.get("web_name") or meta.get("second_name") or str(element_id),
            "first_name": meta.get("first_name", ""),
            "second_name": meta.get("second_name", ""),
            "element_type": meta.get("position"),
            "points": (live_points or {}).get(element_id, 0),
        })

    entry_history = data.get("entry_history", {})
    return {
        "entry_id": entry_id,
        "gw": gw,
        "points": entry_history.get("points", 0),
        "net_points": entry_history.get("points", 0) - entry_history.get("event_transfers_cost", 0),
        "transfer_cost": entry_history.get("event_transfers_cost", 0),
        "bank": entry_history.get("bank"),
        "value": entry_history.get("value"),
        "picks": picks,
    }


def get_player_gw_points(
    entry_id: int,
    gw: int,
) -> int | None:
    """
    Return the net points for an FPL entry in a given GW.

    FPL points minus transfer cost.
    """

    key = (entry_id, gw)
    if key not in _entry_gw_cache:
        _entry_gw_cache[key] = fpl_get(
            FPL_PICKS.format(entry_id=entry_id, gw=gw)
        )

    data = _entry_gw_cache[key]
    if data is None:
        return None

    entry_history = data.get(
        "entry_history",
        {},
    )

    points = entry_history.get(
        "points",
        0,
    )

    transfer_cost = entry_history.get(
        "event_transfers_cost",
        0,
    )

    return points - transfer_cost


def prefetch_gw_picks(gw: int, league: dict, transfers: dict) -> None:
    """
    Fetch the picks of every manager for this GW IN PARALLEL and fill
    _entry_gw_cache, so later calls hit the cache instead of the network.
    """

    keys = []

    for team, tdata in league.items():
        for _name, current_id in tdata["players"].items():
            rid = resolve_player_id_for_gw(team, current_id, gw, transfers)
            if rid is not None and (rid, gw) not in _entry_gw_cache:
                keys.append((rid, gw))

    if not keys:
        return

    def fetch(key):
        return key, fpl_get(
            FPL_PICKS.format(entry_id=key[0], gw=key[1])
        )

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        for key, data in executor.map(fetch, keys):
            _entry_gw_cache[key] = data


# ─────────────────────────────────────────────
# LOAD LOCAL FILES
# ─────────────────────────────────────────────

def load_league() -> dict:
    """
    Load league.json and return teams.
    """

    with open(
        LEAGUE_FILE,
        encoding="utf-8",
    ) as file:

        return json.load(file)["teams"]


def load_fixtures() -> dict[int, list]:
    """
    Load fixtures.json.

    Returns:
        {
            1: [...],
            2: [...],
            ...
        }
    """

    with open(
        FIXTURES_FILE,
        encoding="utf-8",
    ) as file:

        raw = json.load(file)["fixtures"]

    return {
        int(gw): matchups
        for gw, matchups in raw.items()
    }


def load_chips() -> dict:
    """
    Load data/chips.json.

    Returns {} if the file doesn't exist.
    """

    if not CHIPS_FILE.exists():

        log.info(
            "chips.json not found — "
            "running without chip adjustments"
        )

        return {}

    with open(
        CHIPS_FILE,
        encoding="utf-8",
    ) as file:

        data = json.load(file)

    data.pop("_comment", None)

    return data


# player_transfers.json lives in the repo ROOT (confirmed actual location).
# data/player_transfers.json is kept only as a legacy fallback in case an
# older layout is still in use somewhere — root is always tried first.
PLAYER_TRANSFERS_FILES = [
    REPO_ROOT / "player_transfers.json",
    REPO_ROOT / "data" / "player_transfers.json",
]

# Set by load_player_transfers() so main()'s validation step can report
# exactly which file (if any) was actually used.
_player_transfers_path_used: Path | None = None


def load_player_transfers() -> dict:
    """
    Load player_transfers.json.

    Structure (FPL account migration — SAME person, different FPL
    entry id mid-season; NOT a different player joining the team):
        {
          "TeamName": {
            "changes": [
              {
                "person": "Manager Name",       # optional, for docs only
                "effective_gw": 2,
                "old_entry_id": 111,
                "new_entry_id": 222,
                "free_transfers": 1,
                "transfers_made": 7,
                "cost_per_transfer": 4
              }
            ]
          }
        }

    Search order:
      1) REPO_ROOT / "player_transfers.json"            (actual location)
      2) REPO_ROOT / "data" / "player_transfers.json"   (legacy fallback)

    Returns {} — with a clear warning logged — if neither exists
    (feature is fully optional — teams with no entry behave exactly
    as before).
    """

    global _player_transfers_path_used

    for path in PLAYER_TRANSFERS_FILES:

        if not path.exists():
            continue

        with open(path, encoding="utf-8") as file:
            data = json.load(file)

        data.pop("_comment", None)

        _player_transfers_path_used = path

        log.info(
            f"player_transfers.json loaded from: {path}"
        )

        return data

    _player_transfers_path_used = None

    log.warning(
        "player_transfers.json not found at "
        f"{PLAYER_TRANSFERS_FILES[0]} or {PLAYER_TRANSFERS_FILES[1]} — "
        "running without mid-season FPL account-migration adjustments"
    )

    return {}


def validate_player_transfers(transfers: dict) -> None:
    """
    Sanity-check the loaded player_transfers.json against the exact
    reported scenario (The Masterminds / Shika) and log the result
    clearly, so a path/config problem is obvious immediately instead
    of silently producing wrong standings. Read-only — never mutates
    `transfers` and never invents data.
    """

    log.info("─" * 55)
    log.info("player_transfers.json validation")
    log.info("─" * 55)

    log.info(
        f"Loaded from: "
        f"{_player_transfers_path_used if _player_transfers_path_used else 'NOT FOUND — running with {}'}"
    )

    team = "The Masterminds"
    team_transfers = transfers.get(team)

    if not team_transfers:
        log.warning(
            f"No migration record found for '{team}' in the loaded file — "
            f"GW1 will use whatever id league.json currently has for this slot."
        )
        log.info("─" * 55)
        return

    log.info(f"Migration record found for '{team}': {team_transfers}")

    # league.json's current id for this slot (Shika's new FPL account).
    current_id = 9822516

    gw1_id = resolve_player_id_for_gw(team, current_id, 1, transfers)
    gw2_id = resolve_player_id_for_gw(team, current_id, 2, transfers)
    gw2_cost = get_transfer_cost_for_gw(team, 2, transfers)

    log.info(f"GW1 resolves to entry id : {gw1_id}  (expected 5145412)")
    log.info(f"GW2 resolves to entry id : {gw2_id}  (expected 9822516)")
    log.info(f"GW2 transfer cost        : {gw2_cost}  (expected 24)")

    ok = (gw1_id == 5145412) and (gw2_id == 9822516) and (gw2_cost == 24)

    if ok:
        log.info("✅ Validation PASSED — migration config resolves exactly as expected.")
    else:
        log.warning(
            "⚠️ Validation FAILED — resolved values above do not match the "
            "expected scenario. Check the effective_gw / old_entry_id / "
            "new_entry_id / transfers_made / free_transfers / "
            "cost_per_transfer values in the loaded file."
        )

    log.info("─" * 55)


# ─────────────────────────────────────────────
# PLAYER TRANSFERS SYSTEM
# ─────────────────────────────────────────────

def _find_change_for_current_id(
    team: str,
    current_id: int,
    transfers: dict,
) -> dict | None:
    """
    Find the account-migration record (if any) whose new_entry_id matches
    the id currently stored in league.json for this team/slot.
    """

    team_transfers = transfers.get(team)

    if not team_transfers:
        return None

    for change in team_transfers.get("changes", []):

        try:
            new_id = int(change.get("new_entry_id"))
        except (TypeError, ValueError):
            continue

        if new_id == int(current_id):
            return change

    return None


def resolve_player_id_for_gw(
    team: str,
    current_id: int,
    gw: int,
    transfers: dict,
) -> int | None:
    """
    Resolve the FPL entry id to actually use for this team's player slot
    (identified by the id CURRENTLY stored in league.json) at a given GW.

    This is the SAME real person before and after — only the FPL entry
    id changes (account migration), never their identity/name.

    Before the change's effective_gw → old_entry_id (real historical data,
    never overwritten).
    From effective_gw onward → current_id (== new_entry_id) unchanged.

    Returns None if the slot's old id is unknown for a GW before the swap
    (caller must skip fetching rather than invent an id).
    """

    change = _find_change_for_current_id(team, current_id, transfers)

    if not change:
        return current_id

    effective_gw = int(change.get("effective_gw", 1))

    if gw < effective_gw:
        old_id = change.get("old_entry_id")
        return int(old_id) if old_id is not None else None

    return current_id


def resolve_player_name_for_gw(
    team: str,
    current_name: str,
    current_id: int,
    gw: int,
    transfers: dict,
) -> str:
    """
    The person's display name NEVER changes across an FPL account
    migration — only the underlying entry id does. This function is
    kept (rather than removed) so every call site that historically
    asked "what name should this GW show" keeps working unchanged, but
    it now always returns the same league.json name.
    """

    return current_name


def get_transfer_cost_for_gw(
    team: str,
    gw: int,
    transfers: dict,
) -> int:
    """
    Sum of all transfer-cost penalties that apply to `team` on exactly
    this `gw` (i.e. change["effective_gw"] == gw). Zero for every other
    GW, so the -24 (or whatever) is never repeated.

        charged_transfers = max(0, transfers_made - free_transfers)
        transfer_cost = charged_transfers * cost_per_transfer
    """

    team_transfers = transfers.get(team)

    if not team_transfers:
        return 0

    total_cost = 0

    for change in team_transfers.get("changes", []):

        if int(change.get("effective_gw", -1)) != int(gw):
            continue

        made = int(change.get("transfers_made", 0) or 0)
        free = int(change.get("free_transfers", 0) or 0)
        cost_each = int(change.get("cost_per_transfer", 4) or 4)

        charged = max(0, made - free)
        total_cost += charged * cost_each

    return total_cost


def get_transfer_details_for_gw(
    team: str,
    gw: int,
    transfers: dict,
) -> dict | None:
    """
    Same as get_transfer_cost_for_gw but returns the full breakdown
    (used to embed transparency info into current_standings.json).
    Returns None if nothing applies to this team/gw.
    """

    team_transfers = transfers.get(team)

    if not team_transfers:
        return None

    for change in team_transfers.get("changes", []):

        if int(change.get("effective_gw", -1)) != int(gw):
            continue

        made = int(change.get("transfers_made", 0) or 0)
        free = int(change.get("free_transfers", 0) or 0)
        cost_each = int(change.get("cost_per_transfer", 4) or 4)
        charged = max(0, made - free)

        return {
            "gw": gw,
            "team": team,
            "transfers_made": made,
            "free_transfers": free,
            "charged_transfers": charged,
            "cost_per_transfer": cost_each,
            "transfer_cost": charged * cost_each,
        }

    return None


# ─────────────────────────────────────────────
# CHIPS SYSTEM
# ─────────────────────────────────────────────

def half_key(gw: int) -> str:
    """
    GW1-19 = first half
    GW20-35 = second half
    """

    return "h1" if gw <= 19 else "h2"


def get_chip_slot(
    chips: dict,
    team: str,
    chip_key: str,
    gw: int,
) -> dict | None:
    """
    Return the activated chip record.
    """

    team_chips = chips.get(team)

    if not team_chips:
        return None

    # bonus3 is single-use
    if chip_key == "bonus3":

        slot = team_chips.get("bonus3")

        if (
            slot
            and slot.get("used")
            and slot.get("gw") == gw
            and slot.get("status") == "used"
        ):
            return slot

        return None

    slot = (
        team_chips.get(chip_key) or {}
    ).get(
        half_key(gw)
    )

    if (
        slot
        and slot.get("gw") == gw
        and slot.get("status") == "used"
    ):
        return slot

    return None
  def refund_later_mutual_1v1(chips: dict, home: str, away: str, gw: int) -> bool:
    """After deadline: keep earlier 1v1, clear the later team's slot so chip returns."""
    home_duel = get_chip_slot(chips, home, "one_v_one", gw)
    away_duel = get_chip_slot(chips, away, "one_v_one", gw)
    if not (home_duel and away_duel):
        return False
    hk = half_key(gw)
    h_at = home_duel.get("activatedAt") or ""
    a_at = away_duel.get("activatedAt") or ""
    loser = away if h_at <= a_at else home
    chips[loser]["one_v_one"][hk] = None
    act = chips[loser].get("activeThisGW") or {}
    if act.get("gw") == gw and act.get("key") == "one_v_one":
        chips[loser]["activeThisGW"] = None
    log.info(f"GW{gw}: refunded 1v1 for {loser} (second activation)")
    return True

# ─────────────────────────────────────────────
# FIXTURE / 1v1 HELPERS
# ─────────────────────────────────────────────

def get_scheduled_opponent(
    fixtures: dict,
    team: str,
    gw: int,
) -> str | None:
    """
    Return the scheduled opponent.
    """

    for matchup in fixtures.get(gw, []):

        if len(matchup) < 2:
            continue

        home, away = matchup[0], matchup[1]

        if home == team and away != "BYE":
            return away

        if away == team and home != "BYE":
            return home

    return None


def get_1v1_duel_for_match(
    chips: dict,
    fixtures: dict,
    home: str,
    away: str,
    gw: int,
    raw_player_pts: dict,
) -> tuple[str, dict] | None:
    """
    Resolve a valid 1v1 activation.
    """

    home_duel = get_chip_slot(
        chips,
        home,
        "one_v_one",
        gw,
    )

    away_duel = get_chip_slot(
        chips,
        away,
        "one_v_one",
        gw,
    )

       # Both activated → keep the earlier activation only
    if home_duel and away_duel:
        h_at = home_duel.get("activatedAt") or ""
        a_at = away_duel.get("activatedAt") or ""
        if h_at <= a_at:
            log.info(
                f"GW{gw}: 1v1 conflict {home} vs {away} — "
                f"keep {home} (earlier), ignore {away}"
            )
            away_duel = None
        else:
            log.info(
                f"GW{gw}: 1v1 conflict {home} vs {away} — "
                f"keep {away} (earlier), ignore {home}"
            )
            home_duel = None
    if home_duel:

        team = home
        opponent = away
        duel = home_duel

    elif away_duel:

        team = away
        opponent = home
        duel = away_duel

    else:

        return None

    if (
        get_scheduled_opponent(
            fixtures,
            team,
            gw,
        )
        != opponent
    ):

        log.warning(
            f"GW{gw}: 1v1 fixture mismatch "
            f"for {team} — ignoring activation"
        )

        return None

    my_player = duel.get("myPlayer")
    opp_player = duel.get("oppPlayer")

    my_pts = (
        raw_player_pts.get(team) or {}
    ).get(my_player)

    opp_pts = (
        raw_player_pts.get(opponent) or {}
    ).get(opp_player)

    if my_pts is None or opp_pts is None:

        log.warning(
            f"GW{gw}: 1v1 missing player data "
            f"for {team} vs {opponent}"
        )

        return None

    return team, {
        "opponent": opponent,
        "myPlayer": my_player,
        "oppPlayer": opp_player,
        "myPts": my_pts,
        "oppPts": opp_pts,
    }


# ─────────────────────────────────────────────
# PLAYER POINTS
# ─────────────────────────────────────────────

def team_player_points_dict(
    team_name: str,
    gw: int,
    league: dict,
    cache: dict,
    transfers: dict,
    warnings: list | None = None,
) -> dict | None:
    """
    Return:

        {
            player_name: raw_points
        }

    Uses shared cache. Resolves each player's FPL entry id per-GW via
    player_transfers.json, so a mid-season replacement never overwrites
    the departing manager's real GW history, and never repeats itself
    once the new manager is in place.

    Never aborts on the first missing player — every failure is logged
    individually. Returns None overall if ANY player's real points are
    unavailable — we never substitute a fabricated 0.
    """

    players = league[team_name]["players"]

    result = {}
    missing = []

    for player_name, current_id in players.items():

        entry_id = resolve_player_id_for_gw(
            team_name,
            current_id,
            gw,
            transfers,
        )

        if entry_id is None:
            msg = (
                f"GW{gw}: {team_name} / {player_name} — "
                f"old_player_id not set in player_transfers.json"
            )
            log.warning(msg)
            if warnings is not None:
                warnings.append(msg)
            missing.append(player_name)
            continue

        key = (
            entry_id,
            gw,
        )

        if key not in cache:

            log.info(
                f"Fetching GW{gw} — "
                f"{team_name} / {player_name} "
                f"(id={entry_id})"
            )

            cache[key] = get_player_gw_points(
                entry_id,
                gw,
            )

            if API_DELAY:
                time.sleep(API_DELAY)

        points = cache[key]

        if points is None:
            msg = (
                f"GW{gw}: {team_name} / {player_name} (id={entry_id}) — "
                f"FPL API returned no data for this entry/GW "
                f"(404, private entry, or the id does not exist for that GW). "
                f"Check https://fantasy.premierleague.com/api/entry/{entry_id}/event/{gw}/picks/ "
                f"directly to confirm the id is correct."
            )
            log.warning(msg)
            if warnings is not None:
                warnings.append(msg)
            missing.append(player_name)
            continue

        result[player_name] = points

    if missing:
        return None

    return result


# ─────────────────────────────────────────────
# SKIP LOGIC FOR FINISHED GAMEWEEKS
# ─────────────────────────────────────────────

def gw_needs_fetch(gw: int, current_gw: int) -> bool:
    """
    The current GW and the previous one are always fetched (late matches
    and bonus points get confirmed after the GW ends). Older GWs are only
    fetched if their saved files are missing, or FULL_RECOMPUTE=1.
    """

    if FULL_RECOMPUTE or gw >= current_gw - 1:
        return True

    return not (
        (GW_HISTORY_DIR / f"gw{gw}.json").exists()
        and (LINEUPS_DIR / f"gw{gw}.json").exists()
    )


def load_cached_gw(gw: int, league: dict, transfers: dict) -> bool:
    """
    Fill _shared_cache from the saved gw_history/gwN.json.
    Returns False if the file is missing or incomplete (caller must
    then fetch the GW from FPL normally).
    """

    path = GW_HISTORY_DIR / f"gw{gw}.json"

    if not path.exists():
        return False

    try:
        with open(path, encoding="utf-8") as file:
            hist = json.load(file)
    except (OSError, ValueError):
        return False

    loaded = {}

    for team, tdata in league.items():

        for _name, current_id in tdata["players"].items():

            rid = resolve_player_id_for_gw(team, current_id, gw, transfers)

            if rid is None:
                return False

            entry = (hist.get(team) or {}).get(str(rid))

            if entry is None or "points" not in entry:
                return False

            loaded[(rid, gw)] = entry["points"]

    _shared_cache.update(loaded)

    return True


# ─────────────────────────────────────────────
# TEAM POINT CALCULATION
# ─────────────────────────────────────────────

def compute_adjusted_team_points(
    team: str,
    gw: int,
    raw_player_pts: dict,
    chips: dict,
    transfers: dict,
) -> int | None:
    """
    Double Player affects team GW points.
    Transfer cost (from player_transfers.json) is subtracted here too,
    so it flows into match results / GF / GA / standings — and only on
    the exact GW it applies to.
    """

    own = raw_player_pts.get(team)

    if own is None:
        return None

    adjusted = dict(own)

    dbl = get_chip_slot(
        chips,
        team,
        "double_player",
        gw,
    )

    if dbl:

        doubled = dbl.get(
            "doubledPlayer"
        )

        zeroed = dbl.get(
            "zeroedPlayer"
        )

        if doubled in adjusted:
            adjusted[doubled] *= 2

        if zeroed in adjusted:
            adjusted[zeroed] = 0

        log.info(
            f"GW{gw}: {team} double_player → "
            f"{doubled} ×2, "
            f"{zeroed} = 0"
        )

    total = sum(adjusted.values())

    transfer_cost = get_transfer_cost_for_gw(team, gw, transfers)

    if transfer_cost:
        log.info(
            f"GW{gw}: {team} transfer cost applied → -{transfer_cost} "
            f"(raw {total} → final {total - transfer_cost})"
        )
        total -= transfer_cost

    return total


# ─────────────────────────────────────────────
# BONUS3
# ─────────────────────────────────────────────

def apply_bonus3_if_won(
    chips: dict,
    team: str,
    gw: int,
    stats: dict,
) -> None:
    """
    Bonus3 gives +3 league points if the team wins.
    """

    slot = get_chip_slot(
        chips,
        team,
        "bonus3",
        gw,
    )

    if slot:

        stats[team]["chipBonus"] += 3

        log.info(
            f"GW{gw}: Bonus3 → "
            f"{team} +3 extra league points"
        )


# ─────────────────────────────────────────────
# MATCH RESULTS
# ─────────────────────────────────────────────

def build_match_result(
    gw: int,
    home: str,
    away: str,
    home_pts: int,
    away_pts: int,
    duel_result=None,
) -> dict:
    """
    Build a JSON-safe match result.

    This is used by the site to display actual scores instead of
    only fixtures.
    """

    winner = None

    if duel_result:

        duel_team, duel = duel_result

        if duel["myPts"] > duel["oppPts"]:
            winner = duel_team

        elif duel["oppPts"] > duel["myPts"]:
            winner = duel["opponent"]

        result_type = (
            "home_win"
            if winner == home
            else "away_win"
            if winner == away
            else "draw"
        )

        return {
            "gw": gw,
            "home": home,
            "away": away,
            "homePts": home_pts,
            "awayPts": away_pts,
            "result": result_type,
            "winner": winner,
            "type": "1v1",
            "duel": {
                "team": duel_team,
                "myPlayer": duel["myPlayer"],
                "oppPlayer": duel["oppPlayer"],
                "myPts": duel["myPts"],
                "oppPts": duel["oppPts"],
            },
        }

    if home_pts > away_pts:

        winner = home
        result_type = "home_win"

    elif away_pts > home_pts:

        winner = away
        result_type = "away_win"

    else:

        result_type = "draw"

    return {
        "gw": gw,
        "home": home,
        "away": away,
        "homePts": home_pts,
        "awayPts": away_pts,
        "result": result_type,
        "winner": winner,
        "type": "normal",
    }


# ─────────────────────────────────────────────
# PLAYER STANDINGS
# ─────────────────────────────────────────────

def calculate_player_standings(
    current_gw: int,
    fixtures: dict,
    league: dict,
    pts_cache: dict,
    transfers: dict,
) -> list[dict]:
    """
    Sum raw player points only for GWs where the player's team actually
    played. When an FPL account migration is configured for a slot,
    the points from BOTH the old and new entry id are summed under ONE
    row — it's the same real person.
    """

    def team_has_bye(
        team: str,
        gw: int,
    ) -> bool:

        for matchup in fixtures.get(
            gw,
            [],
        ):

            if team in matchup:

                return "BYE" in matchup

        return True

    player_totals = []

    for team_name, team_data in league.items():

        for player_name, current_id in team_data["players"].items():

            total = 0

            for gw in range(1, current_gw + 1):

                if team_has_bye(team_name, gw):
                    continue

                resolved_id = resolve_player_id_for_gw(
                    team_name, current_id, gw, transfers
                )

                if resolved_id is None:
                    continue

                pts = pts_cache.get((resolved_id, gw))

                if pts is not None:
                    total += pts

            player_totals.append({
                "name": player_name,
                "team": team_name,
                "points": total,
            })

    return sorted(
        player_totals,
        key=lambda p: -p["points"],
    )


# ─────────────────────────────────────────────
# OUTPUT
# ─────────────────────────────────────────────

def write_output(
    team_rows: list,
    player_rows: list,
    matches: list,
    transfer_adjustments: list,
    current_gw: int,
) -> None:
    """
    Write current_standings.json.

    If nothing changed except `last_updated`, the file is left untouched
    so no empty commit is produced.
    """

    OUTPUT_FILE.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    now = datetime.now(
        timezone.utc
    ).strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    payload = {
        "current_gw": current_gw,
        "last_updated": now,

        "teams": team_rows,

        "players": player_rows,

        "matches": matches,

        "transfer_adjustments": transfer_adjustments,
    }

    if OUTPUT_FILE.exists():
        try:
            with open(OUTPUT_FILE, encoding="utf-8") as file:
                old = json.load(file)

            old_cmp = {k: v for k, v in old.items() if k != "last_updated"}
            new_cmp = {k: v for k, v in payload.items() if k != "last_updated"}

            if old_cmp == new_cmp:
                log.info("No data change — keeping existing current_standings.json")
                return
        except (OSError, ValueError):
            pass

    with open(
        OUTPUT_FILE,
        "w",
        encoding="utf-8",
    ) as file:

        json.dump(
            payload,
            file,
            ensure_ascii=False,
            indent=2,
        )

    log.info(
        f"Written → {OUTPUT_FILE}"
    )


# ─────────────────────────────────────────────
# MAIN CALCULATOR
# ─────────────────────────────────────────────

def _run_with_shared_cache(
    current_gw: int,
    league: dict,
    fixtures: dict,
    chips: dict,
    transfers: dict,
) -> tuple[list, list, list]:
    """
    Calculate team standings and match results.

    Returns:
        (
            team_rows,
            match_results,
            transfer_adjustments
        )
    """

    team_names = list(
        league.keys()
    )

    stats = {
        team: {
            "played": 0,
            "won": 0,
            "draw": 0,
            "lost": 0,

            "gf": 0,
            "ga": 0,
            "gd": 0,

            "matchPts": 0,

            "bonus": 0,

            "chipBonus": 0,

            "total": 0,
        }
        for team in team_names
    }

    gw_team_pts = {}

    match_results = []
    transfer_adjustments = []

    for gw in range(
        1,
        current_gw + 1,
    ):

        matchups = fixtures.get(
            gw,
            [],
        )

        # ─────────────────────────────────
        # Finished GW with saved files?
        # → load points from gw_history, no FPL requests.
        # Otherwise fetch all picks in parallel + live points.
        # ─────────────────────────────────

        skip_fetch = False

        if not gw_needs_fetch(gw, current_gw):
            skip_fetch = load_cached_gw(gw, league, transfers)

            if skip_fetch:
                log.info(f"GW{gw}: loaded from saved history (no FPL requests)")

        live_points: dict[int, int] = {}

        if not skip_fetch:
            prefetch_gw_picks(gw, league, transfers)
            live_points = get_gw_live_points(gw)

        # ─────────────────────────────────
        # Record any transfer-cost adjustment
        # that applies to this GW (transparency log)
        # ─────────────────────────────────

        for team in team_names:
            details = get_transfer_details_for_gw(team, gw, transfers)
            if details:
                transfer_adjustments.append(details)

        # ─────────────────────────────────
        # Raw player points
        # ─────────────────────────────────

        raw_player_pts = {}

        for team in team_names:

            raw_player_pts[team] = (
                team_player_points_dict(
                    team,
                    gw,
                    league,
                    _shared_cache,
                    transfers,
                )
            )

        # ─────────────────────────────────
        # Adjusted team points
        # (double_player chip + transfer cost)
        # ─────────────────────────────────

        gw_team_pts[gw] = {}

        for team in team_names:

            gw_team_pts[gw][team] = (
                compute_adjusted_team_points(
                    team,
                    gw,
                    raw_player_pts,
                    chips,
                    transfers,
                )
            )

        # ─────────────────────────────────
        # Save GW history + lineups
        # (only for GWs fetched this run)
        # ─────────────────────────────────

        if not skip_fetch:

            gw_hist = {}

            for team in team_names:

                gw_hist[team] = {}

                for player_name, current_id in league[team]["players"].items():

                    resolved_id = resolve_player_id_for_gw(
                        team, current_id, gw, transfers
                    )

                    if resolved_id is None:
                        continue

                    resolved_name = resolve_player_name_for_gw(
                        team, player_name, current_id, gw, transfers
                    )

                    pts = _shared_cache.get((resolved_id, gw))

                    if pts is not None:

                        gw_hist[team][str(resolved_id)] = {
                            "player": resolved_name,
                            "points": pts,
                        }

            GW_HISTORY_DIR.mkdir(
                parents=True,
                exist_ok=True,
            )

            with open(
                GW_HISTORY_DIR / f"gw{gw}.json",
                "w",
                encoding="utf-8",
            ) as file:

                json.dump(
                    gw_hist,
                    file,
                    ensure_ascii=False,
                    indent=2,
                )

            gw_lineups = {}

            for team in team_names:

                gw_lineups[team] = {}

                for manager_name, current_id in league[team]["players"].items():

                    resolved_id = resolve_player_id_for_gw(
                        team, current_id, gw, transfers
                    )

                    if resolved_id is None:
                        log.warning(
                            f"GW{gw}: skipping lineup for {team} / "
                            f"{manager_name} — old_player_id not configured "
                            f"in player_transfers.json"
                        )
                        continue

                    resolved_name = resolve_player_name_for_gw(
                        team, manager_name, current_id, gw, transfers
                    )

                    lineup = get_player_gw_picks(resolved_id, gw, live_points)

                    if lineup is None:
                        log.warning(
                            f"GW{gw}: Could not fetch lineup for "
                            f"{team} / {resolved_name} (id={resolved_id})"
                        )
                        continue

                    lineup["manager"] = resolved_name
                    gw_lineups[team][str(resolved_id)] = lineup

            LINEUPS_DIR.mkdir(parents=True, exist_ok=True)
            lineup_file = LINEUPS_DIR / f"gw{gw}.json"

            with open(lineup_file, "w", encoding="utf-8") as file:
                json.dump(
                    gw_lineups,
                    file,
                    ensure_ascii=False,
                    indent=2,
                )

            log.info(f"GW{gw}: lineups written → {lineup_file}")

        # ─────────────────────────────────
        # Fixtures
        # ─────────────────────────────────

        log.info(
            f"GW{gw}: Processing "
            f"{len(matchups)} fixture(s)"
        )

        for matchup in matchups:

            if len(matchup) < 2:
                continue

            home, away = (
                matchup[0],
                matchup[1],
            )

            if (
                home == "BYE"
                or away == "BYE"
            ):
                continue

            home_pts = gw_team_pts[gw].get(home)
            away_pts = gw_team_pts[gw].get(away)

            if (
                home_pts is None
                or away_pts is None
            ):

                log.warning(
                    f"GW{gw}: Missing points "
                    f"for {home} vs {away} "
                    f"— skipping"
                )

                continue

            # ─────────────────────────────
            # Played
            # ─────────────────────────────

            stats[home]["played"] += 1
            stats[away]["played"] += 1

            # ─────────────────────────────
            # GF / GA
            # ─────────────────────────────

            stats[home]["gf"] += home_pts
            stats[home]["ga"] += away_pts

            stats[away]["gf"] += away_pts
            stats[away]["ga"] += home_pts

            # ─────────────────────────────
            # 1v1
            # ─────────────────────────────

            duel_result = get_1v1_duel_for_match(
                chips,
                fixtures,
                home,
                away,
                gw,
                raw_player_pts,
            )

            match_result = build_match_result(
                gw,
                home,
                away,
                home_pts,
                away_pts,
                duel_result,
            )

            match_results.append(
                match_result
            )

            # ─────────────────────────────
            # 1v1 RESULT
            # ─────────────────────────────

            if duel_result:

                duel_team, duel = duel_result

                if duel["myPts"] > duel["oppPts"]:

                    winner = duel_team
                    loser = duel["opponent"]

                    stats[winner]["won"] += 1
                    stats[winner]["matchPts"] += 3
                    stats[loser]["lost"] += 1

                    apply_bonus3_if_won(
                        chips,
                        winner,
                        gw,
                        stats,
                    )

                    log.info(
                        f"GW{gw}: 1v1 WIN → "
                        f"{winner} "
                        f"({duel['myPlayer']} "
                        f"{duel['myPts']}) vs "
                        f"{loser} "
                        f"({duel['oppPlayer']} "
                        f"{duel['oppPts']})"
                    )

                elif duel["oppPts"] > duel["myPts"]:

                    winner = duel["opponent"]
                    loser = duel_team

                    stats[winner]["won"] += 1
                    stats[winner]["matchPts"] += 3
                    stats[loser]["lost"] += 1

                    apply_bonus3_if_won(
                        chips,
                        winner,
                        gw,
                        stats,
                    )

                    log.info(
                        f"GW{gw}: 1v1 LOSS → "
                        f"{loser}; WIN → {winner}"
                    )

                else:

                    stats[home]["draw"] += 1
                    stats[home]["matchPts"] += 1

                    stats[away]["draw"] += 1
                    stats[away]["matchPts"] += 1

                    log.info(
                        f"GW{gw}: 1v1 DRAW → "
                        f"{home} vs {away} "
                        f"({duel['myPts']}-"
                        f"{duel['oppPts']})"
                    )

            # ─────────────────────────────
            # NORMAL RESULT
            # ─────────────────────────────

            elif home_pts > away_pts:

                stats[home]["won"] += 1
                stats[home]["matchPts"] += 3
                stats[away]["lost"] += 1

                apply_bonus3_if_won(
                    chips,
                    home,
                    gw,
                    stats,
                )

                log.info(
                    f"GW{gw}: "
                    f"{home} {home_pts} – "
                    f"{away_pts} {away} "
                    f"→ WIN {home}"
                )

            elif away_pts > home_pts:

                stats[away]["won"] += 1
                stats[away]["matchPts"] += 3
                stats[home]["lost"] += 1

                apply_bonus3_if_won(
                    chips,
                    away,
                    gw,
                    stats,
                )

                log.info(
                    f"GW{gw}: "
                    f"{home} {home_pts} – "
                    f"{away_pts} {away} "
                    f"→ WIN {away}"
                )

            else:

                stats[home]["draw"] += 1
                stats[home]["matchPts"] += 1

                stats[away]["draw"] += 1
                stats[away]["matchPts"] += 1

                log.info(
                    f"GW{gw}: "
                    f"{home} {home_pts} – "
                    f"{away_pts} {away} "
                    f"→ DRAW"
                )

    # ─────────────────────────────────────
    # FINAL TOTALS
    # ─────────────────────────────────────

    for team in team_names:

        stats[team]["gd"] = (
            stats[team]["gf"]
            - stats[team]["ga"]
        )

        stats[team]["total"] = (
            stats[team]["matchPts"]
            + stats[team]["chipBonus"]
        )

    # ─────────────────────────────────────
    # SORT
    # ─────────────────────────────────────

    sorted_teams = sorted(
        team_names,
        key=lambda team: (
            -stats[team]["total"],
            -stats[team]["gd"],
            -stats[team]["matchPts"],
            -stats[team]["gf"],
            -stats[team]["won"],
        ),
    )

    team_rows = [
        {
            "name": team,
            **stats[team],
        }
        for team in sorted_teams
    ]

    return team_rows, match_results, transfer_adjustments


# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────

def main():

    log.info("═" * 55)

    log.info(
        "El7amla Standings Updater — start"
        + (" (FULL RECOMPUTE)" if FULL_RECOMPUTE else "")
    )

    log.info("═" * 55)

    # ─────────────────────────────────────
    # 1. Detect current GW
    # ─────────────────────────────────────

    log.info(
        "Fetching current gameweek "
        "from FPL bootstrap…"
    )

    current_gw = get_current_gw()

    log.info(
        f"Current GW: {current_gw}"
    )

    # ─────────────────────────────────────
    # 2. Load local data
    # ─────────────────────────────────────

    league = load_league()
    fixtures = load_fixtures()
    chips = load_chips()
    transfers = load_player_transfers()

    validate_player_transfers(transfers)

    # ─────────────────────────────────────
    # 3. Respect league season length
    # ─────────────────────────────────────

    season_gws = sorted(
        fixtures
    )

    if not season_gws:

        raise RuntimeError(
            "fixtures.json contains "
            "no gameweeks"
        )

    season_max_gw = season_gws[-1]

    if current_gw > season_max_gw:

        log.info(
            f"Capping FPL GW "
            f"{current_gw} to league "
            f"season GW {season_max_gw}"
        )

        current_gw = season_max_gw

    # ─────────────────────────────────────
    # 4. Shared cache
    # ─────────────────────────────────────

    global _shared_cache, _entry_gw_cache

    _shared_cache = {}
    _entry_gw_cache = {}

    # ─────────────────────────────────────
    # 5. Calculate standings + matches
    # ─────────────────────────────────────

    team_rows, match_results, transfer_adjustments = (
        _run_with_shared_cache(
            current_gw,
            league,
            fixtures,
            chips,
            transfers,
        )
    )

    # ─────────────────────────────────────
    # 6. Player standings
    # ─────────────────────────────────────

    log.info(
        "Calculating player standings…"
    )

    player_rows = (
        calculate_player_standings(
            current_gw,
            fixtures,
            league,
            _shared_cache,
            transfers,
        )
    )

    # ─────────────────────────────────────
    # 7. Write JSON
    # ─────────────────────────────────────

    write_output(
        team_rows,
        player_rows,
        match_results,
        transfer_adjustments,
        current_gw,
    )

    log.info(
        f"Match results: "
        f"{len(match_results)}"
    )

    if transfer_adjustments:
        log.info(
            f"Transfer-cost adjustments applied: "
            f"{len(transfer_adjustments)}"
        )
        for adj in transfer_adjustments:
            log.info(
                f"  GW{adj['gw']} {adj['team']}: "
                f"{adj['transfers_made']} made, "
                f"{adj['free_transfers']} free, "
                f"{adj['charged_transfers']} charged "
                f"→ -{adj['transfer_cost']}"
            )

    log.info("═" * 55)
    log.info("Done ✓")
    log.info("═" * 55)


# ─────────────────────────────────────────────
# SHARED CACHE
# ─────────────────────────────────────────────

_shared_cache: dict = {}


# ─────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────

if __name__ == "__main__":
    main()
