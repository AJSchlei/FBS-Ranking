#!/usr/bin/env python3
"""
Fetch a season of FBS results from CollegeFootballData.com into ranker CSV.

The output is exactly what fbs_ranker.py reads:

    date,home_team,home_score,away_team,away_score

Completed games are written with a home_ranked / away_ranked column marking
whether each side belongs in the rankings.  A game against an FCS or other
non-FBS opponent is kept, with that side marked unranked: it counts toward the
FBS team's record — which is how a loss to an FCS team shows up at all — while
the FCS team stays out of the game graph and out of the standings.

Games between two non-FBS teams are dropped; neither side would be ranked.

An API key is normally required (free, from
https://collegefootballdata.com/key).  Pass it with --api-key or, better, put
it in the CFBD_API_KEY environment variable so it stays out of your shell
history.  If no key is configured the request is still attempted, because
some environments authenticate on the caller's behalf and the key is not
visible to this process; the API's own 401/403 is what reports a missing
key, not a guess made before asking:

    export CFBD_API_KEY=...
    python fetch_games.py --year 2025 --out games_2025.csv
    python fbs_ranker.py games_2025.csv

Rematches:
    A conference championship game is often a rematch of a regular-season
    meeting.  Both meetings are written by default, because the ranker counts
    every meeting: a split series is 1-1 with points from both games.  The
    repeated pairs are listed so you can see them.  --on-duplicate can drop
    one of the meetings, or refuse the season outright, if you want that.

This script only reads from the API; it never writes anything back.
"""

import argparse
import csv
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

API_URL = "https://api.collegefootballdata.com/games"
TIMEOUT = 60


