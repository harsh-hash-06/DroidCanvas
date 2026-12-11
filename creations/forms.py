from django import forms
from django.core.exceptions import ValidationError

from categories.models import Category, CategoryField

from .models import Creation, CreationAsset, ModerationRecord
from .validators import (
    validate_apk,
    validate_category_attachment,
    validate_dynamic_value,
    validate_preview_image,
)


def _coerce_boolean(value):
    if value == 'True':
        return True
    if value == 'False':
        return False
    raise ValueError('Select a true or false value.')


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    widget = MultipleFileInput

    def clean(self, data, initial=None):
        if not data:
            if self.required:
                raise ValidationError(self.error_messages['required'], code='required')
            return []
        files = data if isinstance(data, (list, tuple)) else [data]
        return [forms.FileField.clean(self, upload, initial) for upload in files]


class CategorySelectionForm(forms.Form):
    category = forms.ModelChoiceField(queryset=Category.objects.none())

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['category'].queryset = Category.objects.filter(is_active=True)


class ModerationDecisionForm(forms.Form):
    decision = forms.ChoiceField(
        choices=ModerationRecord.Decision.choices,
        widget=forms.RadioSelect,
    )
    comment = forms.CharField(
        required=False,
        widget=forms.Textarea,
    )


class DynamicCreationForm(forms.Form):
    title = forms.CharField(max_length=200)
    description = forms.CharField(
        required=False,
        widget=forms.Textarea,
    )

    def __init__(self, *args, category, instance=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.category = category
        self.instance = instance
        self.file_category_fields = list(
            category.fields.filter(
                is_active=True,
                field_type=CategoryField.FieldType.FILE,
            )
        )
        initial_values = {}
        if instance is not None:
            self.initial.setdefault('title', instance.title)
            self.initial.setdefault('description', instance.description)
            initial_values = {
                item.category_field.key: item.value
                for item in instance.field_values.select_related('category_field')
            }

        for category_field in category.fields.filter(is_active=True):
            if category_field.field_type == CategoryField.FieldType.FILE:
                continue
            self.fields[category_field.key] = self._build_category_field(category_field)
            if category_field.key in initial_values:
                value = initial_values[category_field.key]
                if category_field.field_type == CategoryField.FieldType.BOOLEAN:
                    value = str(value)
                self.initial[category_field.key] = value

        existing_file_field_ids = set()
        if instance is not None:
            existing_file_field_ids = set(
                instance.assets.filter(
                    asset_type=CreationAsset.AssetType.CATEGORY_ATTACHMENT,
                    category_field__isnull=False,
                ).values_list('category_field_id', flat=True)
            )
        for category_field in self.file_category_fields:
            self.fields[self._upload_field_name(category_field)] = MultipleFileField(
                label=category_field.label,
                help_text=self._file_help_text(category_field),
                required=(
                    category_field.is_required
                    and category_field.pk not in existing_file_field_ids
                ),
            )

        self.fields['preview_images'] = MultipleFileField(
            label='Preview images',
            help_text='JPG, JPEG, PNG, or WebP; up to 5 MiB per image.',
            required=False,
        )
        if category.slug == 'applications':
            self.fields['application_apks'] = MultipleFileField(
                label='Application APKs',
                help_text='APK files are privately stored and security-scanned.',
                required=False,
            )

    def clean(self):
        cleaned_data = super().clean()
        field_values = {}
        for category_field in self.category.fields.filter(is_active=True).exclude(
            field_type=CategoryField.FieldType.FILE,
        ):
            if category_field.key not in cleaned_data:
                continue
            try:
                field_values[category_field.key] = validate_dynamic_value(
                    category_field,
                    cleaned_data[category_field.key],
                )
            except ValidationError as exc:
                self.add_error(category_field.key, exc)
        cleaned_data['field_values'] = field_values

        for category_field in self.file_category_fields:
            self._validate_uploads(
                self._upload_field_name(category_field),
                lambda upload, field=category_field: validate_category_attachment(
                    upload,
                    field,
                ),
            )
        self._validate_uploads('preview_images', validate_preview_image)
        if self.category.slug == 'applications':
            self._validate_uploads('application_apks', validate_apk)
        return cleaned_data

    def uploaded_assets(self):
        for category_field in self.file_category_fields:
            for upload in self.cleaned_data.get(
                self._upload_field_name(category_field),
                [],
            ):
                yield (
                    upload,
                    CreationAsset.AssetType.CATEGORY_ATTACHMENT,
                    category_field,
                )
        for upload in self.cleaned_data.get('preview_images', []):
            yield upload, CreationAsset.AssetType.PREVIEW_IMAGE, None
        for upload in self.cleaned_data.get('application_apks', []):
            yield upload, CreationAsset.AssetType.APPLICATION_APK, None

    @staticmethod
    def _upload_field_name(category_field):
        return f'upload_{category_field.key}'

    @staticmethod
    def _file_help_text(category_field):
        extensions = ', '.join(category_field.allowed_extensions)
        details = []
        if extensions:
            details.append(f'Allowed: {extensions}')
        if category_field.max_file_size:
            details.append(f'Maximum size: {category_field.max_file_size} bytes')
        return '; '.join(details) or category_field.help_text

    def _validate_uploads(self, field_name, validator):
        for upload in self.cleaned_data.get(field_name, []):
            try:
                validator(upload)
            except ValidationError as exc:
                self.add_error(field_name, exc)

    @staticmethod
    def _build_category_field(category_field):
        required = category_field.is_required
        common = {
            'label': category_field.label,
            'help_text': category_field.help_text,
            'required': required,
        }
        field_type = category_field.field_type
        if field_type == CategoryField.FieldType.TEXT:
            return forms.CharField(**common)
        if field_type == CategoryField.FieldType.TEXTAREA:
            return forms.CharField(widget=forms.Textarea, **common)
        if field_type == CategoryField.FieldType.INTEGER:
            return forms.CharField(
                widget=forms.NumberInput(attrs={'step': '1'}),
                **common,
            )
        if field_type == CategoryField.FieldType.DECIMAL:
            return forms.CharField(
                widget=forms.NumberInput(attrs={'step': 'any'}),
                **common,
            )
        if field_type == CategoryField.FieldType.BOOLEAN:
            return forms.TypedChoiceField(
                choices=(('True', 'Yes'), ('False', 'No')),
                coerce=_coerce_boolean,
                empty_value=None,
                widget=forms.RadioSelect,
                label=category_field.label,
                help_text=category_field.help_text,
                required=required,
            )
        if field_type in (
            CategoryField.FieldType.SELECT,
            CategoryField.FieldType.MULTI_SELECT,
        ):
            choices = [(choice, choice) for choice in category_field.choices]
            if field_type == CategoryField.FieldType.MULTI_SELECT:
                return forms.MultipleChoiceField(choices=choices, **common)
            return forms.ChoiceField(
                choices=[('', '---------'), *choices],
                **common,
            )
        if field_type == CategoryField.FieldType.URL:
            return forms.URLField(**common)
        raise ValidationError(
            f'Unsupported category field type: {category_field.field_type}'
        )
