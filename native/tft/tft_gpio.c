#define _GNU_SOURCE

#include <errno.h>
#include <fcntl.h>
#include <linux/gpio.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

/*
 * Orange Pi PC Plus, gpiochip0.
 * Line order is important: GPIO v2 value masks use request order.
 */
enum {
    PIN_RST = 0,
    PIN_CS,
    PIN_RS,
    PIN_WR,
    PIN_RD,
    PIN_D0,
    PIN_D1,
    PIN_D2,
    PIN_D3,
    PIN_D4,
    PIN_D5,
    PIN_D6,
    PIN_D7,
    PIN_COUNT
};

static const unsigned int offsets[PIN_COUNT] = {
    13, 14, 110, 68, 71,
    64, 65, 66, 67, 19, 18, 10, 20
};

typedef struct {
    int chip_fd;
    int line_fd;
    uint64_t data_mask;
    uint64_t wr_mask;
} TFT;

static int set_values(TFT *t, uint64_t mask, uint64_t bits)
{
    struct gpio_v2_line_values values = {
        .mask = mask,
        .bits = bits
    };

    return ioctl(t->line_fd, GPIO_V2_LINE_SET_VALUES_IOCTL, &values);
}

static int set_pin(TFT *t, unsigned int pin, int high)
{
    uint64_t mask = 1ULL << pin;
    return set_values(t, mask, high ? mask : 0);
}

/*
 * Precomputed GPIO data patterns.
 * This avoids converting every byte into GPIO bits at runtime.
 */
static uint64_t data_lookup[256];

static void initialize_data_lookup(void)
{
    for (unsigned int byte = 0; byte < 256; byte++) {
        uint64_t bits = 0;

        for (unsigned int bit = 0; bit < 8; bit++) {
            if (byte & (1U << bit))
                bits |= 1ULL << (PIN_D0 + bit);
        }

        data_lookup[byte] = bits;
    }
}

/*
 * One GPIO operation sets all data bits and WR low.
 * The second operation returns WR high.
 */
static inline int bus_write(TFT *t, uint8_t byte)
{
    uint64_t bits = data_lookup[byte];

    if (set_values(t, t->data_mask | t->wr_mask, bits))
        return -1;

    return set_values(t, t->wr_mask, t->wr_mask);
}

static int command(TFT *t, uint8_t cmd,
                   const uint8_t *data, size_t length)
{
    if (set_pin(t, PIN_CS, 0) ||
        set_pin(t, PIN_RS, 0) ||
        bus_write(t, cmd))
        return -1;

    if (length) {
        if (set_pin(t, PIN_RS, 1))
            return -1;

        for (size_t i = 0; i < length; i++) {
            if (bus_write(t, data[i]))
                return -1;
        }
    }

    return set_pin(t, PIN_CS, 1);
}

static int reset_display(TFT *t)
{
    if (set_pin(t, PIN_RST, 1))
        return -1;
    usleep(100000);

    if (set_pin(t, PIN_RST, 0))
        return -1;
    usleep(100000);

    if (set_pin(t, PIN_RST, 1))
        return -1;
    usleep(150000);

    return 0;
}

static int initialize_display(TFT *t)
{
#define CMD(c) if (command(t, (c), NULL, 0)) return -1
#define DATA(c, ...) do { \
    const uint8_t d[] = {__VA_ARGS__}; \
    if (command(t, (c), d, sizeof(d))) return -1; \
} while (0)

    CMD(0x01);
    usleep(150000);
    CMD(0x28);

    DATA(0xCF, 0x00, 0xC1, 0x30);
    DATA(0xED, 0x64, 0x03, 0x12, 0x81);
    DATA(0xE8, 0x85, 0x00, 0x78);
    DATA(0xCB, 0x39, 0x2C, 0x00, 0x34, 0x02);
    DATA(0xF7, 0x20);
    DATA(0xEA, 0x00, 0x00);
    DATA(0xC0, 0x23);
    DATA(0xC1, 0x10);
    DATA(0xC5, 0x3E, 0x28);
    DATA(0xC7, 0x86);

    DATA(0x36, 0x28);
    DATA(0x3A, 0x55);
    DATA(0xB1, 0x00, 0x18);
    DATA(0xB6, 0x08, 0x82, 0x27);
    DATA(0xF2, 0x00);
    DATA(0x26, 0x01);

    DATA(0xE0,
         0x0F, 0x31, 0x2B, 0x0C, 0x0E,
         0x08, 0x4E, 0xF1, 0x37, 0x07,
         0x10, 0x03, 0x0E, 0x09, 0x00);

    DATA(0xE1,
         0x00, 0x0E, 0x14, 0x03, 0x11,
         0x07, 0x31, 0xC1, 0x48, 0x08,
         0x0F, 0x0C, 0x31, 0x36, 0x0F);

    CMD(0x11);
    usleep(120000);
    CMD(0x29);
    usleep(50000);

