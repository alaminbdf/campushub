from django.urls import path
from apps.dashboards import views

app_name = "dashboards"

urlpatterns = [
    path("", views.home_view, name="home"),
    path("export/<slug:report_kind>/", views.export_csv_view, name="export_csv"),
    path("health/", views.health_view, name="health"),
]
