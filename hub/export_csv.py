#!/usr/bin/env python3
"""
export_csv.py
Exports everything in the database to plain CSV files (one row per timestamp)
for backup and for the analysis notebook.

Run it with:  ./run.sh backup
Files appear in the backups/ folder, named with today's date.
"""

import csv
import os
import time
from datetime import datetime, timezone

DATASETS = {
    "node": 'r._measurement == "node"',
    "reference_ead": 'r._measurement == "reference" and r.source == "EAD"',
    "reference_metar": 'r._measurement == "reference" and r.source == "METAR"',
    "link": 'r._measurement == "link"',
}

SKIP_COLUMNS = {"result", "table", "_start", "_stop", "_measurement"}


def main():
    from influxdb_client import InfluxDBClient

    bucket = os.getenv("INFLUX_BUCKET", "weather")
    days = int(os.getenv("EXPORT_DAYS", "120"))
    out_dir = os.getenv("EXPORT_DIR", "/backups")
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    os.makedirs(out_dir, exist_ok=True)

    client = InfluxDBClient(url=os.getenv("INFLUX_URL", "http://influxdb:8086"),
                            token=os.getenv("INFLUX_TOKEN"), org=os.getenv("INFLUX_ORG"),
                            timeout=120000)
    query_api = client.query_api()

    for name, condition in DATASETS.items():
        flux = f'''
from(bucket: "{bucket}")
  |> range(start: -{days}d)
  |> filter(fn: (r) => {condition})
  |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
'''
        rows = []
        columns = []
        for table in query_api.query(flux):
            for record in table.records:
                row = {k: v for k, v in record.values.items() if k not in SKIP_COLUMNS}
                t = row.pop("_time")
                row = {"time_utc": t.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                       "unix_time": int(t.timestamp()), **row}
                rows.append(row)
                for key in row:
                    if key not in columns:
                        columns.append(key)
        rows.sort(key=lambda r: r["unix_time"])
        path = os.path.join(out_dir, f"{bucket}_{name}_{stamp}.csv")
        with open(path, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=columns or ["time_utc"])
            writer.writeheader()
            writer.writerows(rows)
        print(f"{name}: {len(rows)} rows -> {path}")

    client.close()


if __name__ == "__main__":
    main()
