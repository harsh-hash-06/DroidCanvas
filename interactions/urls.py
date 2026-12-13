from django.urls import path

from .views import (
    creation_detail,
    like_creation_view,
    resource_click,
    unlike_creation_view,
)


app_name = 'interactions'

urlpatterns = [
    path('creations/<int:creation_id>/', creation_detail, name='creation-detail'),
    path('creations/<int:creation_id>/like/', like_creation_view, name='like'),
    path('creations/<int:creation_id>/unlike/', unlike_creation_view, name='unlike'),
    path(
        'creations/<int:creation_id>/resource-click/',
        resource_click,
        name='resource-click',
    ),
]
