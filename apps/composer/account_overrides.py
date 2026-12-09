"""Composer text contracts. An empty string is authored; only NULL inherits."""

TEXT_FIELDS = ("title", "caption", "first_comment")


def _supported(account, field):
    if field == "title":
        return account.field_config["needs_title"]
    if field == "first_comment":
        return account.supports_first_comment()
    return True


def saved_text(children):
    result = {}
    for pp in children:
        values = {
            field: value
            for field in TEXT_FIELDS
            if (value := getattr(pp, f"platform_specific_{field}")) is not None and _supported(pp.social_account, field)
        }
        if values:
            result[str(pp.social_account_id)] = values
    return result


def _requested_text(data, account_id, *, preview=False):
    """Read only this account's explicit writes, or its untouched preview values.

    ``set`` may carry an intentionally empty string; ``inherit`` is the only
    removal. ``saved`` transports old values to the stateless preview, never to
    storage. A blank legacy input came from every *unopened* editor too.
    """
    values = {}
    for field in TEXT_FIELDS:
        key = f"{field}_{account_id}"
        if data.get(f"override_inherit_{key}") == "1":
            value = None
        elif f"override_set_{key}" in data:
            value = data[f"override_set_{key}"]
        elif preview and f"override_saved_{key}" in data:
            value = data[f"override_saved_{key}"]
        else:
            legacy = "comment" if field == "first_comment" else field
            value = data.get(f"override_{legacy}_{account_id}", "").strip()
            if not value:
                continue
        values[field] = value
    return values


def submitted_text(data, account, *, preview=False):
    values = _requested_text(data, account.pk, preview=preview)
    return {field: value for field, value in values.items() if _supported(account, field)}


def draft_text_edits(data, selected_ids):
    """Only authored fields in this selection; saved preview snapshots are never edits."""
    if not any(key.startswith("override_") and not key.startswith("override_saved_") for key in data):
        return {}
    return {str(aid): values for aid in selected_ids if (values := _requested_text(data, aid))}


def stored_draft_text(rows, edits):
    """Compare exact stored values (including NULL versus '') with the attempted edits."""
    if edits:
        fields = [f"platform_specific_{field}" for field in TEXT_FIELDS]
        for row in rows.filter(social_account_id__in=edits).only("social_account_id", "status", *fields):
            wanted = edits[str(row.social_account_id)]
            yield row, all(getattr(row, f"platform_specific_{field}") == value for field, value in wanted.items())


def draft_text_is_stored(rows, edits):
    confirmed = {str(pp.social_account_id) for pp, matches in stored_draft_text(rows, edits) if matches}
    return confirmed == edits.keys()


def reviewable_shared(post):
    return {**{field: getattr(post, field) for field in TEXT_FIELDS}, "tags": tuple(post.tags or ())}


def copy_changed(before, after, stored, edits):
    """Compare this edit, not a reconstructed historical approval. Only NULL inherits."""
    if before["tags"] != after["tags"]:  # Tags are post-wide review metadata.
        return True
    for field in TEXT_FIELDS:
        old = stored[field]
        new = edits.get(field, old)
        if (before[field] if old is None else old) != (after[field] if new is None else new):
            return True
    return False


def changed_approved_copies(post, before, *, account_ids=None, data=None):
    """Plan invalidation of retained copies under the parent's write lock, before any write."""
    after = reviewable_shared(post)
    if before == after and not any(
        k.startswith("override_") and not k.startswith("override_saved_") for k in data or ()
    ):
        return set()
    approved = post.platform_posts.filter(status="approved")
    if account_ids is not None:
        approved = approved.filter(social_account_id__in=account_ids)
    changed = set()
    for pp in approved.select_for_update(of=("self",)).select_related("social_account").order_by("pk"):
        stored = {field: getattr(pp, f"platform_specific_{field}") for field in TEXT_FIELDS}
        edits = submitted_text(data, pp.social_account) if data is not None else {}
        if copy_changed(before, after, stored, edits):
            changed.add(pp.pk)
    return changed
