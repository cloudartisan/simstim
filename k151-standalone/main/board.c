#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <stdatomic.h>
#include "room_voice.h"
#include "remote_lease.h"

#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "driver/spi_master.h"
#include "esp_err.h"
#include "esp_check.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"

/* M5Stack CoreS3 / K151 board connections, verified against the local board source. */
#define I2C_SDA GPIO_NUM_12
#define I2C_SCL GPIO_NUM_11
#define I2C_PORT I2C_NUM_1
#define AXP2101_ADDR 0x34
#define AW9523_ADDR 0x58
#define PY32_ADDR 0x6f
#define LTR553_ADDR 0x23
#define SPI_HOST SPI3_HOST
#define LCD_MOSI GPIO_NUM_37
#define LCD_SCLK GPIO_NUM_36
#define LCD_CS GPIO_NUM_3
#define LCD_DC GPIO_NUM_35
#define LCD_WIDTH 320
#define LCD_HEIGHT 240
#define LCD_PCLK_HZ (40 * 1000 * 1000)
#define PY32_VM_EN_REG 0x05
#define LTR_COUNTS_REG 0x8d
#define LCD_BACKLIGHT_REG 0x99
#define LCD_BACKLIGHT_FULL 25u /* Existing boot setting: 3.0 V DLDO1. */
#define LCD_BACKLIGHT_DIM 21u  /* 2.6 V DLDO1; optical visibility needs hardware validation. */
#define IDLE_DIM_AFTER_S 60u
#define TAG "simstim_board"

static i2c_master_bus_handle_t s_i2c;
static i2c_master_dev_handle_t s_py32;
static i2c_master_dev_handle_t s_ltr;
static i2c_master_dev_handle_t s_touch;
static i2c_master_dev_handle_t s_axp;
static spi_device_handle_t s_lcd;
static bool s_ltr_ready;
static SemaphoreHandle_t screen_lock;
static bool portrait_visible;
static bool screen_dimmed;
static uint32_t current_uptime_s;
static uint32_t last_activity_s;
static uint32_t last_animation_s;
#include "idle_portrait.h"
static uint16_t s_frame[LCD_WIDTH * LCD_HEIGHT];
_Static_assert(sizeof(idle_portrait) == sizeof(s_frame), "portrait must fill the panel");

static esp_err_t add_i2c_device(uint8_t address, uint32_t speed,
                                i2c_master_dev_handle_t *out)
{
    const i2c_device_config_t cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = address,
        .scl_speed_hz = speed,
    };
    return i2c_master_bus_add_device(s_i2c, &cfg, out);
}

static esp_err_t reg_read(i2c_master_dev_handle_t dev, uint8_t reg,
                          uint8_t *data, size_t len, int timeout_ms)
{
    return i2c_master_transmit_receive(dev, &reg, 1, data, len, timeout_ms);
}

static esp_err_t reg_write(i2c_master_dev_handle_t dev, uint8_t reg,
                           uint8_t value)
{
    const uint8_t tx[2] = {reg, value};
    return i2c_master_transmit(dev, tx, sizeof(tx), 100);
}

static bool py32_update_bit(uint8_t reg, uint8_t bit, bool set)
{
    uint8_t value = 0;
    if (!s_py32 || reg_read(s_py32, reg, &value, 1, 100) != ESP_OK) return false;
    value = set ? (uint8_t)(value | (1u << bit)) : (uint8_t)(value & ~(1u << bit));
    return reg_write(s_py32, reg, value) == ESP_OK;
}

/* Establish the host bus only; no PMIC, expander, or panel writes here. */
static esp_err_t init_i2c_bus(void)
{
    const i2c_master_bus_config_t bus_cfg = {
        .i2c_port = I2C_PORT,
        .sda_io_num = I2C_SDA,
        .scl_io_num = I2C_SCL,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = 1,
    };
    ESP_RETURN_ON_ERROR(i2c_new_master_bus(&bus_cfg, &s_i2c), TAG, "I2C bus init");

    return ESP_OK;
}

