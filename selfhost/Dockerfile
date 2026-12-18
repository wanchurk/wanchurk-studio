FROM --platform=$BUILDPLATFORM node:22-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS styles
WORKDIR /app/theme/static_src
COPY theme/static_src/package*.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY theme/static_src/ ./
COPY templates/ /app/templates/
COPY apps/ /app/apps/
RUN --network=none npm run build

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libpq5 curl ffmpeg gettext \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN python -c "from pathlib import Path; r=Path('requirements.txt').read_text(); assert '# Dev/Test' in r and '# Monitoring' in r; Path('/tmp/runtime.txt').write_text(r.split('# Dev/Test')[0] + r.split('# Monitoring')[1])" \
    && pip install --no-cache-dir -r /tmp/runtime.txt && pip check
COPY manage.py Caddyfile LICENSE ./
COPY apps/ apps/
COPY config/ config/
COPY providers/ providers/
COPY locale/ locale/
COPY templates/ templates/
COPY static/ static/
COPY theme/__init__.py theme/apps.py theme/
COPY theme/static/ theme/static/
COPY --from=styles /app/theme/static/css/dist/styles.css theme/static/css/dist/styles.css
COPY selfhost/plan.py selfhost/plan.py
RUN --network=none set -eu; \
    for po in locale/zh_Hans/LC_MESSAGES/*.po; do msgfmt -o "${po%.po}.mo" "$po"; done; \
    DJANGO_SETTINGS_MODULE=config.settings.production SECRET_KEY="$(python -c 'import secrets;print(secrets.token_hex(48))')" \
        ENCRYPTION_KEY_SALT="$(python -c 'import secrets;print(secrets.token_hex(32))')" \
        DATABASE_URL=sqlite:///:memory: python manage.py collectstatic --noinput --verbosity 0; \
    mkdir -p /app/media; chown 65532:65532 /app/media; chmod 0755 /app/media; \
    install -d -o 65532 -g 65532 -m 0700 /var/tmp/studio-uploads
USER 65532:65532
EXPOSE 8000
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "2"]
