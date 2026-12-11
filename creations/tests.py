from io import BytesIO
import os
import struct
import tempfile
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from accounts.models import UserProfile
from categories.models import Category, CategoryField

from .clamav import ClamAVError, ClamAVScanner
from .models import Creation, CreationAsset, CreationFieldValue, ModerationRecord
from .services import (
    AssetQuarantinedError,
    AssetRejectedError,
    add_creation_asset,
    create_creation,
    moderate_creation,
    scan_apk_asset,
    set_creation_field_values,
    update_creation,
    validate_creation_for_submission,
)
from .storage import private_asset_storage
from .validators import (
    APPLICATION_APK_MAX_SIZE,
    PREVIEW_IMAGE_MAX_SIZE,
    validate_apk,
    validate_dynamic_value,
    validate_preview_image,
)


class CreationTestCase(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.creator = user_model.objects.create_user(
            username='creator',
            password='test-password',
        )
        self.reviewer = user_model.objects.create_user(
            username='reviewer',
            password='test-password',
        )
        self.reviewer.profile.role = UserProfile.Role.REVIEWER
        self.reviewer.profile.save(update_fields=('role',))
        self.administrator = user_model.objects.create_user(
            username='administrator',
            password='test-password',
        )
        self.administrator.profile.role = UserProfile.Role.ADMINISTRATOR
        self.administrator.profile.save(update_fields=('role',))
        self.category = Category.objects.create(name='Samples', slug='samples')

        self.storage_directory = tempfile.TemporaryDirectory()
        self.old_storage_location = private_asset_storage._location
        private_asset_storage._location = self.storage_directory.name
        private_asset_storage.__dict__.pop('location', None)
        self.addCleanup(self._restore_storage)

    def _restore_storage(self):
        private_asset_storage._location = self.old_storage_location
        private_asset_storage.__dict__.pop('location', None)
        self.storage_directory.cleanup()

    def create_creation(self, category=None):
        return Creation.objects.create(
            creator=self.creator,
            category=category or self.category,
            title='Sample creation',
        )

    @staticmethod
    def image_upload(name='preview.png', image_format='PNG'):
        content = BytesIO()
        Image.new('RGB', (2, 2), color='blue').save(content, format=image_format)
        return SimpleUploadedFile(name, content.getvalue())

    @staticmethod
    def zip_upload(name='asset.zip'):
        content = BytesIO()
        with zipfile.ZipFile(content, 'w') as archive:
            archive.writestr('folder/readme.txt', 'test')
        return SimpleUploadedFile(name, content.getvalue())

    @staticmethod
    def apk_upload(name='app.apk'):
        content = BytesIO()
        with zipfile.ZipFile(content, 'w') as archive:
            archive.writestr('AndroidManifest.xml', b'<manifest/>')
            archive.writestr('classes.dex', b'dex\n035\x00')
        return SimpleUploadedFile(name, content.getvalue())

    def test_creation_defaults_pending_and_relates_to_creator_and_category(self):
        creation = self.create_creation()

        self.assertEqual(creation.status, Creation.Status.PENDING)
        self.assertEqual(creation.creator, self.creator)
        self.assertEqual(creation.category, self.category)

    def test_field_value_must_be_unique_and_match_creation_category(self):
        field = CategoryField.objects.create(
            category=self.category,
            label='Setting',
            key='setting',
        )
        other_category = Category.objects.create(name='Other', slug='other')
        other_field = CategoryField.objects.create(
            category=other_category,
            label='Setting',
            key='setting',
        )
        creation = self.create_creation()
        value = CreationFieldValue(
            creation=creation,
            category_field=field,
            value='safe value',
        )
        value.full_clean()
        value.save()

        with self.assertRaises(ValidationError):
            CreationFieldValue(
                creation=creation,
                category_field=other_field,
                value='wrong category',
            ).full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                CreationFieldValue.objects.create(
                    creation=creation,
                    category_field=field,
                    value='duplicate',
                )

    def test_dynamic_values_are_type_checked_and_required_values_gate_approval(self):
        field = CategoryField.objects.create(
            category=self.category,
            label='Mode',
            key='mode',
            field_type=CategoryField.FieldType.SELECT,
            is_required=True,
            choices=['Light', 'Dark'],
        )
        creation = self.create_creation()

        with self.assertRaises(ValidationError):
            validate_creation_for_submission(creation)
        with self.assertRaises(ValidationError):
            validate_dynamic_value(field, 'Unknown')
        set_creation_field_values(creation, self.creator, {'mode': 'Dark'})
        validate_creation_for_submission(creation)
        self.assertEqual(creation.field_values.get(category_field=field).value, 'Dark')

    def test_file_fields_cannot_be_stored_as_dynamic_values(self):
        field = CategoryField.objects.create(
            category=self.category,
            label='Download',
            key='download',
            field_type=CategoryField.FieldType.FILE,
            allowed_extensions=['zip'],
        )
        creation = self.create_creation()

        with self.assertRaises(ValidationError):
            set_creation_field_values(creation, self.creator, {'download': 'unsafe/path.zip'})
        self.assertFalse(CreationFieldValue.objects.filter(category_field=field).exists())

    def test_only_active_creators_can_create_and_edit(self):
        category = Category.objects.create(name='Apps', slug='applications')
        creation = create_creation(self.creator, category, 'App', {})
        self.assertEqual(creation.status, Creation.Status.PENDING)

        with self.assertRaises(PermissionDenied):
            create_creation(self.administrator, category, 'Not allowed', {})
        with self.assertRaises(PermissionDenied):
            update_creation(creation, self.reviewer, title='Not allowed')

    def test_preview_images_are_validated_and_multiple_previews_are_allowed(self):
        creation = self.create_creation()
        first = add_creation_asset(
            creation,
            self.creator,
            self.image_upload(),
            CreationAsset.AssetType.PREVIEW_IMAGE,
        )
        second = add_creation_asset(
            creation,
            self.creator,
            self.image_upload('second.png'),
            CreationAsset.AssetType.PREVIEW_IMAGE,
        )
        self.assertEqual(creation.assets.filter(
            asset_type=CreationAsset.AssetType.PREVIEW_IMAGE,
        ).count(), 2)
        self.assertEqual(first.content_type, 'image/png')
        self.assertEqual(second.file_size, first.file_size)

        with self.assertRaises(ValidationError):
            validate_preview_image(self.image_upload('mismatch.jpg'))
        oversized = SimpleUploadedFile(
            'oversized.png',
            b'x' * (PREVIEW_IMAGE_MAX_SIZE + 1),
        )
        with self.assertRaises(ValidationError):
            validate_preview_image(oversized)

    def test_category_attachment_uses_configured_extensions_and_size(self):
        field = CategoryField.objects.create(
            category=self.category,
            label='Download',
            key='download',
            field_type=CategoryField.FieldType.FILE,
            allowed_extensions=['zip'],
            max_file_size=1024,
        )
        creation = self.create_creation()
        asset = add_creation_asset(
            creation,
            self.creator,
            self.zip_upload(),
            CreationAsset.AssetType.CATEGORY_ATTACHMENT,
            category_field=field,
        )
        self.assertEqual(asset.category_field, field)
        self.assertEqual(asset.scan_status, CreationAsset.ScanStatus.NOT_REQUIRED)

        with self.assertRaises(ValidationError):
            add_creation_asset(
                creation,
                self.creator,
                SimpleUploadedFile('wrong.txt', b'not a zip'),
                CreationAsset.AssetType.CATEGORY_ATTACHMENT,
                category_field=field,
            )
        with self.assertRaises(ValidationError):
            add_creation_asset(
                creation,
                self.creator,
                SimpleUploadedFile('large.zip', b'x' * 1025),
                CreationAsset.AssetType.CATEGORY_ATTACHMENT,
                category_field=field,
            )

    def test_camera_preset_file_upload_is_rejected(self):
        category = Category.objects.create(name='Camera Presets', slug='camera-presets')
        field = CategoryField.objects.create(
            category=category,
            label='Preset file',
            key='preset_file',
            field_type=CategoryField.FieldType.FILE,
            allowed_extensions=['zip'],
            is_active=False,
        )
        creation = self.create_creation(category)

        with self.assertRaises(ValidationError):
            add_creation_asset(
                creation,
                self.creator,
                self.zip_upload(),
                CreationAsset.AssetType.CATEGORY_ATTACHMENT,
                category_field=field,
            )

    def test_apk_structure_and_package_metadata_are_validated(self):
        parsed_apk = SimpleNamespace(
            get_android_manifest_xml=lambda: object(),
            get_package=lambda: 'com.example.sample',
            get_androidversion_name=lambda: '1.0',
            get_androidversion_code=lambda: '1',
        )
        with patch('creations.validators._parse_apk_file', return_value=parsed_apk):
            metadata = validate_apk(self.apk_upload())
        self.assertEqual(metadata['apk_metadata']['package_name'], 'com.example.sample')

        invalid_package = SimpleNamespace(
            get_android_manifest_xml=lambda: object(),
            get_package=lambda: '../bad',
            get_androidversion_name=lambda: None,
            get_androidversion_code=lambda: None,
        )
        with patch('creations.validators._parse_apk_file', return_value=invalid_package):
            with self.assertRaises(ValidationError):
                validate_apk(self.apk_upload())

        with self.assertRaises(ValidationError):
            validate_apk(self.zip_upload('not-an-apk.zip'))
        missing_manifest = BytesIO()
        with zipfile.ZipFile(missing_manifest, 'w') as archive:
            archive.writestr('readme.txt', 'not an APK')
        with self.assertRaises(ValidationError):
            validate_apk(SimpleUploadedFile('missing.apk', missing_manifest.getvalue()))

        with self.assertRaises(ValidationError):
            validate_apk(self.apk_upload())

        oversized = SimpleNamespace(
            name='large.apk',
            size=APPLICATION_APK_MAX_SIZE + 1,
        )
        with self.assertRaises(ValidationError):
            validate_apk(oversized)

    def test_apk_scan_error_and_detection_leave_asset_quarantined(self):
        creation = self.create_creation(
            Category.objects.create(name='Applications', slug='applications')
        )
        parsed_apk = SimpleNamespace(
            get_android_manifest_xml=lambda: object(),
            get_package=lambda: 'com.example.app',
            get_androidversion_name=lambda: '1',
            get_androidversion_code=lambda: '1',
        )
        with patch('creations.validators._parse_apk_file', return_value=parsed_apk):
            with patch('creations.services.ClamAVScanner') as scanner_class:
                scanner_class.return_value.scan.return_value = True
                asset = add_creation_asset(
                    creation,
                    self.creator,
                    self.apk_upload(),
                    CreationAsset.AssetType.APPLICATION_APK,
                )
        self.assertEqual(asset.scan_status, CreationAsset.ScanStatus.CLEAN)
        self.assertIsNotNone(asset.scanned_at)
        self.assertEqual(asset.apk_metadata['package_name'], 'com.example.app')
        self.assertTrue(os.path.exists(asset.file.path))
        moderate_creation(
            creation,
            self.reviewer,
            ModerationRecord.Decision.APPROVED,
        )
        self.assertTrue(asset.is_publicly_available)

        def scanner_unavailable(file_object):
            raise ClamAVError('unavailable')

        with self.assertLogs('creations.services', level='ERROR'):
            with self.assertRaises(AssetQuarantinedError) as quarantined:
                scan_apk_asset(
                    asset,
                    scanner=SimpleNamespace(scan=scanner_unavailable),
                )
        asset.refresh_from_db()
        self.assertEqual(asset.scan_status, CreationAsset.ScanStatus.ERROR)
        self.assertIsNotNone(asset.scanned_at)
        self.assertFalse(asset.is_publicly_available)
        self.assertEqual(quarantined.exception.asset.pk, asset.pk)
        self.assertEqual(
            Client().get(reverse('creations:asset-download', args=(asset.pk,))).status_code,
            404,
        )

        with self.assertRaises(AssetRejectedError):
            scan_apk_asset(
                asset,
                scanner=SimpleNamespace(scan=lambda file_object: False),
            )
        asset.refresh_from_db()
        self.assertEqual(asset.scan_status, CreationAsset.ScanStatus.INFECTED)
        self.assertFalse(asset.is_publicly_available)

    def test_only_approved_assets_are_public_and_approved_edits_repend(self):
        creation = self.create_creation()
        asset = add_creation_asset(
            creation,
            self.creator,
            self.image_upload(),
            CreationAsset.AssetType.PREVIEW_IMAGE,
        )
        client = Client()
        download_url = reverse('creations:asset-download', args=(asset.pk,))
        self.assertEqual(client.get(download_url).status_code, 404)

        client.force_login(self.creator)
        self.assertEqual(client.get(download_url).status_code, 200)
        client.logout()
        client.force_login(self.administrator)
        self.assertEqual(client.get(download_url).status_code, 404)

        record = moderate_creation(
            creation,
            self.reviewer,
            ModerationRecord.Decision.APPROVED,
            'Approved',
        )
        self.assertEqual(record.reviewer, self.reviewer)
        response = client.get(download_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertIn('inline', response['Content-Disposition'])

        update_creation(creation, self.creator, title='Edited creation')
        creation.refresh_from_db()
        self.assertEqual(creation.status, Creation.Status.PENDING)
        self.assertEqual(creation.moderation_records.count(), 1)
        self.assertEqual(client.get(download_url).status_code, 404)

    def test_rejected_assets_are_not_public_and_reviewer_access_is_authenticated(self):
        creation = self.create_creation()
        asset = add_creation_asset(
            creation,
            self.creator,
            self.image_upload(),
            CreationAsset.AssetType.PREVIEW_IMAGE,
        )
        download_url = reverse('creations:asset-download', args=(asset.pk,))
        client = Client()

        client.force_login(self.reviewer)
        self.assertEqual(client.get(download_url).status_code, 200)
        moderate_creation(
            creation,
            self.reviewer,
            ModerationRecord.Decision.REJECTED,
            'Not ready',
        )
        client.logout()
        self.assertEqual(client.get(download_url).status_code, 404)

        client.force_login(self.creator)
        self.assertEqual(client.get(download_url).status_code, 200)

    def test_only_reviewers_moderate_and_each_decision_is_retained(self):
        creation = self.create_creation()
        with self.assertRaises(PermissionDenied):
            moderate_creation(
                creation,
                self.administrator,
                ModerationRecord.Decision.APPROVED,
            )
        with self.assertRaises(PermissionDenied):
            moderate_creation(
                creation,
                self.creator,
                ModerationRecord.Decision.REJECTED,
            )

        first = moderate_creation(
            creation,
            self.reviewer,
            ModerationRecord.Decision.REJECTED,
            'Needs changes',
        )
        update_creation(creation, self.creator, description='Updated after rejection')
        second = moderate_creation(
            creation,
            self.reviewer,
            ModerationRecord.Decision.APPROVED,
            'Updated and approved',
        )
        self.assertEqual(
            list(creation.moderation_records.values_list('decision', flat=True)),
            [ModerationRecord.Decision.REJECTED, ModerationRecord.Decision.APPROVED],
        )
        self.assertEqual(first.comment, 'Needs changes')
        self.assertEqual(second.comment, 'Updated and approved')

    def test_application_apk_is_not_a_dynamic_file_value_and_requires_scan_for_approval(self):
        applications = Category.objects.create(name='Applications', slug='applications')
        creation = self.create_creation(applications)
        apk_field = CategoryField.objects.create(
            category=applications,
            label='APK',
            key='apk',
            field_type=CategoryField.FieldType.FILE,
            allowed_extensions=['apk'],
        )
        with self.assertRaises(ValidationError):
            CreationFieldValue(
                creation=creation,
                category_field=apk_field,
                value='path.apk',
            ).full_clean()

        asset = CreationAsset.objects.create(
            creation=creation,
            asset_type=CreationAsset.AssetType.APPLICATION_APK,
            original_filename='application.apk',
            file_size=10,
            scan_status=CreationAsset.ScanStatus.PENDING,
        )
        with self.assertRaises(ValidationError):
            moderate_creation(
                creation,
                self.reviewer,
                ModerationRecord.Decision.APPROVED,
            )
        self.assertFalse(asset.is_publicly_available)

    def test_private_storage_does_not_generate_public_urls(self):
        with self.assertRaises(ValueError):
            private_asset_storage.url('creations/private.apk')

    def test_clamav_stream_protocol_sends_chunks_and_requires_clean_response(self):
        class FakeSocket:
            def __init__(self):
                self.sent = []
                self.response = b'stream: OK\x00'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def settimeout(self, timeout):
                self.timeout = timeout

            def connect(self, address):
                self.address = address

            def sendall(self, data):
                self.sent.append(data)

            def recv(self, size):
                response, self.response = self.response, b''
                return response

        fake_socket = FakeSocket()
        with patch('creations.clamav.socket.socket', return_value=fake_socket):
            self.assertTrue(ClamAVScanner().scan(BytesIO(b'APK bytes')))
        sent = b''.join(fake_socket.sent)
        self.assertIn(b'zINSTREAM\x00', sent)
        self.assertIn(struct.pack('!I', len(b'APK bytes')) + b'APK bytes', sent)
        self.assertTrue(sent.endswith(struct.pack('!I', 0)))

        fake_socket = FakeSocket()
        fake_socket.response = b'stream: ERROR\x00'
        with patch('creations.clamav.socket.socket', return_value=fake_socket):
            with self.assertRaises(ClamAVError):
                ClamAVScanner().scan(BytesIO(b'APK bytes'))

    @override_settings(CLAMD_HOST='203.0.113.8')
    def test_clamav_tcp_configuration_rejects_non_loopback_hosts(self):
        with self.assertRaises(ClamAVError):
            ClamAVScanner().scan(BytesIO(b'APK bytes'))