static esp_err_t init_power_and_io(void)
{

    ESP_RETURN_ON_ERROR(add_i2c_device(AXP2101_ADDR, 400000, &s_axp), TAG, "AXP attach");
    /* Preserve the established AXP2101 boot power sequence and exact register values. */
    uint8_t value = 0;
    ESP_RETURN_ON_ERROR(reg_read(s_axp, 0x90, &value, 1, 100), TAG, "AXP read 90");
    ESP_RETURN_ON_ERROR(reg_write(s_axp, 0x90, value | 0xb4), TAG, "AXP write 90a");
    ESP_RETURN_ON_ERROR(reg_write(s_axp, LCD_BACKLIGHT_REG, LCD_BACKLIGHT_FULL), TAG, "AXP write 99");
    ESP_RETURN_ON_ERROR(reg_write(s_axp, 0x97, 0x1e - 2), TAG, "AXP write 97");
    ESP_RETURN_ON_ERROR(reg_write(s_axp, 0x69, 0x35), TAG, "AXP write 69");
    ESP_RETURN_ON_ERROR(reg_write(s_axp, 0x30, 0x3f), TAG, "AXP write 30");
    ESP_RETURN_ON_ERROR(reg_write(s_axp, 0x90, 0xbf), TAG, "AXP write 90b");
    ESP_RETURN_ON_ERROR(reg_write(s_axp, 0x94, 28), TAG, "AXP write 94");
    ESP_RETURN_ON_ERROR(reg_write(s_axp, 0x95, 28), TAG, "AXP write 95");
    /* Readback is diagnostic only; it does not establish optical output. */
    uint8_t ldo_enable, backlight;
    if (reg_read(s_axp, 0x90, &ldo_enable, 1, 100) == ESP_OK &&
        reg_read(s_axp, LCD_BACKLIGHT_REG, &backlight, 1, 100) == ESP_OK)
        ESP_LOGI(TAG, "LCD backlight PMIC readback: enable=0x%02x level=0x%02x", ldo_enable, backlight);
    else
        ESP_LOGW(TAG, "LCD backlight PMIC readback unavailable");
    /* Charging is left in the proven default-enabled state; no NVS is used. */

    i2c_master_dev_handle_t aw = NULL;
    ESP_RETURN_ON_ERROR(add_i2c_device(AW9523_ADDR, 400000, &aw), TAG, "AW9523 attach");
    ESP_RETURN_ON_ERROR(reg_write(aw, 0x02, 0x07), TAG, "AW P0 init");
    ESP_RETURN_ON_ERROR(reg_write(aw, 0x03, 0x8f), TAG, "AW P1 init");
    ESP_RETURN_ON_ERROR(reg_write(aw, 0x04, 0x18), TAG, "AW P0 config");
    ESP_RETURN_ON_ERROR(reg_write(aw, 0x05, 0x0c), TAG, "AW P1 config");
    ESP_RETURN_ON_ERROR(reg_write(aw, 0x11, 0x10), TAG, "AW GCR init");
    ESP_RETURN_ON_ERROR(reg_write(aw, 0x12, 0xff), TAG, "AW LED P0 init");
    ESP_RETURN_ON_ERROR(reg_write(aw, 0x13, 0xff), TAG, "AW LED P1 init");
    vTaskDelay(pdMS_TO_TICKS(50));

    if (add_i2c_device(LTR553_ADDR, 100000, &s_ltr) == ESP_OK) {
        uint8_t part = 0, manufacturer = 0;
        vTaskDelay(pdMS_TO_TICKS(100));
        if (reg_read(s_ltr, 0x86, &part, 1, 50) == ESP_OK &&
            reg_read(s_ltr, 0x87, &manufacturer, 1, 50) == ESP_OK &&
            part == 0x92 && manufacturer == 0x05 &&
            reg_write(s_ltr, 0x84, 0x02) == ESP_OK &&
            /* Lite-On: 60 kHz, 100% pulse duty, 100 mA peak. */
            reg_write(s_ltr, 0x82, 0x7c) == ESP_OK &&
            reg_write(s_ltr, 0x83, 0x04) == ESP_OK &&
            reg_write(s_ltr, 0x81, 0x23) == ESP_OK) {
            uint8_t cfg[4] = {0};
            s_ltr_ready = reg_read(s_ltr, 0x81, cfg, 4, 100) == ESP_OK &&
                          cfg[0] == 0x23 && cfg[1] == 0x7c && cfg[2] == 4 && cfg[3] == 2;
            ESP_LOGI(TAG, "LTR config readback: %02x %02x %02x %02x", cfg[0],cfg[1],cfg[2],cfg[3]);
            ESP_LOGI(TAG, "LTR-553 proximity initialized (IDs verified)");
        } else {
            ESP_LOGW(TAG, "LTR-553 unavailable or ID/config check failed");
            i2c_master_bus_rm_device(s_ltr);
            s_ltr = NULL;
        }
    }
    return ESP_OK;
}

static bool verify_py32_vm_en_low(void)
{
    uint8_t output_low = 0xff, direction_low = 0xff;
    if (!s_py32 || reg_read(s_py32, PY32_VM_EN_REG, &output_low, 1, 100) != ESP_OK ||
        reg_read(s_py32, 0x03, &direction_low, 1, 100) != ESP_OK ||
        (output_low & 1u) != 0 || (direction_low & 1u) == 0) {
        ESP_LOGE(TAG, "PY32 VM EN low readback not confirmed; refusing board-ready state");
        return false;
    }
    return true;
}

