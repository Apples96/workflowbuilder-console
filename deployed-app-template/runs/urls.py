"""URL routes for the runs app.

Mounted at the project root by main/urls.py. Every entry is wrapped
in ``login_required`` at the view level — there are no public paths
here.
"""

from django.urls import path

from . import views

urlpatterns = [
    path("", views.run_list, name="run_list"),
    path("runs/new/", views.run_new, name="run_new"),
    path("runs/<int:run_id>/", views.run_detail, name="run_detail"),
    path("runs/<int:run_id>/report", views.run_report, name="run_report"),
    path("media/<path:path>", views.protected_media, name="protected_media"),
]
