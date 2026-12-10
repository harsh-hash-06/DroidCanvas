from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase

from .models import RoleRequest, UserProfile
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