static bool init_py32_servo_gate(void)
{
    if (add_i2c_device(PY32_ADDR, 100000, &s_py32) != ESP_OK) {
        ESP_LOGE(TAG, "PY32 unavailable: refusing board-ready state; servo remains unpowered");
        return false;
    }
    /* Drive the safety gate before version polling or any other peripheral writes. */
    if (!py32_update_bit(0x05, 0, false) ||  /* latch low */
        !py32_update_bit(0x09, 0, false) ||  /* disable pull-up */
        !py32_update_bit(0x0b, 0, true)  ||  /* pull-down */
        !py32_update_bit(0x03, 0, true)) {   /* output */
        ESP_LOGE(TAG, "PY32 VM EN low/output setup failed: refusing board-ready state");
        return false;
    }
    if (!verify_py32_vm_en_low()) return false;

    uint8_t version = 0;
    bool found = false;
    for (unsigned retry = 0; retry < 5; ++retry) {
        if (reg_read(s_py32, 0x02, &version, 1, 100) == ESP_OK &&
            version != 0x00 && version != 0xff) {
            found = true;
            break;
        }
        vTaskDelay(pdMS_TO_TICKS(500));
    }
    if (!found) {
        ESP_LOGE(TAG, "PY32 version unavailable after VM EN low; refusing board-ready state");
        return false;
    }
    ESP_LOGI(TAG, "PY32 v%02x VM EN low verified (output latch and direction)", version);
    return true;
}

static esp_err_t spi_tx(const void *data, size_t len, bool data_mode)
{
    ESP_RETURN_ON_ERROR(gpio_set_level(LCD_DC, data_mode ? 1 : 0), TAG, "LCD DC");
    spi_transaction_t t = {0};
    t.length = len * 8;
    t.tx_buffer = data;
    return spi_device_transmit(s_lcd, &t);
}

static esp_err_t lcd_cmd(uint8_t command, const uint8_t *params, size_t n)
{
    ESP_RETURN_ON_ERROR(spi_tx(&command, 1, false), TAG, "LCD command");
    if (n) ESP_RETURN_ON_ERROR(spi_tx(params, n, true), TAG, "LCD parameters");
    return ESP_OK;
}

static esp_err_t apply_ili9342e_init(void)
{
    /* Panel sequence from the local K151 StackChan ILI9342E init table. */
    static const struct { uint8_t cmd, len, p[15]; uint16_t delay_ms; } init[] = {
        {0xdd,1,{0x01},0}, {0x3a,1,{0x55},0}, {0x21,0,{0},0},
        {0x36,1,{0x08},0}, {0xd5,1,{0x00},0}, {0xb1,1,{0x22},0},
        {0xc8,1,{0x38},0}, {0xcb,1,{0x1c},0}, {0xc9,1,{0x1a},0},
        {0xca,1,{0x1a},0}, {0xb7,4,{0x5a,0x41,0x11,0x19},0},
        {0xe4,15,{0x04,0x08,0x11,0x06,0x12,0x07,0x3a,0x76,0x47,0x07,0x0f,0x0a,0x11,0x19,0x05},0},
        {0xe5,15,{0x02,0x03,0x07,0x06,0x12,0x07,0x36,0x5f,0x48,0x06,0x10,0x0c,0x16,0x14,0x09},0},
        {0x11,0,{0},120}, {0x29,0,{0},120},
    };
    for (size_t i = 0; i < sizeof(init) / sizeof(init[0]); ++i) {
        ESP_RETURN_ON_ERROR(lcd_cmd(init[i].cmd, init[i].p, init[i].len), TAG, "ILI9342E init");
        if (init[i].delay_ms) vTaskDelay(pdMS_TO_TICKS(init[i].delay_ms));
    }
    return ESP_OK;
}

