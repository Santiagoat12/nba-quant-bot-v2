# CHANGELOG v3.2 — Refactor completo desde v2.2

Fecha: 2026-12-02
Rama base: `main` @ `cdb0d59` (v2.2)
Rama de trabajo: `refactor/v3.2-complete`
Version nueva: `3.2.0`

Este changelog documenta el refactor completo solicitado. No se hizo merge a
`main`.

---

## Bloque A — Modelo estadistico y matematico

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

## Bloque B — Scrapers y calidad de datos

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

## Bloque C — Riesgo, bankroll y validacion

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

## Bloque D — Arquitectura, concurrencia y seguridad

### `api/server.py`

- `verify_token` con `X-API-Token` / Bearer.
- (Corregido en v3.2.3: `API_TOKEN` es obligatorio siempre; se eliminó loopback.)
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

## Bloque E — Dashboard web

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

---

# Continuacion v3.2 — diagnostico, bot cliente y dashboard interactivo

## Diagnostico de Tiers vacios

- `models/funnel.py` (NUEVO): embudo secuencial con etapas
  capturadas -> emparejadas -> game logs >=5 -> proyeccion -> edge >0 ->
  edge > K*SE -> Tier -> riesgo/Kelly -> pick final.
- Motivos de descarte y `unmatched_players` (max 50) en `summary.funnel` y
  `summary.unmatched_players`.
- `GET /api/nba/picks` expone el embudo sin cambiar umbrales.
- Numeros reales de una corrida con 212 entradas book-level (BetPlay+Rushbet):
  - 106 lineas unicas capturadas,
  - 106 emparejadas,
  - 106 con >=5 game logs,
  - 106 con proyeccion,
  - 22 con edge >0,
  - 14 con edge > K*SE,
  - 22 con Tier (incluye 8 needs_review),
  - 0 riesgo/Kelly OK,
  - 0 picks finales.
  - Motivos: `no_tier` 84 y `kelly_below_min` 22.
  - Con `MIN_STAKE_COP=250` aparecen 5 lineas con stake; con 100 aparecen 16.
    No se cambio el default de 500.
- Otra corrida real (horario sin player props) dio `unique_lines=0`: Kambi
  devolvio detail con solo 3 mercados de partido. El dashboard ahora distingue
  "no hay props" de "los filtros no aprueban".
- `nba_api` sin `leaguedashplayergamelogs`: deteccion con `find_spec`, log INFO
  y fallback limpio a `LeagueGameLog` (6880 filas en el entorno del usuario),
  sin ERROR ruidoso.

## Bot Telegram cliente de la API

- `bot/telegram_bot.py` solo usa `httpx.AsyncClient`; no importa collectors.
- Reintentos con backoff ante API caida; error claro.
- `/props <jugador>` consulta `/api/nba/props` y agrupa lineas.
- `/summary` consulta `/api/nba/picks` y muestra el embudo.
- `mask_secrets` + filtro de logging: token de Telegram, API_TOKEN y ODDS_API_KEY
  nunca se imprimen; URLs Telegram se enmascaran como `/bot****/...`.
- Si falta `TELEGRAM_CHAT_ID`, `getUpdates` lo detecta y lo guarda en `.env`
  (sin imprimir el token).
- Comandos existentes conservados; se agregan `/props` y `/summary`.

## Arranque unico

- `python run_all.py` levanta API + bot con health check real, logs
  `logs/api.log` y `logs/bot.log`, SIGINT/SIGTERM y URL final del dashboard.
- `python run_all.py --api-only` levanta solo la API.
- Si falta `TELEGRAM_BOT_TOKEN`, arranca solo la API y avisa en una linea.
- Si el bot muere, la API sigue activa y se advierte.

## Dashboard interactivo

- Tabla agrupada por partido/jugador/mercado/linea con mejor cuota y casa,
  consenso sin margen, EV vs consenso (solo 2+ casas) y numero de casas.
- Busqueda, filtros por mercado/casa/partido/minimo de casas, needs_review,
  solo con pick y favoritos.
- Orden por cualquier columna, paginacion y exportacion CSV.
- Panel lateral: cuotas por casa, historial `odds_history`, ultimos 15 game logs
  con sparkline SVG, lesiones, B2B y std empirica.
