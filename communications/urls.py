from django.urls import path

from . import views

urlpatterns = [
    path("admin/emails", views.emails),
    path("admin/emails/audience", views.audience),
    path("admin/emails/preview", views.preview),
    path("admin/emails/test", views.send_test),
    path("admin/emails/<int:pk>", views.email_detail),
    path("admin/emails/<int:pk>/send", views.send_next),
    path("admin/emails/<int:pk>/retry", views.retry),
]
