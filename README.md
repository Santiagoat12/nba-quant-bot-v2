# NBA Quant Bot Colombia v2.2 (API Propia + Contraste Sharp Opcional)

## Novedades en v2.2
- **Shrinkage Bayesiano por partidos jugados (`gp_l10`, `gp_l5`):** Si un jugador jugó pocos partidos recientes (ej. regreso de lesión como Ja Morant), el peso de `L5`/`L10` baja proporcionalmente y vuelve al promedio de temporada.
- **Protección contra regreso reciente:** Jugadores con `<= 2` juegos en L5 no entran automáticamente a Tier A y muestran alerta de muestra baja.
- **Amortiguador de EV > +12%:** Suaviza divergencias extremas contra el mercado y avisa confirmar titularidad/rotación.
- **Contraste opcional con The Odds API (`/contraste`):** Compara las mejores cuotas de BetPlay, Rushbet, Stake y Betano contra Pinnacle/sharp books solo cuando tú lo pides (0 créditos en uso normal).
