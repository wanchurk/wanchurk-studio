"""One validation boundary for the editor, queue and YouTube upload worker."""

VISIBILITY = ("private", "unlisted", "public")


def upload_issue(title: str | None, description: str | None, extra: dict | None) -> str:
    options = extra or {}
    if options.get("privacy_status") not in VISIBILITY:
        return "Choose who can see this YouTube video: private, unlisted or public."
    if not isinstance(options.get("self_declared_made_for_kids"), bool):
        return "Choose whether this YouTube video is made for kids."
    if not isinstance(title, str) or not title.strip() or len(title) > 100 or any(c in title for c in "<>"):
        return "Enter a YouTube title of 1–100 characters without angle brackets."
    if (
        not isinstance(description, str)
        or len(description.encode("utf-8")) > 5000
        or any(c in description for c in "<>")
    ):
        return "Use at most 5,000 UTF-8 bytes for the YouTube description and remove angle brackets."
    if options.get("youtube_notice_acknowledged") is not True:
        return "Review the YouTube upload notice and confirm the video settings in the composer."
    return ""
