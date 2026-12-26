from django.urls import path

from . import practice, views

app_name = "power"
urlpatterns = [
    path("<int:pk>/practice/", practice.page, name="practice"),
    path("", views.index, name="index"),
    path("ups/add/", views.edit, name="add"),
    path("ups/<int:pk>/", views.edit, name="ups"),
    path("ups/<int:pk>/delete/", views.delete, name="delete"),
    path("order/", views.save_order, name="order"),
    path("hosts/<int:pk>/", views.act, name="act"),
]