#undef CMD
#undef DATA
    return 0;
}

void tft_close(TFT *t);
TFT *tft_open(const char *chip_path)
{
    TFT *t = calloc(1, sizeof(*t));
    if (!t)
        return NULL;

    initialize_data_lookup();

    t->chip_fd = -1;
    t->line_fd = -1;

    for (unsigned int i = PIN_D0; i <= PIN_D7; i++)
        t->data_mask |= 1ULL << i;

    t->wr_mask = 1ULL << PIN_WR;

    t->chip_fd = open(chip_path, O_RDONLY | O_CLOEXEC);
    if (t->chip_fd < 0)
        goto fail;

    struct gpio_v2_line_request req = {0};

    memcpy(req.offsets, offsets, sizeof(offsets));
    req.num_lines = PIN_COUNT;
    req.config.flags = GPIO_V2_LINE_FLAG_OUTPUT;
    snprintf(req.consumer, sizeof(req.consumer), "storybox-tft-c");

    if (ioctl(t->chip_fd, GPIO_V2_GET_LINE_IOCTL, &req))
        goto fail;

    t->line_fd = req.fd;

    if (set_pin(t, PIN_CS, 1) ||
        set_pin(t, PIN_WR, 1) ||
        set_pin(t, PIN_RD, 1) ||
        set_pin(t, PIN_RS, 1) ||
        reset_display(t) ||
        initialize_display(t))
        goto fail;

    return t;

fail:
    tft_close(t);
    return NULL;
}

int tft_write_rgb888(TFT *t,
                     const uint8_t *pixels,
                     int width, int height,
                     int x, int y, int stride)
{
    if (!t || !pixels || width <= 0 || height <= 0 ||
        x < 0 || y < 0 || x + width > 320 ||
        y + height > 240 || stride < width * 3) {
        errno = EINVAL;
        return -1;
    }

    int x2 = x + width - 1;
    int y2 = y + height - 1;

    const uint8_t col[] = {
        (uint8_t)(x >> 8), (uint8_t)x,
        (uint8_t)(x2 >> 8), (uint8_t)x2
    };
    const uint8_t row[] = {
        (uint8_t)(y >> 8), (uint8_t)y,
        (uint8_t)(y2 >> 8), (uint8_t)y2
    };

    if (command(t, 0x2A, col, sizeof(col)) ||
        command(t, 0x2B, row, sizeof(row)))
        return -1;

    if (set_pin(t, PIN_CS, 0) ||
        set_pin(t, PIN_RS, 0) ||
        bus_write(t, 0x2C) ||
        set_pin(t, PIN_RS, 1))
        return -1;

    for (int j = 0; j < height; j++) {
        const uint8_t *p = pixels + (size_t)j * stride;

        for (int i = 0; i < width; i++, p += 3) {
            uint16_t color =
                ((uint16_t)(p[0] & 0xF8) << 8) |
                ((uint16_t)(p[1] & 0xFC) << 3) |
                (p[2] >> 3);

            if (bus_write(t, color >> 8) ||
                bus_write(t, color & 0xFF)) {
                set_pin(t, PIN_CS, 1);
                return -1;
            }
        }
    }

    return set_pin(t, PIN_CS, 1);
}

void tft_close(TFT *t)
{
    if (!t)
        return;

    if (t->line_fd >= 0)
        close(t->line_fd);

    if (t->chip_fd >= 0)
        close(t->chip_fd);

    free(t);
}
