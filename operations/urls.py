from django.urls import path

from . import views
from .week import week

app_name = "operations"
urlpatterns = [
    path("", views.jobs, name="jobs"),
    path("week/", week, name="week"),
    path("<uuid:pk>/", views.job, name="job"),
    path("<uuid:pk>/retry/", views.retry, name="retry"),
    path("<uuid:pk>/cancel/", views.cancel, name="cancel"),
    path("acknowledge/", views.acknowledge, name="acknowledge_all"),
    path("<uuid:pk>/acknowledge/", views.acknowledge, name="acknowledge"),
    path("<uuid:pk>/resolve/", views.resolve, name="resolve"),
]
