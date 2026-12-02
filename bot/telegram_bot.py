"""Bot de Telegram v3.2: cliente HTTP async, validacion de /bet y errores granulares."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote

import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import config

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("bot.telegram")

ENV_PATH = Path(__file__).resolve().parents[1] / ".env"
MARKET_LABELS = {
    "player_points": "Puntos",
    "player_rebounds": "Rebotes",
    "player_assists": "Asistencias",
    "player_threes": "Triples",
    "player_pra": "PRA",
    "player_pr": "P+R",
    "player_pa": "P+A",
    "player_ra": "R+A",
}


def mask_secrets(value: Any) -> str:
    """Enmascara tokens en logs/errores. Nunca devuelve el secreto."""
    text = str(value)
    for secret, replacement in (
        (config.TELEGRAM_BOT_TOKEN, "bot****"),
        (config.API_TOKEN, "api****"),
        (config.ODDS_API_KEY, "odds****"),
    ):
        if secret:
            text = text.replace(secret, replacement)
    # URLs de Telegram: https://api.telegram.org/bot123456:ABC.../...
    text = re.sub(r"(/bot)[^/\s]+", r"\1****", text)
    text = re.sub(r"(bot)([0-9]{5,}:[A-Za-z0-9_-]{10,})", r"\1****", text)
    return text


class _RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = mask_secrets(record.msg)
            if record.args:
                # Preservar ints/floats: logging usa %d/%f y convertirlos a str
                # rompe el formateo (y ensuciaria los logs con tracebacks).
                record.args = tuple(
                    mask_secrets(a) if isinstance(a, str) else a for a in record.args
                )
        except Exception:
            pass
        return True


def _install_redaction() -> None:
    redaction = _RedactionFilter()
    for handler in logging.getLogger().handlers:
        handler.addFilter(redaction)
    for name in ("httpx", "httpcore", "telegram", "telegram.ext"):
        logging.getLogger(name).addFilter(redaction)


_install_redaction()


def _fmt_cop(val: float) -> str:
    return f"${int(round(val)):,} COP".replace(",", ".")


def _headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if config.API_TOKEN:
        headers["X-API-Token"] = config.API_TOKEN
    return headers


def _format_pick_card(idx: int, p: dict) -> str:
    pay = p["payout"]
    watch = " âš ï¸" if p.get("needs_review") else ""
    lines = [
        f"*{idx}. {p['selection']}*{watch}",
        f"   ðŸŸ {p['match_name']} | ðŸ¦ *{p['bookmaker']}*",
        f"   ðŸ’° Cuota *{p['odds']:.2f}* (x$1.000 ganas +{_fmt_cop(pay['per_1000_profit'])}) | Acierto: *{p['est_prob_pct']:.1f}%* (EV *{p['ev_pct']:+.1f}%*)",
        f"   ðŸ’µ Stake: *{_fmt_cop(pay['stake_cop'])}* -> Recibes {_fmt_cop(pay['return_cop'])} (+{_fmt_cop(pay['profit_cop'])})",
    ]
    if p.get("kind") == "prop":
        lines.append(
            f"   ðŸ“Š Proy *{p['projection']}* (Temp {p['avg_season']} | L10 {p['avg_l10']} | L5 {p['avg_l5']})"
        )
        if p.get("min_summary"):
            lines.append(f"   â± {p['min_summary']}")
    b2b_txt = p.get("b2b_summary", "âœ… Sin B2B")
    rival_txt = f" Â· {p['rival_def']}" if p.get("rival_def") else ""
    lines.append(f"   ðŸ”„ {b2b_txt}{rival_txt}")
    if p.get("injuries_summary"):
        lines.append(f"   ðŸ¥ {p['injuries_summary']}")
    if p.get("warnings"):
        lines.append("   âš ï¸ _" + " Â· ".join(p["warnings"]) + "_")
    if p.get("player_options_count", 1) > 1:
        lines.append(
            f"   âš ï¸ _Este jugador tiene {p['player_options_count']} lÃ­neas arriba: escoge solo 1 para no duplicar riesgo._"
        )
    return "\n".join(lines)


def _new_client(timeout: int = 40) -> httpx.AsyncClient:
    """Indireccion para poder inyectar MockTransport en tests."""
    return httpx.AsyncClient(timeout=timeout)


async def _request_json(
    method: str,
    path: str,
    payload: Optional[dict] = None,
    timeout: int = 40,
    attempts: int = 3,
) -> Any:
    """Cliente unico de la API local, con reintentos y backoff."""
    url = f"{config.API_BASE_URL.rstrip('/')}{path}"
    last_error = ""
    for attempt in range(max(1, attempts)):
        try:
            async with _new_client(timeout) as client:
                response = await client.request(method, url, json=payload, headers=_headers())
        except (httpx.RequestError, httpx.TimeoutException) as exc:
            last_error = str(exc)
        else:
            if response.status_code < 400:
                try:
                    return response.json()
                except Exception as exc:
                    raise RuntimeError(f"API devolvio JSON invalido: {exc}") from exc
            body = (response.text or "")[:180]
            if response.status_code >= 500:
                last_error = f"HTTP {response.status_code}: {body}"
            else:
                raise RuntimeError(f"API HTTP {response.status_code}: {body}")
        if attempt < attempts - 1:
            await asyncio.sleep(0.6 * (2 ** attempt))
    raise RuntimeError(
        f"API local no disponible en {config.API_BASE_URL}. "
        f"Verifica que `python run_all.py` este corriendo. Detalle: {mask_secrets(last_error)}"
    )


async def _api_get(path: str, timeout: int = 40) -> Any:
    return await _request_json("GET", path, timeout=timeout)


async def _api_post(path: str, payload: Optional[dict] = None, timeout: int = 90) -> Any:
    return await _request_json("POST", path, payload=payload, timeout=timeout)


async def _wait_refresh(max_wait: int = 90) -> Optional[Dict[str, Any]]:
    for _ in range(max(1, max_wait // 3)):
        await asyncio.sleep(3)
        try:
            state = await _api_get("/api/nba/refresh/status", timeout=10)
        except Exception:
            continue
        if not state.get("running") and (state.get("last_summary") or state.get("last_error")):
            return state
    return None


def _extract_chat_id(payload: Dict[str, Any]) -> Optional[int]:
    updates = payload.get("result") or []
    for update in reversed(updates):
        for field in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat = ((update or {}).get(field) or {}).get("chat") or {}
            chat_id = chat.get("id")
            if chat_id is not None:
                try:
                    return int(chat_id)
                except (TypeError, ValueError):
                    continue
    return None


def _save_env_value(key: str, value: str, env_path: Path = ENV_PATH) -> bool:
    """Guarda una variable en .env sin imprimir ni tocar las demas."""
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    except OSError:
        lines = []
    rendered = f"{key}={value}"
    replaced = False
    out = []
    for line in lines:
        if re.match(rf"^\s*{re.escape(key)}\s*=", line):
            out.append(rendered)
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(rendered)
    try:
        env_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = env_path.with_suffix(".env.tmp")
        tmp.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
        os.replace(tmp, env_path)
        return True
    except OSError as exc:
        logger.warning("No pude guardar TELEGRAM_CHAT_ID en .env: %s", mask_secrets(exc))
        return False


async def resolve_chat_id(env_path: Path = ENV_PATH) -> Optional[int]:
    """Si falta TELEGRAM_CHAT_ID, lo detecta con getUpdates y lo guarda."""
    if config.TELEGRAM_CHAT_ID:
        try:
            return int(config.TELEGRAM_CHAT_ID)
        except ValueError:
            return None
    token = config.TELEGRAM_BOT_TOKEN
    if not token:
        return None
    url = f"https://api.telegram.org/bot{token}/getUpdates?timeout=0&limit=100"
    try:
        async with _new_client(15) as client:
            response = await client.get(url)
        payload = response.json()
    except Exception as exc:
        logger.warning("No pude consultar getUpdates para detectar chat id: %s", mask_secrets(exc))
        return None
    if not payload.get("ok"):
        logger.warning("getUpdates fallo: %s", mask_secrets(payload.get("description", "sin detalle")))
        return None
    chat_id = _extract_chat_id(payload)
    if chat_id is None:
        logger.warning("No hay mensajes en getUpdates. Escribe 'hola' al bot y reinicia si quieres autodetectar el chat id.")
        return None
    if _save_env_value("TELEGRAM_CHAT_ID", str(chat_id), env_path):
        logger.info("TELEGRAM_CHAT_ID detectado y guardado en .env")
    config.TELEGRAM_CHAT_ID = str(chat_id)
    return chat_id


def _funnel_text(summary: Dict[str, Any]) -> str:
    funnel = (summary or {}).get("funnel") or {}
    stages = funnel.get("stages") or []
    if not stages:
        return "Sin datos de embudo. Ejecuta /refresh."
    lines = [
        "*Embudo de props*",
        f"Entradas: {funnel.get('raw_entries', 0)} | Lineas unicas: {funnel.get('unique_lines', 0)}",
        "",
    ]
    reason_map = {r.get("reason"): r.get("count") for r in (funnel.get("reasons") or [])}
    if not funnel.get("unique_lines"):
        live = int(funnel.get("live_props_skipped") or 0)
        if live:
            lines.append(f"Se capturaron {live} props, pero todos son live; el motor no apuesta props en vivo. Espera pre-match.")
        else:
            lines.append("No se capturaron player props en el snapshot. No es un filtro: revisa disponibilidad de Kambi (detail) o ejecuta /refresh mas cerca del partido.")
        return "\n".join(lines)
    if int(funnel.get("live_props_skipped") or 0) and reason_map.get("live"):
        lines.append("")
        lines.append(f"_Hay {funnel.get('live_props_skipped')} props live; el motor no apuesta props en vivo._")
    for stage in stages:
        pct = float(stage.get("pct_of_captured") or 0)
        bars = max(1, round(pct / 5)) if stage.get("count") else 0
        lines.append(f"{stage.get('label', stage.get('key'))}: {stage.get('count', 0)}  `{'#' * bars}` {pct:.0f}%")
    top = funnel.get("top_reason")
    if top:
        lines.append("")
        lines.append(f"Motivo mas frecuente: *{top.get('reason')}* ({top.get('count')} lineas)")
    unmatched = funnel.get("unmatched_players") or []
    if unmatched:
        lines.append(f"Jugadores sin match: {len(unmatched)} (ver /summary en dashboard)")
    risk = next((s for s in stages if s.get("key") == "risk"), {})
    if risk.get("count") == 0 and (reason_map.get("kelly_below_min") or reason_map.get("exposure_limit")):
        lines.append("")
        if reason_map.get("exposure_limit"):
            lines.append("_El modelo encontro edge, pero la exposicion disponible ya no permite stake._")
        else:
            lines.append(
                "_El modelo encontro edge y Tier, pero Kelly fraccional no alcanza "
                f"MIN_STAKE_COP={config.MIN_STAKE_COP}. No se relajan umbrales._"
            )
    return "\n".join(lines)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "*NBA Quant Bot Colombia v3.2* (API Propia Â· 0 creditos)\n\n"
        "*Comandos principales:*\n"
        "/refresh â€” Dispara el refresh de la API y avisa al terminar\n"
        "/refresh stats â€” Recarga completa de promedios NBA (`nba_api`)\n"
        "/picks â€” Resumen completo por niveles (Tier A, B y C)\n"
        "/props <jugador> â€” Lineas y cuotas de un jugador\n"
        "/summary â€” Embudo: por que hay o no hay picks\n"
        "/tiera â€” ðŸŸ¢ Sencillas Alta Fidelidad (mayor % de acierto)\n"
        "/tierb â€” ðŸŸ¡ Sencillas Valor Estandar\n"
        "/tierc â€” ðŸŸ  Opcionales / Por si acaso (cuota alta, stake minimo)\n"
        "/parlays â€” Combinadas seguras (max cuota 2.50, solo Tier A)\n"
        "/contraste â€” Contrasta cuotas CO vs Pinnacle/Sharp (usa 1 credito Odds API)\n"
        "/b2b â€” Equipos en Back-to-Back hoy\n"
        "/lesiones [EQUIPO] â€” Reporte de lesiones (ej: `/lesiones PHI`)\n"
        "/bank â€” Estado de tu bankroll y ROI\n"
        "/bet â€” Registrar apuesta real\n"
        "/settle â€” Liquidar apuesta (`WON`, `LOST`, `VOID`)"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def cmd_refresh(update: Update, context: ContextTypes.DEFAULT_TYPE):
    full = bool(context.args and context.args[0].lower() == "stats")
    await update.message.reply_text("Solicitando refresh a la API local (4 casas + lesiones + B2B)...")
    try:
        res = await _api_post(f"/api/nba/refresh?refresh_stats={'true' if full else 'false'}", timeout=20)
        if not res.get("ok"):
            await update.message.reply_text(f"âš ï¸ {res.get('message') or res.get('error') or 'No se pudo iniciar'}")
            return
        state = await _wait_refresh()
        if not state:
            await update.message.reply_text("Refresco lanzado en background. Consulta /picks en unos segundos.")
            return
        if state.get("last_error"):
            await update.message.reply_text(f"Error al refrescar: {state['last_error']}")
            return
        s = state.get("last_summary") or {}
        books = " | ".join(f"{k}: {v}" for k, v in s.get("book_counts", {}).items())
        b2b = ", ".join(s.get("b2b_teams", [])) or "Ninguno"
        text = (
            "*Actualizacion completada (v3.2)*\n"
            f"Partidos: {s.get('events_count', 0)}\n"
            f"Datos capturados: {books}\n"
            f"Back-to-Back hoy: *{b2b}*\n\n"
            f"ðŸŸ¢ Tier A (Alta fidelidad): *{s.get('tier_a_count', 0)}*\n"
            f"ðŸŸ¡ Tier B (Valor estandar): *{s.get('tier_b_count', 0)}*\n"
            f"ðŸŸ  Tier C (Por si acaso): *{s.get('tier_c_count', 0)}*\n"
            f"ðŸŽ¯ Combinadas seguras: *{s.get('parlays_count', 0)}*\n"
            f"ðŸ”Ž Picks a revisar (edge dentro del ruido): *{s.get('needs_review_count', 0)}*\n\n"
            "Usa /tiera, /tierb, /tierc, /picks o /contraste."
        )
        await update.message.reply_text(text, parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error al refrescar: {mask_secrets(exc)}")


async def cmd_contraste(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Contrastando cuotas de Colombia contra Pinnacle / Sharp books...")
    try:
        res = await _api_get("/api/nba/contrast", timeout=45)
        if not res.get("ok"):
            await update.message.reply_text(f"âš ï¸ {res.get('error', 'No disponible')}")
            return
        comps = res.get("comparisons", [])
        if not comps:
            await update.message.reply_text(
                f"Sin discrepancias claras >= +1.5% frente a Pinnacle/Sharp ahora mismo.\n"
                f"CrÃ©ditos restantes Odds API: {res.get('credits_remaining', '?')}"
            )
            return
        lines = [
            "*âš–ï¸ CONTRASTE COLOMBIA vs SHARP (Odds API)*",
            f"_CrÃ©ditos restantes: {res.get('credits_remaining', '?')}_\n",
        ]
        for i, c in enumerate(comps[:10], 1):
            lines.append(
                f"*{i}. {c['selection']}* ({c['match_name']})\n"
                f"   ðŸ‡¨ðŸ‡´ *{c['co_book']}*: *{c['co_odds']:.2f}* vs ðŸŒ {c['ref_source']}: {c['ref_odds']:.2f}\n"
                f"   Ventaja cuota: *+{c['diff_pct']}%* | EV vs Sharp: *+{c['ev_vs_sharp_pct']}%*"
            )
        await update.message.reply_text("\n\n".join(lines), parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error en contraste: {mask_secrets(exc)}")


async def _send_tier(update: Update, tier_key: str, title: str, subtitle: str, limit: int = 8):
    try:
        data = await _api_get("/api/nba/picks")
        picks = data.get(tier_key, [])[:limit]
        if not picks:
            await update.message.reply_text(f"{title}\nNo hay selecciones activas en este nivel ahora mismo.")
            return
        header = (
            f"*{title}*\n"
            f"_{subtitle}_\n"
            f"_Regla: si un mismo jugador aparece varias veces, escoge solo 1 lÃ­nea._\n\n"
        )
        chunks = []
        current = header
        for i, p in enumerate(picks, 1):
            card = _format_pick_card(i, p)
            if len(current) + len(card) + 2 > 3800:
                chunks.append(current)
                current = card
            else:
                current = f"{current}{card}\n\n" if current == header else f"{current}\n\n{card}"
        if current.strip():
            chunks.append(current)
        for ch in chunks:
            await update.message.reply_text(ch, parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error consultando API local: {mask_secrets(exc)}")


async def cmd_tiera(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_tier(
        update,
        "tier_a",
        "ðŸŸ¢ TIER A â€” SENCILLAS ALTA FIDELIDAD",
        "Mayor % de acierto estimado y cuotas limpias. Revisa la alerta de edge.",
        limit=8,
    )


async def cmd_tierb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_tier(
        update,
        "tier_b",
        "ðŸŸ¡ TIER B â€” SENCILLAS DE VALOR ESTANDAR",
        "Buen balance cuota/probabilidad con EV positivo.",
        limit=8,
    )


async def cmd_tierc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_tier(
        update,
        "tier_c",
        "ðŸŸ  TIER C â€” OPCIONALES (POR SI ACASO)",
        "Probabilidad mas baja pero cuota atractiva. Stake Kelly reducido.",
        limit=6,
    )


async def cmd_picks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_tier(update, "tier_a", "ðŸŸ¢ TIER A â€” ALTA FIDELIDAD (Top 5)", "Lo mas solido de la jornada.", limit=5)
    await _send_tier(update, "tier_b", "ðŸŸ¡ TIER B â€” VALOR ESTANDAR (Top 5)", "Buenas cuotas con valor matematico.", limit=5)
    await _send_tier(update, "tier_c", "ðŸŸ  TIER C â€” POR SI ACASO (Top 3)", "Cuotas altas opcionales (stake reducido).", limit=3)


async def cmd_props(update: Update, context: ContextTypes.DEFAULT_TYPE):
    player = " ".join(context.args).strip()
    if not player:
        await update.message.reply_text("Uso: `/props LeBron James`", parse_mode="Markdown")
        return
    try:
        data = await _api_get(f"/api/nba/props?player={quote(player)}")
        props = data.get("props") or []
        if not props:
            await update.message.reply_text(f"Sin lineas para *{player}* en el snapshot actual.", parse_mode="Markdown")
            return
        grouped: Dict[tuple, Dict[str, Any]] = {}
        for prop in props:
            key = (prop.get("match_name"), prop.get("player"), prop.get("market"), prop.get("line"))
            item = grouped.setdefault(
                key,
                {
                    "match": prop.get("match_name"),
                    "player": prop.get("player"),
                    "market": prop.get("market"),
                    "line": prop.get("line"),
                    "over": None,
                    "under": None,
                },
            )
            for side, field in (("over", "over_odds"), ("under", "under_odds")):
                odds = prop.get(field)
                if odds and (item[side] is None or odds > item[side]["odds"]):
                    item[side] = {"odds": float(odds), "book": prop.get("bookmaker")}
        lines = [f"*Lineas de {player}*", ""]
        for item in list(grouped.values())[:12]:
            label = MARKET_LABELS.get(item["market"], item["market"])
            over = f"Mas {item['over']['odds']:.2f} ({item['over']['book']})" if item["over"] else "â€”"
            under = f"Menos {item['under']['odds']:.2f} ({item['under']['book']})" if item["under"] else "â€”"
            lines.append(f"â€¢ *{item['line']} {label}* â€” {over} / {under}")
        lines.append("")
        lines.append(f"_Snapshot: {data.get('updated_at', '?')}_")
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"âš ï¸ {mask_secrets(exc)}")


async def cmd_summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        data = await _api_get("/api/nba/picks")
        summary = data.get("summary") or {}
        lines = [_funnel_text(summary)]
        lines.append("")
        lines.append(
            f"Tiers: A={summary.get('tier_a_count', 0)} Â· B={summary.get('tier_b_count', 0)} Â· "
            f"C={summary.get('tier_c_count', 0)}"
        )
        lines.append(f"Actualizado: {data.get('updated_at', '?')}")
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"âš ï¸ {mask_secrets(exc)}")


async def cmd_parlays(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        data = await _api_get("/api/nba/picks")
        parlays = data.get("parlays", [])
        if not parlays:
            await update.message.reply_text("No hay combinadas seguras <= 2.50 disponibles en la misma casa.")
            return
        blocks = ["*ðŸŽ¯ COMBINADAS SEGURAS (Solo piernas Tier A Â· Max 2.50)*\n"]
        for idx, par in enumerate(parlays, 1):
            pay = par["payout"]
            legs_txt = "\n".join(f"   â€¢ {l['selection']} @ {l['odds']:.2f}" for l in par["legs"])
            blocks.append(
                f"*{idx}. {par['bookmaker']} â€” Cuota total {par['odds']:.2f}*\n"
                f"{legs_txt}\n"
                f"   Acierto est.: *{par['est_prob_pct']:.1f}%* | EV: *{par['ev_pct']:+.1f}%*\n"
                f"   Stake: {_fmt_cop(pay['stake_cop'])} -> Recibes {_fmt_cop(pay['return_cop'])} (+{_fmt_cop(pay['profit_cop'])})"
            )
        await update.message.reply_text("\n\n".join(blocks), parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error: {mask_secrets(exc)}")


async def cmd_b2b(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        data = await _api_get("/api/nba/b2b")
        b2b = data.get("b2b_teams", [])
        three = data.get("three_in_four_teams", [])
        txt = (
            f"*Calendario Back-to-Back ({data.get('date_et', '')})*\n\n"
            f"Jugaron ayer y vuelven hoy:\n"
            f"*{', '.join(b2b) if b2b else 'Ninguno hoy'}*\n\n"
            f"3 partidos en 4 dias: *{', '.join(three) if three else 'Ninguno'}*\n\n"
            "_El modelo penaliza eficiencia y minutos en B2B y 3-in-4._"
        )
        await update.message.reply_text(txt, parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error: {mask_secrets(exc)}")


async def cmd_lesiones(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        if context.args:
            team = context.args[0].upper()
            data = await _api_get(f"/api/nba/injuries?team={team}")
            injs = data.get("injuries", [])
            if not injs:
                await update.message.reply_text(f"Sin lesiones reportadas para {team}.")
                return
            lines = [f"*Lesiones {team}:*"]
            for x in injs[:12]:
                lines.append(f"â€¢ {x['player']} â€” *{x['status']}* ({x.get('detail', '')[:70]})")
            await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
        else:
            data = await _api_get("/api/nba/injuries")
            by_team = data.get("by_team", {})
            lines = ["*Resumen de bajas (OUT) hoy:*"]
            for tm, lst in sorted(by_team.items()):
                outs = [x["player"] for x in lst if str(x.get("status", "")).upper() == "OUT"]
                if outs:
                    lines.append(f"â€¢ *{tm}*: {', '.join(outs[:4])}")
            lines.append("\nUsa `/lesiones PHI` para ver detalle de un equipo.")
            await update.message.reply_text("\n".join(lines[:35]), parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error: {mask_secrets(exc)}")


async def cmd_bank(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        b = await _api_get("/api/bankroll")
        txt = (
            "*Estado del Bankroll*\n"
            f"Inicial: {_fmt_cop(b['initial_cop'])}\n"
            f"Disponible actual: *{_fmt_cop(b['current_cop'])}*\n"
            f"En juego (pendiente): {_fmt_cop(b['in_play_cop'])}\n"
            f"Exposicion diaria: {_fmt_cop(b.get('daily_exposure_cop', 0))}\n"
            f"Ganadas / Perdidas / Pend.: {b['won']} / {b['lost']} / {b['pending']}\n"
            f"Ganancia neta: *{_fmt_cop(b['total_profit'])}* | ROI: *{b['roi_pct']}%*"
        )
        await update.message.reply_text(txt, parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error: {mask_secrets(exc)}")


async def cmd_bet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = " ".join(context.args)
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 4:
        await update.message.reply_text(
            "Uso:\n`/bet Casa | Seleccion | Cuota | StakeCOP | Tier`\n"
            "Ejemplo:\n`/bet Rushbet | Brice Sensabaugh +1.5 Triples | 1.64 | 600 | A`",
            parse_mode="Markdown",
        )
        return
    try:
        book, sel, odds, stake = parts[0], parts[1], float(parts[2]), float(parts[3])
        tier = parts[4].upper() if len(parts) >= 5 else "B"
    except ValueError:
        await update.message.reply_text("Cuota y stake deben ser numericos. Ej: `1.64 | 600`", parse_mode="Markdown")
        return
    if odds <= 1.0:
        await update.message.reply_text("La cuota debe ser mayor a 1.00.")
        return
    if stake <= 0:
        await update.message.reply_text("El stake debe ser mayor a 0.")
        return
    if tier not in ("A", "B", "C"):
        await update.message.reply_text("Tier debe ser A, B o C.")
        return
    try:
        bank = await _api_get("/api/bankroll")
        max_stake = float(bank["current_cop"]) * config.MAX_STAKE_PCT
        if stake > max_stake + 1e-6:
            await update.message.reply_text(
                f"Stake rechazado: {_fmt_cop(stake)} supera MAX_STAKE_PCT={config.MAX_STAKE_PCT:.0%} "
                f"(max {_fmt_cop(max_stake)})."
            )
            return
        if stake > float(bank["current_cop"]):
            await update.message.reply_text("Stake rechazado: bankroll insuficiente.")
            return
        res = await _api_post(
            "/api/bets",
            {
                "match_name": "NBA",
                "bookmaker": book,
                "market": "Pick",
                "selection": sel,
                "odds": odds,
                "stake_cop": stake,
                "tier": tier,
                "player": sel.split("â€”")[0].strip() if "â€”" in sel else None,
            },
        )
        await update.message.reply_text(
            f"Apuesta *#{res['bet_id']}* registrada ({book} Â· {sel} @ {odds:.2f} Â· {_fmt_cop(stake)}).\n"
            f"Bank disponible: *{_fmt_cop(res['bankroll']['current_cop'])}*",
            parse_mode="Markdown",
        )
    except Exception as exc:
        await update.message.reply_text(f"Error registrando apuesta: {mask_secrets(exc)}")


async def cmd_settle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        await update.message.reply_text("Uso: `/settle ID WON|LOST|VOID` (ej: `/settle 1 WON`)", parse_mode="Markdown")
        return
    try:
        bet_id = int(context.args[0])
        result = context.args[1].upper()
        res = await _api_post(f"/api/bets/{bet_id}/settle", {"result": result})
        bet = res["bet"]
        await update.message.reply_text(
            f"Apuesta *#{bet_id}* liquidada como *{result}*.\n"
            f"Ganancia/Perdida: *{_fmt_cop(bet['profit_cop'])}*\n"
            f"Bank disponible: *{_fmt_cop(res['bankroll']['current_cop'])}*",
            parse_mode="Markdown",
        )
    except Exception as exc:
        await update.message.reply_text(f"Error liquidando: {mask_secrets(exc)}")


def main() -> int:
    if not config.TELEGRAM_BOT_TOKEN:
        logger.error("Falta TELEGRAM_BOT_TOKEN en .env; el bot no puede iniciar.")
        return 1
    if not config.TELEGRAM_CHAT_ID:
        try:
            asyncio.run(resolve_chat_id())
        except Exception as exc:
            logger.warning("No se pudo autodetectar TELEGRAM_CHAT_ID: %s", mask_secrets(exc))
    app = Application.builder().token(config.TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("refresh", cmd_refresh))
    app.add_handler(CommandHandler("contraste", cmd_contraste))
    app.add_handler(CommandHandler("picks", cmd_picks))
    app.add_handler(CommandHandler("props", cmd_props))
    app.add_handler(CommandHandler("summary", cmd_summary))
    app.add_handler(CommandHandler("tiera", cmd_tiera))
    app.add_handler(CommandHandler("tierb", cmd_tierb))
    app.add_handler(CommandHandler("tierc", cmd_tierc))
    app.add_handler(CommandHandler("parlays", cmd_parlays))
    app.add_handler(CommandHandler("b2b", cmd_b2b))
    app.add_handler(CommandHandler("lesiones", cmd_lesiones))
    app.add_handler(CommandHandler("bank", cmd_bank))
    app.add_handler(CommandHandler("bet", cmd_bet))
    app.add_handler(CommandHandler("settle", cmd_settle))
    logger.info("Bot de Telegram v3.2 iniciado como cliente de %s", config.API_BASE_URL)
    app.run_polling()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
