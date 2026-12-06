import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from statistics import mean
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

YAHOO = "https://football.fantasysports.yahoo.com/college/pickdistribution?type=s"
ESPN = "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard"
CENTRAL = ZoneInfo("America/Chicago")
FEED = Path("data/slates.json")
ALIASES = {"miamifl": "miami", "sanjosest": "sanjosestate",
           "hawaii": "hawaii", "louisianalafayette": "louisiana",
           "northcarolinastate": "ncstate", "connecticut": "uconn",
           "massachusetts": "umass", "olemiss": "mississippi"}


def request(url):
    with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=25) as response:
        return response.read().decode("utf-8")


class Distribution(HTMLParser):
    def __init__(self):
        super().__init__()
        self.blocks = []
        self.block = None
        self.field = None
        self.text = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if tag == "dl" and ("favorite" in classes or "underdog" in classes):
            self.block = {"favorite": "favorite" in classes}
        if self.block is None:
            return
        if tag == "dd":
            self.field = next((x for x in ("team", "percent") if x in classes), None)
            self.text = []
        if tag == "a" and self.field == "team":
            self.block["slug"] = attrs.get("href", "").rstrip("/").rsplit("/", 1)[-1]

    def handle_data(self, data):
        if self.field:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag == "dd" and self.field:
            self.block[self.field] = " ".join("".join(self.text).split())
            self.field = None
        if tag == "dl" and self.block is not None:
            self.blocks.append(self.block)
            self.block = None


def parse_slate(html, requested_week):
    parser = Distribution()
    parser.feed(html)
    if not parser.blocks or len(parser.blocks) % 2:
        raise ValueError("Yahoo matchup blocks missing or incomplete")
    games = []
    for index in range(0, len(parser.blocks), 2):
        favorite, dog = parser.blocks[index:index + 2]
        if not favorite["favorite"] or dog["favorite"] or not all(x.get("slug") for x in (favorite, dog)):
            raise ValueError("Unexpected Yahoo matchup structure")

        def team(block):
            raw = block.get("team", "")
            line = re.search(r"\(\s*([+\-−]?\d+(?:\.\d+)?)\s*(?:pts?)?\s*\)\s*$", raw)
            name = raw[:line.start()].strip() if line else re.sub(r"\s*\((?:pk|pick.?em)\)\s*$", "", raw, flags=re.I).strip()
            return name.lstrip("@ "), float(line[1].replace("−", "-")) if line else None

        name, spread = team(favorite)
        opponent, opposite = team(dog)
        if spread is not None and (spread > 0 or (opposite is not None and opposite != -spread)):
            raise ValueError("Yahoo spread sides do not balance")
        games.append(dict(favorite=name, underdog=opponent, spread=spread,
                          favorite_slug=favorite["slug"], underdog_slug=dog["slug"],
                          crowd=[favorite.get("percent"), dog.get("percent")]))
    menu = re.search(r'<ul\b[^>]*\bid=["\x27]ysf-tertiary-week["\x27][^>]*>(.*?)</ul>', html, re.I | re.S)
    current = re.search(r'<li\b[^>]*class=["\x27][^"\x27]*\bselected\b[^"\x27]*["\x27][^>]*>\s*<a[^>]*>\s*<span[^>]*>\s*(\d+)\s*</span>', menu[1], re.I) if menu else None
    if current and int(current[1]) != requested_week:
        raise ValueError("Yahoo returned a different selected week")
    return games


def normalize(value):
    key = re.sub("[^a-z0-9]", "", value.lower())
    return ALIASES.get(key, key)


def team_keys(team):
    names = [team.get("slug", ""), team.get("location", ""), team.get("displayName", "")]
    slugs = [re.sub(r"^\d+-", "", name) for name in names]
    return {normalize(name) for name in names + slugs if name}


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def event_data(events):
    for event in events:
        competitions = event.get("competitions", [])
        if not competitions:
            continue
        comp = competitions[0]
        sides = comp.get("competitors", [])
        if len(sides) != 2:
            continue
        yield event, sides, comp


def winner(edge, favorite, underdog):
    return favorite if edge > 0 else underdog if edge < 0 else None


def projections(history, favorite, underdog, cutoff, home_advantage):
    def previous(team):
        return sorted((x for x in history[team] if x[0] < cutoff), reverse=True)[:10]

    f, u = previous(favorite), previous(underdog)
    if min(len(f), len(u)) < 3:
        return None
    difference = lambda a, b: mean(x[1] - x[2] for x in a) - mean(x[1] - x[2] for x in b)
    margin = difference(f, u) * .65
    offense = mean(x[1] for x in f) - mean(x[1] for x in u)
    defense = mean(x[2] for x in u) - mean(x[2] for x in f)
    return [round(x + home_advantage, 1) for x in
            (margin, .45 * offense + .75 * defense, .65 * difference(f[:4], u[:4]))]


def grade(pick, favorite, spread, margin):
    if pick is None or margin is None:
        return None
    edge = margin + spread
    return "push" if edge == 0 else "win" if (edge > 0) == (pick == favorite) else "loss"


