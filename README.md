# NBA Quant Bot Colombia — v3.2

Bot local de analisis cuantitativo NBA para el mercado regulado de Colombia
(BetPlay, Rushbet, Stake CO, Betano CO), con API FastAPI, dashboard web en
tiempo real, SQLite y bot de Telegram.

> **v3.2** reemplaza el motor de v2.2: distribuciones por prop, std empirica con
> game logs, shrinkage jerarquico, mezcla en log-odds, bootstrap del edge,
> lesiones contextuales, limites de exposicion, CLV y API no bloqueante.

## Cambios principales

- **Modelo:** Binomial Negativa/Poisson para conteos, CDF empirica para props
  combinados, Normal truncada en 0 como fallback. Nada de `norm.cdf` para todo.
- **Varianza:** `player_std` calculado con los ultimos 15 game logs por jugador,
  condicionado a minutos y con shrinkage por posicion (`k=5`).
- **L5/L10:** ventanas disjuntas (ultimos 5 + 5 anteriores + temporada), sin
  doble conteo; pesos segun minutos jugados.
- **Mercado:** mezcla en log-odds con peso heuristico por mercado y liquidez.
- **Edge:** bootstrap de 300 muestras; un pick se marca `needs_review` si
  `edge < K_EDGE * SE(edge)`.
- **Lesiones:** bump por posicion, minutos liberados y estado
  OUT/DOUBTFUL/QUESTIONABLE/GTD, con tope `MAX_INJURY_BUMP`.
- **Riesgo:** Kelly 10% / 6% / 3%, stake maximo 2% del bankroll, limites diario,
  por jugador y por mercado. `MIN_STAKE_COP` ya **no** fuerza apuestas.
- **Combinadas:** penalizacion de correlacion 0.85 y bloqueo del mismo jugador.
- **Scrapers:** rate limiting global, reintentos con jitter, Kambi con 3 hilos,
  Stake con normalizacion de probabilidad desde cuota, Betano con parser de
  `sixPackBlocks`, logs de diagnostico.
- **CLV:** `closing_lines`, `odds_history` ampliado, scheduler a <5 min del
  inicio y resumen de CLV por Tier/mercado.
- **API:** refresh en `BackgroundTasks`, lock, token para escrituras, GET sin
  refresh y 404 si no hay snapshot.
- **Telegram:** `httpx.AsyncClient`, validacion de cuota/stake y errores
  granulares.
- **Dashboard:** `api/static/index.html` con tabla agrupada, filtros, panel lateral,
  historial de odds, game logs, favoritos, CSV, embudo y progreso real.
- **Diagnostico:** `summary.funnel` y `summary.unmatched_players` explican por que
  una linea no llega a pick; no se relajan umbrales.
- **Telegram:** cliente puro de la API, sin scraping local; `/props` y `/summary`.
- **Arranque:** `python run_all.py` levanta API + bot; `--api-only` o token
  ausente levantan solo la API.

## Requisitos

- Linux/WSL (Ubuntu recomendado), Python 3.11+.
- Sin GPU. Sin dependencias de pago.
- Credenciales opcionales: Telegram y The Odds API.

## Instalacion en WSL

```bash
git clone https://github.com/Santiagoat12/nba-quant-bot-v2.git
cd nba-quant-bot-v2
git checkout refactor/v3.2-complete

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edita .env con tus credenciales (NUNCA lo subas)
```

## Configuracion

Variables mas importantes (ver `.env.example`):

