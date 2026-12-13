from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.core.management import call_command
from io import StringIO

from .display_order import CATEGORY_DISPLAY_ORDER, order_categories_for_display
from .models import Category, CategoryField


class CategoryFoundationTests(TestCase):
    def test_category_slug_is_generated_and_unique(self):
        category = Category.objects.create(name='Wallpapers')
        self.assertEqual(category.slug, 'wallpapers')

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Category.objects.create(name='Wallpapers', slug='wallpapers')

    def test_category_field_unique_key_per_category(self):
        category = Category.objects.create(name='Icons', slug='icons')
        CategoryField.objects.create(
            category=category,
            label='Icon style',
            key='style',
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                CategoryField.objects.create(
                    category=category,
                    label='Duplicate style',
                    key='style',
                )

    def test_category_field_validation(self):
        category = Category.objects.create(name='Games', slug='games')
        select_field = CategoryField(
            category=category,
            label='Genre',
            key='genre',
            field_type=CategoryField.FieldType.SELECT,
        )
        with self.assertRaises(ValidationError):
            select_field.full_clean()

        file_field = CategoryField(
            category=category,
            label='Download',
            key='download',
            field_type=CategoryField.FieldType.FILE,
            allowed_extensions=['apk'],
            max_file_size=0,
        )
        with self.assertRaises(ValidationError):
            file_field.full_clean()

    def test_deactivating_category_or_field_preserves_rows(self):
        category = Category.objects.create(name='Themes', slug='themes')
        field = CategoryField.objects.create(
            category=category,
            label='Theme type',
            key='theme_type',
        )

        category.is_active = False
        category.save(update_fields=('is_active',))
        field.is_active = False
        field.save(update_fields=('is_active',))

        category.refresh_from_db()
        field.refresh_from_db()
        self.assertFalse(category.is_active)
        self.assertFalse(field.is_active)
        self.assertEqual(field.category_id, category.pk)

    def test_valid_category_field_save(self):
        category = Category.objects.create(name='Ringtones', slug='ringtones')
        field = CategoryField.objects.create(
            category=category,
            label='Audio file',
            key='audio_file',
            field_type=CategoryField.FieldType.FILE,
            is_required=True,
            allowed_extensions=['mp3', 'ogg', 'm4a'],
            max_file_size=10 * 1024 * 1024,
        )
        self.assertEqual(field.category, category)

    def test_seed_categories_is_idempotent(self):
        output = StringIO()
        call_command('seed_categories', stdout=output)
        call_command('seed_categories', stdout=output)

        self.assertEqual(Category.objects.count(), 7)
        self.assertGreater(CategoryField.objects.count(), 0)

    def test_seed_categories_uses_exact_initial_category_names(self):
        call_command('seed_categories', stdout=StringIO())

        expected_names = {
            'Applications',
            'Wallpapers',
            'Icon Packs',
            'Camera Presets',
            'Fonts',
            'Ringtones',
            'Notification Sounds',
        }
        self.assertEqual(set(Category.objects.values_list('name', flat=True)), expected_names)

    def test_categories_use_the_agreed_display_order(self):
        for slug in reversed(CATEGORY_DISPLAY_ORDER):
            Category.objects.create(name=slug, slug=slug)

        categories = order_categories_for_display(Category.objects.all())

        self.assertEqual(
            [category.slug for category in categories],
            list(CATEGORY_DISPLAY_ORDER),
        )

    def test_seed_deactivates_camera_preset_upload_field_without_deleting_it(self):
        category = Category.objects.create(
            name='Camera Presets',
            slug='camera-presets',
        )
        preset_file = CategoryField.objects.create(
            category=category,
            label='Preset file',
            key='preset_file',
            field_type=CategoryField.FieldType.FILE,
            allowed_extensions=['zip', 'dng', 'xml'],
            is_required=True,
        )

        call_command('seed_categories', stdout=StringIO())

        preset_file.refresh_from_db()
        self.assertFalse(preset_file.is_active)
        self.assertTrue(CategoryField.objects.filter(pk=preset_file.pk).exists())
        self.assertEqual(
            set(category.fields.values_list('key', flat=True)),
            {'preset_file', 'compatible_camera_app'},
        )
