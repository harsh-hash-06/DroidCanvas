import hashlib
import hmac

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.conf import settings
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from accounts.models import UserProfile
from categories.models import Category, CategoryField
from creations.models import Creation, CreationFieldValue

from .models import InteractionEvent, Like
from .services import (
    get_engagement_statistics,
    like_creation,
    record_interaction_event,
    resolve_resource_url,
    unlike_creation,
)


class InteractionModelTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username='interaction-user',
            password='test-password',
        )
        self.other_user = user_model.objects.create_user(
            username='other-interaction-user',
            password='test-password',
        )
        self.category = Category.objects.create(
            name='Interaction samples',
            slug='interaction-samples',
        )
        self.creation = Creation.objects.create(
            creator=self.user,
            category=self.category,
            title='First creation',
        )
        self.other_creation = Creation.objects.create(
            creator=self.user,
            category=self.category,
            title='Second creation',
        )

    def test_like_creation(self):
        like = Like.objects.create(user=self.user, creation=self.creation)

        self.assertEqual(like.user, self.user)
        self.assertEqual(like.creation, self.creation)
        self.assertIsNotNone(like.created_at)

    def test_duplicate_user_creation_like_is_prevented_by_database(self):
        Like.objects.create(user=self.user, creation=self.creation)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Like.objects.create(user=self.user, creation=self.creation)

    def test_different_users_can_like_the_same_creation(self):
        Like.objects.create(user=self.user, creation=self.creation)
        Like.objects.create(user=self.other_user, creation=self.creation)

        self.assertEqual(self.creation.likes.count(), 2)

    def test_user_can_like_different_creations(self):
        Like.objects.create(user=self.user, creation=self.creation)
        Like.objects.create(user=self.user, creation=self.other_creation)

        self.assertEqual(self.user.creation_likes.count(), 2)

    def test_like_is_deleted_when_its_user_is_deleted(self):
        Like.objects.create(user=self.other_user, creation=self.creation)

        self.other_user.delete()

        self.assertFalse(Like.objects.filter(creation=self.creation).exists())

    def test_interaction_event_supports_both_event_types(self):
        events = [
            InteractionEvent.objects.create(creation=self.creation, event_type=event_type)
            for event_type in InteractionEvent.EventType.values
        ]

        self.assertEqual(
            [event.event_type for event in events],
            ['view', 'resource_click'],
        )

    def test_interaction_event_supports_authenticated_and_anonymous_records(self):
        authenticated_event = InteractionEvent.objects.create(
            creation=self.creation,
            user=self.user,
            event_type=InteractionEvent.EventType.VIEW,
        )
        anonymous_event = InteractionEvent.objects.create(
            creation=self.creation,
            event_type=InteractionEvent.EventType.RESOURCE_CLICK,
            session_digest='a' * 64,
        )

        self.assertEqual(authenticated_event.user, self.user)
        self.assertIsNone(authenticated_event.session_digest)
        self.assertIsNone(anonymous_event.user)
        self.assertEqual(anonymous_event.session_digest, 'a' * 64)

    def test_deleting_user_preserves_event_with_null_user(self):
        event = InteractionEvent.objects.create(
            creation=self.creation,
            user=self.other_user,
            event_type=InteractionEvent.EventType.VIEW,
        )

        self.other_user.delete()
        event.refresh_from_db()

        self.assertIsNone(event.user_id)
        self.assertTrue(Creation.objects.filter(pk=self.creation.pk).exists())

    def test_deleting_creation_removes_associated_likes_and_events(self):
        like = Like.objects.create(user=self.other_user, creation=self.creation)
        event = InteractionEvent.objects.create(
            creation=self.creation,
            user=self.other_user,
            event_type=InteractionEvent.EventType.VIEW,
        )

        self.creation.delete()

        self.assertFalse(Like.objects.filter(pk=like.pk).exists())
        self.assertFalse(InteractionEvent.objects.filter(pk=event.pk).exists())


class InteractionServiceTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.creator = user_model.objects.create_user(
            username='service-creator',
            password='test-password',
        )
        self.reviewer = user_model.objects.create_user(
            username='service-reviewer',
            password='test-password',
        )
        self.reviewer.profile.role = UserProfile.Role.REVIEWER
        self.reviewer.profile.save(update_fields=('role',))
        self.administrator = user_model.objects.create_user(
            username='service-administrator',
            password='test-password',
        )
        self.administrator.profile.role = UserProfile.Role.ADMINISTRATOR
        self.administrator.profile.save(update_fields=('role',))
        self.category = Category.objects.create(
            name='Service samples',
            slug='service-samples',
        )
        self.approved_creation = Creation.objects.create(
            creator=self.creator,
            category=self.category,
            title='Approved creation',
            status=Creation.Status.APPROVED,
        )
        self.pending_creation = Creation.objects.create(
            creator=self.creator,
            category=self.category,
            title='Pending creation',
        )
        self.rejected_creation = Creation.objects.create(
            creator=self.creator,
            category=self.category,
            title='Rejected creation',
            status=Creation.Status.REJECTED,
        )

    def test_all_active_roles_can_like_approved_creations(self):
        for user in (self.creator, self.reviewer, self.administrator):
            with self.subTest(role=user.profile.role):
                like = like_creation(user, self.approved_creation.pk)
                self.assertEqual(like.user, user)
                self.assertEqual(like.creation, self.approved_creation)

        self.assertEqual(self.approved_creation.likes.count(), 3)

    def test_duplicate_like_attempts_return_the_existing_like(self):
        first_like = like_creation(self.creator, self.approved_creation.pk)
        second_like = like_creation(self.creator, self.approved_creation.pk)

        self.assertEqual(first_like.pk, second_like.pk)
        self.assertEqual(self.approved_creation.likes.count(), 1)

    def test_unlike_removes_only_the_requesting_users_like(self):
        like_creation(self.creator, self.approved_creation.pk)
        other_like = like_creation(self.reviewer, self.approved_creation.pk)

        self.assertTrue(unlike_creation(self.creator, self.approved_creation.pk))
        self.assertFalse(unlike_creation(self.creator, self.approved_creation.pk))
        self.assertEqual(
            list(self.approved_creation.likes.values_list('pk', flat=True)),
            [other_like.pk],
        )

    def test_anonymous_users_cannot_like(self):
        with self.assertRaises(PermissionDenied):
            like_creation(AnonymousUser(), self.approved_creation.pk)

    def test_inactive_accounts_and_profiles_cannot_like(self):
        inactive_account = get_user_model().objects.create_user(
            username='inactive-account',
            password='test-password',
            is_active=False,
        )
        inactive_profile = get_user_model().objects.create_user(
            username='inactive-profile',
            password='test-password',
        )
        inactive_profile.profile.is_active = False
        inactive_profile.profile.save(update_fields=('is_active',))

        for user in (inactive_account, inactive_profile):
            with self.subTest(username=user.username):
                with self.assertRaises(PermissionDenied):
                    like_creation(user, self.approved_creation.pk)

    def test_pending_and_rejected_creations_cannot_be_liked_or_tracked(self):
        request = self.authenticated_request(self.creator)
        for creation in (self.pending_creation, self.rejected_creation):
            with self.subTest(status=creation.status):
                with self.assertRaises(Creation.DoesNotExist):
                    like_creation(self.creator, creation.pk)
                with self.assertRaises(Creation.DoesNotExist):
                    record_interaction_event(
                        request,
                        creation.pk,
                        InteractionEvent.EventType.VIEW,
                    )

        self.assertFalse(Like.objects.exists())
        self.assertFalse(InteractionEvent.objects.exists())

    def test_missing_creation_cannot_be_liked_or_tracked(self):
        missing_id = self.approved_creation.pk + 100

        with self.assertRaises(Creation.DoesNotExist):
            like_creation(self.creator, missing_id)
        with self.assertRaises(Creation.DoesNotExist):
            record_interaction_event(
                self.authenticated_request(self.creator),
                missing_id,
                InteractionEvent.EventType.VIEW,
            )

    def test_authenticated_event_is_recorded_against_request_user(self):
        request = self.authenticated_request(self.reviewer)
        event_id = record_interaction_event(
            request,
            self.approved_creation.pk,
            InteractionEvent.EventType.VIEW,
        )
        event = InteractionEvent.objects.get(pk=event_id)

        self.assertEqual(event.user, self.reviewer)
        self.assertIsNone(event.session_digest)

    def test_every_event_is_recorded_without_deduplication(self):
        request = self.authenticated_request(self.creator)

        first_event_id = record_interaction_event(
            request,
            self.approved_creation.pk,
            InteractionEvent.EventType.VIEW,
        )
        second_event_id = record_interaction_event(
            request,
            self.approved_creation.pk,
            InteractionEvent.EventType.VIEW,
        )

        self.assertNotEqual(first_event_id, second_event_id)
        self.assertEqual(
            InteractionEvent.objects.filter(
                creation=self.approved_creation,
                event_type=InteractionEvent.EventType.VIEW,
            ).count(),
            2,
        )

    def test_anonymous_event_stores_only_keyed_session_digest(self):
        request = self.anonymous_request()
        request.session.create()
        raw_session_key = request.session.session_key

        event_id = record_interaction_event(
            request,
            self.approved_creation.pk,
            InteractionEvent.EventType.RESOURCE_CLICK,
        )
        expected_digest = hmac.new(
            settings.SECRET_KEY.encode('utf-8'),
            raw_session_key.encode('utf-8'),
            hashlib.sha256,
        ).hexdigest()
        event = InteractionEvent.objects.get(pk=event_id)

        self.assertIsNone(event.user)
        self.assertEqual(event.session_digest, expected_digest)
        self.assertEqual(event_id, event.pk)
        self.assertNotEqual(event.session_digest, raw_session_key)
        self.assertFalse(
            InteractionEvent.objects.filter(session_digest=raw_session_key).exists()
        )

    def test_anonymous_event_creates_missing_session_key(self):
        request = self.anonymous_request()
        self.assertIsNone(request.session.session_key)

        event_id = record_interaction_event(
            request,
            self.approved_creation.pk,
            InteractionEvent.EventType.VIEW,
        )
        event = InteractionEvent.objects.get(pk=event_id)

        self.assertIsNotNone(request.session.session_key)
        self.assertIsNotNone(event.session_digest)
        self.assertNotEqual(event.session_digest, request.session.session_key)

    def test_anonymous_event_requires_django_session_middleware(self):
        request = RequestFactory().get('/')
        request.user = AnonymousUser()

        with self.assertRaises(PermissionDenied):
            record_interaction_event(
                request,
                self.approved_creation.pk,
                InteractionEvent.EventType.VIEW,
            )

    def test_invalid_event_type_is_rejected(self):
        with self.assertRaises(ValidationError):
            record_interaction_event(
                self.authenticated_request(self.creator),
                self.approved_creation.pk,
                'download',
            )

    def test_resource_url_returns_none_when_field_is_missing(self):
        self.assertIsNone(resolve_resource_url(self.approved_creation))

    def test_resource_url_returns_none_for_inactive_or_wrong_type_field(self):
        inactive_field = CategoryField.objects.create(
            category=self.category,
            label='Resource URL',
            key='resource_url',
            field_type=CategoryField.FieldType.URL,
            is_active=False,
        )
        CreationFieldValue.objects.create(
            creation=self.approved_creation,
            category_field=inactive_field,
            value='https://example.com/resource',
        )
        self.assertIsNone(resolve_resource_url(self.approved_creation))

        inactive_field.is_active = True
        inactive_field.field_type = CategoryField.FieldType.TEXT
        inactive_field.save(update_fields=('is_active', 'field_type'))
        self.assertIsNone(resolve_resource_url(self.approved_creation))

    def test_resource_url_returns_none_for_empty_or_invalid_saved_value(self):
        category_field = CategoryField.objects.create(
            category=self.category,
            label='Resource URL',
            key='resource_url',
            field_type=CategoryField.FieldType.URL,
        )
        field_value = CreationFieldValue.objects.create(
            creation=self.approved_creation,
            category_field=category_field,
            value='',
        )
        self.assertIsNone(resolve_resource_url(self.approved_creation))

        invalid_urls = (
            'javascript:alert(1)',
            'data:text/html,hi',
            'file:///etc/passwd',
            'ftp://example.com/resource',
            'ftps://example.com/resource',
            'custom://example.com/resource',
        )
        for invalid_url in invalid_urls:
            with self.subTest(url=invalid_url):
                field_value.value = invalid_url
                field_value.save(update_fields=('value',))
                self.assertIsNone(resolve_resource_url(self.approved_creation))

    def test_resource_url_uses_valid_saved_dynamic_value(self):
        category_field = CategoryField.objects.create(
            category=self.category,
            label='Resource URL',
            key='resource_url',
            field_type=CategoryField.FieldType.URL,
        )
        expected_url = 'https://example.com/resource'
        CreationFieldValue.objects.create(
            creation=self.approved_creation,
            category_field=category_field,
            value=expected_url,
        )

        self.assertEqual(resolve_resource_url(self.approved_creation), expected_url)

    def test_resource_url_is_not_resolved_for_unapproved_creation(self):
        category_field = CategoryField.objects.create(
            category=self.category,
            label='Resource URL',
            key='resource_url',
            field_type=CategoryField.FieldType.URL,
        )
        CreationFieldValue.objects.create(
            creation=self.pending_creation,
            category_field=category_field,
            value='https://example.com/resource',
        )

        self.assertIsNone(resolve_resource_url(self.pending_creation))

    def test_engagement_statistics_use_separate_accurate_aggregates(self):
        Like.objects.create(user=self.creator, creation=self.approved_creation)
        Like.objects.create(user=self.reviewer, creation=self.approved_creation)
        Like.objects.create(user=self.creator, creation=self.pending_creation)
        for event_type in (
            InteractionEvent.EventType.VIEW,
            InteractionEvent.EventType.VIEW,
            InteractionEvent.EventType.VIEW,
            InteractionEvent.EventType.RESOURCE_CLICK,
            InteractionEvent.EventType.RESOURCE_CLICK,
        ):
            InteractionEvent.objects.create(
                creation=self.approved_creation,
                event_type=event_type,
            )
        InteractionEvent.objects.create(
            creation=self.pending_creation,
            event_type=InteractionEvent.EventType.VIEW,
        )

        with self.assertNumQueries(2):
            stats = get_engagement_statistics(self.approved_creation.pk)

        self.assertEqual(
            stats,
            {
                'like_count': 2,
                'view_count': 3,
                'resource_click_count': 2,
            },
        )

    @staticmethod
    def authenticated_request(user):
        request = RequestFactory().get('/')
        request.user = user
        return request

    @staticmethod
    def anonymous_request():
        request = RequestFactory().get('/')
        SessionMiddleware(lambda current_request: None).process_request(request)
        request.user = AnonymousUser()
        return request


class InteractionViewTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.creator = user_model.objects.create_user(
            username='view-creator',
            password='test-password',
        )
        self.category = Category.objects.create(
            name='View samples',
            slug='view-samples',
        )
        self.approved_creation = Creation.objects.create(
            creator=self.creator,
            category=self.category,
            title='Public creation',
            description='Public details',
            status=Creation.Status.APPROVED,
        )
        self.pending_creation = Creation.objects.create(
            creator=self.creator,
            category=self.category,
            title='Pending creation',
        )
        self.rejected_creation = Creation.objects.create(
            creator=self.creator,
            category=self.category,
            title='Rejected creation',
            status=Creation.Status.REJECTED,
        )
        self.detail_url = reverse(
            'interactions:creation-detail',
            kwargs={'creation_id': self.approved_creation.pk},
        )
        self.like_url = reverse(
            'interactions:like',
            kwargs={'creation_id': self.approved_creation.pk},
        )
        self.unlike_url = reverse(
            'interactions:unlike',
            kwargs={'creation_id': self.approved_creation.pk},
        )
        self.resource_click_url = reverse(
            'interactions:resource-click',
            kwargs={'creation_id': self.approved_creation.pk},
        )

    def test_approved_creation_detail_is_public_and_records_anonymous_view(self):
        response = self.client.get(self.detail_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Public creation')
        self.assertContains(response, 'Public details')
        self.assertContains(response, 'to like this creation.')
        self.assertContains(response, 'creations/site.css')
        self.assertEqual(response.context['statistics']['view_count'], 1)
        event = InteractionEvent.objects.get(
            creation=self.approved_creation,
            event_type=InteractionEvent.EventType.VIEW,
        )
        self.assertIsNone(event.user)
        self.assertIsNotNone(event.session_digest)

    def test_authenticated_detail_access_records_view_for_authenticated_user(self):
        self.client.force_login(self.creator)

        response = self.client.get(self.detail_url)

        self.assertEqual(response.status_code, 200)
        event = InteractionEvent.objects.get(
            creation=self.approved_creation,
            event_type=InteractionEvent.EventType.VIEW,
        )
        self.assertEqual(event.user, self.creator)
        self.assertIsNone(event.session_digest)

    def test_authenticated_user_who_liked_creation_sees_unlike_control(self):
        Like.objects.create(
            user=self.creator,
            creation=self.approved_creation,
        )
        self.client.force_login(self.creator)

        response = self.client.get(self.detail_url)

        self.assertContains(response, f'action="{self.unlike_url}"')
        self.assertContains(response, 'aria-label="Unlike Public creation"')
        self.assertNotContains(response, 'aria-label="Like Public creation"')

    def test_authenticated_user_who_has_not_liked_creation_sees_like_control(self):
        self.client.force_login(self.creator)

        response = self.client.get(self.detail_url)

        self.assertContains(response, f'action="{self.like_url}"')
        self.assertContains(response, 'aria-label="Like Public creation"')
        self.assertNotContains(response, 'aria-label="Unlike Public creation"')

    def test_valid_resource_url_renders_post_form_with_csrf_token(self):
        self.add_resource_url('https://trusted.example/resource')

        response = self.client.get(self.detail_url)

        self.assertContains(
            response,
            f'<form method="post" action="{self.resource_click_url}">',
        )
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertContains(response, 'Open external resource')
        self.assertNotContains(response, 'https://trusted.example/resource')

    def test_creation_detail_displays_metadata_and_engagement_counts(self):
        user_model = get_user_model()
        other_user = user_model.objects.create_user(
            username='another-view-visitor',
            password='test-password',
        )
        Like.objects.create(user=self.creator, creation=self.approved_creation)
        Like.objects.create(user=other_user, creation=self.approved_creation)
        InteractionEvent.objects.create(
            creation=self.approved_creation,
            event_type=InteractionEvent.EventType.VIEW,
        )
        InteractionEvent.objects.create(
            creation=self.approved_creation,
            event_type=InteractionEvent.EventType.VIEW,
        )
        InteractionEvent.objects.create(
            creation=self.approved_creation,
            event_type=InteractionEvent.EventType.RESOURCE_CLICK,
        )

        response = self.client.get(self.detail_url)

        expected_date = date_format(
            timezone.localtime(self.approved_creation.created_at),
            'F j, Y',
        )
        self.assertContains(response, 'View samples')
        self.assertContains(response, expected_date)
        self.assertContains(response, '<dt>Likes</dt>')
        self.assertContains(response, '<dd>2</dd>')
        self.assertContains(response, '<dt>Views</dt>')
        self.assertContains(response, '<dd>3</dd>')
        self.assertContains(response, '<dt>Resource clicks</dt>')
        self.assertContains(response, '<dd>1</dd>')

    def test_pending_and_rejected_creation_details_return_404_without_views(self):
        for creation in (self.pending_creation, self.rejected_creation):
            with self.subTest(status=creation.status):
                url = reverse(
                    'interactions:creation-detail',
                    kwargs={'creation_id': creation.pk},
                )
                self.assertEqual(self.client.get(url).status_code, 404)

        self.assertFalse(InteractionEvent.objects.exists())

    def test_like_and_unlike_post_actions_redirect_and_change_only_own_like(self):
        self.client.force_login(self.creator)
        response = self.client.post(self.like_url)

        self.assertRedirects(response, self.detail_url)
        self.assertTrue(
            Like.objects.filter(
                user=self.creator,
                creation=self.approved_creation,
            ).exists()
        )

        response = self.client.post(self.unlike_url)

        self.assertRedirects(response, self.detail_url)
        self.assertFalse(
            Like.objects.filter(
                user=self.creator,
                creation=self.approved_creation,
            ).exists()
        )

    def test_anonymous_like_requires_login(self):
        response = self.client.post(self.like_url)

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('accounts:login'), response.url)
        self.assertFalse(Like.objects.exists())

    def test_get_requests_do_not_mutate_likes(self):
        self.client.force_login(self.creator)

        self.assertEqual(self.client.get(self.like_url).status_code, 405)
        self.assertEqual(self.client.get(self.unlike_url).status_code, 405)
        self.assertFalse(Like.objects.exists())

    def test_anonymous_unlike_requires_login_and_preserves_existing_like(self):
        Like.objects.create(
            user=self.creator,
            creation=self.approved_creation,
        )

        response = self.client.post(self.unlike_url)

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('accounts:login'), response.url)
        self.assertTrue(
            Like.objects.filter(
                user=self.creator,
                creation=self.approved_creation,
            ).exists()
        )

    def test_unlike_requires_csrf_token_and_preserves_existing_like(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.creator)
        like = Like.objects.create(
            user=self.creator,
            creation=self.approved_creation,
        )

        response = client.post(self.unlike_url)

        self.assertEqual(response.status_code, 403)
        self.assertTrue(Like.objects.filter(pk=like.pk).exists())

    def test_inactive_accounts_and_profiles_cannot_like_through_views(self):
        user_model = get_user_model()
        inactive_account = user_model.objects.create_user(
            username='view-inactive-account',
            password='test-password',
            is_active=False,
        )
        inactive_profile = user_model.objects.create_user(
            username='view-inactive-profile',
            password='test-password',
        )
        inactive_profile.profile.is_active = False
        inactive_profile.profile.save(update_fields=('is_active',))

        for user in (inactive_account, inactive_profile):
            with self.subTest(username=user.username):
                self.client.force_login(user)
                response = self.client.post(self.like_url)
                expected_status = 403 if user.is_active else 302
                self.assertEqual(response.status_code, expected_status)

        self.assertFalse(Like.objects.exists())

    def test_unavailable_creation_like_returns_404(self):
        for creation in (self.pending_creation, self.rejected_creation):
            with self.subTest(status=creation.status):
                url = reverse('interactions:like', kwargs={'creation_id': creation.pk})
                self.client.force_login(self.creator)
                self.assertEqual(self.client.post(url).status_code, 404)

        self.assertFalse(Like.objects.exists())

    def test_resource_click_records_event_and_redirects_to_saved_url(self):
        self.add_resource_url('https://trusted.example/download')

        response = self.client.post(self.resource_click_url)

        self.assertRedirects(
            response,
            'https://trusted.example/download',
            fetch_redirect_response=False,
        )
        self.assertEqual(
            InteractionEvent.objects.filter(
                creation=self.approved_creation,
                event_type=InteractionEvent.EventType.RESOURCE_CLICK,
            ).count(),
            1,
        )

    def test_resource_click_rejects_get_and_put_without_recording_event(self):
        for method in ('get', 'put'):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.resource_click_url)

                self.assertEqual(response.status_code, 405)
                self.assertFalse(
                    InteractionEvent.objects.filter(
                        creation=self.approved_creation,
                        event_type=InteractionEvent.EventType.RESOURCE_CLICK,
                    ).exists()
                )

    def test_missing_resource_url_redirects_to_detail_without_click_event(self):
        response = self.client.post(
            self.resource_click_url,
            {'url': 'https://attacker.example'},
            follow=True,
        )

        self.assertRedirects(response, self.detail_url)
        self.assertContains(response, 'no valid external resource link')
        self.assertNotContains(response, 'Open external resource')
        self.assertFalse(
            InteractionEvent.objects.filter(
                creation=self.approved_creation,
                event_type=InteractionEvent.EventType.RESOURCE_CLICK,
            ).exists()
        )

    def test_resource_url_edge_cases_do_not_record_or_redirect_to_browser_url(self):
        browser_url = 'https://attacker.example/redirect'
        category_field = None
        field_value = None

        cases = ('missing', 'empty', 'inactive', 'invalid')
        for case in cases:
            with self.subTest(case=case):
                if case == 'empty':
                    category_field = CategoryField.objects.create(
                        category=self.category,
                        label='Resource URL',
                        key='resource_url',
                        field_type=CategoryField.FieldType.URL,
                    )
                    field_value = CreationFieldValue.objects.create(
                        creation=self.approved_creation,
                        category_field=category_field,
                        value='',
                    )
                elif case == 'inactive':
                    category_field.is_active = False
                    category_field.save(update_fields=('is_active',))
                    field_value.value = 'https://trusted.example/resource'
                    field_value.save(update_fields=('value',))
                elif case == 'invalid':
                    category_field.is_active = True
                    category_field.save(update_fields=('is_active',))
                    field_value.value = 'ftp://untrusted.example/file'
                    field_value.save(update_fields=('value',))

                response = self.client.post(
                    self.resource_click_url,
                    {'url': browser_url, 'next': browser_url},
                )

                self.assertEqual(response.status_code, 302)
                self.assertEqual(response['Location'], self.detail_url)
                self.assertNotEqual(response['Location'], browser_url)
                self.assertFalse(
                    InteractionEvent.objects.filter(
                        creation=self.approved_creation,
                        event_type=InteractionEvent.EventType.RESOURCE_CLICK,
                    ).exists()
                )

    def test_invalid_resource_url_redirects_to_detail_without_click_event(self):
        self.add_resource_url('ftp://untrusted.example/file')

        response = self.client.post(
            self.resource_click_url,
            {'url': 'https://attacker.example'},
            follow=True,
        )

        self.assertRedirects(response, self.detail_url)
        self.assertFalse(
            InteractionEvent.objects.filter(
                creation=self.approved_creation,
                event_type=InteractionEvent.EventType.RESOURCE_CLICK,
            ).exists()
        )

    def test_browser_supplied_redirect_destination_is_ignored(self):
        saved_url = 'https://trusted.example/resource'
        self.add_resource_url(saved_url)

        response = self.client.post(
            self.resource_click_url,
            {'url': 'https://attacker.example', 'next': 'https://attacker.example'},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], saved_url)
        self.assertTrue(
            InteractionEvent.objects.filter(
                creation=self.approved_creation,
                event_type=InteractionEvent.EventType.RESOURCE_CLICK,
            ).exists()
        )

    def test_csrf_protects_like_and_resource_click_posts(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.creator)
        self.add_resource_url('https://trusted.example/resource')

        like_response = client.post(self.like_url)
        click_response = client.post(self.resource_click_url)

        self.assertEqual(like_response.status_code, 403)
        self.assertEqual(click_response.status_code, 403)
        self.assertFalse(Like.objects.exists())
        self.assertFalse(
            InteractionEvent.objects.filter(
                event_type=InteractionEvent.EventType.RESOURCE_CLICK,
            ).exists()
        )

    def test_creation_description_and_dynamic_values_are_html_escaped(self):
        self.approved_creation.description = '<script>alert(1)</script>'
        self.approved_creation.save(update_fields=('description',))
        category_field = CategoryField.objects.create(
            category=self.category,
            label='User-provided detail',
            key='user_detail',
            field_type=CategoryField.FieldType.TEXT,
        )
        CreationFieldValue.objects.create(
            creation=self.approved_creation,
            category_field=category_field,
            value='<img src=x onerror=alert(1)>',
        )

        response = self.client.get(self.detail_url)
        rendered = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', rendered)
        self.assertIn('&lt;img src=x onerror=alert(1)&gt;', rendered)
        self.assertNotIn('<script>alert(1)</script>', rendered)
        self.assertNotIn('<img src=x onerror=alert(1)>', rendered)

    def add_resource_url(self, value):
        category_field = CategoryField.objects.create(
            category=self.category,
            label='Resource URL',
            key='resource_url',
            field_type=CategoryField.FieldType.URL,
        )
        CreationFieldValue.objects.create(
            creation=self.approved_creation,
            category_field=category_field,
            value=value,
        )