- Panel de embudo con barras y explicacion del motivo principal.
- Barra de estado con ultima actualizacion, lineas por casa y progreso real del
  refresh (`/api/nba/refresh/status`).
- Auto-refresh cada 30 s conservando filtros, orden, pagina, scroll y panel.
- Responsive, modo oscuro, sin build; grafico inline sin CDN.

## Endpoints nuevos

- `GET /api/nba/odds-history`
- `GET /api/nba/player/{player_name}`
- `GET /api/nba/refresh/status` ahora incluye `progress`, `stage`, `message`.

## Tests

```text
75 passed
```

Nuevos: `tests/test_funnel.py`, `tests/test_bot.py`, `tests/test_run_all.py`.
Cubren embudo, motivos, riesgo/exposicion, cliente httpx con mock, enmascarado
de secretos, chat id, comandos `/props` y `/summary`, y `run_all --api-only`.

## Verificacion manual

- API real con `uvicorn` y dashboard `GET /` 200.
- POST `/api/nba/refresh` 202; poll de progreso hasta 100.
- Dashboard renderizado con Edge headless: 106 lineas, 4 Tier A, 2 Tier B,
  panel de embudo, sin errores de JavaScript en consola.
- `run_all.py --api-only` arranco en puerto libre y `/health` + `/` dieron 200.
- `.env` no esta trackeado por git; `.gitignore` lo excluye.

## Limitaciones

- Kambi puede no publicar player props en ciertos horarios; con `unique_lines=0`
  no hay picks. Se documenta y se muestra en el dashboard.
- No se agregaron fuentes nuevas de props (Stake/Betano no las aportan al modelo).
- Los umbrales EV/K_EDGE/Kelly/exposicion no se relajaron.

---

# Fix regresion Kambi — player props v3.2.1

## Causa raiz

Kambi cambio el schema de player props en el endpoint
`/betoffer/event/{id}.json`:

- Antes: `criterion.englishLabel` = `Points Scored By The Player - Including
  Overtime`, outcomes `OT_OVER`/`OT_UNDER` y `line` numerica.
- Ahora: `criterion.englishLabel` = `10+ Points Scored By The Player -
  Including Overtime`, outcome unico `OT_YES` (a veces `OT_NO`), y el umbral
  viene en el label; el `line` del outcome es 10000.

El parser v3.2.1 seguia comparando solo los labels exactos viejos y solo
aceptaba `OT_OVER`/`OT_UNDER`. Evidencia con un evento real:

```text
betOffers 409
old_exact_labels 0
sample_new ['10+ Points Scored By The Player - Including Overtime', ...]
outcome_types ['OT_CROSS','OT_ONE','OT_OVER','OT_TWO','OT_UNDER','OT_YES']
```

No era el rate limiter, el filtro de frescura ni `match_player`: era el
contrato del scraper. Ademas, `max_prop_events=12` recortaba eventos cuando
habia mas de 12 partidos; se subio a `KAMBI_MAX_PROP_EVENTS=50`.

## Arreglo

- `KAMBI_PROP_PATTERNS` + `kambi_prop_stat()` reconocen labels con umbral y
  labels historicos.
- Se aceptan `OT_YES`/`OT_NO` y `OT_OVER`/`OT_UNDER`.
- El umbral `10+` se modela como linea `9.5` (P(X >= 10)) y se conserva
  `line_label="10+"` para mostrar.
- `ALLOW_ONE_SIDED_PROPS=true` permite evaluar la cara Yes con cuota implicita;
  no se inventa un under.
- El detalle por evento se expone en `summary.scraper`:
  `betoffers`, `prop_betoffers`, `prop_outcomes`, `props`, `one_sided`,
  `live_props`, `reasons` y `events`.
- Se guarda una muestra `data/debug/kambi_betoffer_<event_id>.json` con
  `KAMBI_DEBUG_SAMPLE=true`.
- Los props live se capturan y se muestran en el dashboard, pero el motor los
  descarta con motivo `live` (no se apuesta en vivo), coherente con v2.2.

## Verificacion real

Una captura aislada de BetPlay devolvio:

```text
props 295
prop_betoffers 317
prop_outcomes 317
one_sided 295
live_props 295
reasons {'status_not_open': 22}
```

En el refresh completo:

