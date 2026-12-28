"""Observe a normal, authorized schedule. No injected race or change of grants."""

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
def test_schedule_rechecks_the_actor_before_the_first_write(owner_client, workspace, social_account):
    from apps.api_keys.models import ApiKey

    when = timezone.now() + timedelta(days=3)
    post = Post.objects.create(workspace=workspace, caption="Ready")
    child = PlatformPost.objects.create(post=post, social_account=social_account, status="draft")
    locks = []

    def observe(execute, sql, params, many, context):
        for name, table in [
            ("post", Post._meta.db_table),
            ("row", PlatformPost._meta.db_table),
            ("grant", ApiKey._meta.db_table),
            ("actor", WorkspaceMembership._meta.db_table),
            ("account", social_account._meta.db_table),
        ]:
            if f'FROM "{table}"' in sql and "FOR UPDATE" in sql:
                locks.append(name)
            if name == "row" and sql.startswith(f'UPDATE "{table}"'):
                locks.append("write")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(observe):
        result = owner_client.post(
            f"/api/v1/posts/{post.pk}/schedule",
            data=json.dumps({"scheduled_at": when.isoformat()}),
            content_type="application/json",
        )
    assert result.status_code == 200
    child.refresh_from_db()
    assert child.status == "scheduled" and child.scheduled_at == when
    assert set(locks[: locks.index("write")]) >= {"post", "row", "actor", "grant", "account"}
    assert locks.index("post") < locks.index("row") < locks.index("actor") < locks.index("write")
