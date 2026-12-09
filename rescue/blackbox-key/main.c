// SPDX-License-Identifier: GPL-3.0-only
// BlackBox USB_KEY handoff for a Seeed XIAO RP2040.
//
// The mask ROM of the JieLi AC791N enters USB UBOOT (4C4A:8057) when it sees key 0x16EF on D+/D-
// at power-on, even if the flash bootloader is garbage. OpenPocket through v42 wrote from 0x4000
// and, on BlackBox V22/V23, overwrote the bootloader tail [0x4000, 0x5CA0), so the ROM jumps into
// that tail and Windows sees no USB device at all.
//
// This firmware only does the key and the 1 ms calibration pulses, then flips a USB mux so the
// PC's own host owns D+/D-. tools/uboot_rescue.py (RESCUE.bat) writes the flash. There is no
// erase and no write in this file: FB01, FB02, FB04 and FC12 are not implemented, on purpose.
//
// Timing and polarity follow kurogedelic/FM-1-transporter (MIT), which was proven on the same
// chip in the FM-1: D+ = clock, D- = data. tools/usb_key.py is the same spec.
//
// Wiring (also docs/RESCUE-WINDOWS.md):
//   GP0 / D6  pedalside D+ through the mux (TS3USB221 port 1)
//   GP1 / D7  pedalside D-
//   GP2 / D8  mux S: low = this board, high = the PC
//   GND common. Pedal VBUS is NOT connected. The pedal runs on its battery.

#include <stdio.h>

#include "hardware/clocks.h"
#include "hardware/gpio.h"
#include "hardware/pio.h"
#include "pico/stdlib.h"

#include "usb_key.pio.h"

#define USB_KEY_WORD 0x16EF
#define PIO_HZ 1000000
#define KEY_PACKET_US 340
#define GAP_PROBES 4
#define GAP_PROBE_SPACING_US 35
#define ACK_PROBE_LOWS 2
#define DP_HIGH_TIMEOUT_MS 500
#define PULSE_SAMPLE_US 100
#define PULSE_LOW_SAMPLES 3
#define HANDOFF_PULSE_MS 6000
#define CAL_DONE_MIN_MS 1000

#define PIN_DP 0
#define PIN_DM 1
#define MUX_PIN 2
#define MUX_KEY 0
#define MUX_PC 1

// XIAO RP2040 RGB, active low.
#define LED_R 17
#define LED_G 16
#define LED_B 25
#define LED_ON 0

static PIO pio = pio0;
static uint sm_key, sm_sof, off_key, off_sof;

static void rgb(bool r, bool g, bool b) {
    gpio_put(LED_R, LED_ON ? r : !r);
    gpio_put(LED_G, LED_ON ? g : !g);
    gpio_put(LED_B, LED_ON ? b : !b);
}

static void mux_select(int side) { gpio_put(MUX_PIN, side); }

static void pad_setup(uint pin) {
    gpio_set_drive_strength(pin, GPIO_DRIVE_STRENGTH_2MA);
    gpio_set_slew_rate(pin, GPIO_SLEW_RATE_SLOW);
    gpio_set_pulls(pin, false, true);
}

static void release_bus(void) {
    pio_sm_set_enabled(pio, sm_key, false);
    pio_sm_set_enabled(pio, sm_sof, false);
    const uint pins[] = {PIN_DP, PIN_DM};
    for (uint i = 0; i < 2; i++) {
        uint pin = pins[i];
        gpio_set_function(pin, GPIO_FUNC_SIO);
        gpio_set_dir(pin, GPIO_IN);
        gpio_put(pin, 0);
        gpio_set_outover(pin, GPIO_OVERRIDE_NORMAL);
        gpio_set_oeover(pin, GPIO_OVERRIDE_NORMAL);
        gpio_set_inover(pin, GPIO_OVERRIDE_NORMAL);
    }
}

// The mux moves to the PC first, while the pulses are still running, and only then are the pins
// released. The other order leaves the ROM with neither pulses nor a host, and it boots flash.
static void handoff_to_pc(void) {
    mux_select(MUX_PC);
    sleep_us(50);
    release_bus();
    rgb(false, false, true);
    printf("mux=pc\n");
}

static bool dp(void) { return gpio_get(PIN_DP); }
static bool dm(void) { return gpio_get(PIN_DM); }

static bool probe_high(uint pin) {
    gpio_set_function(pin, GPIO_FUNC_SIO);
    gpio_put(pin, 1);
    gpio_set_dir(pin, GPIO_OUT);
    busy_wait_us_32(2);
    bool v = gpio_get(pin);
    gpio_set_dir(pin, GPIO_IN);
    gpio_put(pin, 0);
    return v;
}

static void key_start(void) {
    pio_sm_set_enabled(pio, sm_key, false);
    pio_sm_config c = usb_key_pp_program_get_default_config(off_key);
    sm_config_set_set_pins(&c, PIN_DP, 2);
    sm_config_set_out_pins(&c, PIN_DM, 1);
    sm_config_set_sideset_pins(&c, PIN_DP);
    sm_config_set_out_shift(&c, false, false, 32);          // shift left: MSB of the word first
    sm_config_set_clkdiv(&c, (float)clock_get_hz(clk_sys) / PIO_HZ);
    pio_sm_init(pio, sm_key, off_key, &c);
    uint32_t mask = (1u << PIN_DP) | (1u << PIN_DM);
    pio_sm_set_pins_with_mask(pio, sm_key, 0, mask);
    pio_sm_set_pindirs_with_mask(pio, sm_key, 0, mask);
    pio_sm_clear_fifos(pio, sm_key);
    pio_sm_set_enabled(pio, sm_key, true);
}

