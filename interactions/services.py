import hashlib
import hmac

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import Count, Q
from django.utils.encoding import force_bytes

from accounts.permissions import is_profile_active
from categories.models import CategoryField
from creations.models import Creation, CreationFieldValue
from creations.validators import validate_dynamic_value

from .models import InteractionEvent, Like


def like_creation(user, creation_id):
    _require_active_user(user)
    with transaction.atomic():
        creation = _get_approved_creation(creation_id, lock=True)
        like, _ = Like.objects.get_or_create(user=user, creation=creation)
    return like


def unlike_creation(user, creation_id):
    _require_active_user(user)
    with transaction.atomic():
        creation = _get_approved_creation(creation_id, lock=True)
        deleted_count, _ = Like.objects.filter(
            user=user,
            creation=creation,
        ).delete()
    return deleted_count > 0


def record_interaction_event(request, creation_id, event_type):
    if event_type not in InteractionEvent.EventType.values:
        raise ValidationError({'event_type': 'Choose a supported interaction event.'})

    with transaction.atomic():
        creation = _get_approved_creation(creation_id, lock=True)
        user = getattr(request, 'user', None)
        if user is not None and getattr(user, 'is_authenticated', False):
            event = InteractionEvent.objects.create(
                creation=creation,
                user=user,
                event_type=event_type,
            )
        else:
            event = InteractionEvent.objects.create(
                creation=creation,
                event_type=event_type,
                session_digest=_anonymous_session_digest(request),
            )
        return event.pk


def resolve_resource_url(creation):
    approved_creation = Creation.objects.filter(
        pk=creation.pk,
        status=Creation.Status.APPROVED,
    ).first()
    if approved_creation is None:
        return None

    category_field = CategoryField.objects.filter(
        category_id=approved_creation.category_id,
        key='resource_url',
        field_type=CategoryField.FieldType.URL,
        is_active=True,
    ).first()
    if category_field is None:
        return None

    try:
        field_value = CreationFieldValue.objects.get(
            creation=approved_creation,
            category_field=category_field,
        )
    except CreationFieldValue.DoesNotExist:
        return None

    try:
        resource_url = validate_dynamic_value(category_field, field_value.value)
        if not resource_url:
            return None
        URLValidator(schemes=('http', 'https'))(resource_url)
    except ValidationError:
        return None
    return resource_url


def get_engagement_statistics(creation_id):
    like_count = Like.objects.filter(creation_id=creation_id).count()
    event_counts = InteractionEvent.objects.filter(
        creation_id=creation_id,
    ).aggregate(
        view_count=Count(
            'pk',
            filter=Q(event_type=InteractionEvent.EventType.VIEW),
        ),
        resource_click_count=Count(
            'pk',
            filter=Q(event_type=InteractionEvent.EventType.RESOURCE_CLICK),
        ),
    )
    return {
        'like_count': like_count,
        'view_count': event_counts['view_count'],
        'resource_click_count': event_counts['resource_click_count'],
    }


def _require_active_user(user):
    if not is_profile_active(user):
        raise PermissionDenied('Only users with active accounts and profiles may like creations.')


def _get_approved_creation(creation_id, lock=False):
    creations = Creation.objects.filter(status=Creation.Status.APPROVED)
    if lock:
        creations = creations.select_for_update()
    return creations.get(pk=creation_id)


def _anonymous_session_digest(request):
    session = getattr(request, 'session', None)
    if session is None:
        raise PermissionDenied('Anonymous event recording requires an active Django session.')

    session_key = session.session_key
    if not session_key:
        session.create()
        session_key = session.session_key
    if not session_key:
        raise RuntimeError('Django did not create a session key for an anonymous request.')

    return hmac.new(
        force_bytes(settings.SECRET_KEY),
        force_bytes(session_key),
        hashlib.sha256,
    ).hexdigest()