```text
unique_lines 297
raw_entries 592
live_props_skipped 592
reasons [{'reason':'live','count':296}]
book_counts BetPlay 604, Rushbet 597, Betano 74, Stake 432
```

`props=296/297` demuestra que la captura ya no esta en 0. Esa corrida tenia solo
props live (los futuros aun no tenian player props); por eso no hay picks.
Cuando haya props pre-match, el motor los evalua con una o dos caras.

## Tests

- Fixture `tests/fixtures/kambi_player_props.json` con labels de umbral,
  `OT_YES` y moneyline.
- Test de contrato que exige 3 props parseados, lineas 9.5/5.5/24.5,
  `line_label` `10+` y un mercado de partido.
- Test de prop one-sided en `test_model.py`.
- Total: **75 passed**.

---

# Auditoría v3.2.2 — P0/P1/P2

## P0

- Props one-sided: se descuenta `ONE_SIDED_MARGIN=0.07` de la cuota
  implícita; solo Tier C, siempre `needs_review`. Si no cumple umbrales C, se
  descarta. No se relajó ningún umbral.
- Exposición diaria con `TIMEZONE` (default `America/Bogota`); el corte ya no
  ocurre a las 7 PM Colombia.
- Límites de stake/exposición sobre equity actual (`current + pending`), no
  `max(initial, equity)`.
- `_loopback` ya no acepta `testclient`; `API_HOST` público o
  `X-Forwarded-For`/`X-Real-IP`/`Forwarded` exigen `API_TOKEN`.
- Todos los handlers de Telegram usan `filters.Chat(TELEGRAM_CHAT_ID)`; un
  chat ajeno es ignorado. `main` no arranca con token/chat inválidos.
- TTL `STATS_TTL_HOURS=6` para `player_stats`, `team_metrics` y `player_std`;
  `refresh_stats=true` sigue forzando.

## P1

- Kambi: patrón `(3|three)[- ]point` corregido; criterios de jugador no
  reconocidos cuentan como `stat_desconocido`; fixture con los 8 stats en
  formato `N+`.
- Mojibake corregido en bot/changelog; test global falla si aparece mojibake

- Placeholders `tu_token_aqui` / `tu_chat_id_aqui` y chat IDs no numéricos se
  tratan como ausentes; `run_all` no inicia bot con token inválido.
- Lesiones: filtro 48h solo para QUESTIONABLE/GTD/DAY-TO-DAY; OUT se conserva.
  `DAY-TO-DAY` corregido; `usage_rate` eliminado y posición tomada de nba_stats.
- B2B/3-in-4 por fecha de cada partido; match_key en fecha ET; fallback de
  `normalize_date` avisa en log.
- Posiciones persistidas en SQLite (`player_positions`) y completadas por
  lotes de 80 entre refreshes; se reporta cuántas faltan.
- Distribución empírica con suavizado Laplace; probabilidad estadística
  limitada a [0.03, 0.97] antes de log-odds.
- Bootstrap: incertidumbre extra por lesiones/matchup/B2B; Tier se calcula
  antes del bootstrap; `summary.elapsed_ms` y `refresh_seconds`.
- Tope `MAX_TOTAL_ADJUSTMENT=0.15` con warning; se guarda bruto y aplicado.
- Scheduler CLV: set de partidos capturados por día, scrape solo de próximos;
  `AUTO_REFRESH` cada `REFRESH_INTERVAL_MIN`.
- Bot `/bet` toma `match_key/player/side/line/market_code` del pick, valida
  stake contra equity y registra CLV.

## P2

- `rate_limiter` acepta `expected_status`; los 404/403 esperados de
  Stake/Betano se registran INFO, no ERROR.
- Stake: `_implied_stake_probability` documenta que `provider_prob` incluye
  margen; alias histórico conservado.
- Kambi freshness desactivada por defecto (`KAMBI_FRESHNESS_SECONDS=0`).
- Telegram: tarjetas y listas dinámicas en HTML con `html.escape`.
- `odds_history` retención `ODDS_HISTORY_DAYS=30`; `requirements.lock`;
  `LOGS_DIR` relativo al repo; imports duplicados limpiados.

## Verificación

```text
pytest -q: 104 passed
```

Benchmark sintético de 500 props (mismo entorno, CPU):
`BOOTSTRAP_SAMPLES=30` ≈ 118.8 s; `=300` ≈ 103.0 s (variación de carga).
El bootstrap es el costo dominante; `BOOTSTRAP_SAMPLES` es configurable.

