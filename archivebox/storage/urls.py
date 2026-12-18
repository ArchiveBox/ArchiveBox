from django.urls import path
from . import views

app_name = "storage"
urlpatterns = [
    path("", views.index, name="index"),
    path("check/", views.check, name="check"),
    path("configure/", views.configure, name="configure"),
]
