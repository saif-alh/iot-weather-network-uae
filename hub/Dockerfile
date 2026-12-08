FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY weather_hub.py simulate_node.py export_csv.py ./

CMD ["python", "weather_hub.py"]
