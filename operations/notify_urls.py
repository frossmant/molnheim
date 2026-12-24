from django.urls import path

from . import notify_views as views

app_name = "notify"
urlpatterns = [
    path("", views.targets, name="targets"),
    path("new/", views.edit, name="target_new"),
    path("sent/", views.sent, name="sent"),
    path("mib/", views.mib, name="mib"),
    path("<int:pk>/", views.edit, name="target"),
    path("<int:pk>/test/", views.test, name="test"),
    path("<int:pk>/change/", views.change, name="change"),
]