static esp_err_t init_lcd(void)
{
    const spi_bus_config_t bus = {
        .mosi_io_num = LCD_MOSI,
        .miso_io_num = GPIO_NUM_NC,
        .sclk_io_num = LCD_SCLK,
        .quadwp_io_num = GPIO_NUM_NC,
        .quadhd_io_num = GPIO_NUM_NC,
        .max_transfer_sz = LCD_WIDTH * LCD_HEIGHT * sizeof(uint16_t),
    };
    ESP_RETURN_ON_ERROR(spi_bus_initialize(SPI_HOST, &bus, SPI_DMA_CH_AUTO), TAG, "SPI bus");
    ESP_RETURN_ON_ERROR(gpio_set_direction(LCD_DC, GPIO_MODE_OUTPUT), TAG, "LCD DC output");
    const gpio_config_t cs_cfg = {
        .pin_bit_mask = 1ULL << LCD_CS,
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
    };
    ESP_RETURN_ON_ERROR(gpio_config(&cs_cfg), TAG, "LCD CS output");
    ESP_RETURN_ON_ERROR(gpio_set_level(LCD_CS, 1), TAG, "LCD CS idle");
    const spi_device_interface_config_t dev = {
        .clock_speed_hz = LCD_PCLK_HZ,
        .mode = 2,
        .spics_io_num = LCD_CS,
        .queue_size = 1,
        .flags = SPI_DEVICE_HALFDUPLEX,
    };
    ESP_RETURN_ON_ERROR(spi_bus_add_device(SPI_HOST, &dev, &s_lcd), TAG, "LCD device");

    /* AW9523 controls the panel reset line; use the known K151 pulse sequence. */
    i2c_master_dev_handle_t aw = NULL;
    ESP_RETURN_ON_ERROR(add_i2c_device(AW9523_ADDR, 400000, &aw), TAG, "AW9523 panel reset attach");
    ESP_RETURN_ON_ERROR(reg_write(aw, 0x03, 0x81), TAG, "LCD reset low");
    vTaskDelay(pdMS_TO_TICKS(20));
    ESP_RETURN_ON_ERROR(reg_write(aw, 0x03, 0x83), TAG, "LCD reset high");
    vTaskDelay(pdMS_TO_TICKS(10));

    vTaskDelay(pdMS_TO_TICKS(10));
    ESP_RETURN_ON_ERROR(lcd_cmd(0x01, NULL, 0), TAG, "LCD software reset");
    vTaskDelay(pdMS_TO_TICKS(20));
    ESP_RETURN_ON_ERROR(lcd_cmd(0x11, NULL, 0), TAG, "LCD sleep out");
    vTaskDelay(pdMS_TO_TICKS(100));
    const uint8_t madctl = 0x08; /* BGR, 320x240 unmirrored/unrotated */
    const uint8_t colmod = 0x55; /* RGB565 */
    ESP_RETURN_ON_ERROR(lcd_cmd(0x36, &madctl, 1), TAG, "LCD MADCTL");
    ESP_RETURN_ON_ERROR(lcd_cmd(0x3a, &colmod, 1), TAG, "LCD COLMOD");
    /* Proven ILI9341 baseline vendor sequence from the local IDF app component. */
    static const struct { uint8_t cmd, len, p[15]; } init[] = {
        {0xcf,3,{0x00,0xaa,0xe0}}, {0xed,4,{0x67,0x03,0x12,0x81}},
        {0xe8,3,{0x8a,0x01,0x78}}, {0xcb,5,{0x39,0x2c,0x00,0x34,0x02}},
        {0xf7,1,{0x20}}, {0xea,2,{0x00,0x00}}, {0xc0,1,{0x23}},
        {0xc1,1,{0x11}}, {0xc5,2,{0x43,0x4c}}, {0xc7,1,{0xa0}},
        {0xb1,2,{0x00,0x1b}}, {0xf2,1,{0x00}}, {0x26,1,{0x01}},
        {0xe0,15,{0x1f,0x36,0x36,0x3a,0x0c,0x05,0x4f,0x87,0x3c,0x08,0x11,0x35,0x19,0x13,0x00}},
        {0xe1,15,{0x00,0x09,0x09,0x05,0x13,0x0a,0x30,0x78,0x43,0x07,0x0e,0x0a,0x26,0x2c,0x1f}},
        {0xb7,1,{0x07}}, {0xb6,3,{0x08,0x82,0x27}},
    };
    for (size_t i = 0; i < sizeof(init) / sizeof(init[0]); ++i)
        ESP_RETURN_ON_ERROR(lcd_cmd(init[i].cmd, init[i].p, init[i].len), TAG, "LCD init table");
    /* Read FT6336 ID only to select the known panel revision; no touch data/gestures. */
    i2c_master_dev_handle_t ft6336 = NULL;
    if (add_i2c_device(0x38, 400000, &ft6336) == ESP_OK) {
        const uint8_t work_mode[2] = {0x00, 0x00};
        const uint8_t id_reg = 0xa3;
        uint8_t id[6] = {0};
        if (i2c_master_transmit(ft6336, work_mode, sizeof(work_mode), 100) == ESP_OK &&
            reg_read(ft6336, id_reg, id, sizeof(id), 100) == ESP_OK &&
            id[0] != 0 && id[0] != 0xff && id[5] != 0 && id[5] != 0xff) {
            ESP_LOGI(TAG, "FT6336 panel ID firm=0x%02x vendor=0x%02x", id[3], id[5]);
            if (id[3] == 0x12 && id[5] == 0x11)
                ESP_RETURN_ON_ERROR(apply_ili9342e_init(), TAG, "ILI9342E panel sequence");
        } else {
            ESP_LOGW(TAG, "FT6336 panel ID unavailable; using baseline ILI9341 init");
        }
        s_touch = ft6336;
    }
    ESP_RETURN_ON_ERROR(lcd_cmd(0x21, NULL, 0), TAG, "LCD invert on");
    ESP_RETURN_ON_ERROR(lcd_cmd(0x29, NULL, 0), TAG, "LCD display on");
    return ESP_OK;
}

