# vatsim-atc-collector

Recolector personal de actividad de controladores de VATSIM para **VATSIM Route Planner**.

GitHub Actions corre `collect.py` cada hora; cada corrida lee el feed público de VATSIM
(`data.vatsim.net/v3/vatsim-data.json`) cada 2 minutos durante ~55 minutos y guarda una fila por
sesión de controlador en `data/sessions/AAAA-MM.csv`:

| columna | qué es |
|---|---|
| callsign, cid, facility | identificación de la posición (sin nombres) |
| frequency | frecuencia; `199.998` = conectado sin dar servicio |
| logon, first_seen, last_seen | inicio de la sesión y ventana en que se vio |
| snapshots | lecturas en que apareció |
| text | texto del controlador (p. ej. "I control CHA, GSO, AGS") para modelar el top-down |

Datos públicos de VATSIM; uso personal.
