FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    gcc \
    g++ \
    python3-dev \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip uninstall -y pyrofork >/dev/null 2>&1 || true
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p downloads temp logs

# Flask keep-alive server port (see keep_alive.py / config.PORT)
EXPOSE 8080

CMD ["python", "bot.py"]