static esp_err_t lcd_flush(void)
{
    const uint8_t col[4] = {0, 0, (LCD_WIDTH - 1) >> 8, (LCD_WIDTH - 1) & 0xff};
    const uint8_t row[4] = {0, 0, (LCD_HEIGHT - 1) >> 8, (LCD_HEIGHT - 1) & 0xff};
    ESP_RETURN_ON_ERROR(lcd_cmd(0x2a, col, sizeof(col)), TAG, "LCD column window");
    ESP_RETURN_ON_ERROR(lcd_cmd(0x2b, row, sizeof(row)), TAG, "LCD row window");
    ESP_RETURN_ON_ERROR(lcd_cmd(0x2c, NULL, 0), TAG, "LCD RAM write");
    ESP_RETURN_ON_ERROR(gpio_set_level(LCD_DC, 1), TAG, "LCD data mode");
    /* Keep each RAMWR data transaction within the SPI hardware limit. */
    const size_t stripe = LCD_WIDTH * 4;
    for (size_t i = 0; i < LCD_WIDTH * LCD_HEIGHT; i += stripe) {
        spi_transaction_t t = {0};
        t.length = stripe * sizeof(uint16_t) * 8;
        t.tx_buffer = s_frame + i;
        ESP_RETURN_ON_ERROR(spi_device_transmit(s_lcd, &t), TAG, "LCD pixel stripe");
    }
    return ESP_OK;
}

/* 5x7 glyphs used by the warning and activity cues. */
static const uint8_t *glyph(char c)
{
    static const uint8_t blank[5] = {0,0,0,0,0};
    static const uint8_t letters[26][5] = {
        ['A'-'A'] = {0x7e,0x11,0x11,0x11,0x7e},
        ['B'-'A'] = {0x7f,0x49,0x49,0x49,0x36},
        ['C'-'A'] = {0x3e,0x41,0x41,0x41,0x22},
        ['D'-'A'] = {0x7f,0x41,0x41,0x22,0x1c},
        ['E'-'A'] = {0x7f,0x49,0x49,0x49,0x41},
        ['F'-'A'] = {0x7f,9,9,9,1},
        ['G'-'A'] = {0x3e,0x41,0x49,0x49,0x7a},
        ['H'-'A'] = {0x7f,8,8,8,0x7f},
        ['I'-'A'] = {0,0x41,0x7f,0x41,0},
        ['K'-'A'] = {0x7f,8,0x14,0x22,0x41},
        ['L'-'A'] = {0x7f,0x40,0x40,0x40,0x40},
        ['M'-'A'] = {0x7f,2,0x0c,2,0x7f},
        ['N'-'A'] = {0x7f,4,8,0x10,0x7f},
        ['O'-'A'] = {0x3e,0x41,0x41,0x41,0x3e},
        ['P'-'A'] = {0x7f,9,9,9,6},
        ['R'-'A'] = {0x7f,9,0x19,0x29,0x46},
        ['S'-'A'] = {0x46,0x49,0x49,0x49,0x31},
        ['T'-'A'] = {1,1,0x7f,1,1},
        ['U'-'A'] = {0x3f,0x40,0x40,0x40,0x3f},
        ['V'-'A'] = {0x1f,0x20,0x40,0x20,0x1f},
        ['W'-'A'] = {0x3f,0x40,0x38,0x40,0x3f},
        ['X'-'A'] = {0x63,0x14,8,0x14,0x63},
        ['Y'-'A'] = {0x03,0x04,0x78,0x04,0x03},
    };
    if (c >= 'A' && c <= 'Z') return letters[c-'A'];
    if (c == '-') { static const uint8_t dash[5]={8,8,8,8,8}; return dash; }
    return blank;
}

