"""Bot de Telegram v3.2: cliente HTTP async, validacion de /bet y errores granulares."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional

import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import config

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("bot.telegram")


def _fmt_cop(val: float) -> str:
    return f"${int(round(val)):,} COP".replace(",", ".")


def _headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if config.API_TOKEN:
        headers["X-API-Token"] = config.API_TOKEN
    return headers


def _format_pick_card(idx: int, p: dict) -> str:
    pay = p["payout"]
    watch = " ⚠️" if p.get("needs_review") else ""
    lines = [
        f"*{idx}. {p['selection']}*{watch}",
        f"   🏟 {p['match_name']} | 🏦 *{p['bookmaker']}*",
        f"   💰 Cuota *{p['odds']:.2f}* (x$1.000 ganas +{_fmt_cop(pay['per_1000_profit'])}) | Acierto: *{p['est_prob_pct']:.1f}%* (EV *{p['ev_pct']:+.1f}%*)",
        f"   💵 Stake: *{_fmt_cop(pay['stake_cop'])}* -> Recibes {_fmt_cop(pay['return_cop'])} (+{_fmt_cop(pay['profit_cop'])})",
    ]
    if p.get("kind") == "prop":
        lines.append(
            f"   📊 Proy *{p['projection']}* (Temp {p['avg_season']} | L10 {p['avg_l10']} | L5 {p['avg_l5']})"
        )
        if p.get("min_summary"):
            lines.append(f"   ⏱ {p['min_summary']}")
    b2b_txt = p.get("b2b_summary", "✅ Sin B2B")
    rival_txt = f" · {p['rival_def']}" if p.get("rival_def") else ""
    lines.append(f"   🔄 {b2b_txt}{rival_txt}")
    if p.get("injuries_summary"):
        lines.append(f"   🏥 {p['injuries_summary']}")
    if p.get("warnings"):
        lines.append("   ⚠️ _" + " · ".join(p["warnings"]) + "_")
    if p.get("player_options_count", 1) > 1:
        lines.append(
            f"   ⚠️ _Este jugador tiene {p['player_options_count']} líneas arriba: escoge solo 1 para no duplicar riesgo._"
        )
    return "\n".join(lines)


async def _api_get(path: str, timeout: int = 40) -> Any:
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(f"{config.API_BASE_URL}{path}", headers=_headers())
    except httpx.HTTPError as exc:
        raise RuntimeError(f"No se pudo conectar con la API local: {exc}") from exc
    if response.status_code >= 400:
        detail = response.text[:200]
        raise RuntimeError(f"API HTTP {response.status_code}: {detail}")
    return response.json()


async def _api_post(path: str, payload: Optional[dict] = None, timeout: int = 90) -> Any:
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(f"{config.API_BASE_URL}{path}", json=payload, headers=_headers())
    except httpx.HTTPError as exc:
        raise RuntimeError(f"No se pudo conectar con la API local: {exc}") from exc
    if response.status_code >= 400:
        detail = response.text[:200]
        raise RuntimeError(f"API HTTP {response.status_code}: {detail}")
    return response.json()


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


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "*NBA Quant Bot Colombia v3.2* (API Propia · 0 creditos)\n\n"
        "*Comandos principales:*\n"
        "/refresh — Escanea BetPlay, Rushbet, Stake, Betano + Lesiones + B2B\n"
        "/refresh stats — Recarga completa de promedios NBA (`nba_api`)\n"
        "/picks — Resumen completo por niveles (Tier A, B y C)\n"
        "/tiera — 🟢 Sencillas Alta Fidelidad (mayor % de acierto)\n"
        "/tierb — 🟡 Sencillas Valor Estandar\n"
        "/tierc — 🟠 Opcionales / Por si acaso (cuota alta, stake minimo)\n"
        "/parlays — Combinadas seguras (max cuota 2.50, solo Tier A)\n"
        "/contraste — Contrasta cuotas CO vs Pinnacle/Sharp (usa 1 credito Odds API)\n"
        "/b2b — Equipos en Back-to-Back hoy\n"
        "/lesiones [EQUIPO] — Reporte de lesiones (ej: `/lesiones PHI`)\n"
        "/bank — Estado de tu bankroll y ROI\n"
        "/bet — Registrar apuesta real\n"
        "/settle — Liquidar apuesta (`WON`, `LOST`, `VOID`)"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def cmd_refresh(update: Update, context: ContextTypes.DEFAULT_TYPE):
    full = bool(context.args and context.args[0].lower() == "stats")
    await update.message.reply_text("Escaneando las 4 casas de Colombia + lesiones + B2B... (background)")
    try:
        res = await _api_post(f"/api/nba/refresh?refresh_stats={'true' if full else 'false'}", timeout=20)
        if not res.get("ok"):
            await update.message.reply_text(f"⚠️ {res.get('message') or res.get('error') or 'No se pudo iniciar'}")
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
            f"🟢 Tier A (Alta fidelidad): *{s.get('tier_a_count', 0)}*\n"
            f"🟡 Tier B (Valor estandar): *{s.get('tier_b_count', 0)}*\n"
            f"🟠 Tier C (Por si acaso): *{s.get('tier_c_count', 0)}*\n"
            f"🎯 Combinadas seguras: *{s.get('parlays_count', 0)}*\n"
            f"🔎 Picks a revisar (edge dentro del ruido): *{s.get('needs_review_count', 0)}*\n\n"
            "Usa /tiera, /tierb, /tierc, /picks o /contraste."
        )
        await update.message.reply_text(text, parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error al refrescar: {exc}")


async def cmd_contraste(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Contrastando cuotas de Colombia contra Pinnacle / Sharp books...")
    try:
        res = await _api_get("/api/nba/contrast", timeout=45)
        if not res.get("ok"):
            await update.message.reply_text(f"⚠️ {res.get('error', 'No disponible')}")
            return
        comps = res.get("comparisons", [])
        if not comps:
            await update.message.reply_text(
                f"Sin discrepancias claras >= +1.5% frente a Pinnacle/Sharp ahora mismo.\n"
                f"Créditos restantes Odds API: {res.get('credits_remaining', '?')}"
            )
            return
        lines = [
            "*⚖️ CONTRASTE COLOMBIA vs SHARP (Odds API)*",
            f"_Créditos restantes: {res.get('credits_remaining', '?')}_\n",
        ]
        for i, c in enumerate(comps[:10], 1):
            lines.append(
                f"*{i}. {c['selection']}* ({c['match_name']})\n"
                f"   🇨🇴 *{c['co_book']}*: *{c['co_odds']:.2f}* vs 🌍 {c['ref_source']}: {c['ref_odds']:.2f}\n"
                f"   Ventaja cuota: *+{c['diff_pct']}%* | EV vs Sharp: *+{c['ev_vs_sharp_pct']}%*"
            )
        await update.message.reply_text("\n\n".join(lines), parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error en contraste: {exc}")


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
            f"_Regla: si un mismo jugador aparece varias veces, escoge solo 1 línea._\n\n"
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
        await update.message.reply_text(f"Error consultando API local: {exc}")


async def cmd_tiera(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_tier(
        update,
        "tier_a",
        "🟢 TIER A — SENCILLAS ALTA FIDELIDAD",
        "Mayor % de acierto estimado y cuotas limpias. Revisa la alerta de edge.",
        limit=8,
    )


async def cmd_tierb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_tier(
        update,
        "tier_b",
        "🟡 TIER B — SENCILLAS DE VALOR ESTANDAR",
        "Buen balance cuota/probabilidad con EV positivo.",
        limit=8,
    )


async def cmd_tierc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_tier(
        update,
        "tier_c",
        "🟠 TIER C — OPCIONALES (POR SI ACASO)",
        "Probabilidad mas baja pero cuota atractiva. Stake Kelly reducido.",
        limit=6,
    )


async def cmd_picks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_tier(update, "tier_a", "🟢 TIER A — ALTA FIDELIDAD (Top 5)", "Lo mas solido de la jornada.", limit=5)
    await _send_tier(update, "tier_b", "🟡 TIER B — VALOR ESTANDAR (Top 5)", "Buenas cuotas con valor matematico.", limit=5)
    await _send_tier(update, "tier_c", "🟠 TIER C — POR SI ACASO (Top 3)", "Cuotas altas opcionales (stake reducido).", limit=3)


async def cmd_parlays(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        data = await _api_get("/api/nba/picks")
        parlays = data.get("parlays", [])
        if not parlays:
            await update.message.reply_text("No hay combinadas seguras <= 2.50 disponibles en la misma casa.")
            return
        blocks = ["*🎯 COMBINADAS SEGURAS (Solo piernas Tier A · Max 2.50)*\n"]
        for idx, par in enumerate(parlays, 1):
            pay = par["payout"]
            legs_txt = "\n".join(f"   • {l['selection']} @ {l['odds']:.2f}" for l in par["legs"])
            blocks.append(
                f"*{idx}. {par['bookmaker']} — Cuota total {par['odds']:.2f}*\n"
                f"{legs_txt}\n"
                f"   Acierto est.: *{par['est_prob_pct']:.1f}%* | EV: *{par['ev_pct']:+.1f}%*\n"
                f"   Stake: {_fmt_cop(pay['stake_cop'])} -> Recibes {_fmt_cop(pay['return_cop'])} (+{_fmt_cop(pay['profit_cop'])})"
            )
        await update.message.reply_text("\n\n".join(blocks), parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error: {exc}")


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
        await update.message.reply_text(f"Error: {exc}")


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
                lines.append(f"• {x['player']} — *{x['status']}* ({x.get('detail', '')[:70]})")
            await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
        else:
            data = await _api_get("/api/nba/injuries")
            by_team = data.get("by_team", {})
            lines = ["*Resumen de bajas (OUT) hoy:*"]
            for tm, lst in sorted(by_team.items()):
                outs = [x["player"] for x in lst if str(x.get("status", "")).upper() == "OUT"]
                if outs:
                    lines.append(f"• *{tm}*: {', '.join(outs[:4])}")
            lines.append("\nUsa `/lesiones PHI` para ver detalle de un equipo.")
            await update.message.reply_text("\n".join(lines[:35]), parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error: {exc}")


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
        await update.message.reply_text(f"Error: {exc}")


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
                "player": sel.split("—")[0].strip() if "—" in sel else None,
            },
        )
        await update.message.reply_text(
            f"Apuesta *#{res['bet_id']}* registrada ({book} · {sel} @ {odds:.2f} · {_fmt_cop(stake)}).\n"
            f"Bank disponible: *{_fmt_cop(res['bankroll']['current_cop'])}*",
            parse_mode="Markdown",
        )
    except Exception as exc:
        await update.message.reply_text(f"Error registrando apuesta: {exc}")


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
        await update.message.reply_text(f"Error liquidando: {exc}")


def main():
    if not config.TELEGRAM_BOT_TOKEN:
        raise RuntimeError("Falta TELEGRAM_BOT_TOKEN en .env")
    app = Application.builder().token(config.TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("refresh", cmd_refresh))
    app.add_handler(CommandHandler("contraste", cmd_contraste))
    app.add_handler(CommandHandler("picks", cmd_picks))
    app.add_handler(CommandHandler("tiera", cmd_tiera))
    app.add_handler(CommandHandler("tierb", cmd_tierb))
    app.add_handler(CommandHandler("tierc", cmd_tierc))
    app.add_handler(CommandHandler("parlays", cmd_parlays))
    app.add_handler(CommandHandler("b2b", cmd_b2b))
    app.add_handler(CommandHandler("lesiones", cmd_lesiones))
    app.add_handler(CommandHandler("bank", cmd_bank))
    app.add_handler(CommandHandler("bet", cmd_bet))
    app.add_handler(CommandHandler("settle", cmd_settle))
    logger.info("Bot de Telegram v3.2 iniciado (conectado a %s)", config.API_BASE_URL)
    app.run_polling()


if __name__ == "__main__":
    main()
