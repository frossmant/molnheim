from django.urls import path

from . import views

app_name = "patches"
urlpatterns = [
    path("", views.index, name="index"),
    path("settings/", views.settings, name="settings"),
    path("settings/remove/", views.remove, name="remove"),
    path("read/", views.read_now, name="read"),
    path("plans/<int:pk>/cancel/", views.forget_plan, name="forget_plan"),
    path("install/", views.install_patches, name="install"),
    path("<int:pk>/", views.detail, name="detail"),
    path("<int:pk>/acknowledge/", views.acknowledge, name="acknowledge"),
]
