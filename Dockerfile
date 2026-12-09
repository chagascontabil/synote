FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 SYNOTE_DATA_DIR=/dados
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY synote ./synote
COPY agente ./agente

RUN useradd --system --uid 10001 --home /dados synote && mkdir -p /dados && chown synote /dados
USER synote
VOLUME /dados
EXPOSE 8000

CMD ["python", "-m", "synote", "web", "--host", "0.0.0.0", "--port", "8000"]
