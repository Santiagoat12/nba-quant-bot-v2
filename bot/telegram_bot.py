import logging
import requests
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import config

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("bot.telegram")


def _fmt_cop(val: float) -> str:
    return f"${int(round(val)):,} COP".replace(",", ".")


def _format_pick_card(idx: int, p: dict) -> str:
    pay = p["payout"]
    lines = [
        f"*{idx}. {p['selection']}*",
        f"   🏟 {p['match_name']} | 🏦 *{p['bookmaker']}*",
        f"   💰 Cuota *{p['odds']:.2f}* (x$1.000 ganas +{_fmt_cop(pay['per_1000_profit'])}) | Acierto: *{p['est_prob_pct']:.1f}%* (EV *+{p['ev_pct']:.1f}%*)",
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


def _api_get(path: str, timeout: int = 40):
    r = requests.get(f"{config.API_BASE_URL}{path}", timeout=timeout)
    r.raise_for_status()
    return r.json()


def _api_post(path: str, payload: dict = None, timeout: int = 90):
    r = requests.post(f"{config.API_BASE_URL}{path}", json=payload, timeout=timeout)
    r.raise_for_status()
    return r.json()


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "*NBA Quant Bot Colombia v2.2* (API Propia · 0 creditos)\n\n"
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
    await update.message.reply_text("Escaneando las 4 casas de Colombia + lesiones + B2B... (tarda ~15-25s)")
    try:
        res = _api_post(f"/api/nba/refresh?refresh_stats={'true' if full else 'false'}", timeout=120)
        s = res["summary"]
        books = " | ".join(f"{k}: {v}" for k, v in s.get("book_counts", {}).items())
        b2b = ", ".join(s.get("b2b_teams", [])) or "Ninguno"
        text = (
            "*Actualizacion completada (v2.2)*\n"
            f"Partidos: {s['events_count']}\n"
            f"Datos capturados: {books}\n"
            f"Back-to-Back hoy: *{b2b}*\n\n"
            f"🟢 Tier A (Alta fidelidad): *{s['tier_a_count']}*\n"
            f"🟡 Tier B (Valor estandar): *{s['tier_b_count']}*\n"
            f"🟠 Tier C (Por si acaso): *{s['tier_c_count']}*\n"
            f"🎯 Combinadas seguras: *{s['parlays_count']}*\n\n"
            "Usa /tiera, /tierb, /tierc, /picks o /contraste."
        )
        await update.message.reply_text(text, parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error al refrescar: {exc}")


async def cmd_contraste(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Contrastando cuotas de Colombia contra Pinnacle / Sharp books...")
    try:
        res = _api_get("/api/nba/contrast", timeout=45)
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
            f"*⚖️ CONTRASTE COLOMBIA vs SHARP (Odds API)*",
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
        data = _api_get("/api/nba/picks")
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
        "Mayor % de acierto estimado y cuotas limpias (confluencia mercado + estadistica).",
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
        "Probabilidad mas baja pero cuota atractiva. Solo stake minimo o para seguimiento.",
        limit=6,
    )


async def cmd_picks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_tier(update, "tier_a", "🟢 TIER A — ALTA FIDELIDAD (Top 5)", "Lo mas solido de la jornada.", limit=5)
    await _send_tier(update, "tier_b", "🟡 TIER B — VALOR ESTANDAR (Top 5)", "Buenas cuotas con valor matematico.", limit=5)
    await _send_tier(update, "tier_c", "🟠 TIER C — POR SI ACASO (Top 3)", "Cuotas altas opcionales (stake minimo).", limit=3)


async def cmd_parlays(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        data = _api_get("/api/nba/picks")
        parlays = data.get("parlays", [])
        if not parlays:
            await update.message.reply_text("No hay combinadas seguras <= 2.50 disponibles en la misma casa.")
            return
        blocks = ["*🎯 COMBINADAS SEGURAS (Solo piernas Tier A · Max 2.50)*\n"]
        for idx, par in enumerate(parlays, 1):
            pay = par["payout"]
            legs_txt = "\n".join(
                f"   • {l['selection']} @ {l['odds']:.2f}" for l in par["legs"]
            )
            blocks.append(
                f"*{idx}. {par['bookmaker']} — Cuota total {par['odds']:.2f}*\n"
                f"{legs_txt}\n"
                f"   Acierto est.: *{par['est_prob_pct']:.1f}%* | EV: *+{par['ev_pct']:.1f}%*\n"
                f"   Stake: {_fmt_cop(pay['stake_cop'])} -> Recibes {_fmt_cop(pay['return_cop'])} (+{_fmt_cop(pay['profit_cop'])})"
            )
        await update.message.reply_text("\n\n".join(blocks), parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error: {exc}")


async def cmd_b2b(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        data = _api_get("/api/nba/b2b")
        b2b = data.get("b2b_teams", [])
        txt = (
            f"*Calendario Back-to-Back ({data.get('date_et', '')})*\n\n"
            f"Equipos que jugaron ayer y vuelven a jugar hoy:\n"
            f"*{', '.join(b2b) if b2b else 'Ninguno hoy'}*\n\n"
            "_El modelo penaliza eficiencia y minutos en equipos B2B y beneficia al rival descansado._"
        )
        await update.message.reply_text(txt, parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error: {exc}")


async def cmd_lesiones(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        if context.args:
            team = context.args[0].upper()
            data = _api_get(f"/api/nba/injuries?team={team}")
            injs = data.get("injuries", [])
            if not injs:
                await update.message.reply_text(f"Sin lesiones reportadas para {team}.")
                return
            lines = [f"*Lesiones {team}:*"]
            for x in injs[:12]:
                lines.append(f"• {x['player']} — *{x['status']}* ({x['detail'][:70]})")
            await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
        else:
            data = _api_get("/api/nba/injuries")
            by_team = data.get("by_team", {})
            lines = ["*Resumen de bajas (OUT) hoy:*"]
            for tm, lst in sorted(by_team.items()):
                outs = [x["player"] for x in lst if x["status"].lower() == "out"]
                if outs:
                    lines.append(f"• *{tm}*: {', '.join(outs[:4])}")
            lines.append("\nUsa `/lesiones PHI` para ver detalle de un equipo.")
            await update.message.reply_text("\n".join(lines[:35]), parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error: {exc}")


async def cmd_bank(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        b = _api_get("/api/bankroll")
        txt = (
            "*Estado del Bankroll*\n"
            f"Inicial: {_fmt_cop(b['initial_cop'])}\n"
            f"Disponible actual: *{_fmt_cop(b['current_cop'])}*\n"
            f"En juego (pendiente): {_fmt_cop(b['in_play_cop'])}\n"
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
            "Ejemplo:\n`/bet Rushbet | Brice Sensabaugh +1.5 Triples | 1.64 | 1000 | A`",
            parse_mode="Markdown",
        )
        return
    try:
        book, sel, odds, stake = parts[0], parts[1], float(parts[2]), float(parts[3])
        tier = parts[4].upper() if len(parts) >= 5 else "B"
        res = _api_post(
            "/api/bets",
            {
                "match_name": "NBA",
                "bookmaker": book,
                "market": "Pick",
                "selection": sel,
                "odds": odds,
                "stake_cop": stake,
                "tier": tier,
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
        res = _api_post(f"/api/bets/{bet_id}/settle", {"result": result})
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
    logger.info("Bot de Telegram v2.2 iniciado (conectado a %s)", config.API_BASE_URL)
    app.run_polling()


if __name__ == "__main__":
    main()
