cmake_minimum_required(VERSION 3.13)

# PICO_SDK_PATH must point at a pico-sdk checkout (2.0 or 2.1; RP2040, not RP2350).
include(pico_sdk_import.cmake)

project(blackbox_key C CXX ASM)
pico_sdk_init()

add_executable(blackbox_key main.c)
pico_generate_pio_header(blackbox_key ${CMAKE_CURRENT_LIST_DIR}/usb_key.pio)
target_link_libraries(blackbox_key pico_stdlib hardware_pio)
pico_enable_stdio_usb(blackbox_key 1)
pico_enable_stdio_uart(blackbox_key 0)
pico_add_extra_outputs(blackbox_key)
