import logging
import os
from pathlib import PurePosixPath

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, transaction
from django.utils import timezone
from django.utils.text import get_valid_filename

from accounts.permissions import can_create_or_edit, can_moderate
from categories.models import CategoryField

from .clamav import ClamAVError, ClamAVScanner
from .models import Creation, CreationAsset, CreationFieldValue, ModerationRecord
from .validators import (
    validate_category_attachment,
    validate_dynamic_value,
    validate_preview_image,
)

logger = logging.getLogger(__name__)


class AssetQuarantinedError(Exception):
    def __init__(self, asset):
        self.asset = asset
        super().__init__(
            f'Asset {asset.pk} remains quarantined because its security scan did not complete.'
        )


class AssetRejectedError(Exception):
    def __init__(self, asset):
        self.asset = asset
        super().__init__(f'Asset {asset.pk} was rejected by the security scanner.')


def create_creation(creator, category, title, field_values, description=''):
    _require_creator(creator)
    if not category.is_active:
        raise ValidationError({'category': 'Inactive categories cannot receive submissions.'})
    with transaction.atomic():
        creation = Creation.objects.create(
            creator=creator,
            category=category,
            title=title,
            description=description,
            status=Creation.Status.PENDING,
        )
        creation.full_clean()
        _set_field_values(creation, field_values)
    return creation


def update_creation(creation, editor, field_values=None, title=None, description=None):
    _require_owner_creator(editor, creation)
    with transaction.atomic():
        creation = Creation.objects.select_for_update().get(pk=creation.pk)
        if title is not None:
            creation.title = title
        if description is not None:
            creation.description = description
        if field_values is not None:
            _set_field_values(creation, field_values)
        if creation.status in (Creation.Status.APPROVED, Creation.Status.REJECTED):
            creation.status = Creation.Status.PENDING
        creation.full_clean()
        creation.save()
    return creation


def set_creation_field_values(creation, editor, field_values):
    _require_owner_creator(editor, creation)
    with transaction.atomic():
        creation = Creation.objects.select_for_update().get(pk=creation.pk)
        _set_field_values(creation, field_values)
        if creation.status in (Creation.Status.APPROVED, Creation.Status.REJECTED):
            creation.status = Creation.Status.PENDING
        creation.save(update_fields=('status', 'updated_at'))
    return creation


def add_creation_asset(creation, uploader, upload, asset_type, category_field=None):
    _require_owner_creator(uploader, creation)
    if not creation.category.is_active:
        raise ValidationError({'category': 'Inactive categories cannot receive uploads.'})

    if asset_type == CreationAsset.AssetType.PREVIEW_IMAGE:
        if category_field is not None:
            raise ValidationError({'category_field': 'Preview images do not use category fields.'})
        metadata = validate_preview_image(upload)
    elif asset_type == CreationAsset.AssetType.CATEGORY_ATTACHMENT:
        if category_field is None:
            raise ValidationError({'category_field': 'Choose a category file field.'})
        if category_field.category_id != creation.category_id:
            raise ValidationError({'category_field': 'The field must belong to the creation category.'})
        metadata = validate_category_attachment(upload, category_field)
    elif asset_type == CreationAsset.AssetType.APPLICATION_APK:
        if category_field is not None:
            raise ValidationError({'category_field': 'Application APKs do not use dynamic file fields.'})
        if creation.category.slug != 'applications':
            raise ValidationError({'asset_type': 'Application APKs are only allowed in Applications.'})
        from .validators import validate_apk

        metadata = validate_apk(upload)
    else:
        raise ValidationError({'asset_type': 'Unsupported asset type.'})

    original_filename = get_valid_filename(
        PurePosixPath(upload.name.replace('\\', '/')).name
    )[:255]
    if not original_filename:
        raise ValidationError({'file': 'The uploaded file must have a valid filename.'})
    is_apk = (
        asset_type == CreationAsset.AssetType.APPLICATION_APK
        or os.path.splitext(original_filename)[1].lower() == '.apk'
    )
    asset = CreationAsset(
        creation=creation,
        asset_type=asset_type,
        category_field=category_field,
        original_filename=original_filename,
        content_type=metadata['content_type'],
        file_size=metadata['file_size'],
        apk_metadata=metadata['apk_metadata'],
        scan_status=(
            CreationAsset.ScanStatus.PENDING
            if is_apk
            else CreationAsset.ScanStatus.NOT_REQUIRED
        ),
    )
    asset.file = upload
    asset.full_clean(exclude=('file',))
    try:
        with transaction.atomic():
            creation = Creation.objects.select_for_update().get(pk=creation.pk)
            if creation.status in (Creation.Status.APPROVED, Creation.Status.REJECTED):
                creation.status = Creation.Status.PENDING
                creation.save(update_fields=('status', 'updated_at'))
            asset.creation = creation
            asset.save()
    except (DatabaseError, OSError):
        if (
            asset.file._committed
            and asset.file.name.startswith(f'creations/{creation.pk}/')
        ):
            try:
                asset.file.storage.delete(asset.file.name)
            except OSError:
                logger.exception('Could not clean up a failed creation asset upload.')
        raise

    if is_apk:
        scan_apk_asset(asset)
    return asset


