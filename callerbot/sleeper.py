"""Cliente mínimo de la API pública de Sleeper (sin autenticación): equipos y quién está OTC en el draft."""
from __future__ import annotations

import logging

import httpx

from .fleaflicker import DraftState, FleaflickerError, Pick, Team

log = logging.getLogger(__name__)

API = "https://api.sleeper.app/v1"
PLATFORM = "SLEEPER"  # se guarda en la columna sport de la liga


class SleeperError(FleaflickerError):
    """Hereda de FleaflickerError para que el bot trate igual los fallos de las dos plataformas."""


def is_sleeper_id(league_id: int) -> bool:
    # Los IDs de Sleeper son números de 18-19 cifras; los de Fleaflicker, de 5-6.
    return league_id > 10**12


async def _get(client: httpx.AsyncClient, path: str):
    r = await client.get(f"{API}/{path}", timeout=20)
    if r.status_code != 200:
        raise SleeperError(f"Sleeper respondió {r.status_code}")
    data = r.json()
    if data is None:
        raise SleeperError("Sleeper no conoce esa liga")
    return data


async def fetch_teams(client: httpx.AsyncClient, league_id: int) -> tuple[dict, list[Team]]:
    """La liga y sus equipos (id = roster_id), con el display_name de Sleeper de cada dueño."""
    league = await _get(client, f"league/{league_id}")
    users = await _get(client, f"league/{league_id}/users")
    rosters = await _get(client, f"league/{league_id}/rosters")
    by_user = {u["user_id"]: u for u in users}
    teams = []
    for r in sorted(rosters, key=lambda r: r["roster_id"]):
        owner_ids = [r.get("owner_id"), *(r.get("co_owners") or [])]
        owners = [by_user[o].get("display_name") or by_user[o].get("username") for o in owner_ids if o in by_user]
        main = by_user.get(r.get("owner_id")) or {}
        name = (main.get("metadata") or {}).get("team_name") or main.get("display_name") or f"Equipo {r['roster_id']}"
        teams.append(Team(id=int(r["roster_id"]), name=name, owners=[o for o in owners if o]))
    return league, teams


def _slot_for(pick_no: int, teams: int, draft_type: str, reversal_round: int) -> tuple[int, int]:
    """Ronda y posición (1..teams) del pick número pick_no en un draft snake, linear o con 3rd round reversal."""
    rnd = (pick_no - 1) // teams + 1
    idx = (pick_no - 1) % teams
    reverse = False
    if draft_type == "snake":
        reverse = rnd % 2 == 0
        if reversal_round and rnd >= reversal_round:
            reverse = not reverse  # a partir de esa ronda se invierte el sentido una vez más
    return rnd, (teams - idx if reverse else idx + 1)


async def fetch_state(client: httpx.AsyncClient, league_id: int) -> DraftState:
    league, teams = await fetch_teams(client, league_id)
    by_roster = {t.id: t for t in teams}
    draft_id = league.get("draft_id")
    if not draft_id:
        return DraftState(teams=teams, on_the_clock=None, picks_made=0)
    draft = await _get(client, f"draft/{draft_id}")
    slots = {int(s): int(r) for s, r in (draft.get("slot_to_roster_id") or {}).items() if r is not None}
    for slot, roster_id in slots.items():
        if roster_id in by_roster:
            by_roster[roster_id].slot = slot
    teams.sort(key=lambda t: t.slot or 999)
    picks = await _get(client, f"draft/{draft_id}/picks")
    status = draft.get("status")
    settings = draft.get("settings") or {}
    n, rounds = int(settings.get("teams") or len(teams)), int(settings.get("rounds") or 0)
    made = len(picks)
    log.info("Sleeper liga %s draft %s: estado %s, %s picks hechos", league_id, draft_id, status, made)
    if status not in ("drafting", "paused") or not n or (rounds and made >= n * rounds):
        return DraftState(teams=teams, on_the_clock=None, picks_made=made)
    overall = made + 1
    rnd, slot = _slot_for(overall, n, draft.get("type") or "snake", int(settings.get("reversal_round") or 0))
    roster_id = slots.get(slot)
    # Picks traspasados: el dueño actual de esa ronda de ese equipo original.
    for tp in await _get(client, f"draft/{draft_id}/traded_picks"):
        if int(tp.get("round") or 0) == rnd and tp.get("roster_id") == roster_id:
            roster_id = tp.get("owner_id")
    team = by_roster.get(roster_id) or Team(id=roster_id or 0, name=f"Equipo {roster_id}")
    return DraftState(teams=teams, on_the_clock=Pick(overall=overall, round=rnd, slot=slot, team=team), picks_made=made)