static void key_send_packet(void) {
    pio_gpio_init(pio, PIN_DP);
    pio_gpio_init(pio, PIN_DM);
    pio_sm_put_blocking(pio, sm_key, (uint32_t)USB_KEY_WORD << 16);
    sleep_us(KEY_PACKET_US);
}

static int gap_sense(bool *alive) {
    int lows = 0;
    int dp_highs = 0;
    for (int i = 0; i < GAP_PROBES; i++) {
        sleep_us(GAP_PROBE_SPACING_US);
        if (dp()) {
            if (++dp_highs >= 2) return 2;
        } else {
            dp_highs = 0;
        }
        if (probe_high(PIN_DM)) {
            *alive = true;
            lows = 0;
        } else if (*alive && ++lows >= ACK_PROBE_LOWS) {
            return 1;
        }
    }
    return 0;
}

static void pulse_start(void) {
    gpio_set_drive_strength(PIN_DP, GPIO_DRIVE_STRENGTH_8MA);
    pio_gpio_init(pio, PIN_DP);
    pio_sm_config c = sof_pulse_program_get_default_config(off_sof);
    sm_config_set_set_pins(&c, PIN_DP, 1);
    sm_config_set_clkdiv(&c, (float)clock_get_hz(clk_sys) / PIO_HZ);
    pio_sm_init(pio, sm_sof, off_sof, &c);
    pio_sm_set_pins_with_mask(pio, sm_sof, 0, 1u << PIN_DP);
    pio_sm_set_pindirs_with_mask(pio, sm_sof, 0, 1u << PIN_DP);
    pio_sm_set_enabled(pio, sm_sof, true);
}

static bool wait_dp_high(uint32_t timeout_ms) {
    uint64_t deadline = time_us_64() + (uint64_t)timeout_ms * 1000;
    int highs = 0;
    int dm_highs = 0;
    while (time_us_64() < deadline) {
        if (dp()) {
            if (++highs >= 5) return true;
        } else {
            highs = 0;
        }
        if (dm()) {
            if (++dm_highs == 5) printf("D- is high, not D+. The two data wires are swapped.\n");
        } else {
            dm_highs = 0;
        }
        sleep_us(50);
    }
    return false;
}

static void pulse_phase(void) {
    printf("pulsing\n");
    pulse_start();
    uint64_t start = time_us_64();
    uint32_t low_samples = 0;
    for (;;) {
        sleep_us(PULSE_SAMPLE_US);
        uint64_t elapsed = time_us_64() - start;
        if (!dp()) {
            if (++low_samples == PULSE_LOW_SAMPLES && elapsed >= (uint64_t)CAL_DONE_MIN_MS * 1000) {
                printf("cal-done %llu ms\n", (unsigned long long)(elapsed / 1000));
                return;
            }
        } else {
            low_samples = 0;
        }
        if (elapsed >= (uint64_t)HANDOFF_PULSE_MS * 1000) {
            printf("pulse-timeout %d ms\n", HANDOFF_PULSE_MS);
            return;
        }
    }
}

static void key_until_ack(void) {
    bool alive = false;
    uint32_t packets = 0;
    key_start();
    printf("keying 0x%04X\n", USB_KEY_WORD);
    for (;;) {
        key_send_packet();
        packets++;
        int s = gap_sense(&alive);
        if (!s) {
            if ((packets % 4000u) == 0) {
                rgb(true, false, false);
                printf("keying packets=%lu\n", (unsigned long)packets);
            }
            continue;
        }
        release_bus();
        printf("ack packets=%lu\n", (unsigned long)packets);
        rgb(true, true, false);
        if (s == 2 || wait_dp_high(DP_HIGH_TIMEOUT_MS)) {
            printf("dp-high\n");
            pulse_phase();
            return;
        }
        printf("false-ack\n");
        alive = false;
        key_start();
    }
}

int main(void) {
    stdio_init_all();
    gpio_init(LED_R);
    gpio_set_dir(LED_R, GPIO_OUT);
    gpio_init(LED_G);
    gpio_set_dir(LED_G, GPIO_OUT);
    gpio_init(LED_B);
    gpio_set_dir(LED_B, GPIO_OUT);
    rgb(false, false, false);

    gpio_init(MUX_PIN);
    gpio_set_dir(MUX_PIN, GPIO_OUT);
    mux_select(MUX_KEY);

    gpio_init(PIN_DP);
    gpio_init(PIN_DM);
    pad_setup(PIN_DP);
    pad_setup(PIN_DM);

    off_key = pio_add_program(pio, &usb_key_pp_program);
    off_sof = pio_add_program(pio, &sof_pulse_program);
    sm_key = pio_claim_unused_sm(pio, true);
    sm_sof = pio_claim_unused_sm(pio, true);
    release_bus();

    printf("BLACKBOX-KEY 1\n");
    printf("Pedal OFF, battery charged, VBUS not connected. Switch the pedal ON now.\n");
    key_until_ack();
    handoff_to_pc();
    printf("PC should see USB 4C4A:8057. RESCUE.bat can run. Reset this board to key again.\n");
    for (;;) {
        sleep_ms(1000);
        printf("holding mux=pc\n");
    }
}
