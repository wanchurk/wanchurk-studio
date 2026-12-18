"""Emit private Compose JSON only to the installing user's protected file."""

import json
import re
import secrets
import sys
from pathlib import Path

POSTGRES = "postgres:16-alpine@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93"
CADDY = "caddy:2-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0"
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


def plan(image, target):
    if not re.fullmatch(r"ghcr\.io/wanchurk/wanchurk-studio@sha256:[a-f0-9]{64}", image):
        raise ValueError("Expected a verified Studio image digest")
    local = target == "local"
    if not local and (len(target) > 100 or not re.fullmatch(rf"(?:{LABEL}\.)+[a-z]{{2,63}}", target)):
        raise ValueError("Use a lowercase DNS hostname, without URL scheme, port or path (maximum 100 characters)")
    host = "127.0.0.1" if local else target
    origin = "http://127.0.0.1:8765" if local else f"https://{host}"
    password = secrets.token_hex(32)
    env = {
        "DJANGO_SETTINGS_MODULE": "config.settings.selfhost",
        "DEBUG": "False",
        "ALLOWED_HOSTS": host,
        "APP_URL": origin,
        "SECRET_KEY": secrets.token_hex(48),
        "ENCRYPTION_KEY_SALT": secrets.token_hex(32),
        "DATABASE_URL": f"postgres://studio:{password}@postgres:5432/studio",
        "SIGNUP_MODE": "closed",
        "STORAGE_BACKEND": "local",
        "EMAIL_BACKEND_TYPE": "disabled",
        "MEDIA_ROOT": "/app/media",
        "SERVE_MEDIA": "True" if local else "False",
    }
    db = {
        "image": POSTGRES,
        "environment": {"POSTGRES_USER": "studio", "POSTGRES_DB": "studio", "POSTGRES_PASSWORD": password},
        "healthcheck": {
            "test": ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "studio", "-d", "studio"],
            "interval": "3s",
            "timeout": "4s",
            "retries": 30,
        },
        "volumes": ["database:/var/lib/postgresql/data"],
        "restart": "unless-stopped",
    }
    runtime = {
        "image": image,
        "environment": env,
        "security_opt": ["no-new-privileges:true"],
        "cap_drop": ["ALL"],
        "read_only": True,
        "tmpfs": ["/tmp:size=512m,mode=1777"],
    }
    migrate = {
        **runtime,
        "command": ["python", "manage.py", "migrate", "--noinput"],
        "depends_on": {"postgres": {"condition": "service_healthy"}},
        "restart": "no",
    }
    common = {
        **runtime,
        # Private per service: allow a full 1 GiB input and output plus processing space.
        "tmpfs": ["/tmp:size=3072m,mode=1777,nosuid,nodev"],
        "depends_on": {"migrate": {"condition": "service_completed_successfully"}},
        # Anonymous Docker volumes are per container. Never expose staging to Caddy.
        "volumes": ["media:/app/media", "/var/tmp/studio-uploads"],
        "restart": "unless-stopped",
    }
    app = {
        **common,
        "command": [
            "gunicorn",
            "config.wsgi:application",
            "--bind",
            "0.0.0.0:8000",
            "--workers",
            "2",
            "--threads",
            "2",
        ],
        "healthcheck": {
            "test": ["CMD", "curl", "--fail", "--silent", "-H", f"Host: {host}", "http://127.0.0.1:8000/health/"],
            "interval": "5s",
            "timeout": "4s",
            "retries": 24,
        },
    }
    worker = {**common, "command": ["python", "manage.py", "run_studio_worker"]}
    services = {"postgres": db, "migrate": migrate, "app": app, "worker": worker}
    volumes = {"database": {}, "media": {}}
    result = {"name": "studio-" + secrets.token_hex(8), "services": services, "volumes": volumes}
    if local:
        app["ports"] = ["127.0.0.1:8765:8000"]
    else:
        config = (Path(__file__).resolve().parents[1] / "Caddyfile").read_text(encoding="utf-8")
        config = config.replace("{$APP_DOMAIN:localhost}", host).replace("{$CADDY_MEDIA_ROOT:/app/media}", "/app/media")
        if "$" in config or not config.startswith(host + " {"):
            raise ValueError("Unexpected Caddy template")
        result["configs"] = {"proxy": {"content": config}}
        volumes.update({"certs": {}, "edge": {}})
        services["caddy"] = {
            "image": CADDY,
            "ports": ["80:80", "443:443"],
            "configs": [{"source": "proxy", "target": "/etc/caddy/Caddyfile"}],
            "volumes": ["certs:/data", "edge:/config", "media:/app/media:ro"],
            "depends_on": {"app": {"condition": "service_healthy"}},
            "restart": "unless-stopped",
        }
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.stdout.isatty():
        sys.exit("Run via the installer. Never display the private deployment plan.")
    try:
        print(json.dumps(plan(*sys.argv[1:]), indent=2))
    except ValueError as exc:
        sys.exit(str(exc))
