import re
import unicodedata
import logging
from datetime import datetime, timezone
from typing import Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
NBA_TZ = ZoneInfo("America/New_York")

NBA_TEAMS = {
    "atlanta hawks": "ATL",
    "boston celtics": "BOS",
    "brooklyn nets": "BKN",
    "charlotte hornets": "CHA",
    "chicago bulls": "CHI",
    "cleveland cavaliers": "CLE",
    "dallas mavericks": "DAL",
    "denver nuggets": "DEN",
    "detroit pistons": "DET",
    "golden state warriors": "GSW",
    "houston rockets": "HOU",
    "indiana pacers": "IND",
    "la clippers": "LAC",
    "los angeles clippers": "LAC",
    "la lakers": "LAL",
    "los angeles lakers": "LAL",
    "memphis grizzlies": "MEM",
    "miami heat": "MIA",
    "milwaukee bucks": "MIL",
    "minnesota timberwolves": "MIN",
    "new orleans pelicans": "NOP",
    "new york knicks": "NYK",
    "oklahoma city thunder": "OKC",
    "orlando magic": "ORL",
    "philadelphia 76ers": "PHI",
    "philadelphia sixers": "PHI",
    "phoenix suns": "PHX",
    "portland trail blazers": "POR",
    "sacramento kings": "SAC",
    "san antonio spurs": "SAS",
    "toronto raptors": "TOR",
    "utah jazz": "UTA",
    "washington wizards": "WAS",
}

ABBR_TO_NAME = {
    "ATL": "Atlanta Hawks",
    "BOS": "Boston Celtics",
    "BKN": "Brooklyn Nets",
    "CHA": "Charlotte Hornets",
    "CHI": "Chicago Bulls",
    "CLE": "Cleveland Cavaliers",
    "DAL": "Dallas Mavericks",
    "DEN": "Denver Nuggets",
    "DET": "Detroit Pistons",
    "GSW": "Golden State Warriors",
    "HOU": "Houston Rockets",
    "IND": "Indiana Pacers",
    "LAC": "LA Clippers",
    "LAL": "Los Angeles Lakers",
    "MEM": "Memphis Grizzlies",
    "MIA": "Miami Heat",
    "MIL": "Milwaukee Bucks",
    "MIN": "Minnesota Timberwolves",
    "NOP": "New Orleans Pelicans",
    "NYK": "New York Knicks",
    "OKC": "Oklahoma City Thunder",
    "ORL": "Orlando Magic",
    "PHI": "Philadelphia 76ers",
    "PHX": "Phoenix Suns",
    "POR": "Portland Trail Blazers",
    "SAC": "Sacramento Kings",
    "SAS": "San Antonio Spurs",
    "TOR": "Toronto Raptors",
    "UTA": "Utah Jazz",
    "WAS": "Washington Wizards",
}

ESPN_ABBR_MAP = {
    "GS": "GSW",
    "NO": "NOP",
    "NY": "NYK",
    "SA": "SAS",
    "UTAH": "UTA",
    "WSH": "WAS",
    "PHO": "PHX",
    "BKN": "BKN",
    "CHA": "CHA",
}


def strip_accents(text: str) -> str:
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def normalize_name(text: str) -> str:
    t = strip_accents(text or "").lower().strip()
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def team_to_abbr(name: str) -> str:
    if not name:
        return ""
    up = name.strip().upper()
    if up in ABBR_TO_NAME:
        return up
    if up in ESPN_ABBR_MAP:
        return ESPN_ABBR_MAP[up]
    norm = normalize_name(name)
    if norm in NBA_TEAMS:
        return NBA_TEAMS[norm]
    for full, abbr in NBA_TEAMS.items():
        if full in norm or norm in full:
            return abbr
        nickname = full.split()[-1]
        if nickname in norm.split():
            return abbr
    return ""


def normalize_date(date_str: Optional[str]) -> str:
    """Normaliza fechas de eventos a ``YYYY-MM-DD`` en hora ET.

    Acepta ISO-8601, ``YYYYMMDD``, epoch (s/ms) o vacio. Si no se puede
    interpretar, avisa en log y usa la fecha ET actual.
    """
    if date_str:
        raw = str(date_str).strip()
        if re.fullmatch(r"\d{8}", raw):
            return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
        if re.match(r"^\d{10}(\d{3})?$", raw):
            value = int(raw)
            if value > 10_000_000_000:
                value /= 1000.0
            try:
                dt = datetime.fromtimestamp(value, tz=timezone.utc).astimezone(NBA_TZ)
                return dt.date().isoformat()
            except (OverflowError, OSError, ValueError):
                pass
        iso = raw.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=NBA_TZ)
            return dt.astimezone(NBA_TZ).date().isoformat()
        except ValueError:
            pass
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%m/%d/%Y"):
            try:
                dt = datetime.strptime(raw[:19], fmt).replace(tzinfo=NBA_TZ)
                return dt.date().isoformat()
            except ValueError:
                continue
        logger.warning("[teams] fecha no interpretable %r; uso fecha ET actual", date_str)
    return datetime.now(NBA_TZ).date().isoformat()


def make_match_key(team_a: str, team_b: str, date_str: Optional[str] = None) -> str:
    """Clave de partido con fecha para evitar colisiones entre jornadas.

    v2.2 generaba ``ATL_vs_BOS``; un partido el 1 y otro el 15 de diciembre
    colisionaban. v3.2 añade ``YYYY-MM-DD``.
    """
    a = team_to_abbr(team_a) or normalize_name(team_a)
    b = team_to_abbr(team_b) or normalize_name(team_b)
    pair = sorted([a, b])
    return f"{pair[0]}_vs_{pair[1]}_{normalize_date(date_str)}"


def parse_match_teams(event_name: str) -> Tuple[str, str]:
    if not event_name:
        return "", ""
    for sep in [" - ", " vs ", " @ ", " vs. ", " v "]:
        if sep in event_name:
            parts = event_name.split(sep, 1)
            return parts[0].strip(), parts[1].strip()
    return event_name.strip(), ""
