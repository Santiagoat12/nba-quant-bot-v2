"""Catalogo canonico de jugadores NBA y matching difuso.

v2.2 hacia ``normalize_name`` y comparaba strings. Eso fallaba con acentos,
sufijos (Jr./III), nombres cortos y cambios de grafia entre casas de apuestas.

Este modulo expone:
- ``ALIASES``: al menos 150 alias normalizados -> nombre canonico.
- ``canonical_player(name)``: resuelve alias exacto.
- ``match_player(name, candidates, threshold=0.88)``: fuzzy matching seguro;
  devuelve ``None`` si es ambiguo.
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from utils.teams import normalize_name

# Nombres canonicos (grafia de display). La mayoria son jugadores relevantes
# de temporadas recientes; tambien leyendas para cubrir contenido historico.
NBA_PLAYERS: Tuple[str, ...] = (
    "LeBron James",
    "Anthony Davis",
    "Luka Dončić",
    "Kyrie Irving",
    "Stephen Curry",
    "Klay Thompson",
    "Draymond Green",
    "Jimmy Butler",
    "Bam Adebayo",
    "Giannis Antetokounmpo",
    "Damian Lillard",
    "Jayson Tatum",
    "Jaylen Brown",
    "Joel Embiid",
    "Tyrese Maxey",
    "Paul George",
    "Kawhi Leonard",
    "James Harden",
    "Nikola Jokić",
    "Jamal Murray",
    "Shai Gilgeous-Alexander",
    "Chet Holmgren",
    "Jalen Williams",
    "Anthony Edwards",
    "Rudy Gobert",
    "Karl-Anthony Towns",
    "Jalen Brunson",
    "Mikal Bridges",
    "Devin Booker",
    "Kevin Durant",
    "Bradley Beal",
    "Zion Williamson",
    "Brandon Ingram",
    "Ja Morant",
    "Jaren Jackson Jr.",
    "Desmond Bane",
    "Trae Young",
    "Dejounte Murray",
    "LaMelo Ball",
    "Miles Bridges",
    "Paolo Banchero",
    "Franz Wagner",
    "Cade Cunningham",
    "Jaden Ivey",
    "Evan Mobley",
    "Donovan Mitchell",
    "Darius Garland",
    "Tyrese Haliburton",
    "Pascal Siakam",
    "Scottie Barnes",
    "RJ Barrett",
    "Immanuel Quickley",
    "Fred VanVleet",
    "Alperen Sengun",
    "Amen Thompson",
    "Ausar Thompson",
    "Jalen Green",
    "De'Aaron Fox",
    "Domantas Sabonis",
    "Keegan Murray",
    "Lauri Markkanen",
    "Walker Kessler",
    "Victor Wembanyama",
    "Jeremy Sochan",
    "Deandre Ayton",
    "Anfernee Simons",
    "Scoot Henderson",
    "Shaedon Sharpe",
    "Jusuf Nurkić",
    "CJ McCollum",
    "Herbert Jones",
    "Trey Murphy III",
    "Jonas Valančiūnas",
    "Jordan Poole",
    "Kyle Kuzma",
    "Tyus Jones",
    "Nikola Vučević",
    "Zach LaVine",
    "Coby White",
    "Josh Giddey",
    "Alex Caruso",
    "Jalen Suggs",
    "Wendell Carter Jr.",
    "Cole Anthony",
    "Tobias Harris",
    "Myles Turner",
    "Bennedict Mathurin",
    "Andrew Nembhard",
    "Aaron Nesmith",
    "Josh Hart",
    "OG Anunoby",
    "Mitchell Robinson",
    "Isaiah Hartenstein",
    "Luguentz Dort",
    "Jalen Johnson",
    "Onyeka Okongwu",
    "Clint Capela",
    "De'Andre Hunter",
    "Bogdan Bogdanović",
    "Nikola Jović",
    "Jaime Jaquez Jr.",
    "Tyler Herro",
    "Terry Rozier",
    "Duncan Robinson",
    "Derrick White",
    "Jrue Holiday",
    "Kristaps Porziņģis",
    "Al Horford",
    "Payton Pritchard",
    "Sam Hauser",
    "Brook Lopez",
    "Bobby Portis",
    "Khris Middleton",
    "Gary Trent Jr.",
    "Norman Powell",
    "Ivica Zubac",
    "Russell Westbrook",
    "Austin Reaves",
    "D'Angelo Russell",
    "Rui Hachimura",
    "Gabe Vincent",
    "Jarred Vanderbilt",
    "Max Christie",
    "Dalton Knecht",
    "Bronny James",
    "Brandin Podziemski",
    "Jonathan Kuminga",
    "Moses Moody",
    "Buddy Hield",
    "Kevon Looney",
    "Trayce Jackson-Davis",
    "Andrew Wiggins",
    "Chris Paul",
    "Harrison Barnes",
    "Devin Vassell",
    "Keldon Johnson",
    "Zach Collins",
    "Jakob Poeltl",
    "Gradey Dick",
    "Ochai Agbaji",
    "Jalen Duren",
    "Nicolas Claxton",
    "Cam Thomas",
    "Dennis Schröder",
    "Cameron Johnson",
    "Dorian Finney-Smith",
    "De'Anthony Melton",
    "Malcolm Brogdon",
    "Delon Wright",
    "Javonte Green",
    "Ayo Dosunmu",
    "Patrick Williams",
    "Matas Buzelis",
    "Lonzo Ball",
    "Kevin Huerter",
    "Trey Lyles",
    "Malik Monk",
    "Keon Ellis",
    "Davion Mitchell",
    "Alex Len",
    "Mason Plumlee",
    "Jock Landale",
    "Steven Adams",
    "Dillon Brooks",
    "Tari Eason",
    "Jabari Smith Jr.",
    "Reed Sheppard",
    "Cam Whitmore",
    "Kentavious Caldwell-Pope",
    "Moritz Wagner",
    "Goga Bitadze",
    "Jonathan Isaac",
    "Caleb Martin",
    "Cody Martin",
    "Nick Richards",
    "Mark Williams",
    "Vasilije Micić",
    "Tre Mann",
    "Grant Williams",
    "Seth Curry",
    "Cody Zeller",
    "Michael Jordan",
    "Kobe Bryant",
    "Shaquille O'Neal",
    "Tim Duncan",
    "Hakeem Olajuwon",
    "Magic Johnson",
    "Larry Bird",
    "Bill Russell",
    "Wilt Chamberlain",
    "Oscar Robertson",
    "Jerry West",
    "Kareem Abdul-Jabbar",
    "Dirk Nowitzki",
    "Dwyane Wade",
    "Allen Iverson",
    "Steve Nash",
    "Jason Kidd",
    "Kevin Garnett",
    "Paul Pierce",
    "Ray Allen",
)

# Alias explicitos (clave ya normalizada). Se añaden automaticamente los
# nombres completos; este bloque cubre apodos y errores frecuentes.
_NICKNAME_ALIASES: Dict[str, str] = {
    "lebron": "LeBron James",
    "king james": "LeBron James",
    "bron": "LeBron James",
    "the king": "LeBron James",
    "ad": "Anthony Davis",
    "the brow": "Anthony Davis",
    "luka": "Luka Dončić",
    "luka magic": "Luka Dončić",
    "doncic": "Luka Dončić",
    "kyrie": "Kyrie Irving",
    "uncle drew": "Kyrie Irving",
    "steph": "Stephen Curry",
    "chef curry": "Stephen Curry",
    "steph curry": "Stephen Curry",
    "klay": "Klay Thompson",
    "dray": "Draymond Green",
    "jimmy buckets": "Jimmy Butler",
    "bam": "Bam Adebayo",
    "greek freak": "Giannis Antetokounmpo",
    "giannis": "Giannis Antetokounmpo",
    "dame": "Damian Lillard",
    "dame time": "Damian Lillard",
    "tatum": "Jayson Tatum",
    "jaylen": "Jaylen Brown",
    "jojo": "Joel Embiid",
    "the process": "Joel Embiid",
    "pg13": "Paul George",
    "the klaw": "Kawhi Leonard",
    "kawhi": "Kawhi Leonard",
    "the beard": "James Harden",
    "joker": "Nikola Jokić",
    "jokic": "Nikola Jokić",
    "sga": "Shai Gilgeous-Alexander",
    "shai": "Shai Gilgeous-Alexander",
    "wemby": "Victor Wembanyama",
    "ant": "Anthony Edwards",
    "ant man": "Anthony Edwards",
    "kat": "Karl-Anthony Towns",
    "spida": "Donovan Mitchell",
    "dbook": "Devin Booker",
    "booker": "Devin Booker",
    "kd": "Kevin Durant",
    "russ": "Russell Westbrook",
    "westbrook": "Russell Westbrook",
    "cp3": "Chris Paul",
    "zion": "Zion Williamson",
    "ja": "Ja Morant",
    "morant": "Ja Morant",
    "lamelo": "LaMelo Ball",
    "cade": "Cade Cunningham",
    "hali": "Tyrese Haliburton",
    "sabonis": "Domantas Sabonis",
    "rudy": "Rudy Gobert",
    "gobert": "Rudy Gobert",
    "kp": "Kristaps Porziņģis",
    "porzingis": "Kristaps Porziņģis",
    "jimmy": "Jimmy Butler",
    "bogdan": "Bogdan Bogdanović",
    "schroder": "Dennis Schröder",
    "nurkic": "Jusuf Nurkić",
    "vucevic": "Nikola Vučević",
    "valanciunas": "Jonas Valančiūnas",
    "micic": "Vasilije Micić",
    "luka doncic": "Luka Dončić",
    "nikola jokic": "Nikola Jokić",
    "kristaps porzingis": "Kristaps Porziņģis",
}


def _strip_suffixes(text: str) -> str:
    t = normalize_name(text)
    t = re.sub(r"\b(jr|sr|ii|iii|iv|v)$", "", t).strip()
    return t


def _build_aliases() -> Dict[str, str]:
    aliases: Dict[str, str] = {}
    for canonical in NBA_PLAYERS:
        aliases[normalize_name(canonical)] = canonical
        no_suffix = _strip_suffixes(canonical)
        if no_suffix:
            aliases.setdefault(no_suffix, canonical)
        # Nombre + apellido sin acentos ya queda cubierto por normalize_name.
    aliases.update(_NICKNAME_ALIASES)
    return aliases


ALIASES: Dict[str, str] = _build_aliases()
ALIAS_COUNT = len(ALIASES)


def lookup_alias(name: str) -> Optional[str]:
    if not name:
        return None
    norm = normalize_name(name)
    if norm in ALIASES:
        return ALIASES[norm]
    no_suffix = _strip_suffixes(name)
    return ALIASES.get(no_suffix)


def canonical_player(name: str) -> str:
    """Devuelve el nombre canonico si se conoce; si no, el nombre limpio."""
    found = lookup_alias(name)
    if found:
        return found
    cleaned = re.sub(r"\s+", " ", (name or "").strip())
    return cleaned


def _as_name(candidate: Any) -> str:
    if isinstance(candidate, str):
        return candidate
    if isinstance(candidate, dict):
        for key in ("player", "name", "displayName", "PLAYER_NAME"):
            if candidate.get(key):
                return str(candidate[key])
    return str(candidate or "")


def _score(name: str, candidate: str) -> float:
    a = normalize_name(name)
    b = normalize_name(candidate)
    if not a or not b:
        return 0.0
    ca = lookup_alias(name)
    cb = lookup_alias(candidate)
    if ca and cb and ca == cb:
        return 1.0
    if a == b or _strip_suffixes(a) == _strip_suffixes(b):
        return 1.0

    ratio = SequenceMatcher(None, a, b).ratio()
    # Apellido unico: "Morant" vs "Ja Morant". Solo lo usamos como refuerzo;
    # la ambiguedad se resuelve despues comparando el segundo candidato.
    a_tokens = set(a.split())
    b_tokens = set(b.split())
    if a_tokens and b_tokens and (a_tokens <= b_tokens or b_tokens <= a_tokens):
        ratio = max(ratio, 0.93)
    # Inicial + apellido: "j morant" vs "ja morant".
    if len(a_tokens) >= 1 and len(b_tokens) >= 1:
        a_last, b_last = list(a_tokens)[-1], list(b_tokens)[-1]
        if a_last == b_last and a[0] == b[0]:
            ratio = max(ratio, 0.94)
    return ratio


def match_player(name: str, candidates: Iterable[Any], threshold: float = 0.88) -> Optional[Any]:
    """Empareja ``name`` contra ``candidates`` de forma conservadora.

    Retorna el candidato original (string o dict) o ``None`` si no hay match
    suficientemente claro. Si los dos mejores estan empatados, es ambiguo.
    """
    if not name or not candidates:
        return None
    scored: List[Tuple[float, Any, str]] = []
    for cand in candidates:
        cname = _as_name(cand)
        if not cname:
            continue
        scored.append((_score(name, cname), cand, cname))
    if not scored:
        return None
    scored.sort(key=lambda x: x[0], reverse=True)
    best_score, best_cand, _ = scored[0]
    if best_score < threshold:
        return None
    if len(scored) > 1:
        second_score = scored[1][0]
        # Empate tecnico: no adivinar.
        if second_score >= threshold and (best_score - second_score) < 0.02:
            return None
    return best_cand


def build_candidate_index(candidates: Iterable[Any]) -> Dict[str, Any]:
    """Indexa candidatos por clave normalizada y por nombre canonico."""
    index: Dict[str, Any] = {}
    for cand in candidates:
        cname = _as_name(cand)
        if not cname:
            continue
        index.setdefault(normalize_name(cname), cand)
        canon = lookup_alias(cname)
        if canon:
            index.setdefault(normalize_name(canon), cand)
    return index
