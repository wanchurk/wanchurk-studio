import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("name", ["install.sh", "install.ps1"])
def test_signature_gates_run_before_any_studio_code(name):
    script = ROOT / "selfhost" / name
    assert script.is_file(), "Installer missing"
    code = script.read_text(encoding="utf-8")
    for needed in [
        "verify-blob",
        "--certificate-identity",
        "--certificate-oidc-issuer",
        "https://token.actions.githubusercontent.com",
        "https://github.com/wanchurk/wanchurk-studio/.github/workflows/selfhost.yml@refs/heads/main",
        "--certificate-github-workflow-sha",
        "ghcr.io/wanchurk/wanchurk-studio",
        "--pull",
        "--network",
        "selfhost_code",
    ]:
        assert needed in code
    assert code.index("verify-blob") < code.index("/app/selfhost/plan.py")
    assert not any(
        x in code
        for x in [
            "--insecure",
            "--skip",
            "-SkipCertificateCheck",
            "--privileged",
            "docker.sock:/",
            ":latest",
            "--ignore-tlog",
            "--ignore-sct",
        ]
    )


def test_build_is_manual_and_signs_the_exact_image():
    file = ROOT / ".github/workflows/selfhost.yml"
    assert file.is_file(), "Signed release workflow missing"
    body = file.read_text(encoding="utf-8")
    assert "workflow_dispatch:" in body and "refs/heads/main" in body
    assert "pull_request" not in body and "id-token: write" in body and "packages: write" in body
    assert "linux/amd64,linux/arm64" in body
    assert "cosign sign " in body and "cosign sign-blob " in body and "cosign verify " in body
    assert "--draft" in body and "--target" in body
    assert all(re.fullmatch(r"[a-f0-9]{40}", x) for x in re.findall(r"uses: [^@]+@(\S+)", body))


def test_selfhost_context_cannot_copy_local_state():
    file = ROOT / "selfhost" / "Dockerfile.dockerignore"
    assert file.is_file(), "Release context needs an allowlist"
    rules = file.read_text().strip().splitlines()
    assert rules[0] == "**" and "**/.env*" in rules
    assert "**/tests/**" in rules and "**/node_modules/**" in rules
    build = (ROOT / "selfhost/Dockerfile").read_text()
    assert not re.search(r"(?m)^COPY (?:--[^ ]+ )?\. ", build)
    assert all("@sha256:" in line for line in build.splitlines() if line.startswith("FROM "))
    assert "USER 65532:65532" in build


@pytest.mark.parametrize("name", ["install.sh", "install.ps1", "smoke.sh"])
def test_private_plan_does_not_use_daemon_logging(name):
    text = (ROOT / "selfhost" / name).read_text(encoding="utf-8").replace("\\\n", " ")
    generators = [line for line in text.splitlines() if "/app/selfhost/plan.py" in line]
    assert generators
    for command in generators:
        options = command.split("/app/selfhost/plan.py")[0].split()
        assert "--log-driver=none" in options
        assert options.index("--log-driver=none") < options.index("python")


@pytest.mark.parametrize("name", ["install.sh", "install.ps1", "smoke.sh"])
def test_installer_uses_a_challenge_before_issuing(name):
    code = (ROOT / "selfhost" / name).read_text(encoding="utf-8")
    assert "selfhost_code --challenge" in code
    start = code.index("selfhost_code --challenge")
    check = code.index("/setup/instance/", start)
    issue = code.index("selfhost_code --issue", check)
    assert start < check < issue
    request = code[start:issue]
    assert "--max-filesize 64" in request and "%{http_code}" in request
    assert "200" in request and "--location" not in request and "| grep" not in request
    assert "X-Studio-Challenge:" in request and "--noproxy" in request


@pytest.mark.parametrize("name", ["README.md", "README.zh-CN.md"])
def test_operator_recovery_uses_portable_shell_variables(name):
    document = (ROOT / "selfhost" / name).read_text(encoding="utf-8")
    (block,) = [s for s in re.findall(r"```sh\n(.*?)\n```", document, re.S) if "selfhost_code --issue" in s]
    assert re.search(r"(?m)^\s*status=", block) is None  # zsh's special read-only exit status
    assert '"$http_status" = 200' in block
    assert "--max-filesize 64" in block and "selfhost_code --challenge" in block


@pytest.mark.parametrize("name", ["install.sh", "install.ps1"])
def test_print_recovery_document_for_the_installed_tag_before_setup(name):
    code = (ROOT / "selfhost" / name).read_text(encoding="utf-8")
    tag = "$version" if name.endswith(".sh") else "$tag"
    assert f"/blob/{tag}/selfhost/README.md" in code
    assert code.index("/selfhost/README.md") < code.index("selfhost_code --challenge")
    assert "/selfhost/README.zh-CN.md" in code
    if name.endswith(".sh"):
        assert re.search(r"(?m)^\s*status=", code) is None
