from django.urls import path

from .views import (
    asset_download,
    creator_dashboard,
    edit_creation,
    public_homepage,
    review_creation,
    reviewer_queue,
    select_creation_category,
    submit_creation,
)


app_name = 'creations'

urlpatterns = [
    path('', public_homepage, name='home'),
    path('creations/', creator_dashboard, name='dashboard'),
    path('creations/new/', select_creation_category, name='select-category'),
    path('creations/new/<slug:category_slug>/', submit_creation, name='create'),
    path('creations/<int:creation_id>/edit/', edit_creation, name='edit'),
    path('review/', reviewer_queue, name='review-queue'),
    path('review/<int:creation_id>/', review_creation, name='review-detail'),
    path('assets/<int:asset_id>/download/', asset_download, name='asset-download'),
]
