from django.urls import path, re_path

from archivebox.base_models.admin import HexUUIDConverter

from . import webhook_views as views

app_name = "rules"
urlpatterns = [
    path("", views.index, name="index"),
    path("data/", views.data, name="data"),
    path("save/", views.save, name="save"),
    path("runs/", views.recent_runs, name="runs"),
    path("run/", views.run, name="run"),
    re_path(rf"^runs/(?P<run_id>{HexUUIDConverter.regex})/$", views.progress, name="progress"),
    path("preview/", views.preview, name="preview"),
    re_path(rf"^(?P<rule_id>{HexUUIDConverter.regex})/delete/$", views.delete, name="delete"),
]
