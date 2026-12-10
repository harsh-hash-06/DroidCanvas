from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError

from .models import RoleRequest, UserProfile
from .permissions import (
    approve_role_request,
    assign_reviewer_role,
    reject_role_request,
    revoke_reviewer_role,
)


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'display_name', 'role', 'is_active')
    list_filter = ('role', 'is_active')
    search_fields = ('user__username', 'user__email', 'display_name')
    actions = ('assign_reviewer', 'revoke_reviewer')

    @admin.action(description='Assign reviewer role')
    def assign_reviewer(self, request, queryset):
        changed = 0
        for profile in queryset.select_related('user'):
            try:
                assign_reviewer_role(request.user, profile.user)
                changed += 1
            except (PermissionDenied, ValidationError):
                pass
        if changed:
            self.message_user(request, f'{changed} user(s) assigned the reviewer role.')

    @admin.action(description='Revoke reviewer role')
    def revoke_reviewer(self, request, queryset):
        changed = 0
        for profile in queryset.select_related('user'):
            try:
                revoke_reviewer_role(request.user, profile.user)
                changed += 1
            except (PermissionDenied, ValidationError):
                pass
        if changed:
            self.message_user(request, f'{changed} user(s) reverted to the creator role.')


@admin.register(RoleRequest)
class RoleRequestAdmin(admin.ModelAdmin):
    list_display = ('user', 'status', 'requested_at', 'decided_by', 'decided_at')
    list_filter = ('status',)
    search_fields = ('user__username', 'user__email', 'reason')
    readonly_fields = ('requested_at', 'decided_at')
    actions = ('approve_requests', 'reject_requests')

    @admin.action(description='Approve selected pending requests')
    def approve_requests(self, request, queryset):
        changed = 0
        for role_request in queryset:
            try:
                approve_role_request(role_request, request.user)
                changed += 1
            except (PermissionDenied, ValidationError):
                pass
        if changed:
            self.message_user(request, f'{changed} role request(s) approved.')

    @admin.action(description='Reject selected pending requests')
    def reject_requests(self, request, queryset):
        changed = 0
        for role_request in queryset:
            try:
                reject_role_request(role_request, request.user)
                changed += 1
            except (PermissionDenied, ValidationError):
                pass
        if changed:
            self.message_user(request, f'{changed} role request(s) rejected.')
