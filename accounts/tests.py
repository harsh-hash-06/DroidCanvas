from io import BytesIO
import os

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from PIL import Image

from .models import MAX_PROFILE_PICTURE_SIZE, RoleRequest, UserProfile
from .permissions import (
    approve_role_request,
    assign_reviewer_role,
    can_create_or_edit,
    can_moderate,
    reject_role_request,
    request_reviewer_access,
    revoke_reviewer_role,
)


class RoleFoundationTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.creator = User.objects.create_user(username='creator', password='test-password')
        self.reviewer = User.objects.create_user(username='reviewer', password='test-password')
        self.administrator = User.objects.create_user(
            username='administrator',
            password='test-password',
        )
        self.administrator.profile.role = UserProfile.Role.ADMINISTRATOR
        self.administrator.profile.save(update_fields=('role',))
        self.reviewer.profile.role = UserProfile.Role.REVIEWER
        self.reviewer.profile.save(update_fields=('role',))

    def test_registration_creates_creator_profile(self):
        self.assertEqual(self.creator.profile.role, UserProfile.Role.CREATOR)
        self.assertTrue(self.creator.profile.is_active)

    def test_only_creators_can_request_reviewer_access(self):
        role_request = request_reviewer_access(self.creator, 'I want to moderate.')
        self.assertEqual(role_request.status, RoleRequest.Status.PENDING)

        with self.assertRaises(PermissionDenied):
            request_reviewer_access(self.reviewer, 'Already a reviewer.')
        with self.assertRaises(PermissionDenied):
            request_reviewer_access(self.administrator, 'I am an administrator.')

    def test_duplicate_pending_requests_are_blocked(self):
        request_reviewer_access(self.creator, 'First request.')
        with self.assertRaises(ValidationError):
            request_reviewer_access(self.creator, 'Duplicate request.')

    def test_administrator_approval_assigns_reviewer_role(self):
        role_request = request_reviewer_access(self.creator, 'Please review.')
        approve_role_request(role_request, self.administrator, 'Approved')

        self.creator.profile.refresh_from_db()
        role_request.refresh_from_db()
        self.assertEqual(self.creator.profile.role, UserProfile.Role.REVIEWER)
        self.assertEqual(role_request.status, RoleRequest.Status.APPROVED)
        self.assertEqual(role_request.decided_by, self.administrator)
        self.assertIsNotNone(role_request.decided_at)

    def test_inactive_requester_cannot_be_approved(self):
        role_request = request_reviewer_access(self.creator, 'Please review.')
        self.creator.is_active = False
        self.creator.save(update_fields=('is_active',))

        with self.assertRaises(ValidationError):
            approve_role_request(role_request, self.administrator)

        role_request.refresh_from_db()
        self.creator.profile.refresh_from_db()
        self.assertEqual(role_request.status, RoleRequest.Status.PENDING)
        self.assertEqual(self.creator.profile.role, UserProfile.Role.CREATOR)

        self.creator.is_active = True
        self.creator.save(update_fields=('is_active',))
        self.creator.profile.is_active = False
        self.creator.profile.save(update_fields=('is_active',))
        with self.assertRaises(ValidationError):
            approve_role_request(role_request, self.administrator)

        role_request.refresh_from_db()
        self.assertEqual(role_request.status, RoleRequest.Status.PENDING)

    def test_requester_whose_role_changed_cannot_be_approved(self):
        role_request = request_reviewer_access(self.creator, 'Please review.')
        self.creator.profile.role = UserProfile.Role.REVIEWER
        self.creator.profile.save(update_fields=('role',))

        with self.assertRaises(ValidationError):
            approve_role_request(role_request, self.administrator)

        role_request.refresh_from_db()
        self.creator.profile.refresh_from_db()
        self.assertEqual(role_request.status, RoleRequest.Status.PENDING)
        self.assertEqual(self.creator.profile.role, UserProfile.Role.REVIEWER)

    def test_rejection_does_not_assign_reviewer_role(self):
        role_request = request_reviewer_access(self.creator, 'Please review.')
        reject_role_request(role_request, self.administrator, 'Not yet')

        self.creator.profile.refresh_from_db()
        role_request.refresh_from_db()
        self.assertEqual(self.creator.profile.role, UserProfile.Role.CREATOR)
        self.assertEqual(role_request.status, RoleRequest.Status.REJECTED)

    def test_only_administrators_can_approve_or_reject_requests(self):
        role_request = request_reviewer_access(self.creator, 'Please review.')
        with self.assertRaises(PermissionDenied):
            approve_role_request(role_request, self.creator)
        with self.assertRaises(PermissionDenied):
            reject_role_request(role_request, self.reviewer)
        role_request.refresh_from_db()
        self.assertEqual(role_request.status, RoleRequest.Status.PENDING)

    def test_only_administrators_can_assign_or_revoke_reviewer_roles(self):
        with self.assertRaises(PermissionDenied):
            assign_reviewer_role(self.creator, self.creator)
        assign_reviewer_role(self.administrator, self.creator)
        self.creator.profile.refresh_from_db()
        self.assertEqual(self.creator.profile.role, UserProfile.Role.REVIEWER)

        with self.assertRaises(PermissionDenied):
            revoke_reviewer_role(self.creator, self.creator)
        revoke_reviewer_role(self.administrator, self.creator)
        self.creator.profile.refresh_from_db()
        self.assertEqual(self.creator.profile.role, UserProfile.Role.CREATOR)

    def test_role_permission_boundaries(self):
        self.assertTrue(can_create_or_edit(self.creator))
        self.assertFalse(can_create_or_edit(self.reviewer))
        self.assertFalse(can_create_or_edit(self.administrator))

        self.assertTrue(can_moderate(self.reviewer))
        self.assertFalse(can_moderate(self.creator))
        self.assertFalse(can_moderate(self.administrator))

    def test_profile_picture_rejects_unsupported_or_mismatched_formats(self):
        image_data = self._image_bytes('PNG')
        for filename in ('avatar.gif', 'avatar.jpg'):
            with self.subTest(filename=filename):
                self.creator.profile.profile_picture = SimpleUploadedFile(
                    filename,
                    image_data,
                    content_type='image/png',
                )
                with self.assertRaises(ValidationError) as error:
                    self.creator.profile.full_clean()
                self.assertIn('profile_picture', error.exception.message_dict)

    def test_profile_picture_rejects_files_over_two_megabytes(self):
        image_data = self._oversized_png()
        self.assertGreater(len(image_data), MAX_PROFILE_PICTURE_SIZE)
        self.creator.profile.profile_picture = SimpleUploadedFile(
            'oversized.png',
            image_data,
            content_type='image/png',
        )

        with self.assertRaises(ValidationError) as error:
            self.creator.profile.full_clean()

        self.assertIn('profile_picture', error.exception.message_dict)

    @staticmethod
    def _image_bytes(image_format):
        image_buffer = BytesIO()
        Image.new('RGB', (1, 1), color='blue').save(image_buffer, format=image_format)
        return image_buffer.getvalue()

    @staticmethod
    def _oversized_png():
        image_buffer = BytesIO()
        image = Image.frombytes('RGB', (1024, 1024), os.urandom(1024 * 1024 * 3))
        image.save(image_buffer, format='PNG', compress_level=0)
        return image_buffer.getvalue()
