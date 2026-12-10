from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver


class UserProfile(models.Model):
    class Role(models.TextChoices):
        CREATOR = 'creator', 'Creator'
        REVIEWER = 'reviewer', 'Reviewer'
        ADMINISTRATOR = 'administrator', 'Administrator'

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='profile',
    )
    display_name = models.CharField(max_length=100, blank=True)
    bio = models.TextField(blank=True)
    profile_picture = models.ImageField(upload_to='profile_pictures/', blank=True)
    role = models.CharField(
        max_length=13,
        choices=Role.choices,
        default=Role.CREATOR,
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ('user__username',)

    def __str__(self):
        return self.display_name or self.user.get_username()


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_user_profile(sender, instance, created, **kwargs):
    if created:
        UserProfile.objects.create(user=instance)


class RoleRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        APPROVED = 'approved', 'Approved'
        REJECTED = 'rejected', 'Rejected'

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='role_requests',
    )
    reason = models.TextField()
    status = models.CharField(
        max_length=8,
        choices=Status.choices,
        default=Status.PENDING,
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='role_decisions',
        null=True,
        blank=True,
    )
    requested_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_comment = models.TextField(blank=True)

    class Meta:
        ordering = ('-requested_at',)
        constraints = [
            models.UniqueConstraint(
                fields=('user',),
                condition=models.Q(status='pending'),
                name='unique_pending_role_request_per_user',
            ),
        ]

    def clean(self):
        super().clean()
        if self.decided_by_id:
            try:
                if self.decided_by.profile.role != UserProfile.Role.ADMINISTRATOR:
                    raise ValidationError({
                        'decided_by': 'The deciding user must have the administrator role.',
                    })
            except UserProfile.DoesNotExist:
                raise ValidationError({
                    'decided_by': 'The deciding user must have an administrator profile.',
                })

    def __str__(self):
        return f'{self.user.get_username()} - {self.status}'
