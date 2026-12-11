from django.urls import path

from .views import asset_download


app_name = 'creations'

urlpatterns = [
    path('assets/<int:asset_id>/download/', asset_download, name='asset-download'),
]
