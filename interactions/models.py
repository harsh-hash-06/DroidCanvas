from django.conf import settings
from django.db import models


class Like(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='creation_likes',
    )
    creation = models.ForeignKey(
        'creations.Creation',
        on_delete=models.CASCADE,
        related_name='likes',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=('user', 'creation'),
                name='unique_user_creation_like',
            ),
        ]

    def __str__(self):
        return f'{self.user} likes {self.creation}'


class InteractionEvent(models.Model):
    class EventType(models.TextChoices):
        VIEW = 'view', 'View'
        RESOURCE_CLICK = 'resource_click', 'Resource click'

    creation = models.ForeignKey(
        'creations.Creation',
        on_delete=models.CASCADE,
        related_name='interaction_events',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='interaction_events',
        null=True,
        blank=True,
    )
    event_type = models.CharField(max_length=16, choices=EventType.choices)
    session_digest = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        help_text='HMAC-SHA-256 hex digest of an anonymous session key; never the raw key.',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(
                fields=('creation', 'event_type', 'created_at'),
                name='interact_event_lookup_idx',
            ),
        ]

    def __str__(self):
        return f'{self.get_event_type_display()} for {self.creation}'
