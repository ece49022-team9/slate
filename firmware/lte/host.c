#include <fftw3.h>
#include <math.h>
#include <stdio.h>
#include <time.h>
#include "cell_search.h"
#include "samples.h"

enum { burst_n = ESP_SDR_SAMPLES_MAX };
static float g_x0[2048], g_x1[2048];
static uint32_t words[burst_n];
static fftwf_plan fft;

void fft1024_fwd(float *data) {
    fftwf_execute_dft(fft, (fftwf_complex *)data, (fftwf_complex *)data);
}

static int64_t esp_timer_get_time(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return now.tv_sec * 1000000LL + now.tv_nsec / 1000;
}

#define esp_sdr_rx_burst_words() words
#define P printf
#include "selftest.inc"

int main(void) {
    fft = fftwf_plan_dft_1d(1024, (fftwf_complex *)g_x0, (fftwf_complex *)g_x0,
                            FFTW_FORWARD, FFTW_ESTIMATE | FFTW_UNALIGNED);
    if (!fft || pss_init()) return 1;
    scan_selftest();
    fftwf_destroy_plan(fft);
    return 0;
}
