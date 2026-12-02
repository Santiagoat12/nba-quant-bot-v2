# CHANGELOG v3.2 â€” Refactor completo desde v2.2

Fecha: 2026-12-02
Rama base: `main` @ `cdb0d59` (v2.2)
Rama de trabajo: `refactor/v3.2-complete`
Version nueva: `3.2.0`

Este changelog documenta el refactor completo solicitado. No se hizo merge a
`main`.

---

## Bloque A â€” Modelo estadistico y matematico

### `models/distributions.py` (NUEVO)

- Implementa `poisson_over_under`, `negative_binomial_over_under`,
  `truncated_normal_over_under` y `empirical_over_under`.
- `over_under_probability()` elige distribucion por prop:
  - `player_threes`: Binomial Negativa con fallback Poisson.
  - `player_assists`, `player_rebounds`: Binomial Negativa.
  - `player_pra`, `player_pr`, `player_pa`, `player_ra`: CDF empirica con game
    logs; si no hay muestra, Normal truncada en 0.
  - `player_points`: Normal truncada en 0.
- Maneja lineas enteras y `.5`: reporta `p_push` y normaliza
  `p_over + p_under = 1` condicionado a no-push.
- `sample_projection()` para bootstrap parametrico de la media.

### `collectors/nba_stats.py`

- `fetch_player_baselines()` ahora descarga game logs reales:
  - intenta `LeagueDashPlayerGameLogs` (si existe en la version de `nba_api`),
  - fallback a `LeagueGameLog` (`player_or_team_abbreviation="P"`).
- Calcula `l10`/`l5` desde logs, con `gp_l10`, `gp_l5`, `min_l10`, `min_l5`.
- Adjunta `game_logs` (15 juegos) y `minutes_logs` por jugador.
- `conditional_std()` calcula residual de regresion stat ~ minutos e incorpora
  la variabilidad de minutos (`slope * std(minutos)`), para no subestimar la
  varianza de una proyeccion.
- `fetch_player_positions()`:
  - intenta endpoint masivo de bio-stats,
  - fallback a `CommonPlayerInfo` para los 80 jugadores con mas minutos.
- `build_player_std_snapshot()`:
  - std empirica por jugador/stat,
  - shrinkage `w = n/(n+k)`, `k=5`, hacia std por posicion,
  - fallback sintetico con warning si `n < 5`,
  - snapshot `player_std`.
- `estimate_stat_std()` se conserva solo como fallback explicito.
- `resolve_player_entry()` usa matching canonico/fuzzy.

### `models/hybrid_engine.py`

- Elimina `norm.cdf` generico; usa `models.distributions`.
- `_recent_projection()`:
  - separa ultimos 5 y los 5 anteriores (ventanas disjuntas),
  - no suma L5 y L10 como si fueran independientes,
  - pondera por minutos jugados.
- Mezcla en log-odds:
  `logit(p_final) = w*logit(p_stats) + (1-w)*logit(p_mercado)`.
- `_stat_weight()` ajusta por mercado y numero de libros; baja el peso a la
  estadistica con muestra baja.
- `bootstrap_edge()`: 300 muestras, `SE(edge)`, percentiles 5/95.
- `needs_review` si `edge < K_EDGE * SE(edge)`; ya no se amortigua ciegamente
  todo EV >12%. Se mantiene un warning cuando el EV es alto.
- `compute_injury_bump()`:
  - pesos OUT=1.0, DOUBTFUL=0.65, QUESTIONABLE=0.35, GTD=0.20,
  - reparte minutos por posicion (mismo puesto 1.0, mismo grupo 0.30, otro 0.10),
  - cap `MAX_INJURY_BUMP=0.12`.
- `compute_matchup_adjustment()`:
  - sensibilidad por `(prop, posicion)`,
  - `def_rtg` alto = peor defensa = multiplicador >1 (signo verificado),
  - `is_home`, `abs(spread)>8` con factor de blowout.
- Kelly:
  - 0.10 / 0.06 / 0.03 para A/B/C,
  - cap `MAX_STAKE_PCT=0.02`,
  - devuelve 0 si el stake queda bajo `MIN_STAKE_COP` (no fuerza apuestas).
- `build_safe_parlays()`:
  - bloquea mismo jugador,
  - bloquea mismo partido,
  - `PARLAY_CORRELATION_PENALTY=0.85`,
  - solo si el EV ajustado sigue positivo.
