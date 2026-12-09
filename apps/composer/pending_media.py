"""Media selected on one blank composer page, before it has a Post primary key."""

import uuid
from functools import wraps

from django.http import JsonResponse

from apps.media_library.models import MediaAsset
from apps.ui_zh.language import is_chinese

from .models import PostMedia


class PendingMediaConflictError(Exception):
    pass


def handle_pending_conflict(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except PendingMediaConflictError:
            message = (
                "无法确认本稿的选图，未保存更改。请复制未保存的文字，刷新页面并重新选图。"
                if is_chinese(request)
                else "Could not confirm the media for this draft. No changes were saved. "
                "Copy any unsaved text, refresh the page and select the media again."
            )
            return JsonResponse({"errors": {"media": message}, "error": message}, status=409)

    return wrapper


class PendingMedia:
    def __init__(self, request, workspace):
        self.session = request.session
        self.workspace = workspace
        self.legacy_key = f"pending_media_{workspace.pk}"
        self.prefix = f"composer_media:{request.user.pk}:{workspace.pk}:"
        editor = request.headers.get("X-Composer-Editor", "")
        self.key = None
        if editor:
            try:
                self.key = self.prefix + str(uuid.UUID(editor))
            except ValueError as exc:
                raise PendingMediaConflictError from exc
        # Dict order is the pick order; the flag is provenance, not permission.
        self.items = dict(self.session.get(self.key, {})) if self.key else {}

    def require_editor(self):
        if not self.key:
            raise PendingMediaConflictError

    def check_form(self, form):
        shown = list(dict.fromkeys(form.getlist("pending_media_ids")))
        if not self.key:
            # A page rendered before this change still saves its text and keeps the
            # workspace bucket exactly as it always did. It cannot, however, claim
            # new-style pending picks it has no editor identity for.
            if shown:
                raise PendingMediaConflictError
            return
        if shown != list(self.items):
            raise PendingMediaConflictError

    @staticmethod
    def check_bound_form(post, form):
        # An older open page can still display pending controls after a save.
        # Accept them only if those exact links already belong to this post.
        try:
            shown = {uuid.UUID(value) for value in form.getlist("pending_media_ids")}
        except ValueError as exc:
            raise PendingMediaConflictError from exc
        if shown and post.media_attachments.filter(media_asset_id__in=shown).count() != len(shown):
            raise PendingMediaConflictError

    def assets(self):
        if self.key is None:
            legacy = self.session.get(self.legacy_key) or ()
            self.items = dict(legacy) if isinstance(legacy, dict) else {str(a): False for a in legacy}
        if not self.items:
            return []
        eligible = MediaAsset.objects.for_workspace_with_shared(self.workspace.pk, self.workspace.organization_id)
        by_id = {str(a.pk): a for a in eligible.filter(pk__in=self.items)}
        try:
            return [by_id[pk] for pk in self.items]
        except KeyError as exc:
            raise PendingMediaConflictError from exc

    def add(self, assets, *, fresh=False):
        self.require_editor()
        for asset in assets:
            self.items.setdefault(str(asset.pk), fresh)
        self.session[self.key] = self.items

    def remove(self, asset_id):
        self.require_editor()
        if asset_id not in self.items:
            raise PendingMediaConflictError
        fresh = self.items.pop(asset_id)
        if self.items:
            self.session[self.key] = self.items
        else:
            self.session.pop(self.key, None)
        # Library picks never own the underlying file. Even a fresh upload can
        # be staged on another page before either draft has a PostMedia row.
        return fresh and not any(
            asset_id in refs for k, refs in self.session.items() if k.startswith(self.prefix) or k == self.legacy_key
        )

    def bind(self, post, assets):
        if assets:
            PostMedia.objects.bulk_create(
                [PostMedia(post=post, media_asset=asset, position=i) for i, asset in enumerate(assets)]
            )
            self.session.pop(self.key or self.legacy_key, None)
