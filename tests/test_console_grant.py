"""Directory reading is a specific, voluntary grant; finance is purpose-limited reconciliation."""

import pytest
from django.utils import timezone

from apps.accounts.models import User
from tests.test_member_operators import NEW_OPERATOR, operator_data


@pytest.mark.django_db
def test_superuser_can_explicitly_grant_read_only_user_directory_without_finance(client):
    creator = User.objects.create_superuser("directory-manager@example.com", tos_accepted_at=timezone.now())
    client.force_login(creator)
    client.cookies["ui_lang"] = "zh"
    page = client.get(NEW_OPERATOR)
    body = page.content.decode()
    assert "查看网站用户（只读）" in body and "完整邮箱" in body
    assert client.post(NEW_OPERATOR, operator_data(view_site_users="on")).status_code == 302
    granted = User.objects.get(email="operator@example.com")
    assert granted.get_all_permissions() == {"platform_ops.view_operations", "accounts.view_user"}
    granted.tos_accepted_at = timezone.now()
    granted.save(update_fields=["tos_accepted_at"])
    client.force_login(granted)
    assert (
        client.get("/operations/users/").status_code == 200
        and client.get("/operations/receipts/import/").status_code == 403
    )
    assert client.get(NEW_OPERATOR).status_code == 403
