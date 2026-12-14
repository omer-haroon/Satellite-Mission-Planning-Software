from django.urls import path

from . import views

urlpatterns = [
    path("ask/", views.AskView.as_view(), name="assistant-ask"),
    path("status/", views.StatusView.as_view(), name="assistant-status"),
]
