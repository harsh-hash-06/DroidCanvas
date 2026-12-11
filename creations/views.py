from django.core.exceptions import PermissionDenied
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_GET

from accounts.permissions import can_moderate

from .models import CreationAsset


@require_GET
def asset_download(request, asset_id):
    asset = get_object_or_404(
        CreationAsset.objects.select_related('creation', 'creation__creator'),
        pk=asset_id,
    )
    if asset.requires_apk_scan and asset.scan_status != CreationAsset.ScanStatus.CLEAN:
        raise Http404

    if not asset.is_publicly_available:
        user = request.user
        is_owner = user.is_authenticated and asset.creation.creator_id == user.pk
        is_reviewer = False
        if user.is_authenticated:
            try:
                is_reviewer = can_moderate(user)
            except PermissionDenied:
                is_reviewer = False
        if not (is_owner or is_reviewer):
            raise Http404

    try:
        asset_file = asset.file.open('rb')
    except OSError as exc:
        raise Http404 from exc

    is_preview = asset.asset_type == CreationAsset.AssetType.PREVIEW_IMAGE
    response = FileResponse(
        asset_file,
        content_type=asset.content_type or 'application/octet-stream',
    )
    response.headers['Content-Disposition'] = content_disposition_header(
        as_attachment=not is_preview,
        filename=asset.original_filename,
    )
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response
