"""Observe a normal, authorized re-time. No injected race or change of grants."""

import json
from datetime import timedelta

import pytest
from django.db import connection
from django.utils import timezone

from apps.api.tests import test_review_fixes_round2 as api
from apps.composer.models import PlatformPost, Post
from apps.members.models import WorkspaceMembership

user = api.user
organization = api.organization
workspace = api.workspace
workspace_owner = api.workspace_owner
social_account = api.social_account
owner_key = api.owner_key
owner_client = api.owner_client


@pytest.mark.django_db
def test_retime_checks_current_targets_and_permissions_inside_the_write_lock(owner_client, workspace, social_account):
    start = timezone.now() + timedelta(days=1)
    new = start + timedelta(days=1)
    post = Post.objects.create(workspace=workspace, caption="A scheduled post", scheduled_at=start)
    row = PlatformPost.objects.create(post=post, social_account=social_account, status="scheduled", scheduled_at=start)
    seen = []

    def observe(execute, sql, params, many, context):
        # Never capture parameters or key material. Only retain the sequence of operations.
        for name, table in [
            ("parent", Post._meta.db_table),
            ("target", PlatformPost._meta.db_table),
            ("issuer", WorkspaceMembership._meta.db_table),
        ]:
            if f'FROM "{table}"' in sql and "FOR UPDATE" in sql:
                seen.append(name)
            if name == "target" and sql.startswith(f'UPDATE "{table}"'):
                seen.append("write")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(observe):
        result = owner_client.patch(
            f"/api/v1/posts/{post.pk}",
            data=json.dumps({"scheduled_at": new.isoformat()}),
            content_type="application/json",
        )
    assert result.status_code == 200
    row.refresh_from_db()
    post.refresh_from_db()
    assert row.scheduled_at == post.scheduled_at == new
    assert all(event in seen for event in ("parent", "target", "issuer", "write")), seen
    assert seen.index("parent") < seen.index("target") < seen.index("write")
    assert seen.index("parent") < seen.index("issuer") < seen.index("write")
