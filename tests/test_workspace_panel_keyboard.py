"""Layout contracts and rendered names for the workspace keyboard paths."""

import re
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class _FolderControls(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def _folder_dialog(html):
    match = re.search(r'<dialog\b[^>]*\baria-labelledby="media-folder-title".*?</dialog>', html, re.S)
    assert match is not None, "No named modal owns the mobile folder panel"
    return match[0]


class WorkspacePanelKeyboardTests(unittest.TestCase):
    def test_rail_leaves_use_the_same_breakpoint_as_the_workspace(self):
        base = (ROOT / "templates/base.html").read_text()
        css = (ROOT / "theme/static_src/src/operations.css").read_text()
        query = re.search(r"matchMedia\('\(min-width: ([\d.]+rem)\)'\)", base)
        assert query is not None, "Missing font-relative desktop sidebar query"
        breakpoint = re.escape(query[1])
        self.assertRegex(
            css,
            rf"@media\s*\(min-width:\s*{breakpoint}\)\s*\{{\s*"
            r"\.sidebar-collapsed \.sidebar-workspace-children\s*\{\s*display:\s*none;",
        )
        self.assertRegex(
            css,
            rf"@media\s*\(width\s*<\s*{breakpoint}\)\s*\{{\s*\.sidebar-workspace-leaf\s*\{{\s*min-height:\s*44px;",
        )

    def test_mobile_folders_start_in_a_closed_named_dialog(self):
        html = (ROOT / "templates/media_library/library_index.html").read_text()
        whole = _FolderControls()
        whole.feed(html)
        triggers = [a for tag, a in whole.tags if tag == "button" and a.get("aria-controls") == "media-folder-sidebar"]
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0].get("aria-haspopup"), "dialog")
        self.assertTrue({"fixed", "absolute"}.isdisjoint(triggers[0]["class"].split()))

        # Only one copy of the live folder tree, including its HTMX targets.
        self.assertEqual(html.count('id="media-folder-sidebar"'), 1)
        self.assertEqual(html.count('id="folder-tree"'), 1)
        modal = _FolderControls()
        modal.feed(_folder_dialog(html))
        dialog = modal.tags[0][1]
        self.assertNotIn("open", dialog)
        self.assertTrue(any(a.get("id") == "media-folder-sidebar" for _, a in modal.tags))
        self.assertTrue(any(a.get("id") == dialog["aria-labelledby"] for _, a in modal.tags))
        close_names = [a.get("aria-label") for tag, a in modal.tags if tag == "button" and a.get("type") == "button"]
        self.assertIn("{% trans 'Close' %}", close_names)


def test_mobile_folders_use_the_rendered_dialog_and_close_names(client, user):
    from django.urls import reverse

    user.refresh_from_db()
    client.force_login(user)
    url = reverse("media_library:index", kwargs={"workspace_id": user.last_workspace_id})
    for lang, folders, close in (("en", "Folders", "Close"), ("zh", "文件夹", "关闭")):
        client.cookies["ui_lang"] = lang
        response = client.get(url)
        assert response.status_code == 200
        fragment = _folder_dialog(response.content.decode())
        modal = _FolderControls()
        modal.feed(fragment)
        assert re.search(rf'<span\s+id="media-folder-title"[^>]*>\s*{folders}\s*</span>', fragment)
        named = [a.get("type") for tag, a in modal.tags if tag == "button" and a.get("aria-label") == close]
        assert named == ["button"]


if __name__ == "__main__":
    unittest.main()