static void draw_text(int x, int y, const char *text, unsigned scale, uint16_t color)
{
    for (; *text; ++text, x += (int)(6 * scale)) {
        const uint8_t *g = glyph(*text);
        for (unsigned col = 0; col < 5; ++col) {
            for (unsigned row = 0; row < 7; ++row) {
                if ((g[col] >> row) & 1u) {
                    for (unsigned dy = 0; dy < scale; ++dy)
                        for (unsigned dx = 0; dx < scale; ++dx) {
                            const int px = x + (int)(col * scale + dx);
                            const int py = y + (int)(row * scale + dy);
                            if (px >= 0 && px < LCD_WIDTH && py >= 0 && py < LCD_HEIGHT) {
                                /* INVON is required by the K151 panel; send inverted RGB565, MSB first. */
                                const uint16_t inverted = (uint16_t)~color;
                                s_frame[py * LCD_WIDTH + px] = (uint16_t)((inverted << 8) | (inverted >> 8));
                            }
                        }
                }
            }
        }
    }
}

bool board_ambient_light(uint16_t *ch0, uint16_t *ch1)
{
    if (!s_ltr_ready || !ch0 || !ch1) return false;
    uint8_t raw[4], status = 0;
    /* Put just ALS in standby, discard any previous sample, then acquire at
       1x gain with 100 ms integration and 100 ms repetition. PS is untouched. */
    if (reg_write(s_ltr, 0x80, 0x00) != ESP_OK ||
        reg_read(s_ltr, 0x88, raw, sizeof(raw), 50) != ESP_OK ||
        reg_write(s_ltr, 0x85, 0x01) != ESP_OK)
        return false;
    bool valid = false;
    if (reg_write(s_ltr, 0x80, 0x01) == ESP_OK) {
        vTaskDelay(pdMS_TO_TICKS(120));
        for (unsigned attempt = 0; attempt < 10; ++attempt) {
            if (reg_read(s_ltr, 0x8c, &status, 1, 50) != ESP_OK) break;
            if ((status & 0x84u) == 0x04u) { /* new, valid ALS data */
                valid = reg_read(s_ltr, 0x88, raw, sizeof(raw), 50) == ESP_OK;
                break;
            }
            vTaskDelay(pdMS_TO_TICKS(20));
        }
    }
    if (reg_write(s_ltr, 0x80, 0x00) != ESP_OK || !valid) return false;
    *ch1 = (uint16_t)raw[0] | ((uint16_t)raw[1] << 8);
    *ch0 = (uint16_t)raw[2] | ((uint16_t)raw[3] << 8);
    return true;
}

static bool poll_ltr(uint16_t *counts)
{
    if (!s_ltr_ready || !counts) return false;
    uint8_t status = 0, raw[2] = {0,0};
    if (reg_read(s_ltr, 0x8c, &status, 1, 50) != ESP_OK || !(status & 1u) ||
        reg_read(s_ltr, LTR_COUNTS_REG, raw, sizeof(raw), 50) != ESP_OK)
        return false;
    if (raw[1] & 0x80u) return false; /* saturation flag, not count data */
    *counts = (uint16_t)raw[0] | ((uint16_t)(raw[1] & 0x07u) << 8);
    return true;
}

bool board_init(void)
{
    screen_lock = xSemaphoreCreateMutex();
    if (!screen_lock) return false;
    /* PY32 VM EN is the first peripheral touched after the bus comes up. */
    if (init_i2c_bus() != ESP_OK) return false;
    if (!init_py32_servo_gate()) return false;
    if (init_power_and_io() != ESP_OK) return false;
    if (init_lcd() != ESP_OK) return false;
    /* Catch unexpected changes during PMIC/expander/panel bring-up before ready. */
    if (!verify_py32_vm_en_low()) return false;
    memcpy(s_frame, idle_portrait, sizeof(s_frame));
    portrait_visible = lcd_flush() == ESP_OK;
    if (!portrait_visible) return false;
    ESP_LOGI(TAG, "LCD panel initialised; boot frame transmitted");
    extern bool speaker_init(i2c_master_bus_handle_t);
    return speaker_init(s_i2c);
}

/* AXP2101 DLDO1 supplies only the CoreS3 LCD backlight. Change its
 * programmed rail voltage; do not enter ESP32 or panel sleep. */
static bool backlight_set(uint8_t level)
{
    if (!s_axp || reg_write(s_axp, LCD_BACKLIGHT_REG, level) != ESP_OK) return false;
    screen_dimmed = level == LCD_BACKLIGHT_DIM;
    return true;
}

/* Called once on a touch-down edge. A wake touch is consumed by the caller,
 * so it cannot also become a tap or a hold-to-speak gesture. */
bool board_touch_activity(void)
{
    if (!xSemaphoreTake(screen_lock, pdMS_TO_TICKS(100))) return false;
    const bool woke = screen_dimmed;
    last_activity_s = current_uptime_s;
    if (woke) (void)backlight_set(LCD_BACKLIGHT_FULL);
    xSemaphoreGive(screen_lock);
    return woke;
}

