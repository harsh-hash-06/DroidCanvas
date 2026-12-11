import os
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from categories.models import CategoryField

from .storage import private_asset_storage


APPLICATIONS_CATEGORY_SLUG = 'applications'
CAMERA_PRESETS_CATEGORY_SLUG = 'camera-presets'
CAMERA_PRESET_FILE_KEY = 'preset_file'


def creation_asset_upload_to(instance, _filename):
    return f'creations/{instance.creation_id}/{uuid.uuid4().hex}'


class Creation(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        APPROVED = 'approved', 'Approved'
        REJECTED = 'rejected', 'Rejected'

    creator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='creations',
    )
    category = models.ForeignKey(
        'categories.Category',
        on_delete=models.PROTECT,
        related_name='creations',
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    status = models.CharField(
        max_length=8,
        choices=Status.choices,
        default=Status.PENDING,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-created_at',)

    def __str__(self):
        return self.title


class CreationFieldValue(models.Model):
    creation = models.ForeignKey(
        Creation,
        on_delete=models.CASCADE,
        related_name='field_values',
    )
    category_field = models.ForeignKey(
        CategoryField,
        on_delete=models.PROTECT,
        related_name='creation_values',
    )
    value = models.JSONField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=('creation', 'category_field'),
                name='unique_creation_category_field_value',
            ),
        ]

    def clean(self):
        super().clean()
        if not self.creation_id or not self.category_field_id:
            return
        if self.category_field.category_id != self.creation.category_id:
            raise ValidationError({
                'category_field': 'The field must belong to the creation category.',
            })
        if self.category_field.field_type == CategoryField.FieldType.FILE:
            raise ValidationError({
                'category_field': 'File fields must be stored as creation assets.',
            })
        if not self.category_field.is_active:
            raise ValidationError({
                'category_field': 'Inactive category fields cannot receive values.',
            })
        from .validators import validate_dynamic_value

        validate_dynamic_value(self.category_field, self.value)


class CreationAsset(models.Model):
    class AssetType(models.TextChoices):
        PREVIEW_IMAGE = 'preview_image', 'Preview image'
        CATEGORY_ATTACHMENT = 'category_attachment', 'Category attachment'
        APPLICATION_APK = 'application_apk', 'Application APK'

    class ScanStatus(models.TextChoices):
        NOT_REQUIRED = 'not_required', 'Not required'
        PENDING = 'pending', 'Pending'
        CLEAN = 'clean', 'Clean'
        INFECTED = 'infected', 'Infected'
        ERROR = 'error', 'Scan error'

    creation = models.ForeignKey(
        Creation,
        on_delete=models.CASCADE,
        related_name='assets',
    )
    asset_type = models.CharField(max_length=24, choices=AssetType.choices)
    category_field = models.ForeignKey(
        CategoryField,
        on_delete=models.PROTECT,
        related_name='creation_assets',
        null=True,
        blank=True,
    )
    file = models.FileField(
        upload_to=creation_asset_upload_to,
        storage=private_asset_storage,
    )
    original_filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=127, blank=True)
    file_size = models.PositiveBigIntegerField()
    apk_metadata = models.JSONField(default=dict, blank=True)
    scan_status = models.CharField(
        max_length=16,
        choices=ScanStatus.choices,
        default=ScanStatus.NOT_REQUIRED,
    )
    scanned_at = models.DateTimeField(null=True, blank=True)
    scan_error = models.CharField(max_length=255, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('uploaded_at',)
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        asset_type='category_attachment',
                        category_field__isnull=False,
                    )
                    | models.Q(
                        asset_type__in=('preview_image', 'application_apk'),
                        category_field__isnull=True,
                    )
                ),
                name='creation_asset_field_matches_type',
            ),
        ]

    @property
    def requires_apk_scan(self):
        return (
            self.asset_type == self.AssetType.APPLICATION_APK
            or os.path.splitext(self.original_filename)[1].lower() == '.apk'
        )

    @property
    def is_publicly_available(self):
        return (
            Creation.objects.filter(
                pk=self.creation_id,
                status=Creation.Status.APPROVED,
            ).exists()
            and (
                not self.requires_apk_scan
                or self.scan_status == self.ScanStatus.CLEAN
            )
        )

    def clean(self):
        super().clean()
        errors = {}
        if not self.creation_id:
            return

        if self.asset_type == self.AssetType.CATEGORY_ATTACHMENT:
            field = self.category_field
            if field is None:
                errors['category_field'] = 'Category attachments require a file field.'
            elif field.category_id != self.creation.category_id:
                errors['category_field'] = 'The field must belong to the creation category.'
            elif field.field_type != CategoryField.FieldType.FILE:
                errors['category_field'] = 'Attachments require a file-type category field.'
            elif not field.is_active:
                errors['category_field'] = 'Inactive category fields cannot receive uploads.'
            elif (
                field.category.slug == CAMERA_PRESETS_CATEGORY_SLUG
                and field.key == CAMERA_PRESET_FILE_KEY
            ):
                errors['category_field'] = 'Camera Preset file uploads are disabled.'
        elif self.asset_type == self.AssetType.APPLICATION_APK:
            if self.category_field_id:
                errors['category_field'] = 'Application APKs do not use dynamic file fields.'
            if self.creation.category.slug != APPLICATIONS_CATEGORY_SLUG:
                errors['asset_type'] = 'Application APKs are only allowed in Applications.'
            if os.path.splitext(self.original_filename)[1].lower() != '.apk':
                errors['original_filename'] = 'Application APK assets must use the .apk extension.'
        elif self.asset_type == self.AssetType.PREVIEW_IMAGE and self.category_field_id:
            errors['category_field'] = 'Preview images are not category field values.'

        if self.requires_apk_scan and self.scan_status == self.ScanStatus.NOT_REQUIRED:
            errors['scan_status'] = 'APK assets must pass security scanning before publication.'
        if (
            self.requires_apk_scan
            and self.scan_status in (
                self.ScanStatus.CLEAN,
                self.ScanStatus.INFECTED,
                self.ScanStatus.ERROR,
            )
            and self.scanned_at is None
        ):
            errors['scanned_at'] = 'A completed APK scan must have a timestamp.'
        if errors:
            raise ValidationError(errors)


class ModerationRecord(models.Model):
    class Decision(models.TextChoices):
        APPROVED = 'approved', 'Approved'
        REJECTED = 'rejected', 'Rejected'

    creation = models.ForeignKey(
        Creation,
        on_delete=models.PROTECT,
        related_name='moderation_records',
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='creation_moderation_records',
        null=True,
        blank=True,
    )
    decision = models.CharField(max_length=8, choices=Decision.choices)
    comment = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ('created_at',)

    def clean(self):
        super().clean()
        if self.reviewer_id:
            from accounts.permissions import can_moderate

            if not can_moderate(self.reviewer):
                raise ValidationError({
                    'reviewer': 'Only active reviewers can moderate creations.',
                })