def scan_apk_asset(asset, scanner=None):
    if not asset.requires_apk_scan:
        raise ValidationError({'asset': 'Only APK assets require malware scanning.'})
    scanner = scanner or ClamAVScanner()
    try:
        with asset.file.open('rb') as uploaded_file:
            clean = scanner.scan(uploaded_file)
        if not isinstance(clean, bool):
            raise ClamAVError('ClamAV returned an invalid scan verdict.')
    except (ClamAVError, OSError) as exc:
        asset.scan_status = CreationAsset.ScanStatus.ERROR
        asset.scanned_at = timezone.now()
        asset.scan_error = 'ClamAV scan failed; asset remains quarantined.'
        asset.save(update_fields=('scan_status', 'scanned_at', 'scan_error'))
        logger.exception('ClamAV scan failed for creation asset %s.', asset.pk)
        raise AssetQuarantinedError(asset) from exc

    asset.scan_status = (
        CreationAsset.ScanStatus.CLEAN if clean else CreationAsset.ScanStatus.INFECTED
    )
    asset.scanned_at = timezone.now()
    asset.scan_error = '' if clean else 'ClamAV detected a threat.'
    asset.save(update_fields=('scan_status', 'scanned_at', 'scan_error'))
    if not clean:
        raise AssetRejectedError(asset)
    return asset


def moderate_creation(creation, reviewer, decision, comment=''):
    if not can_moderate(reviewer):
        raise PermissionDenied('Only active reviewers can moderate creations.')
    if decision not in (ModerationRecord.Decision.APPROVED, ModerationRecord.Decision.REJECTED):
        raise ValidationError({'decision': 'Choose Approved or Rejected.'})

    with transaction.atomic():
        creation = Creation.objects.select_for_update().get(pk=creation.pk)
        if creation.status != Creation.Status.PENDING:
            raise ValidationError({'status': 'Only pending creations can be moderated.'})
        if decision == ModerationRecord.Decision.APPROVED:
            validate_creation_for_submission(creation)
            if creation.assets.filter(
                asset_type=CreationAsset.AssetType.APPLICATION_APK,
            ).exclude(scan_status=CreationAsset.ScanStatus.CLEAN).exists():
                raise ValidationError({
                    'assets': 'All Application APKs must pass security scanning before approval.',
                })
            if creation.assets.filter(
                original_filename__iendswith='.apk',
            ).exclude(scan_status=CreationAsset.ScanStatus.CLEAN).exists():
                raise ValidationError({
                    'assets': 'All APK attachments must pass security scanning before approval.',
                })

        record = ModerationRecord(
            creation=creation,
            reviewer=reviewer,
            decision=decision,
            comment=comment,
        )
        record.full_clean()
        record.save()
        creation.status = decision
        creation.save(update_fields=('status', 'updated_at'))
    return record


def validate_creation_for_submission(creation):
    fields = creation.category.fields.filter(is_active=True)
    values = {
        item.category_field_id: item
        for item in creation.field_values.select_related('category_field')
    }
    errors = {}
    for category_field in fields:
        if not category_field.is_required:
            continue
        if category_field.field_type == CategoryField.FieldType.FILE:
            if not creation.assets.filter(category_field=category_field).exists():
                errors[category_field.key] = 'A file upload is required.'
            continue
        field_value = values.get(category_field.pk)
        if field_value is None:
            errors[category_field.key] = 'This field is required.'
            continue
        try:
            validate_dynamic_value(category_field, field_value.value)
        except ValidationError as exc:
            errors[category_field.key] = exc.messages
    for asset in creation.assets.select_related('category_field', 'creation__category'):
        try:
            asset.full_clean(exclude=('file',))
        except ValidationError as exc:
            errors[f'asset_{asset.pk}'] = exc.messages
    if errors:
        raise ValidationError(errors)


def _set_field_values(creation, field_values):
    if not isinstance(field_values, dict):
        raise ValidationError({'field_values': 'Dynamic values must be provided as an object.'})
    active_fields = {
        category_field.key: category_field
        for category_field in creation.category.fields.filter(is_active=True)
    }
    unknown_keys = set(field_values) - set(active_fields)
    if unknown_keys:
        raise ValidationError({
            'field_values': f'Unknown or inactive category fields: {", ".join(sorted(unknown_keys))}.',
        })

    for key, raw_value in field_values.items():
        category_field = active_fields[key]
        if category_field.field_type == CategoryField.FieldType.FILE:
            if raw_value not in (None, ''):
                raise ValidationError({
                    key: 'File values must be uploaded as creation assets.',
                })
            continue
        normalized_value = validate_dynamic_value(category_field, raw_value)
        if normalized_value is None:
            CreationFieldValue.objects.filter(
                creation=creation,
                category_field=category_field,
            ).delete()
            continue
        field_value, _ = CreationFieldValue.objects.update_or_create(
            creation=creation,
            category_field=category_field,
            defaults={'value': normalized_value},
        )
        field_value.full_clean()


def _require_creator(user):
    if not can_create_or_edit(user):
        raise PermissionDenied('Only active creators can create or edit creations.')


def _require_owner_creator(user, creation):
    _require_creator(user)
    if creation.creator_id != user.pk:
        raise PermissionDenied('Only the creation owner can edit this creation.')