def enrich(games, events, now, prior):
    history = defaultdict(list)
    for event, sides, _ in event_data(events):
        if event["status"]["type"]["state"] != "post" or not event["status"]["type"].get("completed"):
            continue
        for team, other in (sides, sides[::-1]):
            if str(team.get("score", "")).isdigit() and str(other.get("score", "")).isdigit():
                history[team["team"]["id"]].append((instant(event["date"]) + timedelta(hours=5),
                                                    int(team["score"]), int(other["score"])))
    records = {game["event_id"]: game for game in prior if game.get("event_id")}
    matches = list(event_data(events))
    for game in games:
        fkey, ukey = (normalize(game[x]) for x in ("favorite_slug", "underdog_slug"))
        possibilities = [(event, f, u, comp) for event, sides, comp in matches
                         for f, u in (sides, sides[::-1])
                         if fkey in team_keys(f["team"]) and ukey in team_keys(u["team"])]
        if len(possibilities) != 1:
            continue
        event, f, u, comp = possibilities[0]
        state = event["status"]["type"]
        kickoff = instant(event["date"])
        game.update(event_id=event["id"], kickoff=kickoff.isoformat())
        favorite, dog = f["team"]["id"], u["team"]["id"]
        game.update(favorite_id=favorite, underdog_id=dog)
        old = records.get(event["id"], {})
        adv = 0 if comp.get("neutralSite") else 2.5 if f["homeAway"] == "home" else -2.5
        pregame = now < kickoff and state.get("state") == "pre" and event.get("timeValid") is not False and comp.get("timeValid") is not False
        kickoff_local = kickoff.astimezone(CENTRAL)
        thursday = kickoff_local.date() - timedelta(days=(kickoff_local.weekday() - 3) % 7)
        local = now.astimezone(CENTRAL)
        final = (int(f["score"]) - int(u["score"])
                 if state.get("completed") and str(f.get("score", "")).isdigit()
                 and str(u.get("score", "")).isdigit() else None)
        for key in ("first", "thursday", "saturday"):
            if old.get(key):
                game[key] = old[key]
        line = game["spread"]
        models = projections(history, favorite, dog, min(kickoff, now), adv)
        if line is not None and models is not None:
            def record(reference):
                spread = reference["spread"] if reference["favorite"] == favorite else -reference["spread"]
                votes = [winner(x + spread, favorite, dog) for x in models]
                majority = next((side for side in (favorite, dog) if votes.count(side) >= 2), None)
                return dict(spread=reference["spread"], favorite=reference["favorite"],
                            pick=votes[0], majority=majority, models=models,
                            time=now.isoformat())

            reference = {"spread": line, "favorite": favorite}
            if pregame:
                game.setdefault("first", record(reference))
                if local.date() == thursday and local.hour >= 17:
                    game.setdefault("thursday", record(reference))
                if game.get("thursday") and local.weekday() == 5 and local.date() == thursday + timedelta(days=2) and 6 <= local.hour < 12:
                    game.setdefault("saturday", record(game["thursday"]))
            game["models"] = models
        for key in ("first", "thursday", "saturday"):
            rec = game.get(key)
            if rec:
                margin = final if rec["favorite"] == favorite or final is None else -final
                if margin is not None:
                    rec["result"] = grade(rec["pick"], rec["favorite"], rec["spread"], margin)
                    rec["majority_result"] = grade(rec.get("majority"), rec["favorite"], rec["spread"], margin)
        if final is not None:
            game["final_margin"] = final
    return games


def scoreboard(year):
    start, stop = datetime(year, 8, 1).date(), datetime(year + 1, 1, 10).date()
    days = (stop - start).days
    events = {}
    for offset in range(0, days, 14):
        lo = start + timedelta(days=offset)
        hi = min(stop, lo + timedelta(days=13))
        url = f"{ESPN}?groups=80&limit=300&dates={lo:%Y%m%d}-{hi:%Y%m%d}"
        try:
            events.update((e["id"], e) for e in json.loads(request(url))["events"])
        except (OSError, ValueError, KeyError) as error:
            print(f"ESPN scoreboard {lo} to {hi}: {error}")
    return list(events.values())


def main():
    args = argparse.ArgumentParser()
    args.add_argument("--week", type=int, choices=range(1, 15))
    args.add_argument("--all", action="store_true")
    options = args.parse_args()
    now = datetime.now(timezone.utc)
    year = now.astimezone(CENTRAL).year
    if now.astimezone(CENTRAL).month <= 7:
        year -= 1
    payload = json.loads(FEED.read_text()) if FEED.exists() else {"seasons": {}}
    weeks = payload["seasons"].setdefault(str(year), {})
    if options.all:
        targets = range(1, 15)
    elif options.week:
        targets = [options.week]
    else:
        html = request(YAHOO)
        offered = re.findall(r'pickdistribution\?[^"\s<>]*?week=(\d+)', html)
        if not offered:
            raise ValueError("Could not identify the latest Yahoo week; run manually with a week")
        latest = min(14, max(map(int, offered)))
        targets = sorted(set(map(int, weeks)) | {latest})
    espn = scoreboard(year)
    updated = 0
    for week in targets:
        key = str(week)
        prior = weeks.get(key, {}).get("games", [])
        try:
            games = parse_slate(request(f"{YAHOO}&week={week}"), week)
            archived = {(g["favorite_slug"], g["underdog_slug"]): g for g in prior}
            for game in games:
                existing = archived.get((game["favorite_slug"], game["underdog_slug"]), {})
                for field in ("event_id", "favorite_id", "underdog_id", "kickoff", "models",
                              "first", "thursday", "saturday", "final_margin"):
                    if field in existing:
                        game[field] = existing[field]
            weeks[key] = {"source": "Yahoo public pick distribution", "retrieved": now.isoformat(),
                          "games": enrich(games, espn, now, prior)}
            updated += 1
        except (OSError, ValueError, KeyError) as error:
            print(f"Week {week}: {error}")
            if prior:
                enrich(prior, espn, now, prior)
    if not updated and not any(weeks.values()):
        raise SystemExit("No Yahoo weeks could be retrieved.")
    if not updated:
        print("No Yahoo weeks refreshed; updating available scores only.")
    FEED.parent.mkdir(exist_ok=True)
    FEED.write_text(json.dumps(payload, indent=2) + "\n")


if __name__ == "__main__":
    main()
