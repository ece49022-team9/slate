bool scan_range(int band, int32_t *range) {
    for (size_t i = 0; i < sizeof(bands) / sizeof(bands[0]); ++i) {
        if (bands[i].band != band) continue;
        range[0] = bands[i].lo < 18400 ? 1840000 : bands[i].lo * 100;
        range[1] = bands[i].hi * 100;
        return true;
    }
    return false;
}
