FROM python:3.12-slim

# Shown by registries and by Unraid's Docker tab. The icon URL matches the
# Unraid template's <Icon>.
LABEL org.opencontainers.image.title="Usher" \
      org.opencontainers.image.description="Telegram front desk for a Plex server: requests, subscriptions and issue reports" \
      org.opencontainers.image.source="https://github.com/cajunflavoredbob/usher" \
      org.opencontainers.image.licenses="MIT" \
      net.unraid.docker.icon="https://raw.githubusercontent.com/cajunflavoredbob/usher/main/icon.png"

WORKDIR /app

COPY requirements.txt .
# tornado's test suite and cryptography's hpke stub carry sample keys; nothing
# imports them at runtime. Removed in the same layer so no layer holds them.
RUN pip install --no-cache-dir -r requirements.txt \
 && rm -rf /usr/local/lib/python3.12/site-packages/tornado/test \
           /usr/local/lib/python3.12/site-packages/cryptography/hazmat/bindings/_rust/openssl/hpke.pyi

# Glob, not an explicit list: v0.12.0 shipped broken because two new root
# modules weren't added to the old hand-maintained list. Every root .py is
# an app module, so copy them all.
COPY *.py ./
COPY bot/ ./bot/
# Read at startup for the Admin's What's new DM (bot/release_notes.py).
COPY CHANGELOG.md ./CHANGELOG.md
# The bot's profile photo, uploaded at startup when it changes.
COPY assets/avatar.png ./assets/avatar.png

# /data holds settings.json, the SQLite mappings DB, the encryption key,
# the session secret, and the Plex client id
VOLUME ["/data"]

# HTTP server: /webhook/seerr (webhook receiver) + /admin (webui)
EXPOSE 8765

# Starts as root only long enough to give /data to PUID:PGID (default 99:100)
# and drop to that user, then runs `python -m bot`. See docker_entrypoint.py.
CMD ["python", "docker_entrypoint.py"]
