#!/bin/sh
# Gadgetry status LED for a Raspberry Pi (or any Linux board with libgpiod). EXAMPLE, UNTESTED ON REAL HARDWARE.
#
# Gadgetry's background service runs this script every time its status changes, with the state as the last
# argument (also in $GADGETRY_STATE, with $GADGETRY_DEVICE and $GADGETRY_MESSAGE):
#
#     idle       LED off                    nothing connected
#     waiting    slow blue blink            device seen, getting ready      (red/green LED: slow yellow)
#     working    yellow/blue blink          don't unplug                    (red/green LED: yellow blink)
#     done       solid green                safe to unplug
#     error      solid red                  something went wrong (gadgetry runs shows what)
#     attention  fast red blink             needs you: unlock the phone, tap Allow
#
# Gadgetry stops the previous run of this script (SIGTERM to its process group) before starting the next one, so
# it may loop forever to blink. Nothing here needs root if the user is in the `gpio` group (Raspberry Pi OS).
#
# Install:  sudo install -m 755 led-hook.example.sh /usr/local/bin/gadgetry-led
# Then put the command in ~/.config/gadgetry/automations.json:
#     "indicator": {"command": "/usr/local/bin/gadgetry-led", "state_file": null}
# and try each state without plugging anything in:  gadgetry indicator test done
#
# Needs the `gpioset` command (Debian/Raspberry Pi OS package `gpiod`). Works with libgpiod v1 (Bookworm) and v2.

STATE=${1:-${GADGETRY_STATE:-idle}}

# ---- your wiring (BCM GPIO numbers, not physical pin numbers) -------------------------------------------------
CHIP=${GADGETRY_GPIO_CHIP:-gpiochip0}     # Raspberry Pi 5: also gpiochip0 on current kernels (check `gpiodetect`)
RED=${GADGETRY_LED_RED:-17}               # GPIO17 = physical pin 11
GREEN=${GADGETRY_LED_GREEN:-27}           # GPIO27 = physical pin 13
BLUE=${GADGETRY_LED_BLUE:-22}             # GPIO22 = physical pin 15; set to "" for a two-colour red/green LED
ON=${GADGETRY_LED_ON:-1}                  # 1 for common-cathode / separate LEDs to GND; 0 for common-anode RGB
# -----------------------------------------------------------------------------------------------------------------

OFF=$((1 - ON))
if gpioset --version 2>/dev/null | grep -q ' v1\.'; then V1=1; else V1=; fi
HOLD=

lvl() { [ "$1" = 1 ] && echo "$ON" || echo "$OFF"; }

hold() {            # hold: red green blue (each 0/1), in the background until release
    set -- "$RED=$(lvl "$1")" "$GREEN=$(lvl "$2")" ${BLUE:+"$BLUE=$(lvl "$3")"}
    if [ -n "$V1" ]; then
        gpioset --mode=signal "$CHIP" "$@" &
    else
        gpioset -c "$CHIP" "$@" &
    fi
    HOLD=$!
}

release() {
    if [ -n "$HOLD" ]; then kill "$HOLD" 2>/dev/null; wait "$HOLD" 2>/dev/null; HOLD=; fi
}

trap 'release; exit 0' TERM INT HUP

solid() {           # solid: red green blue -- stays until Gadgetry sends the next state
    hold "$1" "$2" "$3"
    wait "$HOLD"
}

blink() {           # blink: red green blue seconds  [red2 green2 blue2 for the second half; default off]
    while :; do
        hold "$1" "$2" "$3"; sleep "$4"; release
        hold "${5:-0}" "${6:-0}" "${7:-0}"; sleep "$4"; release
    done
}

case "$STATE" in
    idle)      solid 0 0 0 ;;
    waiting)   if [ -n "$BLUE" ]; then blink 0 0 1 1.0; else blink 1 1 0 1.0; fi ;;
    working)   if [ -n "$BLUE" ]; then blink 1 1 0 0.4 0 0 1; else blink 1 1 0 0.4; fi ;;
    done)      solid 0 1 0 ;;
    error)     solid 1 0 0 ;;
    attention) blink 1 0 0 0.25 ;;
    *)         solid 0 0 0 ;;
esac
