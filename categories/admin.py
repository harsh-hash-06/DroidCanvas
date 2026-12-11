from django.contrib import admin

from .models import Category, CategoryField


class CategoryFieldInline(admin.TabularInline):
    model = CategoryField
    extra = 0
    fields = (
        'label',
        'key',
        'field_type',
        'is_required',
        'help_text',
        'choices',
        'allowed_extensions',
        'max_file_size',
        'display_order',
        'is_active',
    )


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'slug', 'is_active', 'created_at')
    list_filter = ('is_active',)
    search_fields = ('name', 'slug', 'description')
    prepopulated_fields = {'slug': ('name',)}
    inlines = (CategoryFieldInline,)


@admin.register(CategoryField)
class CategoryFieldAdmin(admin.ModelAdmin):
    list_display = (
        'category',
        'label',
        'key',
        'field_type',
        'is_required',
        'display_order',
        'is_active',
    )
    list_filter = ('category', 'field_type', 'is_required', 'is_active')
    search_fields = ('category__name', 'label', 'key')