## Hallazgos de auditoría (no bloqueantes)

- `utils/player_aliases._score` usa `list(set)` para la inicial+apellido; el
  orden no es determinista aunque el umbral conservador evita falsos positivos
  en los casos cubiertos.
- El dashboard no puede mostrar EV no-vig de un prop one-sided (no hay under);
  muestra `—` y lo explica.
- `settle_bet` mantiene la exposición diaria acumulada al liquidar; es
  intencional (el límite diario es de stakes del día), mientras jugador/mercado
  se liberan.
- Stake conserva fallback HTML porque sus endpoints JSON internos devuelven
  404; Betano conserva fallback hot/trending.

---

# v3.2.3 — Corrección obligatoria

## Cambios que reemplazan v3.2.2

- `ALLOW_ONE_SIDED_PROPS=false` por defecto. Si se activa: `ONE_SIDED_MARGIN`
  del 7%, solo Tier C con sus umbrales intactos y `needs_review`.
- `API_TOKEN` es obligatorio para TODAS las escrituras y para
  `GET /api/nba/contrast`; se eliminó la excepción de loopback y
  `ALLOW_LOCAL_WRITES`. `TrustedHostMiddleware` usa `ALLOWED_HOSTS`
  (`127.0.0.1,localhost` por defecto). El dashboard guarda el token en
  `localStorage["nba_api_token"]` y lo envía en POST/Actualizar.
- Kambi: mapeo EXACTO por `KAMBI_PROP_LABELS`; se quitó el prefijo `N+`;
  se agregó `three-point field goals made by the player - including overtime`;
  se eliminó `KAMBI_PROP_PATTERNS`; labels de jugador sin mapa cuentan como
  `unmapped_label`. Fixtures con 8 labels N+ y 8 sin N+.
- Telegram: sin autodetección por `getUpdates`; sin chat id entero válido no
  arranca. Redacción sobre `getMessage()`, args vaciados, `exc_info` redactado
  y httpx/httpcore en WARNING. POST sin reintentos y timeout con estado
  desconocido (`/bank` antes de repetir). Confirmaciones de `/bet` y `/settle`
  sin `parse_mode`. Chat ajeno no ejecuta handlers ni llama a la API.
- Lesiones: un OUT antiguo bloquea props del jugador pero no suma bump.
  Se eliminó `usage_rate`.
- Bootstrap: se revirtió la incertidumbre inventada por ajustes; solo se
  ejecuta después de clasificar tier.
- Kambi freshness: `KAMBI_FRESHNESS_SECONDS=0` desactiva explícitamente el
  filtro. Default 0.

## Correcciones adicionales

- CLV filtra por `side` en `save_closing_lines`, `get_closing_line` y
  `compute_clv`.
- `odds_api_contrast` no devuelve URL, texto ni body; solo tipo/status.
- Betano/Stake: handicap con signo al final, descarte `|línea|>40`, epoch ms
  a ISO UTC, merge prefiere start parseable, selección `X` no mapea a equipo y
  filtros de ganador/total por listas blancas.
- `ENABLE_GAME_PICKS=false` por defecto.
- `player_aliases._score` sin reglas de subconjunto/último token.
- Rechazo `team_mismatch`.
- Fallo cerrado si ESPN/B2B fallan; TTL de stats no sobrescribe snapshots
  vacíos y bloquea picks con motivo.
- `/api/nba/picks`: antigüedad máxima 30 min (`PICKS_MAX_AGE_MIN`), partidos
  iniciados, `start_time` inválido y parlays con pierna iniciada se excluyen;
  `stale` y `stale_reason`. Dashboard y bot los muestran.
- Exposición diaria por día Bogotá convirtiendo `created_at`; límites con
  equity = disponible + pendiente; consumo acumulado entre picks.
- `run_all` continúa solo API si token/chat faltan o son inválidos, una línea.
- Requirements fijados a las versiones solicitadas; lock coherente.

## Verificación

`pytest` completo: 130 passed (sin red). Se eliminaron tests de autodetección
de chat (comportamiento eliminado) y se actualizaron los tests que asumían
OUT con bump, loopback sin token, `ALLOW_ONE_SIDED_PROPS=true` y conteo de 8
props.
