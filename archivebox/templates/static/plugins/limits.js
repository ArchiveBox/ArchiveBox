(() => {
    const zeroLabels = {CRAWL_MAX_URLS: 'No limit', CRAWL_MAX_SIZE: 'No limit', SNAPSHOT_MAX_SIZE: 'No limit', CRAWL_TIMEOUT: 'No limit', DELETE_AFTER: 'Keep forever'};
    const configKey = input => input.dataset.configKey || (input.name === 'max_urls' ? 'CRAWL_MAX_URLS' : input.name.toUpperCase());
    const maxima = {CRAWL_MAX_SIZE:100e12, SNAPSHOT_MAX_SIZE:10e12, CRAWL_TIMEOUT:2592000};
    document.querySelectorAll('input[data-config-key][name], #add-form input[name]').forEach(input => {
        const key = configKey(input);
        if (!Object.hasOwn(zeroLabels, key)) return;
        input.dataset.zeroLabel = zeroLabels[key];
        if (maxima[key]) input.dataset.quantityRangeMax = maxima[key];
        if (key === 'CRAWL_MAX_URLS') {
            input.dataset.zeroSliderMax = '1000000';
            input.dataset.sliderLabel = 'URL limit slider';
        }
    });
})();