/* Frame transitions hold screen_lock. Readers must see revocation before the warning
 * transfer, without waiting on that transfer or the periodic sensor poll. */
static atomic_uint room_phase;
static atomic_bool remote_visible;
/* An RX shutdown warning survives consent revocation and sensor warnings. */
static atomic_bool rc2_mic_pending;
/* Protected by screen_lock; updated by the existing sensor sampler only. */
static bool panel_inputs_healthy;

bool board_remote_shown(void) { return atomic_load(&remote_visible); }
void board_remote_hide(void) { atomic_store(&remote_visible, false); }
void board_rc2_mic_pending(bool pending) { atomic_store(&rc2_mic_pending, pending); }

static bool show_remote(bool active_console)
{
    if (!xSemaphoreTake(screen_lock, pdMS_TO_TICKS(100))) return false;
    if (atomic_load(&rc2_mic_pending) || (active_console && board_remote_shown())) {
        xSemaphoreGive(screen_lock);
        return false;
    }
    bool ok = false;
    if (panel_inputs_healthy && atomic_load(&room_phase) == PHASE_NONE) {
        last_activity_s = current_uptime_s;
        if (screen_dimmed && !backlight_set(LCD_BACKLIGHT_FULL)) {
            xSemaphoreGive(screen_lock);
            return false;
        }
        portrait_visible = false;
        memset(s_frame, 0xff, sizeof(s_frame));
        draw_text(40, 70, "REMOTE", 4, active_console ? 0xffe0 : 0xffff);
        draw_text(40, 120, active_console ? "CAM MIC ACCESS" : "MEDIA OFF", active_console ? 3 : 4, 0xffff);
        ok = lcd_flush() == ESP_OK;
    }
    atomic_store(&remote_visible, ok);
    xSemaphoreGive(screen_lock);
    return ok;
}
bool board_remote_show(void) { return show_remote(false); }
bool board_rc2_show(void) { return show_remote(true); }
extern const uint8_t flatline_frame[] __asm__("_binary_flatline_rgb565_start");
static int tri(unsigned t, unsigned period) {t%=period; return (int)(t<period/2?t:period-t);}
static void pixel(unsigned x,unsigned y,uint16_t col) {
    if(x>=320||y>=240)return;
    uint8_t *p=(uint8_t*)s_frame+(320*y+x)*2;p[0]=col>>8;p[1]=col;
}
bool board_room_active(enum room_phase phase) {
    return atomic_load(&room_phase)==phase;
}
bool board_room_frame(unsigned agent,enum room_phase previous,enum room_phase phase,unsigned frame) {
    if(!xSemaphoreTake(screen_lock,pdMS_TO_TICKS(500)))return false;
    if(atomic_load(&rc2_mic_pending) || !board_room_active(previous)) {
        xSemaphoreGive(screen_lock); return false;
    }
    board_remote_hide();
    last_activity_s=current_uptime_s;
    if(screen_dimmed)(void)backlight_set(LCD_BACKLIGHT_FULL);
    uint16_t counts=0; uint8_t touches=0;
    bool healthy=poll_ltr(&counts)&&s_touch&&reg_read(s_touch,2,&touches,1,50)==ESP_OK&&touches<=1;
    bool ok=false;
    if(healthy){
        memcpy(s_frame,agent?flatline_frame:idle_portrait,sizeof(s_frame));
        uint16_t colour=agent?0x47d0:0x4dff;
        unsigned sweep=26+frame*9%170;
        if(agent){
            for(unsigned x=12;x<308;x+=2)pixel(x,sweep,0x2368);
            for(unsigned x=12;x<308;x++){
                unsigned y=199+(phase==4?tri(x+7*frame,38):tri(x+4*frame,52)/3);
                pixel(x,y,colour);pixel(x,y+9,0x2368);
            }
        } else {
            for(unsigned x=15;x<305;x++){
                unsigned y=207+tri(x+6*frame,60)/6;
                if(phase==4)y+=tri(x+13*frame,24)/2;
                pixel(x,y,colour);
            }
        }
        for(unsigned y=223;y<240;y++)for(unsigned x=0;x<320;x++)pixel(x,y,0x0842);
        draw_text(8,226,agent?"DIXIE":"WINTERMUTE",2,colour);
        draw_text(188,226,phase==1?"LISTENING":phase==4?"SPEAKING":phase==3?"FOLLOW UP":"WORKING",2,0xffff);
        ok=lcd_flush()==ESP_OK;
    }
    portrait_visible=false;
    atomic_store(&room_phase,ok?phase:PHASE_NONE);
    xSemaphoreGive(screen_lock);return ok;
}
void board_room_end(void) {
    /* Only the synchronous control task can publish a room phase. */
    atomic_store(&room_phase,PHASE_NONE);
}

