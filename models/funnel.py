"""Embudo de diagnostico del pipeline de props (v3.2.1).

No altera ninguna decision del modelo: solo cuenta por que una linea llega o
no a pick final. Se expone en ``GET /api/nba/picks`` bajo ``summary.funnel``.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Dict, Hashable, Iterable, List, Optional, Tuple

STAGE_DEFS: List[Tuple[str, str, str]] = [
    ("captured", "Lineas capturadas", "props unicos (incluye live)"),
    ("matched", "Jugador emparejado", "match_player contra nba_api"),
    ("game_logs", "Game logs >= 5", "muestra suficiente por stat"),
    ("projection", "Proyeccion calculada", "media ajustada > 0"),
    ("edge_positive", "Edge > 0", "alguna cara con EV positivo"),
    ("edge_significant", "Edge > K x SE", "supera el ruido del bootstrap"),
    ("tier", "Tier A/B/C (incl. needs_review)", "clasifica por probabilidad/cuota/EV"),
    ("risk", "Riesgo/Kelly OK", "stake >= minimo y exposicion disponible"),
    ("final", "Pick final", "entra al snapshot"),
]


class Funnel:
    def __init__(self) -> None:
        self._stages = {key: set() for key, _, _ in STAGE_DEFS}
        self.reasons: Counter[str] = Counter()
        self.unmatched: Dict[str, Dict[str, Any]] = {}
        self.book_counts: Counter[str] = Counter()
        self.raw_entries = 0
        self.live_skipped = 0
        self.needs_review = 0
        self._rejected: set[Hashable] = set()

    def capture(self, key: Hashable, book: str) -> None:
        self.raw_entries += 1
        self.book_counts[str(book or "?")] += 1
        self._stages["captured"].add(key)

    def mark(self, stage: str, key: Hashable) -> None:
        if stage not in self._stages:
            raise KeyError(f"Etapa desconocida: {stage}")
        self._stages[stage].add(key)

    def reject(self, key: Hashable, reason: str) -> None:
        # Solo se registra el primer motivo: el embudo es secuencial.
        if key not in getattr(self, "_rejected", set()):
            self.reasons[reason] += 1
            self._rejected.add(key)

    def add_unmatched(self, player: str, book: str) -> None:
        name = (player or "?").strip() or "?"
        rec = self.unmatched.setdefault(name, {"player": name, "count": 0, "books": set()})
        rec["count"] += 1
        rec["books"].add(str(book or "?"))

    def as_dict(self) -> Dict[str, Any]:
        counts = {key: len(values) for key, values in self._stages.items()}
        captured = max(1, counts["captured"])
        stages = []
        previous = captured
        for key, label, description in STAGE_DEFS:
            count = counts[key]
            stages.append(
                {
                    "key": key,
                    "label": label,
                    "description": description,
                    "count": count,
                    "pct_of_captured": round(count / captured * 100, 1),
                    "pct_of_previous": round(count / max(1, previous) * 100, 1),
                    "drop": max(0, previous - count),
                }
            )
            previous = count if key != "captured" else count
        reasons = [
            {"reason": reason, "count": count, "pct": round(count / captured * 100, 1)}
            for reason, count in self.reasons.most_common()
        ]
        unmatched_players = sorted(
            (
                {
                    "player": rec["player"],
                    "count": rec["count"],
                    "books": sorted(rec["books"]),
                }
                for rec in self.unmatched.values()
            ),
            key=lambda x: (-x["count"], x["player"].lower()),
        )[:50]
        return {
            "stages": stages,
            "raw_entries": self.raw_entries,
            "unique_lines": counts["captured"],
            "live_props_skipped": self.live_skipped,
            "book_lines": dict(sorted(self.book_counts.items())),
            "reasons": reasons,
            "top_reason": reasons[0] if reasons else None,
            "unmatched_players": unmatched_players,
            "needs_review_count": self.needs_review,
        }
