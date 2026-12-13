import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, transaction
from django.db.models import Count, Prefetch
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_GET

from accounts.permissions import can_create_or_edit, can_moderate
from categories.display_order import order_categories_for_display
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


logger = logging.getLogger(__name__)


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
        try:
            creation, scan_failures = _save_creation_with_assets(
                creator=request.user,
                category=category,
                form=form,
            )
        except ValidationError as exc:
            _add_validation_error(form, exc)
        except (DatabaseError, OSError):
            logger.exception('Could not save a creation submission.')
            form.add_error(None, 'The submission could not be saved. Please try again.')
            return render(
                request,
                'creations/creation_form.html',
                {'form': form, 'category': category},
                status=503,
            )
        else:
            for failure in scan_failures:
                messages.error(request, str(failure))
            if scan_failures:
                return redirect('creations:edit', creation_id=creation.pk)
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
            creation, scan_failures = _save_creation_with_assets(
                creator=request.user,
                form=form,
                existing_creation=creation,
            )
        except ValidationError as exc:
            _add_validation_error(form, exc)
        except (DatabaseError, OSError):
            logger.exception('Could not save creation changes.')
            form.add_error(None, 'Your changes could not be saved. Please try again.')
            return render(
                request,
                'creations/creation_form.html',
                {
                    'form': form,
                    'category': creation.category,
                    'creation': creation,
                    'assets': creation.assets.all(),
                },
                status=503,
            )
        else:
            for failure in scan_failures:
                messages.error(request, str(failure))
            if scan_failures:
                return redirect('creations:edit', creation_id=creation.pk)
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


def _save_creation_with_assets(
    *,
    creator,
    form,
    category=None,
    existing_creation=None,
):
    stored_files = []
    scan_failures = []
    transaction_succeeded = False
    try:
        with transaction.atomic():
            if existing_creation is None:
                creation = create_creation(
                    creator=creator,
                    category=category,
                    title=form.cleaned_data['title'],
                    description=form.cleaned_data['description'],
                    field_values=form.cleaned_data['field_values'],
                )
            else:
                creation = update_creation(
                    creation=existing_creation,
                    editor=creator,
                    title=form.cleaned_data['title'],
                    description=form.cleaned_data['description'],
                    field_values=form.cleaned_data['field_values'],
                )
            _store_creation_assets(
                creation,
                creator,
                form,
                stored_files,
                scan_failures,
            )
            validate_creation_for_submission(creation)
        transaction_succeeded = True
    finally:
        if not transaction_succeeded:
            _cleanup_new_asset_files(stored_files)
    return creation, scan_failures


def _store_creation_assets(creation, uploader, form, stored_files, scan_failures):
    for upload, asset_type, category_field in form.uploaded_assets():
        try:
            asset = add_creation_asset(
                creation=creation,
                uploader=uploader,
                upload=upload,
                asset_type=asset_type,
                category_field=category_field,
            )
        except (AssetQuarantinedError, AssetRejectedError) as exc:
            asset = exc.asset
            scan_failures.append(exc)
        if asset.file.name:
            stored_files.append((asset.file.storage, asset.file.name))


def _cleanup_new_asset_files(stored_files):
    for storage, name in stored_files:
        try:
            storage.delete(name)
        except OSError:
            logger.exception('Could not clean up an asset from a rolled-back submission.')


def _require_creator(user):
    if not can_create_or_edit(user):
        raise PermissionDenied('Only active creators can use the creator workflow.')


def public_homepage(request):
    show_workflow_notice = False
    if request.user.is_authenticated:
        if can_create_or_edit(request.user):
            return redirect('creations:dashboard')
        if can_moderate(request.user):
            return redirect('creations:review-queue')
        show_workflow_notice = True

    categories = order_categories_for_display(
        Category.objects.filter(is_active=True),
    )
    creation_cards_by_category = {
        category.pk: []
        for category in categories
    }
    creations = (
        Creation.objects.filter(
            status=Creation.Status.APPROVED,
            category__in=categories,
        )
        .select_related('category', 'creator', 'creator__profile')
        .annotate(like_count=Count('likes'))
        .prefetch_related(
            Prefetch(
                'assets',
                queryset=CreationAsset.objects.filter(
                    asset_type=CreationAsset.AssetType.PREVIEW_IMAGE,
                ).order_by('uploaded_at'),
                to_attr='homepage_preview_assets',
            ),
        )
    )
    for creation in creations:
        preview_assets = creation.homepage_preview_assets
        profile = creation.creator.profile
        like_count = creation.like_count
        creation_cards_by_category[creation.category_id].append({
            'creation': creation,
            'creation_url': reverse(
                'interactions:creation-detail',
                kwargs={'creation_id': creation.pk},
            ),
            'preview_asset': preview_assets[0] if preview_assets else None,
            'preview_alt': f'{creation.title} preview',
            'creator_first_name': creation.creator.first_name,
            'creator_last_name': creation.creator.last_name,
            'creator_name': profile.display_name or creation.creator.get_full_name(),
            'engagement_summary': (
                f'{like_count} like' if like_count == 1 else f'{like_count} likes'
            ),
        })

    return render(
        request,
        'creations/home.html',
        {
            'category_sections': [
                {
                    'category': category,
                    'creation_cards': creation_cards_by_category[category.pk],
                }
                for category in categories
            ],
            'show_workflow_notice': show_workflow_notice,
        },
    )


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
