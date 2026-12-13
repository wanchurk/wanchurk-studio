from django.urls import path

from apps.platform_ops.views import create_operator

from . import views

app_name = "member_ops"
urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("finance/", views.finance, name="finance"),
    path("referrals/", views.referrals, name="referrals"),
    path("users/", views.users, name="users"),
    path("promoters/<uuid:referrer_id>/", views.dashboard, name="promoter"),
    path("receipts/import/", views.import_receipts, name="import_receipts"),
    path("receipts/template.csv", views.csv_template, name="csv_template"),
    path("referral-rate/", views.rate, name="rate"),
    path("administrators/", views.administrators, name="administrators"),
    path("administrators/new/", create_operator, name="create_operator"),
]
