#include <stdint.h>
#include <stdio.h>
#include <time.h>

typedef struct TFT TFT;

extern TFT *tft_open(const char *chip_path);
extern int tft_write_rgb888(
    TFT *t, const uint8_t *pixels,
    int width, int height,
    int x, int y, int stride
);
extern void tft_close(TFT *t);

int main(void)
{
    TFT *tft = tft_open("/dev/gpiochip0");

    if (!tft) {
        perror("TFT initialization failed");
        return 1;
    }

    printf("TFT initialized successfully.\n");

    static uint8_t frame[320 * 240 * 3];

    for (int y = 0; y < 240; y++) {
        for (int x = 0; x < 320; x++) {
            uint8_t *p = &frame[(y * 320 + x) * 3];

            if (x < 80) {
                p[0] = 255; p[1] = 0; p[2] = 0;
            } else if (x < 160) {
                p[0] = 0; p[1] = 255; p[2] = 0;
            } else if (x < 240) {
                p[0] = 0; p[1] = 0; p[2] = 255;
            } else {
                p[0] = 255; p[1] = 255; p[2] = 255;
            }
        }
    }

    struct timespec begin, end;

    clock_gettime(CLOCK_MONOTONIC, &begin);

    for (int pass = 1; pass <= 5; pass++) {
        printf("Frame %d/5...\n", pass);
        fflush(stdout);

        if (tft_write_rgb888(
                tft, frame, 320, 240, 0, 0, 320 * 3)) {
            perror("Frame transfer failed");
            tft_close(tft);
            return 1;
        }
    }

    clock_gettime(CLOCK_MONOTONIC, &end);

    double elapsed =
        (end.tv_sec - begin.tv_sec) +
        (end.tv_nsec - begin.tv_nsec) / 1000000000.0;

    printf("\nFive full-screen transfers successful.\n");
    printf("Transfer time: %.3f seconds\n", elapsed);
    printf("Average per frame: %.2f ms\n", elapsed * 1000.0 / 5.0);
    printf("Frame rate: %.2f FPS\n", 5.0 / elapsed);

    tft_close(tft);
    printf("GPIO released.\n");

    return 0;
}
