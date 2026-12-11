import math
import os
import re
import struct
import tempfile
import warnings
import zipfile
from xml.etree.ElementTree import ParseError

from androguard.core.apk import Error as AndroguardError
from androguard.core.axml import ResParserError
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring as safe_xml_fromstring
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from PIL import Image, UnidentifiedImageError

from categories.models import CategoryField


APPLICATION_APK_MAX_SIZE = 100 * 1024 * 1024
PREVIEW_IMAGE_MAX_SIZE = 5 * 1024 * 1024
PREVIEW_IMAGE_FORMATS = {
    '.jpg': 'JPEG',
    '.jpeg': 'JPEG',
    '.png': 'PNG',
    '.webp': 'WEBP',
}
APK_PACKAGE_PATTERN = re.compile(
    r'^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+$'
)


def validate_dynamic_value(category_field, value):
    field_type = category_field.field_type
    empty = value is None or value == ''
    if empty:
        if category_field.is_required:
            raise ValidationError({category_field.key: 'This field is required.'})
        return None

    if field_type in (CategoryField.FieldType.TEXT, CategoryField.FieldType.TEXTAREA):
        if not isinstance(value, str):
            raise ValidationError({category_field.key: 'Enter text for this field.'})
        return value

    if field_type == CategoryField.FieldType.URL:
        if not isinstance(value, str):
            raise ValidationError({category_field.key: 'Enter a valid URL.'})
        try:
            URLValidator()(value)
        except ValidationError as exc:
            raise ValidationError({category_field.key: 'Enter a valid URL.'}) from exc
        return value

    if field_type == CategoryField.FieldType.INTEGER:
        if isinstance(value, bool):
            raise ValidationError({category_field.key: 'Enter a whole number.'})
        if not isinstance(value, (int, str)):
            raise ValidationError({category_field.key: 'Enter a whole number.'})
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError({category_field.key: 'Enter a whole number.'}) from exc

    if field_type == CategoryField.FieldType.DECIMAL:
        if isinstance(value, bool):
            raise ValidationError({category_field.key: 'Enter a decimal number.'})
        try:
            normalized = str(value).strip()
            if not normalized:
                raise ValueError
            float_value = float(normalized)
            if not math.isfinite(float_value):
                raise ValueError
            return normalized
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValidationError({category_field.key: 'Enter a decimal number.'}) from exc

    if field_type == CategoryField.FieldType.BOOLEAN:
        if not isinstance(value, bool):
            raise ValidationError({category_field.key: 'Enter a boolean value.'})
        return value

    if field_type == CategoryField.FieldType.SELECT:
        if not isinstance(value, str) or value not in category_field.choices:
            raise ValidationError({category_field.key: 'Select one of the available choices.'})
        return value

    if field_type == CategoryField.FieldType.MULTI_SELECT:
        if (
            not isinstance(value, list)
            or any(not isinstance(choice, str) or choice not in category_field.choices for choice in value)
            or len(value) != len(set(value))
        ):
            raise ValidationError({category_field.key: 'Select valid, non-duplicate choices.'})
        return value

    if field_type == CategoryField.FieldType.FILE:
        raise ValidationError({
            category_field.key: 'File values must be uploaded as creation assets.',
        })

    raise ValidationError({category_field.key: 'This field type is not supported.'})


def validate_preview_image(upload):
    extension = os.path.splitext(upload.name)[1].lower()
    expected_format = PREVIEW_IMAGE_FORMATS.get(extension)
    if expected_format is None:
        raise ValidationError('Preview images must be JPG, JPEG, PNG, or WebP.')
    if upload.size > PREVIEW_IMAGE_MAX_SIZE:
        raise ValidationError('Preview images must be no larger than 5 MiB.')

    _validate_image_content(
        upload,
        expected_format,
        'Upload a valid JPG, JPEG, PNG, or WebP image.',
    )
    return {
        'file_size': upload.size,
        'content_type': {
            'JPEG': 'image/jpeg',
            'PNG': 'image/png',
            'WEBP': 'image/webp',
        }[expected_format],
        'apk_metadata': {},
    }


def validate_category_attachment(upload, category_field):
    if category_field.field_type != CategoryField.FieldType.FILE:
        raise ValidationError('Category attachments require a file-type category field.')
    if not category_field.is_active:
        raise ValidationError('Uploads are disabled for inactive category fields.')
    if (
        category_field.category.slug == 'camera-presets'
        and category_field.key == 'preset_file'
    ):
        raise ValidationError('Camera Preset file uploads are disabled.')

    extension = os.path.splitext(upload.name)[1].lower().lstrip('.')
    allowed_extensions = {
        str(value).strip().lower().lstrip('.')
        for value in category_field.allowed_extensions
    }
    if not extension or extension not in allowed_extensions:
        raise ValidationError('This file extension is not allowed for the category field.')
    if category_field.max_file_size and upload.size > category_field.max_file_size:
        raise ValidationError('The file exceeds the category field size limit.')

    if extension == 'apk':
        return validate_apk(upload)

    content_types = {
        'jpg': 'image/jpeg',
        'jpeg': 'image/jpeg',
        'png': 'image/png',
        'webp': 'image/webp',
        'zip': 'application/zip',
        'dng': 'image/tiff',
        'ttf': 'font/ttf',
        'otf': 'font/otf',
        'mp3': 'audio/mpeg',
        'ogg': 'audio/ogg',
        'm4a': 'audio/mp4',
        'xml': 'application/xml',
    }
    if extension not in content_types:
        raise ValidationError('No server-side content validator is configured for this extension.')

    try:
        _validate_file_content(upload, extension)
    finally:
        if hasattr(upload, 'seek'):
            upload.seek(0)
    return {
        'file_size': upload.size,
        'content_type': content_types[extension],
        'apk_metadata': {},
    }


