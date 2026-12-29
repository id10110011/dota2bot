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
RUN --mount=type=secret,id=pip_ca \
    if [ -f /run/secrets/pip_ca ]; then export PIP_CERT=/run/secrets/pip_ca; fi \
    && python -m pip install --disable-pip-version-check --no-cache-dir -r requirements.txt \
    && python -m pip check

COPY --chmod=0644 bot.py ./
COPY dota_bot/ ./dota_bot/
COPY assets/ ./assets/
RUN chmod -R a+rX /app/assets /app/dota_bot

USER bot
ENTRYPOINT ["python", "/app/bot.py"]
