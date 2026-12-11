from django.db import migrations


def deactivate_camera_preset_file(apps, schema_editor):
    CategoryField = apps.get_model('categories', 'CategoryField')
    CategoryField.objects.filter(
        category__slug='camera-presets',
        key='preset_file',
        is_active=True,
    ).update(is_active=False)


class Migration(migrations.Migration):

    dependencies = [
        ('categories', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(
            deactivate_camera_preset_file,
            migrations.RunPython.noop,
        ),
    ]
