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
from django.template.loader import render_to_string
from django.test import (
    Client,
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from django.urls import get_resolver, resolve, reverse
from PIL import Image

from accounts.models import UserProfile
from categories.display_order import CATEGORY_DISPLAY_ORDER
from categories.models import Category, CategoryField

from .clamav import ClamAVError, ClamAVScanner
from .forms import DynamicCreationForm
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


class CreationTestCase(TransactionTestCase):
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
        private_asset_storage.__dict__.pop('base_location', None)
        private_asset_storage.__dict__.pop('location', None)
        self.addCleanup(self._restore_storage)

    def _restore_storage(self):
        private_asset_storage._location = self.old_storage_location
        private_asset_storage.__dict__.pop('base_location', None)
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
        owner_response = client.get(download_url)
        self.assertEqual(owner_response.status_code, 200)
        owner_response.close()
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
        response.close()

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
        reviewer_response = client.get(download_url)
        self.assertEqual(reviewer_response.status_code, 200)
        reviewer_response.close()
        moderate_creation(
            creation,
            self.reviewer,
            ModerationRecord.Decision.REJECTED,
            'Not ready',
        )
        client.logout()
        self.assertEqual(client.get(download_url).status_code, 404)

        client.force_login(self.creator)
        owner_response = client.get(download_url)
        self.assertEqual(owner_response.status_code, 200)
        owner_response.close()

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


class CreatorSubmissionViewTests(TransactionTestCase):
    def setUp(self):
        self.storage_directory = tempfile.TemporaryDirectory()
        self.old_storage_location = private_asset_storage._location
        private_asset_storage._location = self.storage_directory.name
        private_asset_storage.__dict__.pop('base_location', None)
        private_asset_storage.__dict__.pop('location', None)
        self.addCleanup(self._restore_storage)

        user_model = get_user_model()
        self.creator = user_model.objects.create_user(
            username='workflow-creator',
            password='test-password',
        )
        self.reviewer = user_model.objects.create_user(
            username='workflow-reviewer',
            password='test-password',
        )
        self.reviewer.profile.role = UserProfile.Role.REVIEWER
        self.reviewer.profile.save(update_fields=('role',))
        self.administrator = user_model.objects.create_user(
            username='workflow-admin',
            password='test-password',
        )
        self.administrator.profile.role = UserProfile.Role.ADMINISTRATOR
        self.administrator.profile.save(update_fields=('role',))
        self.category = Category.objects.create(
            name='Workflow samples',
            slug='workflow-samples',
        )

    def _restore_storage(self):
        private_asset_storage._location = self.old_storage_location
        private_asset_storage.__dict__.pop('base_location', None)
        private_asset_storage.__dict__.pop('location', None)
        self.storage_directory.cleanup()

    def _stored_file_count(self):
        return sum(
            len(files)
            for _, _, files in os.walk(self.storage_directory.name)
        )

    def test_dynamic_form_supports_existing_non_file_field_types(self):
        field_types = (
            CategoryField.FieldType.TEXT,
            CategoryField.FieldType.TEXTAREA,
            CategoryField.FieldType.INTEGER,
            CategoryField.FieldType.DECIMAL,
            CategoryField.FieldType.BOOLEAN,
            CategoryField.FieldType.SELECT,
            CategoryField.FieldType.MULTI_SELECT,
            CategoryField.FieldType.URL,
        )
        for index, field_type in enumerate(field_types):
            CategoryField.objects.create(
                category=self.category,
                label=f'Field {index}',
                key=f'field_{index}',
                field_type=field_type,
                choices=['First', 'Second'] if field_type in (
                    CategoryField.FieldType.SELECT,
                    CategoryField.FieldType.MULTI_SELECT,
                ) else [],
            )

        form = DynamicCreationForm(category=self.category)

        self.assertEqual(len(form.fields), 3 + len(field_types))
        self.assertIn('First', [choice[0] for choice in form.fields['field_5'].choices])
        self.assertEqual(
            form.fields['field_6'].widget.allow_multiple_selected,
            True,
        )

    def test_submission_saves_normalized_dynamic_values_as_pending(self):
        fields = (
            ('Text', 'text', CategoryField.FieldType.TEXT, True, []),
            ('Notes', 'notes', CategoryField.FieldType.TEXTAREA, False, []),
            ('Count', 'count', CategoryField.FieldType.INTEGER, True, []),
            ('Scale', 'scale', CategoryField.FieldType.DECIMAL, True, []),
            ('Enabled', 'enabled', CategoryField.FieldType.BOOLEAN, False, []),
            ('Style', 'style', CategoryField.FieldType.SELECT, True, ['Flat', 'Line']),
            ('Targets', 'targets', CategoryField.FieldType.MULTI_SELECT, False, ['A', 'B']),
            ('Website', 'website', CategoryField.FieldType.URL, False, []),
        )
        for label, key, field_type, required, choices in fields:
            CategoryField.objects.create(
                category=self.category,
                label=label,
                key=key,
                field_type=field_type,
                is_required=required,
                choices=choices,
            )

        self.client.force_login(self.creator)
        response = self.client.post(
            reverse(
                'creations:create',
                kwargs={'category_slug': self.category.slug},
            ),
            {
                'title': 'Workflow creation',
                'description': 'A test submission',
                'text': 'A value',
                'notes': 'Additional notes',
                'count': '7',
                'scale': '12.50',
                'enabled': 'False',
                'style': 'Flat',
                'targets': ['A', 'B'],
                'website': 'https://example.com',
            },
        )

        self.assertRedirects(response, reverse('creations:dashboard'))
        creation = Creation.objects.get(title='Workflow creation')
        self.assertEqual(creation.status, Creation.Status.PENDING)
        values = {
            item.category_field.key: item.value
            for item in creation.field_values.select_related('category_field')
        }
        self.assertEqual(values['text'], 'A value')
        self.assertEqual(values['count'], 7)
        self.assertEqual(values['scale'], '12.50')
        self.assertFalse(values['enabled'])
        self.assertEqual(values['style'], 'Flat')
        self.assertEqual(values['targets'], ['A', 'B'])

    def test_required_dynamic_values_are_validated_before_creation(self):
        CategoryField.objects.create(
            category=self.category,
            label='Required style',
            key='required_style',
            field_type=CategoryField.FieldType.SELECT,
            is_required=True,
            choices=['Flat', 'Line'],
        )
        self.client.force_login(self.creator)

        response = self.client.post(
            reverse(
                'creations:create',
                kwargs={'category_slug': self.category.slug},
            ),
            {'title': 'Incomplete'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Creation.objects.exists())
        self.assertContains(response, 'This field is required.')

    def test_required_boolean_requires_explicit_value_and_accepts_false(self):
        CategoryField.objects.create(
            category=self.category,
            label='Enabled',
            key='enabled',
            field_type=CategoryField.FieldType.BOOLEAN,
            is_required=True,
        )
        self.client.force_login(self.creator)
        url = reverse(
            'creations:create',
            kwargs={'category_slug': self.category.slug},
        )

        missing_response = self.client.post(url, {'title': 'Missing boolean'})
        self.assertEqual(missing_response.status_code, 200)
        self.assertFalse(Creation.objects.exists())
        self.assertContains(missing_response, 'This field is required.')

        response = self.client.post(
            url,
            {'title': 'Explicit false', 'enabled': 'False'},
        )

        self.assertRedirects(response, reverse('creations:dashboard'))
        value = Creation.objects.get(title='Explicit false').field_values.get()
        self.assertIs(value.value, False)

    def test_optional_boolean_can_be_omitted_or_explicitly_false(self):
        CategoryField.objects.create(
            category=self.category,
            label='Optional flag',
            key='optional_flag',
            field_type=CategoryField.FieldType.BOOLEAN,
            is_required=False,
        )
        self.client.force_login(self.creator)
        url = reverse(
            'creations:create',
            kwargs={'category_slug': self.category.slug},
        )

        omitted_response = self.client.post(url, {'title': 'Omitted'})
        self.assertRedirects(omitted_response, reverse('creations:dashboard'))
        omitted_creation = Creation.objects.get(title='Omitted')
        self.assertFalse(omitted_creation.field_values.exists())

        false_response = self.client.post(
            url,
            {'title': 'False answer', 'optional_flag': 'False'},
        )
        self.assertRedirects(false_response, reverse('creations:dashboard'))
        false_value = Creation.objects.get(
            title='False answer',
        ).field_values.get()
        self.assertIs(false_value.value, False)

    def test_category_selection_excludes_inactive_categories(self):
        inactive = Category.objects.create(
            name='Inactive category',
            slug='inactive-category',
            is_active=False,
        )
        self.client.force_login(self.creator)

        response = self.client.get(reverse('creations:select-category'))

        self.assertContains(response, self.category.name)
        self.assertNotContains(response, inactive.name)
        response = self.client.post(
            reverse('creations:select-category'),
            {'category': inactive.pk},
        )
        self.assertEqual(response.status_code, 200)

    def test_dashboard_is_creator_only_and_lists_only_owned_creations(self):
        own_creation = Creation.objects.create(
            creator=self.creator,
            category=self.category,
            title='Own creation',
        )
        other_creator = get_user_model().objects.create_user(
            username='another-creator',
            password='test-password',
        )
        Creation.objects.create(
            creator=other_creator,
            category=self.category,
            title='Other creation',
        )
        self.client.force_login(self.creator)

        response = self.client.get(reverse('creations:dashboard'))

        self.assertContains(response, own_creation.title)
        self.assertNotContains(response, 'Other creation')

        for user in (self.reviewer, self.administrator):
            self.client.force_login(user)
            self.assertEqual(
                self.client.get(reverse('creations:dashboard')).status_code,
                403,
            )

    @staticmethod
    def image_upload(name='preview.png'):
        content = BytesIO()
        Image.new('RGB', (2, 2), color='blue').save(content, format='PNG')
        return SimpleUploadedFile(name, content.getvalue())

    @staticmethod
    def zip_upload(name='download.zip'):
        content = BytesIO()
        with zipfile.ZipFile(content, 'w') as archive:
            archive.writestr('readme.txt', 'test')
        return SimpleUploadedFile(name, content.getvalue())

    @staticmethod
    def apk_upload(name='application.apk'):
        content = BytesIO()
        with zipfile.ZipFile(content, 'w') as archive:
            archive.writestr('AndroidManifest.xml', b'<manifest/>')
            archive.writestr('classes.dex', b'dex\n035\x00')
        return SimpleUploadedFile(name, content.getvalue())

    def test_submission_accepts_category_attachment_and_multiple_previews(self):
        file_field = CategoryField.objects.create(
            category=self.category,
            label='Download',
            key='download',
            field_type=CategoryField.FieldType.FILE,
            is_required=True,
            allowed_extensions=['zip'],
            max_file_size=1024,
        )
        self.client.force_login(self.creator)

        response = self.client.post(
            reverse(
                'creations:create',
                kwargs={'category_slug': self.category.slug},
            ),
            {
                'title': 'Assets included',
                f'upload_{file_field.key}': self.zip_upload(),
                'preview_images': [
                    self.image_upload('first.png'),
                    self.image_upload('second.png'),
                ],
            },
        )

        self.assertRedirects(response, reverse('creations:dashboard'))
        creation = Creation.objects.get(title='Assets included')
        self.assertEqual(
            creation.assets.filter(
                asset_type=CreationAsset.AssetType.CATEGORY_ATTACHMENT,
                category_field=file_field,
            ).count(),
            1,
        )
        self.assertEqual(
            creation.assets.filter(
                asset_type=CreationAsset.AssetType.PREVIEW_IMAGE,
            ).count(),
            2,
        )

    def test_invalid_category_attachment_is_rejected_before_creation(self):
        CategoryField.objects.create(
            category=self.category,
            label='Download',
            key='download',
            field_type=CategoryField.FieldType.FILE,
            is_required=True,
            allowed_extensions=['zip'],
        )
        self.client.force_login(self.creator)

        response = self.client.post(
            reverse(
                'creations:create',
                kwargs={'category_slug': self.category.slug},
            ),
            {
                'title': 'Invalid asset',
                'upload_download': SimpleUploadedFile('payload.txt', b'not a zip'),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Creation.objects.exists())
        self.assertContains(response, 'file extension is not allowed')

    def test_later_upload_failure_rolls_back_creation_and_cleans_new_files(self):
        for order, label, key in (
            (0, 'First attachment', 'first_attachment'),
            (1, 'Second attachment', 'second_attachment'),
        ):
            CategoryField.objects.create(
                category=self.category,
                label=label,
                key=key,
                field_type=CategoryField.FieldType.FILE,
                is_required=True,
                allowed_extensions=['zip'],
                display_order=order,
            )
        self.client.force_login(self.creator)
        original_add = add_creation_asset
        call_count = 0

        def fail_second_upload(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise OSError('simulated storage failure')
            return original_add(**kwargs)

        with self.assertLogs('creations.views', level='ERROR'):
            with patch(
                'creations.views.add_creation_asset',
                side_effect=fail_second_upload,
            ):
                response = self.client.post(
                    reverse(
                        'creations:create',
                        kwargs={'category_slug': self.category.slug},
                    ),
                    {
                        'title': 'Partial upload',
                        'upload_first_attachment': self.zip_upload('first.zip'),
                        'upload_second_attachment': self.zip_upload('second.zip'),
                    },
                )

        self.assertEqual(response.status_code, 503)
        self.assertContains(
            response,
            'submission could not be saved',
            status_code=503,
        )
        self.assertFalse(Creation.objects.exists())
        self.assertEqual(self._stored_file_count(), 0)

    def test_validation_failure_after_upload_rolls_back_and_cleans_new_file(self):
        CategoryField.objects.create(
            category=self.category,
            label='Download',
            key='download',
            field_type=CategoryField.FieldType.FILE,
            is_required=True,
            allowed_extensions=['zip'],
        )
        self.client.force_login(self.creator)

        with patch(
            'creations.views.validate_creation_for_submission',
            side_effect=ValidationError({'download': 'Simulated validation failure.'}),
        ):
            response = self.client.post(
                reverse(
                    'creations:create',
                    kwargs={'category_slug': self.category.slug},
                ),
                {
                    'title': 'Invalid after persistence',
                    'upload_download': self.zip_upload(),
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Creation.objects.exists())
        self.assertEqual(self._stored_file_count(), 0)
        self.assertContains(response, 'Simulated validation failure.')

    def test_edit_upload_failure_does_not_delete_existing_asset(self):
        first_field = CategoryField.objects.create(
            category=self.category,
            label='Existing attachment',
            key='existing_attachment',
            field_type=CategoryField.FieldType.FILE,
            is_required=True,
            allowed_extensions=['zip'],
            display_order=0,
        )
        next_field = CategoryField.objects.create(
            category=self.category,
            label='New attachment',
            key='new_attachment',
            field_type=CategoryField.FieldType.FILE,
            is_required=True,
            allowed_extensions=['zip'],
            display_order=1,
        )
        creation = Creation.objects.create(
            creator=self.creator,
            category=self.category,
            title='Existing creation',
            status=Creation.Status.APPROVED,
        )
        existing_asset = add_creation_asset(
            creation,
            self.creator,
            self.zip_upload('existing.zip'),
            CreationAsset.AssetType.CATEGORY_ATTACHMENT,
            category_field=first_field,
        )
        creation.status = Creation.Status.APPROVED
        creation.save(update_fields=('status',))
        existing_path = existing_asset.file.path
        self.client.force_login(self.creator)

        with self.assertLogs('creations.views', level='ERROR'):
            with patch(
                'creations.views.add_creation_asset',
                side_effect=OSError('simulated storage failure'),
            ):
                response = self.client.post(
                    reverse('creations:edit', kwargs={'creation_id': creation.pk}),
                    {
                        'title': 'Changed title',
                        f'upload_{next_field.key}': self.zip_upload('new.zip'),
                    },
                )

        self.assertEqual(response.status_code, 503)
        creation.refresh_from_db()
        existing_asset.refresh_from_db()
        self.assertEqual(creation.title, 'Existing creation')
        self.assertEqual(creation.status, Creation.Status.APPROVED)
        self.assertTrue(os.path.exists(existing_path))
        self.assertEqual(creation.assets.count(), 1)
        self.assertEqual(self._stored_file_count(), 1)

    def test_applications_apk_uses_dedicated_asset_type_and_scanner(self):
        applications = Category.objects.create(
            name='Applications',
            slug='applications',
        )
        self.client.force_login(self.creator)
        parsed_apk = SimpleNamespace(
            get_android_manifest_xml=lambda: object(),
            get_package=lambda: 'com.example.workflow',
            get_androidversion_name=lambda: '1.0',
            get_androidversion_code=lambda: '1',
        )

        with patch('creations.validators._parse_apk_file', return_value=parsed_apk):
            with patch('creations.services.ClamAVScanner') as scanner_class:
                scanner_class.return_value.scan.return_value = True
                response = self.client.post(
                    reverse(
                        'creations:create',
                        kwargs={'category_slug': applications.slug},
                    ),
                    {
                        'title': 'APK upload',
                        'application_apks': self.apk_upload(),
                    },
                )

        self.assertRedirects(response, reverse('creations:dashboard'))
        creation = Creation.objects.get(title='APK upload')
        apk = creation.assets.get()
        self.assertEqual(apk.asset_type, CreationAsset.AssetType.APPLICATION_APK)
        self.assertEqual(apk.scan_status, CreationAsset.ScanStatus.CLEAN)
        self.assertFalse(creation.field_values.exists())

    def test_scanner_failure_retains_the_existing_private_quarantine(self):
        applications = Category.objects.create(
            name='Applications',
            slug='applications',
        )
        self.client.force_login(self.creator)
        parsed_apk = SimpleNamespace(
            get_android_manifest_xml=lambda: object(),
            get_package=lambda: 'com.example.quarantined',
            get_androidversion_name=lambda: '1.0',
            get_androidversion_code=lambda: '1',
        )

        with patch('creations.validators._parse_apk_file', return_value=parsed_apk):
            with patch('creations.services.ClamAVScanner') as scanner_class:
                scanner_class.return_value.scan.side_effect = ClamAVError('unavailable')
                with self.assertLogs('creations.services', level='ERROR'):
                    response = self.client.post(
                        reverse(
                            'creations:create',
                            kwargs={'category_slug': applications.slug},
                        ),
                        {
                            'title': 'Quarantined APK',
                            'application_apks': self.apk_upload(),
                        },
                    )

        creation = Creation.objects.get(title='Quarantined APK')
        asset = creation.assets.get()
        self.assertRedirects(
            response,
            reverse('creations:edit', kwargs={'creation_id': creation.pk}),
        )
        self.assertEqual(asset.scan_status, CreationAsset.ScanStatus.ERROR)
        self.assertTrue(os.path.exists(asset.file.path))
        self.assertFalse(asset.is_publicly_available)

    def test_edit_preserves_category_resubmits_and_is_owner_only(self):
        category_field = CategoryField.objects.create(
            category=self.category,
            label='Setting',
            key='setting',
            field_type=CategoryField.FieldType.TEXT,
        )
        creation = Creation.objects.create(
            creator=self.creator,
            category=self.category,
            title='Approved creation',
            status=Creation.Status.APPROVED,
        )
        CreationFieldValue.objects.create(
            creation=creation,
            category_field=category_field,
            value='old',
        )
        self.client.force_login(self.creator)

        response = self.client.post(
            reverse('creations:edit', kwargs={'creation_id': creation.pk}),
            {
                'title': 'Updated creation',
                'description': 'Edited',
                'setting': 'new',
            },
        )

        self.assertRedirects(response, reverse('creations:dashboard'))
        creation.refresh_from_db()
        self.assertEqual(creation.category, self.category)
        self.assertEqual(creation.title, 'Updated creation')
        self.assertEqual(creation.status, Creation.Status.PENDING)
        self.assertEqual(
            creation.field_values.get(category_field=category_field).value,
            'new',
        )

        other_creator = get_user_model().objects.create_user(
            username='edit-other-owner',
            password='test-password',
        )
        self.client.force_login(other_creator)
        self.assertEqual(
            self.client.get(
                reverse('creations:edit', kwargs={'creation_id': creation.pk})
            ).status_code,
            404,
        )

    def test_reviewer_queue_shows_pending_items_and_records_approval(self):
        creation = Creation.objects.create(
            creator=self.creator,
            category=self.category,
            title='Pending review',
            description='Review details',
        )
        field = CategoryField.objects.create(
            category=self.category,
            label='Setting',
            key='setting',
        )
        CreationFieldValue.objects.create(
            creation=creation,
            category_field=field,
            value='review value',
        )
        asset = add_creation_asset(
            creation,
            self.creator,
            self.image_upload(),
            CreationAsset.AssetType.PREVIEW_IMAGE,
        )
        self.client.force_login(self.reviewer)

        queue = self.client.get(reverse('creations:review-queue'))
        self.assertContains(queue, creation.title)
        detail = self.client.get(
            reverse('creations:review-detail', kwargs={'creation_id': creation.pk})
        )
        self.assertContains(detail, 'Review details')
        self.assertContains(detail, 'review value')
        self.assertContains(
            detail,
            reverse('creations:asset-download', kwargs={'asset_id': asset.pk}),
        )
        asset_response = self.client.get(
            reverse('creations:asset-download', kwargs={'asset_id': asset.pk})
        )
        self.assertEqual(asset_response.status_code, 200)
        asset_response.close()

        response = self.client.post(
            reverse('creations:review-detail', kwargs={'creation_id': creation.pk}),
            {'decision': ModerationRecord.Decision.APPROVED, 'comment': 'Looks good'},
        )

        self.assertRedirects(response, reverse('creations:review-queue'))
        creation.refresh_from_db()
        self.assertEqual(creation.status, Creation.Status.APPROVED)
        record = creation.moderation_records.get()
        self.assertEqual(record.reviewer, self.reviewer)
        self.assertEqual(record.comment, 'Looks good')
        self.assertFalse(
            self.client.get(reverse('creations:review-queue')).context['creations']
        )

    def test_reviewer_can_reject_with_comment(self):
        creation = Creation.objects.create(
            creator=self.creator,
            category=self.category,
            title='Needs work',
        )
        self.client.force_login(self.reviewer)

        response = self.client.post(
            reverse('creations:review-detail', kwargs={'creation_id': creation.pk}),
            {'decision': ModerationRecord.Decision.REJECTED, 'comment': 'Please revise'},
        )

        self.assertRedirects(response, reverse('creations:review-queue'))
        creation.refresh_from_db()
        self.assertEqual(creation.status, Creation.Status.REJECTED)
        self.assertEqual(
            creation.moderation_records.get().comment,
            'Please revise',
        )

    def test_creator_and_administrator_cannot_access_reviewer_views(self):
        creation = Creation.objects.create(
            creator=self.creator,
            category=self.category,
            title='Private review',
        )
        queue_url = reverse('creations:review-queue')
        detail_url = reverse(
            'creations:review-detail',
            kwargs={'creation_id': creation.pk},
        )

        for user in (self.creator, self.administrator):
            self.client.force_login(user)
            self.assertEqual(self.client.get(queue_url).status_code, 403)
            self.assertEqual(
                self.client.post(
                    detail_url,
                    {'decision': ModerationRecord.Decision.APPROVED},
                ).status_code,
                403,
            )

    def test_approval_validation_errors_keep_creation_pending(self):
        CategoryField.objects.create(
            category=self.category,
            label='Required value',
            key='required_value',
            is_required=True,
        )
        creation = Creation.objects.create(
            creator=self.creator,
            category=self.category,
            title='Incomplete pending',
        )
        self.client.force_login(self.reviewer)

        response = self.client.post(
            reverse('creations:review-detail', kwargs={'creation_id': creation.pk}),
            {'decision': ModerationRecord.Decision.APPROVED},
        )

        self.assertEqual(response.status_code, 200)
        creation.refresh_from_db()
        self.assertEqual(creation.status, Creation.Status.PENDING)
        self.assertFalse(creation.moderation_records.exists())


class PublicHomepageTests(TestCase):
    CATEGORY_NAMES = {
        'applications': 'Applications',
        'wallpapers': 'Wallpapers',
        'icon-packs': 'Icon Packs',
        'camera-presets': 'Camera Presets',
        'fonts': 'Fonts',
        'ringtones': 'Ringtones',
        'notification-sounds': 'Notification Sounds',
    }

    def setUp(self):
        user_model = get_user_model()
        self.creator = user_model.objects.create_user(
            username='homepage-creator',
            password='test-password',
            first_name='Aster',
            last_name='Maker',
        )
        self.creator.profile.display_name = 'Aster Maker'
        self.creator.profile.save(update_fields=('display_name',))
        self.categories = {
            slug: Category.objects.create(
                name=self.CATEGORY_NAMES[slug],
                slug=slug,
            )
            for slug in reversed(CATEGORY_DISPLAY_ORDER)
        }

    @staticmethod
    def _section_html(response, slug):
        html = response.content.decode()
        marker = f'class="category-section category-section--{slug}"'
        start = html.index(marker)
        next_section = html.find(
            'class="category-section category-section--',
            start + len(marker),
        )
        return html[start:next_section if next_section != -1 else None]

    def test_anonymous_root_renders_public_homepage_and_category_components(self):
        response = self.client.get('/')

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'creations/home.html')
        self.assertEqual(
            [section['category'].slug for section in response.context['category_sections']],
            list(CATEGORY_DISPLAY_ORDER),
        )
        self.assertEqual(
            response.content.count(b'class="category-section category-section--'),
            len(CATEGORY_DISPLAY_ORDER),
        )
        self.assertEqual(response.content.count(b'class="button button-primary"'), 1)
        self.assertContains(response, 'Discover ideas made for Android.')
        self.assertContains(response, 'Join the gallery')
        self.assertContains(response, 'href="/creations/new/"')
        self.assertContains(response, 'href="/static/creations/site.css"')
        self.assertContains(response, 'src="/static/creations/site.js"')
        self.assertContains(response, 'homepage-visual-phone__screen')

    def test_empty_categories_use_compact_icon_states(self):
        response = self.client.get('/')

        self.assertEqual(
            response.content.count(b'No creations are available yet.'),
            len(CATEGORY_DISPLAY_ORDER),
        )
        self.assertEqual(
            response.content.count(b'class="category-section__empty-icon"'),
            len(CATEGORY_DISPLAY_ORDER),
        )

    def test_homepage_footer_links_to_real_category_sections_and_account_routes(self):
        response = self.client.get('/')
        html = response.content.decode()

        self.assertContains(response, 'DroidCanvas')
        self.assertContains(
            response,
            'A welcoming gallery for Android creativity, made for creators and curious minds.',
        )
        self.assertContains(response, 'Explore')
        self.assertContains(response, 'Get involved')
        self.assertContains(response, '&copy; 404 Builders')
        self.assertContains(response, f'href="{reverse("creations:select-category")}"')
        self.assertContains(response, f'href="{reverse("accounts:login")}"')
        self.assertNotContains(response, 'About')

        for slug in CATEGORY_DISPLAY_ORDER:
            category_anchor = f'#category-section-{slug}-heading'
            self.assertIn(f'href="{category_anchor}"', html)
            self.assertIn(f'id="category-section-{slug}-heading"', html)

    def test_homepage_applies_category_order_and_excludes_inactive_categories(self):
        inactive_category = self.categories['wallpapers']
        inactive_category.is_active = False
        inactive_category.save(update_fields=('is_active',))

        response = self.client.get('/')
        expected_slugs = [
            slug for slug in CATEGORY_DISPLAY_ORDER
            if slug != inactive_category.slug
        ]
        category_positions = [
            response.content.index(
                f'class="category-section category-section--{slug}"'.encode()
            )
            for slug in expected_slugs
        ]

        self.assertEqual(category_positions, sorted(category_positions))
        self.assertNotContains(response, 'category-section--wallpapers')
        self.assertEqual(len(response.context['category_sections']), 6)

    def test_homepage_shows_only_approved_creations_in_their_active_categories(self):
        applications = self.categories['applications']
        wallpapers = self.categories['wallpapers']
        inactive = Category.objects.create(
            name='Inactive category',
            slug='inactive-category',
            is_active=False,
        )
        approved = Creation.objects.create(
            creator=self.creator,
            category=applications,
            title='Approved app',
            status=Creation.Status.APPROVED,
        )
        Creation.objects.create(
            creator=self.creator,
            category=applications,
            title='Pending app',
            status=Creation.Status.PENDING,
        )
        Creation.objects.create(
            creator=self.creator,
            category=wallpapers,
            title='Rejected wallpaper',
            status=Creation.Status.REJECTED,
        )
        Creation.objects.create(
            creator=self.creator,
            category=inactive,
            title='Hidden category creation',
            status=Creation.Status.APPROVED,
        )
        approved.likes.create(user=self.creator)

        response = self.client.get('/')
        applications_section = self._section_html(response, 'applications')
        wallpapers_section = self._section_html(response, 'wallpapers')

        self.assertIn('Approved app', applications_section)
        self.assertNotIn('Pending app', response.content.decode())
        self.assertNotIn('Rejected wallpaper', response.content.decode())
        self.assertNotIn('Hidden category creation', response.content.decode())
        self.assertNotIn('category-section--inactive-category', response.content.decode())
        self.assertIn('No creations are available yet.', wallpapers_section)
        self.assertIn('class="creation-card creation-card--item"', applications_section)
        self.assertIn('aria-label="Approved app preview unavailable"', applications_section)
        self.assertIn('creation-card__avatar--initials', applications_section)
        self.assertIn('AM', applications_section)
        self.assertIn('By Aster Maker', applications_section)
        self.assertIn('1 like', applications_section)

    def test_join_action_redirects_anonymous_visitors_to_login_and_returns_to_category_selection(self):
        category_selection_url = reverse('creations:select-category')
        response = self.client.get(category_selection_url)

        self.assertRedirects(
            response,
            f'{reverse("accounts:login")}?next={category_selection_url}',
            fetch_redirect_response=False,
        )
        login_response = self.client.post(
            reverse('accounts:login'),
            {
                'username': self.creator.username,
                'password': 'test-password',
                'next': category_selection_url,
            },
        )
        self.assertRedirects(
            login_response,
            category_selection_url,
            fetch_redirect_response=False,
        )


class LoginAndNavigationTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.creator = user_model.objects.create_user(
            username='login-creator',
            password='test-password',
        )
        self.reviewer = user_model.objects.create_user(
            username='login-reviewer',
            password='test-password',
        )
        self.reviewer.profile.role = UserProfile.Role.REVIEWER
        self.reviewer.profile.save(update_fields=('role',))
        self.administrator = user_model.objects.create_user(
            username='login-admin',
            password='test-password',
        )
        self.administrator.profile.role = UserProfile.Role.ADMINISTRATOR
        self.administrator.profile.save(update_fields=('role',))

    def test_login_redirects_creator_and_reviewer_to_their_workflows(self):
        response = self.client.post(
            reverse('accounts:login'),
            {'username': self.creator.username, 'password': 'test-password'},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.redirect_chain,
            [
                (reverse('creations:home'), 302),
                (reverse('creations:dashboard'), 302),
            ],
        )
        self.assertContains(response, 'My creations')

        self.client.logout()
        response = self.client.post(
            reverse('accounts:login'),
            {'username': self.reviewer.username, 'password': 'test-password'},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.redirect_chain,
            [
                (reverse('creations:home'), 302),
                (reverse('creations:review-queue'), 302),
            ],
        )
        self.assertContains(response, 'Review queue')

    def test_admin_landing_has_no_moderation_navigation(self):
        response = self.client.post(
            reverse('accounts:login'),
            {
                'username': self.administrator.username,
                'password': 'test-password',
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'does not currently have access')
        self.assertNotContains(response, 'Review queue')

    def test_anonymous_creator_page_redirects_to_login_and_logout_uses_post(self):
        response = self.client.get(reverse('creations:dashboard'))
        self.assertRedirects(
            response,
            f"{reverse('accounts:login')}?next={reverse('creations:dashboard')}",
            fetch_redirect_response=False,
        )

        self.client.force_login(self.creator)
        self.assertEqual(
            self.client.post(reverse('accounts:logout')).status_code,
            302,
        )
        self.assertRedirects(
            self.client.get(reverse('creations:dashboard')),
            f"{reverse('accounts:login')}?next={reverse('creations:dashboard')}",
            fetch_redirect_response=False,
        )

    def test_anonymous_join_workflow_redirects_to_login_with_next_destination(self):
        response = self.client.get(reverse('creations:select-category'))

        self.assertRedirects(
            response,
            f"{reverse('accounts:login')}?next={reverse('creations:select-category')}",
            fetch_redirect_response=False,
        )

    def test_named_creation_routes_resolve_from_one_urlconf_mount(self):
        expected_routes = {
            'creations:home': ('/', 'home'),
            'creations:dashboard': ('/creations/', 'dashboard'),
            'creations:select-category': ('/creations/new/', 'select-category'),
            'creations:create': (
                '/creations/new/applications/',
                'create',
            ),
            'creations:edit': ('/creations/42/edit/', 'edit'),
            'creations:review-queue': ('/review/', 'review-queue'),
            'creations:review-detail': ('/review/42/', 'review-detail'),
            'creations:asset-download': ('/assets/42/download/', 'asset-download'),
        }
        route_kwargs = {
            'creations:create': {'category_slug': 'applications'},
            'creations:edit': {'creation_id': 42},
            'creations:review-detail': {'creation_id': 42},
            'creations:asset-download': {'asset_id': 42},
        }

        creations_mount_count = sum(
            getattr(pattern, 'namespace', None) == 'creations'
            for pattern in get_resolver().url_patterns
        )
        self.assertEqual(creations_mount_count, 1)
        for name, (path, url_name) in expected_routes.items():
            resolved_path = reverse(name, kwargs=route_kwargs.get(name))
            self.assertEqual(resolved_path, path)
            self.assertEqual(resolve(path).url_name, url_name)

class FoundationComponentTests(SimpleTestCase):
    @staticmethod
    def _card(title, username, first_name='', last_name='', profile_picture_url='', **overrides):
        creator = SimpleNamespace(
            get_username=username,
            get_full_name=' '.join((first_name, last_name)).strip(),
            first_name=first_name,
            last_name=last_name,
            profile=SimpleNamespace(
                display_name='',
                profile_picture=(
                    SimpleNamespace(url=profile_picture_url)
                    if profile_picture_url
                    else ''
                ),
            ),
        )
        values = {
            'creation_url': '',
            'preview_asset': None,
            'preview_url': '',
            'preview_alt': '',
            'creator_avatar_url': '',
            'creator_url': '',
            'creator_first_name': '',
            'creator_last_name': '',
            'creator_name': '',
            'category_metadata': '',
            'engagement_summary': '',
        }
        values.update(overrides)
        return SimpleNamespace(
            creation=SimpleNamespace(title=title, creator=creator),
            **values,
        )

    def test_creation_card_renders_preview_creator_metadata_and_engagement(self):
        card = self._card(
            'Lumen Player',
            'feneks',
            first_name='Fenek',
            last_name='Ecs',
            profile_picture_url='/media/profile_pictures/feneks.png',
            creation_url='/creations/42/',
            creator_url='/creators/feneks/',
            preview_asset=SimpleNamespace(
                pk=42,
                asset_type=CreationAsset.AssetType.PREVIEW_IMAGE,
            ),
            preview_alt='Music player preview',
            creator_name='Feneks',
            category_metadata='Media & Music',
            engagement_summary='18 likes',
        )
        rendered = render_to_string(
            'creations/components/creation_card.html',
            {'card': card},
        )

        self.assertIn('src="/assets/42/download/"', rendered)
        self.assertIn('alt="Music player preview"', rendered)
        self.assertIn('aria-label="Lumen Player preview unavailable"', rendered)
        self.assertRegex(
            rendered,
            r'aria-label="Lumen Player preview unavailable"\s+hidden',
        )
        self.assertIn('href="/creations/42/"', rendered)
        self.assertIn('src="/media/profile_pictures/feneks.png"', rendered)
        creator_link_start = rendered.index(
            '<a class="creation-card__creator-link" href="/creators/feneks/">'
        )
        creator_link_end = rendered.index('</a>', creator_link_start)
        creator_link = rendered[creator_link_start:creator_link_end]
        self.assertIn('src="/media/profile_pictures/feneks.png"', creator_link)
        self.assertIn('By Feneks', creator_link)
        self.assertIn('Lumen Player', rendered)
        self.assertIn('By Feneks', rendered)
        self.assertIn('Media &amp; Music', rendered)
        self.assertIn('18 likes', rendered)

    def test_creation_card_uses_first_and_last_name_initials_without_profile_picture(self):
        card = self._card(
            'Forest Habit',
            'mira',
            first_name='Mira',
            last_name='Fen',
        )
        rendered = render_to_string(
            'creations/components/creation_card.html',
            {'card': card},
        )

        self.assertIn('creation-card__avatar--initials', rendered)
        self.assertIn('MF', rendered)
        self.assertIn('By Mira Fen', rendered)
        self.assertNotIn('<a class="creation-card__creator-link"', rendered)

    def test_creation_card_uses_an_accessible_neutral_placeholder_without_a_preview(self):
        card = self._card(
            'QuickNote',
            'sam',
            first_name='Sam',
            last_name='Rivera',
        )
        rendered = render_to_string(
            'creations/components/creation_card.html',
            {'card': card},
        )

        self.assertIn('class="creation-card__placeholder"', rendered)
        self.assertIn('aria-label="QuickNote preview unavailable"', rendered)
        self.assertIn('creation-card__placeholder-icon', rendered)
        self.assertNotIn('<img', rendered)

    def test_base_loads_the_preview_image_fallback_script(self):
        rendered = render_to_string(
            'creations/base.html',
            {
                'user': SimpleNamespace(is_authenticated=False),
                'messages': [],
            },
        )

        self.assertIn('src="/static/creations/site.js"', rendered)

    def test_creation_card_links_initials_avatar_and_creator_name_when_url_is_available(self):
        card = self._card(
            'Forest Habit',
            'mira',
            first_name='Mira',
            last_name='Fen',
            creator_url='/creators/mira/',
        )
        rendered = render_to_string(
            'creations/components/creation_card.html',
            {'card': card},
        )

        creator_link_start = rendered.index(
            '<a class="creation-card__creator-link" href="/creators/mira/">'
        )
        creator_link_end = rendered.index('</a>', creator_link_start)
        creator_link = rendered[creator_link_start:creator_link_end]
        self.assertIn('creation-card__avatar--initials', creator_link)
        self.assertIn('MF', creator_link)
        self.assertIn('By Mira Fen', creator_link)

    def test_creation_card_autoescapes_user_supplied_text(self):
        card = self._card(
            '<script>alert(1)</script>',
            'creator',
            creator_name='<img src=x onerror=alert(1)>',
        )
        rendered = render_to_string(
            'creations/components/creation_card.html',
            {'card': card},
        )

        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', rendered)
        self.assertIn('&lt;img src=x onerror=alert(1)&gt;', rendered)
        self.assertNotIn('<script>alert(1)</script>', rendered)
        self.assertNotIn('<img src=x onerror=alert(1)>', rendered)

    def test_category_section_renders_creation_collection_without_repeated_actions(self):
        first_card = self._card(
            'Lumen Player',
            'feneks',
            first_name='Fenek',
            last_name='Ecs',
            creation_url='/creations/1/',
            preview_url='/assets/1/preview/',
            preview_alt='Lumen Player preview',
            creator_name='Feneks',
            creator_avatar_url='/media/profile_pictures/feneks.png',
            category_metadata='Media & Music',
            engagement_summary='18 likes',
        )
        second_card = self._card(
            'Forest Habit',
            'mira',
            first_name='Mira',
            last_name='Fen',
            creation_url='/creations/2/',
            preview_url='/assets/2/preview/',
            preview_alt='Forest Habit preview',
            creator_name='Mira Fen',
            category_metadata='Productivity',
            engagement_summary='7 likes',
        )
        rendered = render_to_string(
            'creations/components/category_section.html',
            {
                'category': SimpleNamespace(
                    slug='applications',
                    name='Applications',
                    description='Discover useful Android applications.',
                ),
                'creation_cards': [first_card, second_card],
            },
        )

        self.assertIn('category-section--applications', rendered)
        self.assertIn('data-lucide="app-window"', rendered)
        self.assertIn('Discover useful Android applications.', rendered)
        self.assertNotIn('category-section__actions', rendered)
        self.assertNotIn('Join the gallery', rendered)
        self.assertNotIn('See all', rendered)
        self.assertIn('Lumen Player', rendered)
        self.assertIn('Forest Habit', rendered)
        self.assertIn('src="/media/profile_pictures/feneks.png"', rendered)
        self.assertIn('MF', rendered)
        self.assertEqual(rendered.count('class="creation-card creation-card--item"'), 2)

    def test_empty_category_section_has_a_subtle_creation_icon_and_message(self):
        rendered = render_to_string(
            'creations/components/category_section.html',
            {
                'category': SimpleNamespace(
                    slug='applications',
                    name='Applications',
                    description='',
                ),
                'creation_cards': [],
            },
        )

        self.assertIn('class="category-section__empty-icon"', rendered)
        self.assertIn('No creations are available yet.', rendered)
        self.assertNotIn('category-section__actions', rendered)

    def test_category_section_uses_a_lucide_icon_for_each_category(self):
        category_icons = (
            ('applications', 'app-window'),
            ('wallpapers', 'image'),
            ('icon-packs', 'shapes'),
            ('camera-presets', 'camera'),
            ('fonts', 'type'),
            ('ringtones', 'music'),
            ('notification-sounds', 'bell'),
        )

        for slug, icon_name in category_icons:
            with self.subTest(category=slug):
                rendered = render_to_string(
                    'creations/components/category_section.html',
                    {
                        'category': SimpleNamespace(
                            slug=slug,
                            name=slug.replace('-', ' ').title(),
                            description='',
                        ),
                        'creation_cards': [],
                    },
                )

                self.assertIn(f'data-lucide="{icon_name}"', rendered)
                self.assertIn('viewBox="0 0 24 24"', rendered)
                self.assertIn('class="category-section__lucide"', rendered)
                self.assertIn(
                    '<span class="category-section__icon" aria-hidden="true">',
                    rendered,
                )
