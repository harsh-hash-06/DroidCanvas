from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from creations.models import Creation

from .models import InteractionEvent, Like
from .services import (
    get_engagement_statistics,
    like_creation,
    record_interaction_event,
    resolve_resource_url,
    unlike_creation,
)


@require_GET
def creation_detail(request, creation_id):
    creation = get_object_or_404(
        Creation.objects.select_related('creator', 'category'),
        pk=creation_id,
        status=Creation.Status.APPROVED,
    )
    try:
        record_interaction_event(
            request,
            creation.pk,
            InteractionEvent.EventType.VIEW,
        )
    except Creation.DoesNotExist as exc:
        raise Http404 from exc

    field_values = creation.field_values.filter(
        category_field__is_active=True,
    ).exclude(
        category_field__key='resource_url',
    ).select_related('category_field')
    return render(
        request,
        'interactions/creation_detail.html',
        {
            'creation': creation,
            'field_values': field_values,
            'resource_url': resolve_resource_url(creation),
            'statistics': get_engagement_statistics(creation.pk),
            'user_has_liked': (
                request.user.is_authenticated
                and Like.objects.filter(
                    user=request.user,
                    creation=creation,
                ).exists()
            ),
        },
    )


@require_POST
@login_required
def like_creation_view(request, creation_id):
    try:
        like_creation(request.user, creation_id)
    except Creation.DoesNotExist as exc:
        raise Http404 from exc
    messages.success(request, 'You liked this creation.')
    return redirect('interactions:creation-detail', creation_id=creation_id)


@require_POST
@login_required
def unlike_creation_view(request, creation_id):
    try:
        unlike_creation(request.user, creation_id)
    except Creation.DoesNotExist as exc:
        raise Http404 from exc
    messages.success(request, 'Your like was removed.')
    return redirect('interactions:creation-detail', creation_id=creation_id)


@require_POST
def resource_click(request, creation_id):
    creation = get_object_or_404(
        Creation,
        pk=creation_id,
        status=Creation.Status.APPROVED,
    )
    resource_url = resolve_resource_url(creation)
    if resource_url is None:
        messages.warning(request, 'This creation has no valid external resource link.')
        return redirect('interactions:creation-detail', creation_id=creation.pk)

    try:
        record_interaction_event(
            request,
            creation.pk,
            InteractionEvent.EventType.RESOURCE_CLICK,
        )
    except Creation.DoesNotExist as exc:
        raise Http404 from exc
    return HttpResponseRedirect(resource_url)
