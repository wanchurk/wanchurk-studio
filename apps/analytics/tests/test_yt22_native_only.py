from apps.analytics.youtube_reports import native_metric
from providers.youtube import YouTubeProvider


def test_native_values_do_not_create_unapproved_period_ratios():
    bundle = {
        "native_current": {"views": 120},
        "native_previous": {"views": 80},
        "present_map": {"views": [True] * 14},
        "series_map": {"views": [10] * 14},
    }
    card = native_metric(bundle, "views", 7)
    assert card.value == 120 and card.available
    assert card.comparison_available is False
    assert not card.delta


def test_api_counts_not_added_to_a_custom_score():
    native = YouTubeProvider._post_metrics_from_statistics({"likeCount": "2", "commentCount": "3", "viewCount": "0"})
    assert native.extra["reported_metrics"] == {"likes": 2, "comments": 3, "views": 0}
    assert native.engagements == 0


def test_youtube_data_is_never_blended_into_multi_account_totals():
    from types import SimpleNamespace
    from unittest.mock import patch

    from apps.analytics.services import combined_totals

    yt = SimpleNamespace(platform="youtube", account_name="A", account_platform_id="UCtest")
    with patch(
        "apps.analytics.services.account_analytics_bundle",
        side_effect=AssertionError("Do not load a channel into the combined calculation"),
    ):
        result = combined_totals([yt], 30)
    assert result["accounts"] == [] and result["cards"] == []
    assert not result["followers"]["available"] and result["separate_youtube"] == [yt]
