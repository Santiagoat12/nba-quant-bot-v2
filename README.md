# NBA Quant Bot Colombia â€” v3.2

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
- **Dashboard:** `api/static/index.html` con polling cada 30s, Tiers A/B/C,
  resaltado de `needs_review`, EV con color y contexto.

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
| `BOOTSTRAP_SAMPLES` | `300` | Muestras del bootstrap |
| `K_EDGE` | `1.0` | Multiplicador de SE para revision |
| `ENABLE_CLOSING_SCHEDULER` | `true` | Captura automatica de cierres |

Si expones la API fuera de `127.0.0.1`, define un `API_TOKEN` largo y aleatorio.
Las escrituras (`POST`) exigen `X-API-Token` o `Authorization: Bearer ...`.
El dashboard local funciona sin token mientras la API escuche en loopback.

## Ejecucion

```bash
# API + bot con health check, logs y manejo de SIGTERM
python run_all.py
```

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
`GET /api/nba/refresh/status` para ver el progreso.

## Endpoints

Lectura (404 si no hay snapshot):

- `GET /health`
- `GET /api/nba/picks`
- `GET /api/nba/events`
- `GET /api/nba/markets`
- `GET /api/nba/props`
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
- API, dashboard y autenticacion.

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
storage/db.py                 WAL, transacciones, exposicion, CLV
utils/player_aliases.py       150+ alias + fuzzy matching
utils/rate_limiter.py         token bucket, reintentos, jitter
bot/telegram_bot.py           bot async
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
  liquidez. No hay backtest historico propio todavÃ­a; la infraestructura de CLV
  ya queda lista para calibrarlos.
- **Push:** en lineas enteras se reporta `push_prob_pct`; el motor usa
  probabilidades condicionadas a no-push. La liquidacion real de push debe
  registrarse como `VOID` manualmente.

## Aviso

Herramienta de analisis, no una garantia de rentabilidad. El juego con dinero
real implica riesgo. Verifica la legislacion y los terminos de cada casa.
