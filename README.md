# IoT Weather Network for Scalable Environmental Monitoring in the UAE

Capstone project (IDS494, Capstone Project II), Zayed University, Fall 2026
**Student:** Saif Abdulla Alhammadi · **Supervisor:** Dr. Kaustuv Ganguli

📄 **[Read the full final report (PDF)](report/IDS494_Final_Report_Saif_Alhammadi_202220746.pdf)**

A low-cost IoT weather node and edge hub, tested at four sites in Abu Dhabi and checked against official stations: METAR reports from Zayed International Airport (OMAA) and Al Bateen Executive Airport (OMAD), and the Environment Agency – Abu Dhabi (EAD) air-quality network.

## Key results

| Measure | Result |
|---|---|
| Data delivered (field deployments) | 99.94% |
| Pressure error after calibration | 3.8 → 0.3 hPa at all four sites |
| Median delay, node to hub | about 1 second |
| Survey (50 respondents) | 90% would use and trust a verified local dashboard |

Temperature accuracy depended on where the node was placed: low siting without a radiation shield read more than 5 °C warm at night.

## How it works

```
ESP32 node (SHT31 · BMP280 · GP2Y1010)
   │  JSON over MQTT every 10 s, offline buffer of 180 readings
   ▼
Raspberry Pi 4 edge hub (Docker)
   ├─ Mosquitto      MQTT broker
   ├─ weather_hub    Python service: validation, calibration, derived values,
   │                 link quality, METAR + EAD reference data
   ├─ InfluxDB 2     time-series storage
   └─ Grafana        live dashboard (remote access via Tailscale)
```

## Repository layout

| Path | Contents |
|---|---|
| `firmware/weather_node/` | ESP32 firmware (Arduino) |
| `hub/` | Hub service, CSV export, node simulator, Dockerfile |
| `grafana/` | Dashboard and provisioning |
| `mosquitto/` | Broker configuration |
| `tests/` | Automated tests for the hub (pytest) |
| `report/` | Final capstone report (PDF) |
| `analysis/` | Scripts that produce the report's figures and tables |
| `docker-compose.yml`, `run.sh`, `pi-setup.sh` | Deployment on the Raspberry Pi |
| `.env.example` | Settings template (no real credentials) |

## Running it

1. On the Raspberry Pi: `sudo ./pi-setup.sh`, then `./run.sh init` (creates `.env` with random passwords) and `./run.sh live` (starts the stack).
2. In `firmware/weather_node/weather_node.ino`, enter your Wi-Fi name and password and the node login shown by `./run.sh node-login`, then flash the ESP32.
3. Open Grafana on port 3000 of the Pi.
4. Without hardware: `./run.sh test` starts a simulated node.

Run the tests with `pytest tests/`.

## Notes

- All passwords and network names in this repository are placeholders.
- The field data and survey responses are not included. The analysis scripts expect `export/weather_all.csv` (from `hub/export_csv.py`) and `survey_responses.csv`.