| Variable | Default | Descripcion |
|---|---:|---|
| `DB_PATH` | `data/nba_quant_v3.sqlite` | SQLite local |
| `API_TOKEN` | vacio | Token de escrituras; si esta vacio solo se permite loopback |
| `MAX_STAKE_PCT` | `0.02` | Stake maximo por apuesta |
| `MAX_DAILY_EXPOSURE_PCT` | `0.15` | Exposicion diaria maxima |
| `MAX_PLAYER_EXPOSURE_PCT` | `0.05` | Exposicion por jugador |
| `MAX_MARKET_EXPOSURE_PCT` | `0.08` | Exposicion por mercado |
| `MIN_STAKE_COP` | `500` | Minimo operativo; si Kelly da menos, no se apuesta |
| `BOOTSTRAP_SAMPLES` | `300` | Muestras del bootstrap |
| `K_EDGE` | `1.0` | Multiplicador de SE para revision |
| `ENABLE_CLOSING_SCHEDULER` | `true` | Captura automatica de cierres |
| `KAMBI_MAX_PROP_EVENTS` | `50` | Eventos Kambi a consultar para props |
| `ALLOW_ONE_SIDED_PROPS` | `true` | Aceptar props Kambi de umbral solo Yes |

Si expones la API fuera de `127.0.0.1`, define un `API_TOKEN` largo y aleatorio.
Las escrituras (`POST`) exigen `X-API-Token` o `Authorization: Bearer ...`.
El dashboard local funciona sin token mientras la API escuche en loopback.

## Ejecucion

```bash
# API + bot con health check, logs y manejo de SIGTERM
python run_all.py

# Solo API (dashboard / tests / sin token de Telegram)
python run_all.py --api-only
```

Si falta `TELEGRAM_BOT_TOKEN`, `run_all.py` arranca solo la API y lo avisa en una
linea. Si falta `TELEGRAM_CHAT_ID`, el bot lo intenta detectar con `getUpdates`
cuando le escribes "hola"; lo guarda en `.env` y nunca imprime el token.

o por separado:

```bash
uvicorn api.server:app --host 127.0.0.1 --port 8000
python -m bot.telegram_bot
```

Dashboard: <http://127.0.0.1:8000>

Primer refresh (obligatorio para que los GET devuelvan datos):

```bash
curl -X POST http://127.0.0.1:8000/api/nba/refresh
curl -X POST "http://127.0.0.1:8000/api/nba/refresh?refresh_stats=true"
```

El refresh corre en background. Consulta
`GET /api/nba/refresh/status` para el progreso real (`progress`, `stage`,
`message`).

## Bot de Telegram

Es un cliente de la API local: no scrapea ni calcula nada.

```text
/start
/refresh [stats]
/picks
/props LeBron James
/summary
/tiera /tierb /tierc /parlays /contraste /b2b /lesiones /bank /bet /settle
```

`/summary` muestra el embudo: líneas capturadas, emparejadas, game logs,
proyección, edge, significancia, Tier, riesgo y pick final, con el motivo de
descarte más frecuente. Si la API está caída, el bot reintenta con backoff y
responde un error claro.

## Diagnostico de props Kambi

Comando aislado (no toca el modelo ni apuestas):

```bash
python - <<'PY'
from collectors.colombia_scraper import fetch_kambi_operator
for casa in ("BetPlay", "Rushbet"):
    data = fetch_kambi_operator(casa, include_props=True)
    stats = data["scraper_stats"]
    print(casa, "props:", len(data["props"]), "stats:", {
        "betoffers": stats["betoffers"],
        "prop_betoffers": stats["prop_betoffers"],
        "props": stats["props"],
        "one_sided": stats["one_sided"],
        "live": stats["live_props"],
        "reasons": stats["reasons"],
        "sample": stats.get("sample_json"),
    })
PY
ls -lh data/debug/kambi_betoffer_*.json
```

El campo que identifica un player prop es
`betOffers[].criterion.englishLabel` (ej. `10+ Points Scored By The Player -
Including Overtime`), y el lado es `outcomes[].type` (`OT_YES` / `OT_NO`).

Lectura (404 si no hay snapshot):

- `GET /health`
- `GET /api/nba/picks`
- `GET /api/nba/events`
- `GET /api/nba/markets`
- `GET /api/nba/props`
- `GET /api/nba/props?player=LeBron%20James`
- `GET /api/nba/odds-history?match_key=...&market=...&line=...&player=...`
- `GET /api/nba/player/{nombre}`
- `GET /api/nba/injuries`
- `GET /api/nba/b2b`
- `GET /api/bankroll`
- `GET /api/bets`
- `GET /api/clv` y `GET /api/clv/{bet_id}`
- `GET /api/exposure`

