"""Read-only HTML adapter for enrolled, protected sandbox destinations. No write endpoint here."""

from uuid import UUID, uuid4

from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import F, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.views.decorators.csrf import ensure_csrf_cookie

from .models import SandboxBlogTarget, SandboxDraft, SandboxMerchant
from .views import has_sandbox_permission, sandbox_endpoint


def _merchants(user, workspace):
    return SandboxMerchant.objects.filter(
        workspace=workspace, organization_id=workspace.organization_id, principal=user, active=True
    )


def _destinations(user, workspace):
    return SandboxBlogTarget.objects.filter(
        workspace=workspace, protected_fixture=True, bound=True, shop__in=_merchants(user, workspace).values("shop")
    ).order_by("shop", "blog_id")


def show_in_navigation(request, workspace):
    if (
        not settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED
        or not workspace
        or not has_sandbox_permission(request, workspace.pk, "create_posts")
    ):
        return False
    return (
        not workspace.is_archived
        and not workspace.organization.deleted_at
        and not workspace.organization.is_deletion_pending
        and _destinations(request.user, workspace).exists()
    )


@sandbox_endpoint("GET", "create_posts")
@ensure_csrf_cookie
def page(request, workspace, target_id=None, draft_id=None):
    targets = list(_destinations(request.user, workspace))
    if not targets:
        raise Http404
    ctx = {"targets": targets}
    if target_id is not None or len(targets) == 1:
        target = targets[0] if target_id is None else next((t for t in targets if t.pk == target_id), None)
        if target is None:
            raise Http404
        merchant = get_object_or_404(_merchants(request.user, workspace), shop=target.shop)
        # Never turn a lost acknowledgement into a success by listing the simulator's unconfirmed local effect.
        drafts = (
            SandboxDraft.objects.filter(
                target=target,
                author=request.user,
                article_input__isPublished=False,
                target__bound=True,
                target__protected_fixture=True,
            )
            .exclude(article_input__has_key="publishDate")
            .filter(
                Q(origin_request__isnull=True)
                | Q(
                    origin_request__confirmed_draft_id=F("pk"),
                    origin_request__target=target,
                    origin_request__merchant=merchant,
                    origin_request__author=request.user,
                )
            )
        )
        ctx.update(target=target, revision=merchant.revision, blank_id=UUID(int=0))
        if draft_id is not None:
            # Only address a readable local draft. Its content still comes from the original revision-guarded GET.
            ctx["detail_id"] = get_object_or_404(drafts.only("pk"), pk=draft_id).pk
        else:
            # Don't send bodies or media to the list, only titles and read handles.
            ctx["drafts"] = Paginator(
                drafts.order_by("article_input__title", "pk").values("pk", title=F("article_input__title")), 20
            ).get_page(request.GET.get("page"))
            ctx["request_key"] = uuid4()
    return render(request, "shopify_blog/desk.html", ctx)
