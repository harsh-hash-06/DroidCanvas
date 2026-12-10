from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.utils.text import slugify


FIELD_KEY_VALIDATOR = RegexValidator(
    regex=r'^[-a-z0-9_]+$',
    message='Field keys may contain only lowercase letters, numbers, underscores, and hyphens.',
)


class Category(models.Model):
    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('name',)

    def clean(self):
        super().clean()
        if not self.slug and self.name:
            self.slug = slugify(self.name)

    def save(self, *args, **kwargs):
        if not self.slug and self.name:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class CategoryField(models.Model):
    class FieldType(models.TextChoices):
        TEXT = 'text', 'Text'
        TEXTAREA = 'textarea', 'Textarea'
        INTEGER = 'integer', 'Integer'
        DECIMAL = 'decimal', 'Decimal'
        BOOLEAN = 'boolean', 'Boolean'
        SELECT = 'select', 'Select'
        MULTI_SELECT = 'multi_select', 'Multiple select'
        FILE = 'file', 'File'
        URL = 'url', 'URL'

    category = models.ForeignKey(
        Category,
        on_delete=models.PROTECT,
        related_name='fields',
    )
    label = models.CharField(max_length=100)
    key = models.CharField(
        max_length=100,
        validators=(FIELD_KEY_VALIDATOR,),
    )
    field_type = models.CharField(
        max_length=20,
        choices=FieldType.choices,
        default=FieldType.TEXT,
    )
    is_required = models.BooleanField(default=False)
    help_text = models.CharField(max_length=255, blank=True)
    choices = models.JSONField(default=list, blank=True)
    allowed_extensions = models.JSONField(default=list, blank=True)
    max_file_size = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text='Maximum file size in bytes.',
    )
    display_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ('display_order', 'label')
        constraints = [
            models.UniqueConstraint(
                fields=('category', 'key'),
                name='unique_category_field_key',
            ),
            models.CheckConstraint(
                condition=models.Q(display_order__gte=0),
                name='category_field_display_order_nonnegative',
            ),
            models.CheckConstraint(
                condition=models.Q(max_file_size__isnull=True) | models.Q(max_file_size__gt=0),
                name='category_field_positive_max_file_size',
            ),
        ]

    def clean(self):
        super().clean()
        if not isinstance(self.choices, list):
            raise ValidationError({'choices': 'Choices must be a JSON list.'})
        if not isinstance(self.allowed_extensions, list):
            raise ValidationError({'allowed_extensions': 'Allowed extensions must be a JSON list.'})
        if self.field_type in (self.FieldType.SELECT, self.FieldType.MULTI_SELECT) and not self.choices:
            raise ValidationError({
                'choices': 'Select and multiple-select fields require at least one choice.',
            })
        if self.field_type != self.FieldType.FILE:
            if self.allowed_extensions:
                raise ValidationError({
                    'allowed_extensions': 'Allowed extensions are valid only for file fields.',
                })
            if self.max_file_size is not None:
                raise ValidationError({
                    'max_file_size': 'Maximum file size is valid only for file fields.',
                })

    def __str__(self):
        return f'{self.category.name}: {self.label}'