Escritura (token o loopback):

- `POST /api/nba/refresh`
- `POST /api/bankroll`
- `POST /api/bets`
- `POST /api/bets/{id}/settle`

## Tests

```bash
pytest -q
```

Cobertura minima incluida:

- distribuciones y complementos,
- Kelly, tiers, bootstrap, lesiones, matchup y proyeccion sin doble conteo,
- alias/matching de jugadores y match key con fecha,
- contratos de parsers Kambi/Stake/Betano,
- migracion SQLite v2.2 -> v3.2, WAL, limites, CLV,
- API, dashboard, autenticacion, embudo, cliente del bot y `run_all --api-only`.

## Estructura

```
api/server.py                 FastAPI, auth, background refresh, scheduler CLV
api/static/index.html         dashboard vanilla
collectors/nba_stats.py       stats, game logs, std empirica
collectors/colombia_scraper.py scrapers CO, rate limit, closing lines
collectors/injuries_b2b.py    ESPN <48h, b2b / 3in4
collectors/odds_api_contrast.py contraste sharp opcional
models/distributions.py       NB, Poisson, truncada, CDF empirica
models/hybrid_engine.py       proyeccion, log-odds, edge, riesgo
models/funnel.py              embudo de diagnostico
storage/db.py                 WAL, transacciones, exposicion, CLV
utils/player_aliases.py       150+ alias + fuzzy matching
utils/rate_limiter.py         token bucket, reintentos, jitter
bot/telegram_bot.py           cliente async de la API
run_all.py                    API + bot, health check, --api-only
tests/                        pytest
```

## Limitaciones conocidas

- **Betano:** la agenda publica (`/api/sports/BASK/events`) devuelve 404 desde
  este entorno; se intentan varias rutas y, como fallback, se usa el endpoint
  `hot/trending` + parser de `sixPackBlocks`. Queda registrado en logs. Cuando
  Betano publique una agenda estable, solo hay que ajustar
  `BETANO_AGENDA_CANDIDATES`.
- **Stake:** los endpoints JSON internos probados devuelven 404; se conserva el
  parser HTML con normalizacion de probabilidad desde la cuota y se guarda una
  muestra del HTML si no hay scripts.
- **CLV:** requiere que el partido tenga `start_time` y que el scheduler este
  activo. Si la casa no publica hora, no se captura cierre automaticamente.
- **Posiciones:** se usa un endpoint masivo cuando expone posicion; si no, se
  consulta `CommonPlayerInfo` para los 80 jugadores con mas minutos.
- **Calibracion:** los pesos estadistica/mercado son heuristicos por mercado y
  liquidez. No hay backtest historico propio todavía; la infraestructura de CLV
  ya queda lista para calibrarlos.
- **Player props:** BetPlay/Rushbet son la fuente principal de props de jugador.
  Kambi ahora publica props de umbral con el formato
  `"10+ Points Scored By The Player - Including Overtime"` y outcome
  `OT_YES`/`OT_NO` (solo Yes en la practica). v3.2.1 parsea ambos formatos
  (umbral y over/under historico). `ALLOW_ONE_SIDED_PROPS=true` permite modelar
  la cara disponible usando la cuota implicita; si se pone `false`, esos props
  se descartan. El detalle por evento y una muestra JSON quedan en
  `summary.scraper` y `data/debug/kambi_betoffer_*.json`.
- **Props live:** se capturan y se muestran en el dashboard, pero el motor no
  apuesta props en vivo. Si `summary.funnel.live_props_skipped` es alto y
  `unique_lines` solo contiene live, espera líneas pre-match.
- **Push:** en lineas enteras se reporta `push_prob_pct`; el motor usa
  probabilidades condicionadas a no-push. La liquidacion real de push debe
  registrarse como `VOID` manualmente.

## Aviso

Herramienta de analisis, no una garantia de rentabilidad. El juego con dinero
real implica riesgo. Verifica la legislacion y los terminos de cada casa.