def validate_apk(upload):
    if os.path.splitext(upload.name)[1].lower() != '.apk':
        raise ValidationError('Application APK uploads must use the .apk extension.')
    if upload.size > APPLICATION_APK_MAX_SIZE:
        raise ValidationError('Application APKs must be no larger than 100 MiB.')
    temporary_path = None
    try:
        upload.seek(0)
        with tempfile.NamedTemporaryFile(suffix='.apk', delete=False) as temporary_file:
            temporary_path = temporary_file.name
            for chunk in upload.chunks():
                temporary_file.write(chunk)
        with zipfile.ZipFile(temporary_path) as apk_archive:
            if 'AndroidManifest.xml' not in apk_archive.namelist():
                raise ValidationError('The APK does not contain an Android manifest.')
        parsed_apk = _parse_apk_file(temporary_path)
        manifest = parsed_apk.get_android_manifest_xml()
        package_name = parsed_apk.get_package()
        if manifest is None or not package_name or not APK_PACKAGE_PATTERN.fullmatch(package_name):
            raise ValidationError('The APK has invalid or missing package metadata.')
        metadata = {
            'package_name': package_name,
            'version_name': parsed_apk.get_androidversion_name(),
            'version_code': parsed_apk.get_androidversion_code(),
        }
    except ValidationError:
        raise
    except (
        OSError,
        ValueError,
        zipfile.BadZipFile,
        RuntimeError,
        struct.error,
        KeyError,
        TypeError,
        IndexError,
        AndroguardError,
        ResParserError,
    ) as exc:
        raise ValidationError('Upload a structurally valid Android APK.') from exc
    finally:
        if hasattr(upload, 'seek'):
            upload.seek(0)
        if temporary_path and os.path.exists(temporary_path):
            os.unlink(temporary_path)

    return {
        'file_size': upload.size,
        'content_type': 'application/vnd.android.package-archive',
        'apk_metadata': metadata,
    }


def _parse_apk_file(path):
    from androguard.core.apk import APK

    return APK(path)


def _validate_file_content(upload, extension):
    if extension in ('jpg', 'jpeg', 'png', 'webp'):
        expected_format = {
            'jpg': 'JPEG',
            'jpeg': 'JPEG',
            'png': 'PNG',
            'webp': 'WEBP',
        }[extension]
        _validate_image_content(upload, expected_format, 'Upload a valid image file.')
        return

    upload.seek(0)
    prefix = upload.read(16)
    upload.seek(0)

    signatures = {
        'jpg': prefix.startswith(b'\xff\xd8\xff'),
        'jpeg': prefix.startswith(b'\xff\xd8\xff'),
        'png': prefix.startswith(b'\x89PNG\r\n\x1a\n'),
        'webp': len(prefix) >= 12 and prefix[:4] == b'RIFF' and prefix[8:12] == b'WEBP',
        'dng': prefix.startswith((b'II*\x00', b'MM\x00*')),
        'ttf': prefix.startswith(b'\x00\x01\x00\x00'),
        'otf': prefix.startswith(b'OTTO'),
        'mp3': prefix.startswith(b'ID3') or (
            len(prefix) >= 2 and prefix[0] == 0xFF and prefix[1] & 0xE0 == 0xE0
        ),
        'ogg': prefix.startswith(b'OggS'),
        'm4a': len(prefix) >= 8 and prefix[4:8] == b'ftyp',
    }
    if extension == 'zip':
        if not zipfile.is_zipfile(upload):
            raise ValidationError('Upload a valid ZIP archive.')
        upload.seek(0)
        return
    if extension == 'xml':
        try:
            upload.seek(0)
            safe_xml_fromstring(upload.read())
        except (DefusedXmlException, ParseError, ValueError, UnicodeDecodeError) as exc:
            raise ValidationError('Upload valid XML content.') from exc
        finally:
            upload.seek(0)
        return
    if not signatures.get(extension, False):
        raise ValidationError('The file contents do not match its extension.')


def _validate_image_content(upload, expected_format, error_message):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(upload) as image:
                if image.format != expected_format:
                    raise ValidationError('The image contents do not match its extension.')
                image.verify()
            upload.seek(0)
            with Image.open(upload) as image:
                image.load()
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        raise ValidationError(error_message) from exc
    finally:
        upload.seek(0)
