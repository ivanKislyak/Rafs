from django.urls import path

from movies import people_views

app_name = "people"

urlpatterns = [
    path("<int:person_id>/", people_views.person_detail, name="detail"),
]
