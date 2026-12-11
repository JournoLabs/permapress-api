from django.urls import path

from permapress_api.auto_publish import notifications_views

app_name = "notifications"

urlpatterns = [
    path("off/<str:token>", notifications_views.turn_off, name="off"),
    path("on/<str:token>", notifications_views.turn_on, name="on"),
]
