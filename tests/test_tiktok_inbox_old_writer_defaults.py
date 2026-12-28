"""An ORM that predates the interlocks omits both columns on INSERT."""

from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from apps.social_accounts.models import SocialAccount
from apps.tiktok_inbox.models import UploadFence, UploadGrant
from apps.workspaces.models import Workspace


@pytest.mark.django_db
@pytest.mark.parametrize("model, marker", [(UploadGrant, "disconnect_key"), (UploadFence, "revocation")])
@pytest.mark.parametrize("method", ["create", "get_or_create"])
def test_pre_interlock_orm_inserts_a_neutral_row(organization, model, marker, method):
    history = MigrationExecutor(connection).loader.project_state([("tiktok_inbox", "0003_original_upload")])
    old = history.apps.get_model("tiktok_inbox", model.__name__)
    assert marker not in {field.name for field in old._meta.local_fields}
    if model is UploadGrant:
        workspace = Workspace.objects.create(organization=organization, name="Old writer")
        account = SocialAccount(
            workspace=workspace, platform="tiktok", account_platform_id="local", account_name="Test"
        )
        SocialAccount.objects.bulk_create([account])
        lookup = {"account_id": account.pk}
    else:
        lookup = {"credential": uuid4().hex}

    try:
        with transaction.atomic():
            if method == "create":
                row = old.objects.create(**lookup)
            else:
                row, created = old.objects.get_or_create(**lookup)
                assert created
    except IntegrityError as exc:
        pytest.fail(
            f"{old.__name__}.{method}: {exc.__cause__.sqlstate} on {exc.__cause__.diag.column_name}", pytrace=False
        )

    current = model.objects.get(pk=row.pk)
    assert getattr(current, marker) == ""
    if model is UploadGrant:
        assert current.receipt == "" and current.expires_at is None
    found, created = old.objects.get_or_create(**lookup)
    assert found.pk == row.pk and not created
