#!/usr/bin/env python3
"""TVC Sleeper sync: extracción segura y validación para TVC Stats Lab (Temporada 2026)."""
import argparse
import datetime as dt
import json
import random
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API = 'https://api.sleeper.app/v1'
LEAGUE_ID = '1322389661489856512'
EXPECTED_SEASON = '2026'
EXPECTED_TEAMS = 12


def fetch_json(path: str):
    url = API + path
    retries = 5
    for attempt in range(1, retries + 1):
        try:
            print(f'Consultando {path} (intento {attempt}/{retries})', flush=True)
            req = urllib.request.Request(
                url,
                headers={
                    'User-Agent': 'TVC-Stats-Lab/1.0',
                    'Accept': 'application/json',
                },
            )
            with urllib.request.urlopen(req, timeout=45) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            retryable = exc.code in (429, 500, 502, 503, 504)
            print(f'HTTP {exc.code} en {path}', file=sys.stderr, flush=True)
            if not retryable or attempt == retries:
                raise RuntimeError(
                    f'Sleeper respondió HTTP {exc.code} en {path} tras {attempt} intento(s)'
                ) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            print(f'Fallo de red en {path}: {exc}', file=sys.stderr, flush=True)
            if attempt == retries:
                raise RuntimeError(
                    f'No se pudo consultar {path} tras {retries} intentos'
                ) from exc
        wait = min(2 ** attempt + random.uniform(0, 1), 18)
        print(f'Reintentando en {wait:.1f}s...', flush=True)
        time.sleep(wait)
    raise RuntimeError(f'No se pudo consultar {path}')


def load_players_catalog(cache_path: Path, max_age_days: int = 7) -> dict:
    """Descarga y cachea el catálogo de jugadores NFL de Sleeper."""
    if cache_path.exists():
        age_seconds = time.time() - cache_path.stat().st_mtime
        if age_seconds < max_age_days * 86400:
            print(f'Usando catálogo de jugadores en caché: {cache_path}', flush=True)
            with cache_path.open('r', encoding='utf-8') as f:
                return json.load(f)

    print('Descargando catálogo /players/nfl (puede tardar unos segundos)...', flush=True)
    raw_players = fetch_json('/players/nfl')
    slim_players = {}
    for pid, info in raw_players.items():
        if not isinstance(info, dict):
            continue
        slim_players[pid] = {
            'full_name': info.get('full_name') or f"{info.get('first_name', '')} {info.get('last_name', '')}".strip() or pid,
            'position': info.get('position'),
            'team': info.get('team'),
            'status': info.get('status'),
            'injury_status': info.get('injury_status'),
        }

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(slim_players, ensure_ascii=False), encoding='utf-8')
    return slim_players


def is_valid_number(val) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def build_player_details(player_ids: list, points_map: dict, catalog: dict) -> list:
    details = []
    for pid in player_ids:
        meta = catalog.get(str(pid), {})
        pts = points_map.get(str(pid))
        details.append({
            'player_id': str(pid),
            'name': meta.get('full_name', str(pid)),
            'position': meta.get('position'),
            'nfl_team': meta.get('team'),
            'points': pts if is_valid_number(pts) else None,
        })
    return details


