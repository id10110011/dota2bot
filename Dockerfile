FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 bot \
    && useradd --uid 10001 --gid bot --no-create-home --shell /usr/sbin/nologin bot \
    && install -d -o bot -g bot -m 0750 /app/data

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY --chmod=0644 bot.py cards.py inspect_party.py ./
COPY assets/ ./assets/
RUN chmod -R a+rX /app/assets

USER bot
ENTRYPOINT ["python", "/app/bot.py"]
