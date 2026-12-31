"""Shared-library file feedback is per item; partial success is never a retry-all."""

from io import BytesIO
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image

from apps.media_library.models import MediaAsset

pytestmark = pytest.mark.django_db


def valid_upload():
    output = BytesIO()
    Image.new("RGB", (8, 8), "blue").save(output, format="PNG")
    return SimpleUploadedFile("kept.png", output.getvalue(), content_type="image/png")


def rejected_upload():
    return SimpleUploadedFile("unavailable.txt", b"not media", content_type="text/plain")


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("case", ["rejected", "partial", "success", "quota"])
def test_shared_upload_outcomes(client, user, lang, case, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    client.force_login(user)
    client.cookies["ui_lang"] = lang
    org = user.org_memberships.get().organization
    if case == "quota":
        settings.STORAGE_QUOTA_ENABLED = True
        settings.STORAGE_QUOTA_DEFAULT = 1
    batch = {
        "rejected": [rejected_upload()],
        "partial": [rejected_upload(), valid_upload()],
        "success": [valid_upload()],
        "quota": [valid_upload()],
    }[case]
    with patch("apps.media_library.views.process_media_asset") as process:
        result = client.post(
            reverse("media_library_org:shared_upload"), {"organization_context": str(org.pk), "files": batch}
        )
    assert result.status_code == {"rejected": 422, "quota": 413, "partial": 200, "success": 200}[case]
    rows = result.json()["results"]
    assert [x["status"] for x in rows] == {
        "rejected": ["error"],
        "partial": ["error", "ok"],
        "success": ["ok"],
        "quota": ["error"],
    }[case]
    assets = MediaAsset.objects.filter(organization=org, workspace__isnull=True)
    assert assets.count() == process.call_count == int(case in ("success", "partial"))
    if assets.exists():
        asset = assets.get()
        assert asset.filename == "kept.png" and asset.uploaded_by_id == user.pk
        assert rows[-1]["id"] == str(asset.pk)
        process.assert_called_once_with(str(asset.pk))
    if case != "success":
        assert rows[0]["code"] == ("quota" if case == "quota" else "invalid")
        assert rows[0]["filename"] == ("kept.png" if case == "quota" else "unavailable.txt")
        assert "attempted=" not in str(rows[0])


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_fragment_reports_only_rejected_file(client, user, lang, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    client.force_login(user)
    client.cookies["ui_lang"] = lang
    org = user.org_memberships.get().organization
    with patch("apps.media_library.views.process_media_asset") as process:
        response = client.post(
            reverse("media_library_org:shared_upload"),
            {"organization_context": str(org.pk), "files": [valid_upload(), rejected_upload()]},
            HTTP_HX_REQUEST="true",
        )
    assert response.status_code == 200 and process.call_count == 1
    markup = response.content.decode()
    assert "kept.png" in markup
    notice = markup.split('role="alert"', 1)[-1].split("</p>", 1)[0]
    assert 'role="alert"' in markup and "unavailable.txt" in notice and "kept.png" not in notice
    assert ("未上传" if lang == "zh" else "Not uploaded") in notice