def run(output_file: Path, cache_file: Path, skip_players: bool = False):
    nfl_state = fetch_json('/state/nfl')
    league = fetch_json(f'/league/{LEAGUE_ID}')
    users = fetch_json(f'/league/{LEAGUE_ID}/users')
    rosters = fetch_json(f'/league/{LEAGUE_ID}/rosters')

    season = str(league.get('season'))
    if season != EXPECTED_SEASON:
        raise ValueError(
            f'La liga ({season}) no corresponde a la temporada {EXPECTED_SEASON}; se cancela.'
        )

    catalog = {} if skip_players else load_players_catalog(cache_file)

    user_by_id = {u['user_id']: u for u in users}
    roster_by_id = {r['roster_id']: r for r in rosters}

    # Determinar hasta qué jornada consultar
    settings = league.get('settings') or {}
    last_scored = int(settings.get('last_scored_leg') or 0)
    state_week = int(nfl_state.get('week') or 0) if str(nfl_state.get('season')) == EXPECTED_SEASON else 0
    max_week_to_check = min(max(last_scored, state_week, 1), 18)

    results = []
    complete_weeks = []
    pending_weeks = []

    for week in range(1, max_week_to_check + 1):
        rows = fetch_json(f'/league/{LEAGUE_ID}/matchups/{week}')
        if not rows:
            pending_weeks.append({'week': week, 'reason': 'Sin datos devueltos por la API'})
            continue

        by_matchup = {}
        unassigned = []
        for row in rows:
            mid = row.get('matchup_id')
            if mid is not None:
                by_matchup.setdefault(mid, []).append(row)
            else:
                unassigned.append(row)

        expected_pairs = EXPECTED_TEAMS // 2
        week_is_complete = (
            week <= last_scored
            and len(unassigned) == 0
            and len(by_matchup) == expected_pairs
            and len(rows) == EXPECTED_TEAMS
            and all(
                len(group) == 2
                and all(is_valid_number(r.get('points')) for r in group)
                for group in by_matchup.values()
            )
        )

        if week_is_complete:
            complete_weeks.append(week)
            week_status = 'complete'
        else:
            reason = (
                'Jornada en curso o aún no marcada como finalizada en Sleeper'
                if week > last_scored
                else f'Estructura incompleta ({len(rows)} rosters, {len(by_matchup)} matchups)'
            )
            pending_weeks.append({'week': week, 'reason': reason})
            week_status = 'pending'

        # Procesar enfrentamientos emparejados (completos o pendientes)
        for matchup_id, group in sorted(by_matchup.items(), key=lambda p: str(p[0])):
            ordered_group = sorted(group, key=lambda r: r['roster_id'])
            for idx, own in enumerate(ordered_group):
                rival = ordered_group[1 - idx] if len(ordered_group) == 2 else {}
                roster = roster_by_id.get(own['roster_id'], {})
                owner_id = roster.get('owner_id')
                user = user_by_id.get(owner_id, {})

                team_name = (
                    (roster.get('metadata') or {}).get('team_name')
                    or (user.get('metadata') or {}).get('team_name')
                    or user.get('display_name')
                    or f"Roster {own['roster_id']}"
                )

                starters = [str(p) for p in (own.get('starters') or []) if p and str(p) != '0']
                all_players = [str(p) for p in (own.get('players') or []) if p and str(p) != '0']
                starters_set = set(starters)
                bench = [p for p in all_players if p not in starters_set]

                players_points = own.get('players_points') or {}
                starters_detail = build_player_details(starters, players_points, catalog)
                bench_detail = build_player_details(bench, players_points, catalog)

                bench_points = round(
                    sum(p['points'] for p in bench_detail if is_valid_number(p['points'])), 2
                )

                results.append({
                    'season': int(EXPECTED_SEASON),
                    'week': week,
                    'status': week_status,
                    'matchup_id': matchup_id,
                    'roster_id': own['roster_id'],
                    'owner_id': owner_id,
                    'manager_username': user.get('username'),
                    'manager_display_name': user.get('display_name'),
                    'team_name': team_name,
                    'opponent_roster_id': rival.get('roster_id'),
                    'points': own.get('points') if is_valid_number(own.get('points')) else None,
                    'custom_points': own.get('custom_points'),
                    'opponent_points': rival.get('points') if is_valid_number(rival.get('points')) else None,
                    'bench_points': bench_points,
                    'starters': starters,
                    'bench': bench,
                    'players': all_players,
                    'starters_detail': starters_detail,
                    'bench_detail': bench_detail,
                    'players_points': players_points,
                })

    results.sort(key=lambda x: (x['week'], x['roster_id']))

    # Validación de unicidad
    keys = [(x['season'], x['week'], x['roster_id']) for x in results]
    if len(keys) != len(set(keys)):
        raise ValueError('Se detectaron registros duplicados (season, week, roster_id); abortando.')

    # Resumen estructurado de equipos y managers
    teams_summary = []
    for r in sorted(rosters, key=lambda x: x['roster_id']):
        u = user_by_id.get(r.get('owner_id'), {})
        teams_summary.append({
            'roster_id': r['roster_id'],
            'owner_id': r.get('owner_id'),
            'manager_username': u.get('username'),
            'manager_display_name': u.get('display_name'),
            'team_name': (
                (r.get('metadata') or {}).get('team_name')
                or (u.get('metadata') or {}).get('team_name')
                or u.get('display_name')
                or f"Roster {r['roster_id']}"
            ),
            'division': (r.get('settings') or {}).get('division'),
            'wins': (r.get('settings') or {}).get('wins', 0),
            'losses': (r.get('settings') or {}).get('losses', 0),
            'ties': (r.get('settings') or {}).get('ties', 0),
            'fpts': (r.get('settings') or {}).get('fpts', 0),
            'fpts_decimal': (r.get('settings') or {}).get('fpts_decimal', 0),
            'fpts_against': (r.get('settings') or {}).get('fpts_against', 0),
            'fpts_against_decimal': (r.get('settings') or {}).get('fpts_against_decimal', 0),
        })

    payload = {
        'schema_version': 2,
        'source': 'Sleeper API',
        'generated_at_utc': dt.datetime.now(dt.timezone.utc).isoformat(),
        'nfl_state': {
            'season': nfl_state.get('season'),
            'season_type': nfl_state.get('season_type'),
            'week': nfl_state.get('week'),
        },
        'league': {
            'league_id': LEAGUE_ID,
            'name': league.get('name'),
            'season': int(EXPECTED_SEASON),
            'status': league.get('status'),
            'total_rosters': league.get('total_rosters'),
            'previous_league_id': league.get('previous_league_id'),
            'roster_positions': league.get('roster_positions'),
            'scoring_settings': league.get('scoring_settings'),
            'last_scored_leg': last_scored,
        },
        'teams': teams_summary,
        'summary': {
            'complete_weeks': sorted(complete_weeks),
            'pending_weeks': pending_weeks,
            'total_complete_weeks': len(complete_weeks),
            'total_pending_weeks': len(pending_weeks),
            'total_matchups': len(results) // 2,
            'total_team_week_rows': len(results),
        },
        'results': results,
    }

    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    print('\n--- EXTRACCIÓN COMPLETADA ---')
    print(f'Archivo generado: {output_file}')
    print(f'Liga: {league.get("name")} ({LEAGUE_ID}) - Temporada {season}')
    print(f'Jornadas completas ({len(complete_weeks)}): {sorted(complete_weeks)}')
    print(f'Jornadas pendientes ({len(pending_weeks)}): {[p["week"] for p in pending_weeks]}')
    print(f'Enfrentamientos registrados: {len(results) // 2}')
    print(f'Registros equipo-semana: {len(results)}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Sincronizador TVC Deportes - Sleeper API 2026')
    parser.add_argument('--output', default='data/sleeper_2026.json', help='Ruta del archivo JSON de salida')
    parser.add_argument('--cache', default='data/players_nfl_cache.json', help='Ruta de caché de jugadores NFL')
    parser.add_argument('--skip-players', action='store_true', help='Omitir descarga de catálogo de jugadores')
    args = parser.parse_args()

    try:
        run(Path(args.output), Path(args.cache), skip_players=args.skip_players)
    except Exception as exc:
        print(f'ERROR de sincronización: {exc}', file=sys.stderr)
        sys.exit(1)
