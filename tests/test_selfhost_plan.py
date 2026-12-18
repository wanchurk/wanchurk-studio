import json
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parents[1]
IMAGE = "ghcr.io/wanchurk/wanchurk-studio@sha256:" + secrets.token_hex(32)


def generate(domain, image=IMAGE):
    script = BASE / "selfhost" / "plan.py"
    assert script.is_file(), "Prebuilt image needs a deployment plan generator"
    return subprocess.run(
        [sys.executable, "-I", str(script), image, domain], capture_output=True, check=False, timeout=15
    )


@pytest.mark.parametrize("domain", ["local", "studio.example.com"])
def test_plan_preserves_isolation_and_image_identity(domain):
    first, second = generate(domain), generate(domain)
    assert first.returncode == second.returncode == 0
    plan, fresh = json.loads(first.stdout), json.loads(second.stdout)
    assert plan["name"] != fresh["name"]
    services = plan["services"]
    assert "ports" not in services["postgres"] and "ports" not in services["worker"]
    assert all("@sha256:" in service["image"] and "build" not in service for service in services.values())
    for name in ("app", "worker", "migrate"):
        assert services[name]["image"] == IMAGE
        assert services[name]["environment"]["SIGNUP_MODE"] == "closed"
        assert services[name]["environment"]["DJANGO_SETTINGS_MODULE"] == "config.settings.selfhost"
        assert not services[name].get("privileged")
    assert services["worker"]["volumes"] == services["app"]["volumes"]
    assert services["app"]["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    assert services["migrate"]["depends_on"]["postgres"]["condition"] == "service_healthy"
    env = services["app"]["environment"]
    pwd = services["postgres"]["environment"]["POSTGRES_PASSWORD"]
    assert len(pwd) >= 40 and pwd in env["DATABASE_URL"]
    assert env["SECRET_KEY"] != fresh["services"]["app"]["environment"]["SECRET_KEY"]
    assert env["ENCRYPTION_KEY_SALT"] != env["SECRET_KEY"]
    if domain == "local":
        assert services["app"]["ports"] == ["127.0.0.1:8765:8000"] and "caddy" not in services
        assert env["APP_URL"] == "http://127.0.0.1:8765"
    else:
        assert "ports" not in services["app"] and services["caddy"]["ports"] == ["80:80", "443:443"]
        assert env["APP_URL"] == "https://" + domain
        assert "@private_media" in plan["configs"]["proxy"]["content"]


@pytest.mark.parametrize(
    "domain",
    [
        "",
        "localhost",
        "127.0.0.1",
        "https://site.example.com",
        "studio.example.com/",
        "host:8443",
        "*.example.com",
        "foo.-example.org",
        "site.example.com\n",
        "bad host",
        "_site.example.com",
        "a" * 64 + ".org",
    ],
)
def test_ambiguous_target_is_rejected(domain):
    p = generate(domain)
    assert p.returncode != 0 and not p.stdout


def test_no_mutable_tags_or_foreign_images():
    for bad in [IMAGE.split("@")[0] + ":latest", IMAGE.replace("wanchurk/", "example/"), IMAGE[:-1]]:
        assert generate("local", bad).returncode != 0


@pytest.mark.parametrize("role", ["app", "worker"])
def test_video_temporaries_fit_without_using_a_shared_media_folder(role, settings):
    import re

    service = json.loads(generate("local").stdout)["services"][role]
    assert service["read_only"]
    (spec,) = [item for item in service["tmpfs"] if item.startswith("/tmp:")]
    size = re.search(r"(?:[:,])size=(\d+)m(?:,|$)", spec)
    assert size is not None
    assert int(size[1]) * 1024**2 > 2 * settings.MEDIA_LIBRARY_MAX_VIDEO_SIZE
    assert "mode=1777" in spec
    assert service["environment"].get("TMPDIR", "/tmp") == "/tmp"


@pytest.mark.parametrize("target", ["local", "studio.example.com"])
def test_multipart_staging_is_private_disk_not_tmpfs_or_public_media(target, settings):
    import ast

    services = json.loads(generate(target).stdout)["services"]
    size = 800 * 1024**2
    assert size <= settings.MEDIA_LIBRARY_MAX_VIDEO_SIZE
    assert settings.MEDIA_LIBRARY_MAX_BULK_UPLOAD >= 4
    assert 3072 * 1024**2 < size * 4 <= settings.STORAGE_QUOTA_DEFAULT
    # Anonymous mounts are distinct per container, even when the target is identical.
    staging = "/var/tmp/studio-uploads"
    assert staging in services["app"]["volumes"]
    for service in services.values():
        assert not any(v.endswith(":" + staging) for v in service.get("volumes", []))
        assert not any(t.startswith(staging) for t in service.get("tmpfs", []))
    assert staging not in json.dumps(services.get("caddy", {}))
    assert staging not in json.dumps(services["postgres"])
    assert staging not in json.dumps(services["migrate"])
    module = ast.parse((BASE / "config/settings/selfhost.py").read_text(encoding="utf-8"))
    assert any(
        isinstance(node, ast.Assign)
        and any(isinstance(key, ast.Name) and key.id == "FILE_UPLOAD_TEMP_DIR" for key in node.targets)
        and isinstance(node.value, ast.Constant)
        and node.value.value == staging
        for node in module.body
    )
