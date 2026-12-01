FROM python:3.12-slim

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
# The bot's profile photo, uploaded at startup when it changes.
COPY assets/avatar.png ./assets/avatar.png

# /data holds settings.json, the SQLite mappings DB, the encryption key,
# the session secret, and the Plex client id
VOLUME ["/data"]

# HTTP server: /webhook/seerr (webhook receiver) + /admin (webui)
EXPOSE 8765

CMD ["python", "-m", "bot"]