- Picks incluyen `std`, `std_source`, `distribution`, `push_prob_pct`,
  `edge_se_pct`, `needs_review`, `injury_bump_pct`, `matchup_adj_pct`,
  `is_home`, `b2b_type`.

### `config.py`

- Version `3.2.0`.
- Nuevas variables: `API_TOKEN`, limites de exposicion, Kelly, bootstrap,
  shrinkage, rate limiting, CLV, `MAX_INJURY_BUMP`.
- `DB_PATH` default `data/nba_quant_v3.sqlite`.

---

## Bloque B â€” Scrapers y calidad de datos

### `utils/rate_limiter.py` (NUEVO)

- `TokenBucket` global thread-safe (`4 req/s`, burst 8).
- `http_get()` con reintentos, backoff exponencial + jitter, `Retry-After`.
- Logging de `status_code`, longitud y `body_head` en fallo.
- `http_get_json()` con error de JSON contextual.
- Soporta `curl_cffi` (impersonacion Chrome) y fallback `requests`.

### `utils/player_aliases.py` (NUEVO)

- Catalogo canonico con **mas de 150 alias** (nombres completos + apodos +
  variantes sin acentos).
- `canonical_player()`, `lookup_alias()`, `match_player()` fuzzy conservador
  (ambiguo -> `None`), `build_candidate_index()`.

### `utils/teams.py`

- `make_match_key(team_a, team_b, date_str)` incluye fecha
  (`BOS_vs_LAL_2026-12-02`) para evitar colisiones entre jornadas.
- `normalize_date()` acepta ISO, `YYYYMMDD` y epoch.
- Alias de equipos ampliados.

### `collectors/colombia_scraper.py`

- Rate limiting y reintentos en todas las casas.
- **Kambi:**
  - max 3 hilos para detalles,
  - validacion de frescura `<30s` por outcome/offer,
  - log de status/longitud si `listView` falla o devuelve 0 eventos,
  - match key con fecha.
- **Stake:**
  - intenta endpoints JSON internos antes del HTML,
  - parser HTML testeable (`_parse_stake_blob`),
  - normalizacion de probabilidad desde cuota (`_normalize_stake_probability`),
  - guarda muestra HTML en `data/debug` si no hay scripts,
  - fecha de inicio extraida del blob.
- **Betano:**
  - intenta agenda completa primero; si las rutas publicas dan 404, fallback a
    `hot/trending` con parser de `sixPackBlocks` (ML, handicap, total),
  - health-check minimo `BETANO_MIN_EVENTS`,
  - logging detallado,
  - home/away explicito cuando existe (`isHome`/`qualifier`).
- `get_best_available_line()` para game markets y props.
- `build_closing_line_rows()` y `capture_closing_lines(match_key)`.
- `fetch_all_colombia()` devuelve `errors`, `captured_at` y book counts.

### `collectors/injuries_b2b.py`

- Reintentos con backoff.
- Filtro de antiguedad `<48h`.
- Enriquecimiento con posicion, minutos, usage y `status_detail`.
- `b2b_type` (`b2b` / `3in4` / `none`) y `three_in_four_teams`.

---

## Bloque C â€” Riesgo, bankroll y validacion

### `storage/db.py`

- SQLite con `PRAGMA journal_mode=WAL`, `busy_timeout=5000`,
  `synchronous=NORMAL`.
- Transacciones explicitas `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK`.
- Migraciones idempotentes con `ALTER TABLE` (compatible con v2.2):
  - `odds_history`: `player`, `side`, `closing_odds`, `closing_at`, `result`,
    `bet_id`.
  - `bets`: `match_key`, `market_code`, `player`, `side`, `line`, `odds_close`,
    `clv`.
  - `bankroll_state`: `daily_exposure_cop`, `daily_exposure_date`,
    `player_exposure_cop`, `market_exposure_cop`.
- Indices `idx_odds_clv`, `idx_odds_bet`, `idx_bets_created`,
  `idx_bets_player`, `idx_bets_market`.
- Tabla `closing_lines` con actualizacion idempotente (no duplica cierres).
- `save_closing_lines()` actualiza `odds_history` y calcula CLV de apuestas.
- `compute_clv()`, `get_clv_summary()` por Tier/mercado.
- `add_bet()` valida y aplica:
  - stake maximo 2%,
  - exposicion diaria 15%,
  - exposicion por jugador 5%,
  - exposicion por mercado 8%,
  - bankroll suficiente,
  - registro en `odds_history` con `bet_id`.
- `settle_bet()` libera exposicion pendiente.
- `pending_exposure()` para auditoria.

### `api/server.py`

