FROM ghcr.io/astral-sh/uv:0.13.9 AS uv
FROM python:3.13-slim-trixie

RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium fonts-liberation novnc openbox tzdata \
    util-linux websockify x11-utils x11vnc xauth xvfb \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 notifier \
    && useradd --uid 10001 --gid notifier --create-home notifier \
    && install -d -m 0700 -o notifier -g notifier \
        /home/notifier/.config /home/notifier/.local /home/notifier/.local/state \
        /home/notifier/.config/info-kierowca-notifier \
        /home/notifier/.local/state/info-kierowca-notifier

WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-cache
COPY src/ src/
RUN uv sync --locked --no-dev --no-editable --no-cache
COPY --chmod=755 docker/entrypoint.sh /usr/local/bin/notifier-entrypoint
ENV HOME=/home/notifier PATH=/app/.venv/bin:$PATH \
    INFO_KIEROWCA_SERVICE=1 PYTHONUNBUFFERED=1 TZ=Europe/Warsaw

USER notifier
ENTRYPOINT ["/usr/local/bin/notifier-entrypoint"]
