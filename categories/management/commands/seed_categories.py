from django.core.management.base import BaseCommand

from categories.models import Category, CategoryField


INITIAL_CATEGORIES = (
    {
        'name': 'Applications',
        'slug': 'applications',
        'description': 'Android applications.',
        'fields': (
            ('Package name', 'package_name', 'text', True, [], []),
            ('Minimum Android version', 'min_android_version', 'text', False, [], []),
        ),
    },
    {
        'name': 'Wallpapers',
        'slug': 'wallpapers',
        'description': 'Static and live wallpapers for Android devices.',
        'fields': (
            ('Resolution', 'resolution', 'text', True, [], []),
            ('Wallpaper type', 'wallpaper_type', 'select', True, ['Static', 'Live'], []),
            ('Wallpaper file', 'wallpaper_file', 'file', True, [], ['jpg', 'jpeg', 'png', 'webp']),
        ),
    },
    {
        'name': 'Icon Packs',
        'slug': 'icon-packs',
        'description': 'Android icon packs.',
        'fields': (
            ('Icon style', 'icon_style', 'select', True, ['Flat', 'Gradient', 'Minimal', '3D'], []),
            ('Icon pack file', 'icon_pack_file', 'file', True, [], ['zip', 'apk']),
        ),
    },
    {
        'name': 'Camera Presets',
        'slug': 'camera-presets',
        'description': 'Presets and filters for camera applications.',
        'fields': (
            ('Compatible camera app', 'compatible_camera_app', 'text', False, [], []),
        ),
    },
    {
        'name': 'Fonts',
        'slug': 'fonts',
        'description': 'Fonts for Android devices.',
        'fields': (
            ('Font file', 'font_file', 'file', True, [], ['ttf', 'otf']),
            ('Font style', 'font_style', 'select', False, ['Regular', 'Bold', 'Italic', 'Light', 'Other'], []),
        ),
    },
    {
        'name': 'Ringtones',
        'slug': 'ringtones',
        'description': 'Ringtone audio files.',
        'fields': (
            ('Audio file', 'audio_file', 'file', True, [], ['mp3', 'ogg', 'm4a']),
            ('Duration', 'duration', 'integer', False, [], []),
        ),
    },
    {
        'name': 'Notification Sounds',
        'slug': 'notification-sounds',
        'description': 'Notification sound audio files.',
        'fields': (
            ('Audio file', 'audio_file', 'file', True, [], ['mp3', 'ogg', 'm4a']),
            ('Duration', 'duration', 'integer', False, [], []),
        ),
    },
)

OBSOLETE_CATEGORY_SLUGS = (
    'games',
    'icons',
    'launchers',
    'themes',
    'widgets',
)


class Command(BaseCommand):
    help = 'Insert the seven initial DroidCanvas categories without duplicates.'

    def handle(self, *args, **options):
        created_categories = 0
        created_fields = 0
        deactivated_camera_preset_fields = 0
        obsolete_categories = Category.objects.filter(slug__in=OBSOLETE_CATEGORY_SLUGS)
        deactivated_fields = CategoryField.objects.filter(
            category__in=obsolete_categories,
            is_active=True,
        ).update(is_active=False)

        deactivated_categories = obsolete_categories.filter(is_active=True).update(is_active=False)

        for category_data in INITIAL_CATEGORIES:
            category, category_created = Category.objects.get_or_create(
                slug=category_data['slug'],
                defaults={
                    'name': category_data['name'],
                    'description': category_data['description'],
                },
            )
            if category_created:
                created_categories += 1

            for display_order, (label, key, field_type, is_required, choices, extensions) in enumerate(
                category_data['fields']
            ):
                _, field_created = CategoryField.objects.get_or_create(
                    category=category,
                    key=key,
                    defaults={
                        'label': label,
                        'field_type': field_type,
                        'is_required': is_required,
                        'choices': choices,
                        'allowed_extensions': extensions,
                        'display_order': display_order,
                        'max_file_size': 100 * 1024 * 1024 if field_type == 'file' else None,
                    },
                )
                if field_created:
                    created_fields += 1

        deactivated_camera_preset_fields = CategoryField.objects.filter(
            category__slug='camera-presets',
            key='preset_file',
            is_active=True,
        ).update(is_active=False)

        self.stdout.write(
            self.style.SUCCESS(
                f'Seeded categories: {created_categories} created, '
                f'{created_fields} fields created, '
                f'{deactivated_camera_preset_fields} Camera Preset upload fields deactivated, '
                f'{deactivated_categories} obsolete categories deactivated, '
                f'{deactivated_fields} obsolete fields deactivated.'
            )
        )