- Scheduler de closing lines cada 45s; detecta partidos a `<5 min`.
- `GET` no dispara refresh: devuelve 404 si no hay snapshot.
- `POST /api/nba/refresh` usa `BackgroundTasks`, responde 202 y lock.
- `GET /api/clv`, `/api/clv/{bet_id}`, `/api/exposure`.

---

## Bloque D â€” Arquitectura, concurrencia y seguridad

### `api/server.py`

- `verify_token` con `X-API-Token` / Bearer.
- Si `API_TOKEN` esta vacio, solo loopback; si esta definido, obligatorio.
- `threading.Lock` para impedir refrescos concurrentes.
- `GET /api/nba/picks` ya no bloquea con scraping.
- Montaje de `StaticFiles` y `/` con `FileResponse`.
- Lifespan con cancelacion limpia del scheduler.

### `bot/telegram_bot.py`

- `httpx.AsyncClient` en vez de `requests`.
- Headers con `X-API-Token`.
- `/bet` valida cuota, stake >0, tier y `MAX_STAKE_PCT` antes de llamar al API.
- `/refresh` hace polling de `refresh/status`.
- Errores HTTP granulares.

### `run_all.py`

- Health check con reintentos (40s) en vez de `time.sleep(2.5)`.
- `SIGINT`/`SIGTERM`.
- Logs a `logs/api.log` y `logs/bot.log`.
- Terminacion ordenada y `kill` de respaldo.

---

## Bloque E â€” Dashboard web

### `api/static/index.html` (NUEVO)

- HTML + CSS + JS vanilla, sin frameworks.
- Tiers A/B/C.
- Polling cada 30s a `/api/nba/picks`.
- Boton de refresh en background.
- Borde amarillo para `needs_review`.
- EV verde/rojo.
- Contexto: proyeccion, temporada, L10, L5, B2B, lesiones, warnings.

### `api/server.py`

- `app.mount("/static", StaticFiles(...))`.
- `GET /` sirve `index.html`.

---

## Tests

Nuevos archivos:

- `tests/conftest.py`
- `tests/test_distributions.py`
- `tests/test_model.py`
- `tests/test_aliases_teams.py`
- `tests/test_scrapers.py`
- `tests/test_db.py`
- `tests/test_api.py`
- `pytest.ini`

Resultado local:

```text
51 passed
```

Cubre distribuciones, Kelly/tiers, bootstrap, lesiones, matchup, proyeccion sin
doble conteo, alias, match key, parsers Kambi/Stake/Betano, migracion SQLite,
WAL, limites de exposicion, CLV, API y dashboard.

Verificaciones adicionales:

- `python -m compileall .` OK.
- Import de todos los modulos OK (`config`, `models`, `collectors`, `storage`,
  `api`, `bot`, `run_all`).
- Smoke test real con `uvicorn`:
  - `/health` 200,
  - `/` 200 con dashboard,
  - refresh real 202 y completado,
  - 10 partidos, BetPlay 528, Rushbet 518, Stake 468, Betano 36,
  - `/api/bets` 200 y `/api/bets/1/settle` 200,
  - `/api/clv/1` responde `available:false` (sin cierre capturado, correcto).

---

## Limitaciones y decisiones documentadas

1. **Betano agenda:** las rutas de agenda publica devolvieron 404 en el entorno
   de prueba. Se mantiene una lista de candidatos y fallback a `hot/trending`
   con parser de `sixPackBlocks`. No se invento un endpoint.
2. **Stake JSON:** los endpoints internos probados devolvieron 404. Se conserva
   parser HTML robusto + muestra de debug + normalizacion desde cuota.
3. **CLV:** depende de `start_time` y del scheduler; partidos sin hora no se
   capturan automaticamente.
4. **Posiciones:** `CommonPlayerInfo` se limita a 80 jugadores por refresh para
   no hacer cientos de requests; el resto usa la posicion masiva o `SF`.
5. **Calibracion:** los pesos log-odds son heuristicos por mercado/liquidez;
   no hay backtest historico propio. La tabla de CLV queda lista para calibrar.
6. **Push:** se reporta `push_prob_pct`; el motor condiciona a no-push y la
   liquidacion manual debe usar `VOID`.

## Compatibilidad

- No se elimino ninguna tabla de v2.2.
- Los campos nuevos se agregan con `ALTER TABLE`.
- El formato de los mensajes de Telegram se conserva, con campos nuevos
  opcionales (`needs_review`, `3in4`).
- No se incluye `.env` real ni credenciales.

