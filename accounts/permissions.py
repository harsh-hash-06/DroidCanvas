from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from .models import UserProfile


def get_profile(user):
    if not getattr(user, 'is_authenticated', False):
        raise PermissionDenied('Authentication is required.')
    try:
        return user.profile
    except UserProfile.DoesNotExist as exc:
        raise PermissionDenied('A user profile is required.') from exc


def is_profile_active(user):
    profile = get_profile(user)
    return bool(user.is_active and profile.is_active)


def is_creator(user):
    return is_profile_active(user) and get_profile(user).role == UserProfile.Role.CREATOR


def is_reviewer(user):
    return is_profile_active(user) and get_profile(user).role == UserProfile.Role.REVIEWER


def is_administrator(user):
    return is_profile_active(user) and get_profile(user).role == UserProfile.Role.ADMINISTRATOR


def can_request_reviewer(user):
    if not is_profile_active(user):
        return False
    return get_profile(user).role == UserProfile.Role.CREATOR


def can_create_or_edit(user):
    return is_creator(user)


def can_moderate(user):
    return is_reviewer(user)


def can_manage_reviewer_roles(user):
    return is_administrator(user)


def request_reviewer_access(user, reason):
    profile = get_profile(user)
    if not is_profile_active(user):
        raise PermissionDenied('Inactive users cannot request reviewer access.')
    if profile.role != UserProfile.Role.CREATOR:
        raise PermissionDenied('Only creators can request reviewer access.')
    if not reason or not reason.strip():
        raise ValidationError({'reason': 'A reason is required.'})

    from .models import RoleRequest

    with transaction.atomic():
        if RoleRequest.objects.filter(
            user=user,
            status=RoleRequest.Status.PENDING,
        ).exists():
            raise ValidationError({'status': 'A pending role request already exists.'})
        return RoleRequest.objects.create(user=user, reason=reason.strip())


def approve_role_request(role_request, administrator, decision_comment=''):
    if not is_administrator(administrator):
        raise PermissionDenied('Only administrators can approve role requests.')
    if role_request.status != role_request.Status.PENDING:
        raise ValidationError({'status': 'Only pending role requests can be approved.'})

    with transaction.atomic():
        role_request = type(role_request).objects.select_for_update().get(pk=role_request.pk)
        if role_request.status != role_request.Status.PENDING:
            raise ValidationError({'status': 'Only pending role requests can be approved.'})

        requester = get_user_model().objects.select_for_update().get(pk=role_request.user_id)
        profile = UserProfile.objects.select_for_update().get(user_id=requester.pk)
        if not requester.is_active or not profile.is_active:
            raise ValidationError({'user': 'Only active users can be approved as reviewers.'})
        if profile.role != UserProfile.Role.CREATOR:
            raise ValidationError({'user': 'Only creators can be approved as reviewers.'})

        role_request.status = role_request.Status.APPROVED
        role_request.decided_by = administrator
        role_request.decided_at = timezone.now()
        role_request.decision_comment = decision_comment
        role_request.full_clean()
        role_request.save(update_fields=('status', 'decided_by', 'decided_at', 'decision_comment'))

        profile.role = UserProfile.Role.REVIEWER
        profile.save(update_fields=('role',))
    return role_request


def reject_role_request(role_request, administrator, decision_comment=''):
    if not is_administrator(administrator):
        raise PermissionDenied('Only administrators can reject role requests.')
    if role_request.status != role_request.Status.PENDING:
        raise ValidationError({'status': 'Only pending role requests can be rejected.'})

    with transaction.atomic():
        role_request = type(role_request).objects.select_for_update().get(pk=role_request.pk)
        if role_request.status != role_request.Status.PENDING:
            raise ValidationError({'status': 'Only pending role requests can be rejected.'})
        role_request.status = role_request.Status.REJECTED
        role_request.decided_by = administrator
        role_request.decided_at = timezone.now()
        role_request.decision_comment = decision_comment
        role_request.full_clean()
        role_request.save(update_fields=('status', 'decided_by', 'decided_at', 'decision_comment'))
    return role_request


def assign_reviewer_role(administrator, user):
    if not is_administrator(administrator):
        raise PermissionDenied('Only administrators can assign reviewer roles.')
    profile = get_profile(user)
    if not is_profile_active(user):
        raise ValidationError({'user': 'Only active users can be assigned the reviewer role.'})
    if profile.role == UserProfile.Role.ADMINISTRATOR:
        raise ValidationError({'role': 'An administrator cannot be changed to reviewer.'})
    profile.role = UserProfile.Role.REVIEWER
    profile.save(update_fields=('role',))
    return profile


def revoke_reviewer_role(administrator, user):
    if not is_administrator(administrator):
        raise PermissionDenied('Only administrators can revoke reviewer roles.')
    profile = get_profile(user)
    if profile.role != UserProfile.Role.REVIEWER:
        raise ValidationError({'role': 'Only the reviewer role can be revoked.'})
    profile.role = UserProfile.Role.CREATOR
    profile.save(update_fields=('role',))
    return profile
