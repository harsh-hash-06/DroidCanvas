from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_GET

from accounts.permissions import can_create_or_edit, can_moderate
from categories.models import Category

from .forms import (
    CategorySelectionForm,
    DynamicCreationForm,
    ModerationDecisionForm,
)
from .models import Creation, CreationAsset
from .services import (
    AssetQuarantinedError,
    AssetRejectedError,
    add_creation_asset,
    create_creation,
    moderate_creation,
    update_creation,
    validate_creation_for_submission,
)


@login_required
def creator_dashboard(request):
    _require_creator(request.user)
    creations = Creation.objects.filter(
        creator=request.user,
    ).select_related('category')
    return render(
        request,
        'creations/dashboard.html',
        {'creations': creations},
    )


@login_required
def select_creation_category(request):
    _require_creator(request.user)
    form = CategorySelectionForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        return redirect(
            'creations:create',
            category_slug=form.cleaned_data['category'].slug,
        )
    return render(
        request,
        'creations/category_select.html',
        {'form': form},
    )


@login_required
def submit_creation(request, category_slug):
    _require_creator(request.user)
    category = get_object_or_404(
        Category,
        slug=category_slug,
        is_active=True,
    )
    form = DynamicCreationForm(
        request.POST or None,
        request.FILES or None,
        category=category,
    )
    if request.method == 'POST' and form.is_valid():
        creation = None
        try:
            creation = create_creation(
                creator=request.user,
                category=category,
                title=form.cleaned_data['title'],
                description=form.cleaned_data['description'],
                field_values=form.cleaned_data['field_values'],
            )
            _store_creation_assets(creation, request.user, form)
            validate_creation_for_submission(creation)
        except ValidationError as exc:
            if creation is not None:
                messages.error(
                    request,
                    f'The creation was saved but could not be submitted: {exc}',
                )
                return redirect('creations:edit', creation_id=creation.pk)
            _add_validation_error(form, exc)
        except (AssetQuarantinedError, AssetRejectedError) as exc:
            messages.error(request, str(exc))
            return redirect('creations:edit', creation_id=creation.pk)
        else:
            messages.success(request, 'Your creation was submitted for review.')
            return redirect('creations:dashboard')
    return render(
        request,
        'creations/creation_form.html',
        {'form': form, 'category': category},
    )


@login_required
def edit_creation(request, creation_id):
    _require_creator(request.user)
    creation = get_object_or_404(
        Creation.objects.prefetch_related(
            'field_values__category_field',
            'assets__category_field',
        ),
        pk=creation_id,
        creator=request.user,
    )
    form = DynamicCreationForm(
        request.POST or None,
        request.FILES or None,
        category=creation.category,
        instance=creation,
    )
    if request.method == 'POST' and form.is_valid():
        try:
            creation = update_creation(
                creation=creation,
                editor=request.user,
                title=form.cleaned_data['title'],
                description=form.cleaned_data['description'],
                field_values=form.cleaned_data['field_values'],
            )
            _store_creation_assets(creation, request.user, form)
            validate_creation_for_submission(creation)
        except ValidationError as exc:
            _add_validation_error(form, exc)
        except (AssetQuarantinedError, AssetRejectedError) as exc:
            form.add_error(
                'application_apks' if 'application_apks' in form.fields else None,
                str(exc),
            )
        else:
            messages.success(request, 'Your changes were saved and sent for review.')
            return redirect('creations:dashboard')
    return render(
        request,
        'creations/creation_form.html',
        {
            'form': form,
            'category': creation.category,
            'creation': creation,
            'assets': creation.assets.all(),
        },
    )


def _store_creation_assets(creation, uploader, form):
    for upload, asset_type, category_field in form.uploaded_assets():
        add_creation_asset(
            creation=creation,
            uploader=uploader,
            upload=upload,
            asset_type=asset_type,
            category_field=category_field,
        )


def _require_creator(user):
    if not can_create_or_edit(user):
        raise PermissionDenied('Only active creators can use the creator workflow.')


@login_required
def workflow_home(request):
    if can_create_or_edit(request.user):
        return redirect('creations:dashboard')
    if can_moderate(request.user):
        return redirect('creations:review-queue')
    return render(request, 'creations/home.html')


@login_required
def reviewer_queue(request):
    _require_reviewer(request.user)
    creations = Creation.objects.filter(
        status=Creation.Status.PENDING,
    ).select_related('creator', 'category')
    return render(
        request,
        'creations/reviewer_queue.html',
        {'creations': creations},
    )


@login_required
def review_creation(request, creation_id):
    _require_reviewer(request.user)
    creation = get_object_or_404(
        Creation.objects.select_related('creator', 'category').prefetch_related(
            'field_values__category_field',
            'assets__category_field',
            'moderation_records__reviewer',
        ),
        pk=creation_id,
        status=Creation.Status.PENDING,
    )
    form = ModerationDecisionForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            moderate_creation(
                creation=creation,
                reviewer=request.user,
                decision=form.cleaned_data['decision'],
                comment=form.cleaned_data['comment'],
            )
        except ValidationError as exc:
            _add_validation_error(form, exc)
        else:
            messages.success(request, 'The creation review was recorded.')
            return redirect('creations:review-queue')
    return render(
        request,
        'creations/review_detail.html',
        {
            'creation': creation,
            'form': form,
            'assets': creation.assets.all(),
            'field_values': creation.field_values.select_related('category_field'),
            'moderation_records': creation.moderation_records.select_related('reviewer'),
        },
    )


def _require_reviewer(user):
    if not can_moderate(user):
        raise PermissionDenied('Only active reviewers can moderate creations.')


def _add_validation_error(form, error):
    if hasattr(error, 'error_dict'):
        for field_name, errors in error.error_dict.items():
            form.add_error(
                field_name if field_name in form.fields else None,
                errors,
            )
        return
    form.add_error(None, error)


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
