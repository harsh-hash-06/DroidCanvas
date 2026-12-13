(function () {
    function showPreviewFallback(image) {
        const placeholder = image.nextElementSibling;
        if (!placeholder || !placeholder.matches('.creation-card__placeholder')) {
            return;
        }

        image.hidden = true;
        placeholder.hidden = false;
    }

    document.addEventListener('error', function (event) {
        const image = event.target;
        if (
            image instanceof HTMLImageElement
            && image.matches('.creation-card__preview img')
        ) {
            showPreviewFallback(image);
        }
    }, true);

    document.querySelectorAll('.creation-card__preview img').forEach(function (image) {
        if (image.complete && image.naturalWidth === 0) {
            showPreviewFallback(image);
        }
    });
})();
