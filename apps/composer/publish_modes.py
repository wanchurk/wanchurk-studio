"""Direct delivery policy shared by the composer menu and its locked write path."""

from apps.ui_zh.language import is_chinese
from apps.ui_zh.middleware import lookup

QUEUE_ACTIONS = frozenset({"add_to_queue", "add_to_queue_priority"})
SCHEDULING_ACTIONS = QUEUE_ACTIONS | {"schedule"}
DIRECT_ACTIONS = SCHEDULING_ACTIONS | {"publish_now"}


def delivery_edit_requires_review(action, changed_approved):
    """Do not commit delivery and an edit invalidating a current approval in the same request."""
    return action in DIRECT_ACTIONS and bool(changed_approved)


def allowed_direct_modes(permissions, workflow_mode, stages=None):
    """None checks capability alone; an empty selection previews a new draft."""
    if not permissions.get("create_posts"):
        return frozenset()
    if stages is not None:
        eligible = {"approved", "scheduled", "failed"}
        if workflow_mode in {"none", "optional"}:
            eligible.add("draft")
        if not (set(stages) or {"draft"}) <= eligible:
            return frozenset()
    # Scheduling (including either queue) is an author action; only Now needs direct-publish permission.
    return DIRECT_ACTIONS if permissions.get("publish_directly") else SCHEDULING_ACTIONS


# key: short selector label, submit label, menu title, hint, icon
_MODES = {
    "publish_now": ("Now", "Publish Now", "Now", "Publish immediately", "play"),
    "add_to_queue": ("Next available", "Add to Queue", "Next Available", "Place in next available slot", "clock"),
    "add_to_queue_priority": ("Prioritise", "Prioritise", "Prioritise", "Add to top of queue", "priority"),
    "schedule": ("Set Date and Time", "Schedule Post", "Set Date and Time", "Choose a specific time", "calendar"),
    "save_draft": ("Draft", "Save Draft", "", "", "draft"),
}


def publish_controls(request, *, current_modes, offered_modes, fresh_blank, proposed, has_calendar_time):
    if proposed:
        initial = "save_draft"
    elif has_calendar_time and "schedule" in current_modes:
        initial = "schedule"
    elif fresh_blank and "publish_now" in current_modes:
        initial = "publish_now"
    else:
        initial = "save_draft"

    chinese = is_chinese(request)

    def choice(key):
        label, action, title, hint, icon = _MODES[key]
        return {
            "value": key,
            "label": lookup(label) if chinese else label,
            "action": lookup(action) if chinese else action,
            "title": title,
            "hint": hint,
            "icon": icon,
        }

    return {
        "draft_mode": choice("save_draft"),
        "requires_review": not current_modes,
        "primary_publish": choice(initial),
        "publish_choices": [choice(key) for key in _MODES if key in offered_modes],
    }