def fetch_games(year, season_type, api_key=None, url=API_URL, timeout=TIMEOUT):
    """Return the raw list of game dicts for a season from the CFBD API.

    *api_key* may be None.  Some environments authenticate outbound requests
    on the caller's behalf -- a proxy that attaches the credential, or a host
    where the endpoint needs none -- and in those the key is genuinely absent
    from the process.  Rather than guess which situation it is in, this sends
    the request and lets the API answer: a 401 or 403 is what says a key was
    needed, and only then is one demanded.
    """
    query = urllib.parse.urlencode({
        "year": year,
        "seasonType": season_type,
        "division": "fbs",
    })
    headers = {
        "Accept": "application/json",
        "User-Agent": "fbs-ranking/1.0",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(f"{url}?{query}", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            if api_key:
                raise SystemExit(
                    f"API rejected the key ({exc.code}). Check CFBD_API_KEY, or "
                    f"get a free key at https://collegefootballdata.com/key"
                ) from None
            raise SystemExit(
                f"API requires a key ({exc.code}) and none was supplied. Set "
                f"CFBD_API_KEY or pass --api-key. Free keys: "
                f"https://collegefootballdata.com/key"
            ) from None
        raise SystemExit(f"API request failed: HTTP {exc.code} {exc.reason}") from None
    except urllib.error.URLError as exc:
        raise SystemExit(f"Could not reach {url}: {exc.reason}") from None


def _first(record, *names):
    """Return the first present, non-None key among *names*.

    CFBD has served both camelCase and snake_case over the years, so accept
    either rather than breaking on a field rename.
    """
    for name in names:
        if record.get(name) is not None:
            return record[name]
    return None


def extract_fbs_games(raw_games):
    """Turn raw API records into ranker rows.

    Keeps every completed game with at least one FBS side, marking any non-FBS
    opponent unranked.  Returns (rows, skipped) where skipped counts why
    records were dropped.

    A side counts as FBS only when the API says so explicitly.  A blank or
    absent classification is not a quiet "probably FBS": CFBD labels the FBS
    and FCS teams it tracks, so the records with nothing in that field are the
    ones for opponents further down — NAIA and Division II schools that turn up
    as the visiting team on an FCS schedule.  Reading a blank as FBS let those
    into the rankings on a single game apiece, sitting in the 50s and 60s on a
    1-0 record with no group and no points.
    """
    rows = []
    skipped = {"not_final": 0, "no_fbs_side": 0, "missing_fields": 0,
               "unclassified": 0}

    for game in raw_games:
        home = _first(game, "homeTeam", "home_team")
        away = _first(game, "awayTeam", "away_team")
        home_score = _first(game, "homePoints", "home_points")
        away_score = _first(game, "awayPoints", "away_points")

        if not home or not away:
            skipped["missing_fields"] += 1
            continue
        if home_score is None or away_score is None:
            # Not played yet, or cancelled.
            skipped["not_final"] += 1
            continue

        home_div = _first(game, "homeClassification", "home_classification")
        away_div = _first(game, "awayClassification", "away_classification")
        # Only an explicit "fbs" counts.  See the note in the docstring.
        home_ranked = str(home_div).strip().lower() == "fbs" if home_div else False
        away_ranked = str(away_div).strip().lower() == "fbs" if away_div else False
        if not home_ranked and not away_ranked:
            if not home_div or not away_div:
                skipped["unclassified"] += 1
            else:
                skipped["no_fbs_side"] += 1
            continue

        start = _first(game, "startDate", "start_date") or ""
        rows.append({
            "date": str(start)[:10],
            "home_team": str(home).strip(),
            "home_score": int(home_score),
            "away_team": str(away).strip(),
            "away_score": int(away_score),
            "home_ranked": str(home_ranked).lower(),
            "away_ranked": str(away_ranked).lower(),
        })

    return rows, skipped


SNAPSHOTS = ("before-championships", "after-championships")


def is_conference_championship(game):
    """Is *game* an FBS conference championship game?

    CFBD files these as regular-season games and names them in the notes
    ("SEC Championship", "Edward Jones Big 12 Championship").  Both sides must
    be FBS and, where the API says, in the same conference: that excludes the
    FCS and lower-division playoffs, whose notes also say "Championship".
    """
    notes = str(_first(game, "notes") or "").lower()
    if "championship" not in notes:
        return False
    if str(_first(game, "seasonType", "season_type") or "regular").lower() != "regular":
        return False
    divisions = (_first(game, "homeClassification", "home_classification"),
                 _first(game, "awayClassification", "away_classification"))
    if any(str(d or "").strip().lower() != "fbs" for d in divisions):
        return False
    home_conf = _first(game, "homeConference", "home_conference")
    away_conf = _first(game, "awayConference", "away_conference")
    return not (home_conf and away_conf and home_conf != away_conf)


def apply_snapshot(raw_games, snapshot):
    """Cut a regular season at the conference championships.

    "after-championships" keeps every game through the last championship
    game's date and drops anything later -- Army-Navy, and any other game
    played after the postseason matchups were set.  "before-championships"
    does the same and also drops the championship games themselves.

    Returns (games, championships) where championships lists the title games
    found.  A season with none is returned unchanged.
    """
    championships = [g for g in raw_games if is_conference_championship(g)]
    if not championships:
        return list(raw_games), championships
    last = max(str(_first(g, "startDate", "start_date") or "")[:10]
               for g in championships)
    kept = [g for g in raw_games
            if str(_first(g, "startDate", "start_date") or "")[:10] <= last]
    if snapshot == "before-championships":
        kept = [g for g in kept if not is_conference_championship(g)]
    return kept, championships


def find_duplicate_pairs(rows):
    """Return {(team_a, team_b): [row, ...]} for pairs appearing more than once."""
    seen = {}
    for row in rows:
        pair = tuple(sorted((row["home_team"], row["away_team"])))
        seen.setdefault(pair, []).append(row)
    return {pair: games for pair, games in seen.items() if len(games) > 1}


def apply_duplicate_policy(rows, policy):
    """Drop repeated meetings according to *policy*.

    "combine" keeps every meeting and is a no-op; "keep_first" and
    "keep_last" reduce each repeated pair to a single game.
    """
    if policy == "combine":
        return list(rows)
    if policy == "keep_last":
        rows = list(reversed(rows))

    kept, seen = [], set()
    for row in rows:
        pair = tuple(sorted((row["home_team"], row["away_team"])))
        if pair in seen:
            continue
        seen.add(pair)
        kept.append(row)

    if policy == "keep_last":
        kept.reverse()
    return kept


def find_unranked_upsets(rows):
    """Games an unranked opponent won: the results most worth surfacing."""
    upsets = []
    for row in rows:
        home_ranked = row.get("home_ranked", "true") == "true"
        away_ranked = row.get("away_ranked", "true") == "true"
        if home_ranked == away_ranked:
            continue                       # both ranked, or neither
        if home_ranked and row["away_score"] > row["home_score"]:
            upsets.append((row, row["away_team"], row["home_team"]))
        elif away_ranked and row["home_score"] > row["away_score"]:
            upsets.append((row, row["home_team"], row["away_team"]))
    return upsets


def write_csv(rows, path):
    fields = ["date", "home_team", "home_score", "away_team", "away_score",
              "home_ranked", "away_ranked"]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="fetch_games",
        description="Fetch an FBS season from CollegeFootballData.com as ranker CSV.",
    )
    parser.add_argument("--year", type=int, required=True,
                        help="Season year, e.g. 2025")
    parser.add_argument("--out", "-o", required=True,
                        help="CSV file to write")
    parser.add_argument("--season-type", default="regular",
                        choices=["regular", "postseason", "both"],
                        help="Which games to fetch (default: regular)")
    parser.add_argument("--api-key",
                        help="CFBD API key (default: CFBD_API_KEY env var)")
    parser.add_argument("--on-duplicate", default="combine",
                        choices=["combine", "error", "keep_first", "keep_last"],
                        help="What to do when a pair of teams meets twice: "
                             "combine keeps both meetings (default, matching "
                             "the ranker), error refuses the season, "
                             "keep_first / keep_last drop one")
    parser.add_argument("--snapshot", choices=SNAPSHOTS,
                        help="Cut the regular season at the conference "
                             "championships: before-championships leaves them "
                             "out, after-championships includes them; either "
                             "drops games played after them, such as Army-Navy")
    args = parser.parse_args(argv)

    if args.snapshot and args.season_type != "regular":
        parser.error("--snapshot applies to --season-type regular only")

    api_key = args.api_key or os.environ.get("CFBD_API_KEY")
    if not api_key:
        # Not an error on its own.  Where the environment stores the
        # credential outside the process -- a proxy that attaches it, or an
        # endpoint that needs none -- refusing here would block a request
        # that would have succeeded.  The API decides, not this guess; a 401
        # or 403 comes back as a clear "set CFBD_API_KEY or pass --api-key".
        print("No CFBD_API_KEY found; sending unauthenticated requests. "
              "If the API needs a key it will say so.", file=sys.stderr)

    season_types = ["regular", "postseason"] if args.season_type == "both" \
        else [args.season_type]

    raw = []
    for season_type in season_types:
        print(f"Fetching {args.year} {season_type} games …")
        raw.extend(fetch_games(args.year, season_type, api_key))

    if args.snapshot:
        before = len(raw)
        raw, championships = apply_snapshot(raw, args.snapshot)
        if not championships:
            print("  No conference championship games found: the snapshot is "
                  "the whole regular season.", file=sys.stderr)
        else:
            print(f"  Snapshot {args.snapshot}: {len(championships)} conference "
                  f"championship game(s) found; dropped {before - len(raw)} "
                  f"record(s)")
            for game in sorted(championships,
                               key=lambda g: str(_first(g, "startDate", "start_date"))):
                print(f"    {str(_first(game, 'startDate', 'start_date'))[:10]}  "
                      f"{_first(game, 'notes')}")

    rows, skipped = extract_fbs_games(raw)
    unranked = sum(1 for r in rows
                   if "false" in (r["home_ranked"], r["away_ranked"]))
    print(f"  {len(raw)} records returned")
    print(f"  {len(rows)} completed games kept "
          f"({len(rows) - unranked} FBS-vs-FBS, {unranked} vs an unranked opponent)")
    print(f"  skipped: {skipped['not_final']} not final, "
          f"{skipped['no_fbs_side']} with no FBS side, "
          f"{skipped['unclassified']} with no FBS side and an unclassified "
          f"team, {skipped['missing_fields']} missing fields")

    if not rows and skipped["unclassified"]:
        print(f"\nNothing was kept: all {skipped['unclassified']} games were "
              f"dropped because neither side was explicitly classified 'fbs'."
              f"\nThe API response is missing its classification fields, so "
              f"there is no way to tell\nFBS teams from the rest. Nothing was "
              f"written.", file=sys.stderr)
        sys.exit(1)

    if not unranked:
        print("\n  WARNING: no games against an unranked opponent were found. "
              "\n  A full FBS season always has some, so the classification "
              "\n  fields may be missing from this response.", file=sys.stderr)

    upsets = find_unranked_upsets(rows)
    if upsets:
        print(f"\n{len(upsets)} loss(es) to an unranked opponent — "
              f"these count against the FBS team:")
        for row, winner, loser in sorted(upsets, key=lambda u: u[0]["date"]):
            ws = max(row["home_score"], row["away_score"])
            ls = min(row["home_score"], row["away_score"])
            print(f"  {row['date']}  {winner} {ws}-{ls} {loser}")

    duplicates = find_duplicate_pairs(rows)
    if duplicates:
        print(f"\n{len(duplicates)} pair(s) met more than once:")
        for (team_a, team_b), games in sorted(duplicates.items()):
            print(f"  {team_a} vs {team_b}")
            for game in games:
                print(f"    {game['date']}  {game['home_team']} "
                      f"{game['home_score']}-{game['away_score']} "
                      f"{game['away_team']}")

        if args.on_duplicate == "error":
            print(
                "\n--on-duplicate error was requested, so nothing was written."
                "\nDrop the flag to keep both meetings as a season series, or "
                "use\nkeep_first / keep_last to count only one of them.",
                file=sys.stderr,
            )
            return 1

        if args.on_duplicate == "combine":
            print("\nBoth meetings are kept: the ranker counts a split series "
                  "as 1-1\nwith points from both games.")
        else:
            before = len(rows)
            rows = apply_duplicate_policy(rows, args.on_duplicate)
            print(f"\nApplied --on-duplicate {args.on_duplicate}: "
                  f"dropped {before - len(rows)} game(s).")

    write_csv(rows, args.out)
    teams = {t for row in rows for t in (row["home_team"], row["away_team"])}
    print(f"\nWrote {len(rows)} games ({len(teams)} teams) to {args.out}")
    print(f"Next: python fbs_ranker.py {args.out} --output rankings_{args.year}.csv")
    return 0


if __name__ == "__main__":
    sys.exit(main())
