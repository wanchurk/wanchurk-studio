"""Telegram preview text is author content, even when it matches a UI label."""

from django.http import HttpResponse
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase
from django.utils.html import escape
from django.utils.text import Truncator
from django.utils.translation import gettext, override

from apps.ui_zh.middleware import UiZhMiddleware


class TelegramPreviewLiteralTests(SimpleTestCase):
    def preview(self, *captions, lang="zh"):
        request = RequestFactory().post("/compose/preview/", HTTP_HX_REQUEST="true")
        request.COOKIES["ui_lang"] = lang
        previews = [
            {
                "account": {"platform": "telegram", "account_name": f"Channel {i}", "account_handle": ""},
                "caption": text,
                "truncated_caption": text,
                "char_count": len(text),
                "char_limit": 4096,
            }
            for i, text in enumerate(captions)
        ]
        with override("zh-hans" if lang == "zh" else "en"):
            body = render_to_string("composer/partials/preview_panel.html", {"previews": previews})
            response = UiZhMiddleware(lambda _: HttpResponse(body))(request)
        return response.content.decode()

    def test_chinese_preview_keeps_previous_literal(self):
        self.assertIn(">Previous<", self.preview("Previous"))

    def test_english_preview_keeps_previous_literal(self):
        self.assertIn(">Previous<", self.preview("Previous", lang="en"))

    def test_two_channels_keep_distinct_labels(self):
        body = self.preview("Save", "Next")
        self.assertEqual(body.count(">Save<"), 1)
        self.assertEqual(body.count(">Next<"), 1)

    def test_empty_state_is_ui_copy_not_another_channels_caption(self):
        with override("zh-hans"):
            empty = gettext("No caption yet…")
        body = self.preview("", "Other caption")
        self.assertIn(f">{empty}<", body)
        self.assertEqual(body.count(">Other caption<"), 1)

    def test_html_remains_text(self):
        text = "<b>Previous</b> & 'Save'\n下一行"
        body = self.preview(text)
        self.assertIn(f">{escape(text)}<", body)
        self.assertNotIn("<b>", body)

    def test_preview_keeps_existing_display_limit(self):
        text = "x" * 201
        for lang, locale in (("zh", "zh-hans"), ("en", "en")):
            with self.subTest(lang=lang), override(locale):
                expected = Truncator(text).chars(200)
                self.assertEqual(len(expected), 200)
                self.assertIn(f">{expected}<", self.preview(text, lang=lang))
