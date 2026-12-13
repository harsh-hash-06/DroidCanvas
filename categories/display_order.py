CATEGORY_DISPLAY_ORDER = (
    'applications',
    'wallpapers',
    'icon-packs',
    'camera-presets',
    'fonts',
    'ringtones',
    'notification-sounds',
)

_CATEGORY_ORDER_INDEX = {
    slug: index
    for index, slug in enumerate(CATEGORY_DISPLAY_ORDER)
}


def order_categories_for_display(categories):
    return sorted(
        categories,
        key=lambda category: _CATEGORY_ORDER_INDEX.get(
            category.slug,
            len(_CATEGORY_ORDER_INDEX),
        ),
    )