void board_tick(uint32_t uptime_s)
{
    if (!xSemaphoreTake(screen_lock,0)) return;
    current_uptime_s = uptime_s;
    if (!last_animation_s) last_animation_s = uptime_s;
    static uint32_t last_log_s;
    uint16_t counts = 0;
    const bool count_valid = poll_ltr(&counts);
    if (!count_valid) atomic_store(&room_phase,PHASE_NONE);
    uint8_t touches=0; bool touch_valid=s_touch && reg_read(s_touch,0x02,&touches,1,50)==ESP_OK && touches<=1;
    panel_inputs_healthy = count_valid && touch_valid && touches == 0;
    if (!panel_inputs_healthy) board_remote_hide();
    const bool shown = board_remote_shown();
    const bool mic_warning = !shown && atomic_load(&rc2_mic_pending);
    if (count_valid && touch_valid && !mic_warning) {
        if (!shown && board_room_active(PHASE_NONE) && uptime_s - last_activity_s >= IDLE_DIM_AFTER_S && !screen_dimmed)
            (void)backlight_set(LCD_BACKLIGHT_DIM);
        if (!shown && board_room_active(PHASE_NONE) && !screen_dimmed && portrait_visible &&
            uptime_s - last_animation_s >= 4) {
            memcpy(s_frame, idle_portrait, sizeof(s_frame));
            /* A tiny breathing glint in the lower-right margin; preserve the
             * portrait and labels by rebuilding each frame from the source. */
            const unsigned pulse = (uptime_s / 4) % 3;
            for (unsigned i = 0; i <= pulse; ++i) pixel(302 + i, 216 + pulse - i, 0x7fff);
            if (lcd_flush() == ESP_OK) last_animation_s = uptime_s;
            else ESP_LOGE(TAG, "LCD idle animation transfer failed");
        }
        if (!portrait_visible && board_room_active(PHASE_NONE) && !shown) {
            memcpy(s_frame, idle_portrait, sizeof(s_frame));
            portrait_visible = lcd_flush() == ESP_OK;
            if (portrait_visible) ESP_LOGI(TAG, "LCD idle portrait transmitted");
            else ESP_LOGE(TAG, "LCD idle portrait draw failed; will retry");
        }
    } else {
        /* Keep diagnostic warnings readable; only the display backlight changes. */
        if (screen_dimmed) (void)backlight_set(LCD_BACKLIGHT_FULL);
        if (count_valid) atomic_store(&room_phase,PHASE_NONE);
        portrait_visible = false;
        /* Compose warnings on their own blank frame. */
        memset(s_frame, 0xff, sizeof(s_frame));
        if (mic_warning) draw_text(30, 90, "MIC MAY BE ON", 3, 0xffe0);
        if (!count_valid) draw_text(42, 158, "LTR COUNT --", 2, 0xffe0);
        if (!touch_valid) draw_text(42, 190, "TOUCH --", 2, 0xffff);
        if (lcd_flush() != ESP_OK) ESP_LOGE(TAG, "LCD refresh failed");
    }
    if (uptime_s != last_log_s) {
        last_log_s = uptime_s;
        if (count_valid) ESP_LOGI(TAG, "uptime_s=%lu ltr553_counts=%u", (unsigned long)uptime_s, (unsigned)counts);
        else ESP_LOGI(TAG, "uptime_s=%lu ltr553_counts=unavailable", (unsigned long)uptime_s);
    }
    xSemaphoreGive(screen_lock);
}

/* Serial command task holds the display until the one-shot activity ends. */
bool board_look_cue(bool camera) {
    if (!xSemaphoreTake(screen_lock,pdMS_TO_TICKS(500))) return false;
    if (atomic_load(&rc2_mic_pending)) { xSemaphoreGive(screen_lock); return false; }
    board_remote_hide();
    last_activity_s=current_uptime_s;
    if(screen_dimmed)(void)backlight_set(LCD_BACKLIGHT_FULL);
    atomic_store(&room_phase,PHASE_NONE);
    portrait_visible = false;
    memset(s_frame,0xff,sizeof(s_frame));
    draw_text(30,80,camera ? "CAMERA ON" : "MOVING",4,0xffe0);
    if (lcd_flush()==ESP_OK) return true;
    xSemaphoreGive(screen_lock);
    return false;
}
void board_look_end(void) { xSemaphoreGive(screen_lock); }

/* Query paths share the same verified live peripheral state as the display. */
bool board_proximity_status(uint16_t *counts, bool *saturated)
{
    if (saturated) *saturated = false;
    return poll_ltr(counts);
}

i2c_master_bus_handle_t board_bus(void) { return s_i2c; }
