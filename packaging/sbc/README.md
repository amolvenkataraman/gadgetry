# Gadgetry on a single-board computer: plug in, wait for green, unplug

A Raspberry Pi (or any small Linux board) with Gadgetry's background service and one LED makes a box anyone can
use: plug in a phone, an SD card or a GoPro, wait until the light is green, unplug. The photos are copied (and,
if you set it up, the phone backed up) without a screen, a keyboard or a password.

> **Untested on real boards.** The service, its rules and the LED hook are tested on a laptop against fake
> devices and a fake hook. The wiring, the polkit rules and the headless mounting below follow the
> documentation of Raspberry Pi OS, libgpiod, polkit and UDisks, but nobody has built this box yet. Expect to
> adjust small things the first time.

## What the light means

| State | LED (example hook) | Meaning |
|---|---|---|
| idle | off | nothing connected (or nothing to do for what is connected) |
| waiting | slow blue blink | a device was seen; getting ready |
| working | yellow/blue blink | copying or backing up: **don't unplug** |
| done | solid green | finished: **safe to unplug** |
| error | solid red | something failed; `gadgetry runs` says what |
| attention | fast red blink | the person has to do something: unlock the phone, tap **Allow** |

With several devices plugged in, the light shows the most urgent one: green only when everything is done.
After a card has been ejected it stays green for 5 minutes (the board can't tell when it is pulled out); the
next device plugged in clears it.

## 1. The board

Raspberry Pi OS Lite (Bookworm or newer), 64-bit, any Pi with USB host ports. A Pi 4 or 5 is plenty; a Pi Zero
2 W works but copies slowly. Store the photos on a USB disk or a network share, not on the Pi's SD card.

```sh
sudo apt install python3-gi gir1.2-glib-2.0 adb udisks2 gvfs-backends gvfs-fuse gpiod exiftool ffmpeg
sudo dpkg -i gadgetry_*_all.deb        # or clone the repository and run `python3 /path/to/checkout/gadgetry ...`
```

GTK isn't needed: `gadgetry daemon --headless` never imports it. `gvfs-backends` is only for phones in
file-transfer mode (MTP) and cameras; leave it out if you only use cards and phones with USB debugging.

## 2. Run the service as your user, from boot

```sh
mkdir -p ~/.config/systemd/user
cp /usr/lib/systemd/user/gadgetry-daemon.service ~/.config/systemd/user/   # or packaging/systemd/ from the repo
systemctl --user daemon-reload
systemctl --user enable --now gadgetry-daemon
sudo loginctl enable-linger "$USER"      # keep your user services running without anyone logged in
journalctl --user -u gadgetry-daemon -f  # watch it
```

A user service (with linger) is the recommended way: it has a user D-Bus session, which gvfs (MTP phones,
cameras) needs. Only one service can run per user; a second `gadgetry daemon` refuses to start.

**Alternative: a system service with its own user.** Create the user (`sudo adduser --system --group
--home /var/lib/gadgetry gadgetry`, then `sudo usermod -aG plugdev,gpio gadgetry`), copy the unit to
`/etc/systemd/system/gadgetry-daemon.service`, add `User=gadgetry` and `Group=gadgetry` under `[Service]`, change
`WantedBy=` to `multi-user.target`, and enable it with `sudo systemctl enable --now gadgetry-daemon`. Without a
user session there is no gvfs, so MTP phones and PTP cameras won't be seen; cards, GoPros and phones with USB
debugging work. Put the rules in `/var/lib/gadgetry/.config/gadgetry/automations.json`.

## 3. Permissions (no password prompts on a headless box)

**Cards and USB drives.** Nobody is "logged in at the seat", so UDisks asks polkit for an administrator password
before mounting or ejecting, which nobody can type. Allow it for your user (polkit 0.106+, `polkitd` on
Bookworm reads JavaScript rules):

```js
// /etc/polkit-1/rules.d/50-gadgetry.rules
polkit.addRule(function (action, subject) {
    var ok = ["org.freedesktop.udisks2.filesystem-mount",
              "org.freedesktop.udisks2.filesystem-mount-other-seat",
              "org.freedesktop.udisks2.eject-media",
              "org.freedesktop.udisks2.eject-media-other-seat",
              "org.freedesktop.udisks2.power-off-drive",
              "org.freedesktop.udisks2.power-off-drive-other-seat"];
    if (ok.indexOf(action.id) >= 0 && subject.user == "pi") {   // your user (or "gadgetry")
        return polkit.Result.YES;
    }
});
```

Older systems with polkit 0.105 (`pkla` files) use `/etc/polkit-1/localauthority/50-local.d/gadgetry.pkla`
with `[gadgetry]`, `Identity=unix-user:pi`, `Action=` the same ids separated by `;`, and `ResultAny=yes`.
Formatting is never allowed this way, and automations can't format anyway.

**Phones (adb).** A udev rule that gives the `plugdev` group the phone's USB debugging interface (the desktop's
`TAG+="uaccess"` only works for someone sitting at the screen):

```sh
echo 'SUBSYSTEM=="usb", ENV{ID_USB_INTERFACES}=="*:ff420?:*", MODE="0660", GROUP="plugdev"' \
  | sudo tee /etc/udev/rules.d/51-android.rules
sudo usermod -aG plugdev "$USER" && sudo udevadm control --reload-rules
```

The first time a phone is plugged in, it asks "Allow USB debugging?" for this board's key: tick **Always allow
from this computer**. Until then the light blinks red (attention).

**GPIO.** Your user must be in the `gpio` group (it is by default on Raspberry Pi OS).

**GoPro over USB (GoPro Connect).** The camera appears as a USB network device and needs DHCP on it.
NetworkManager (Raspberry Pi OS Bookworm's default) does that by itself.

## 4. Rules

Make the rules on the board (or copy `~/.config/gadgetry/automations.json` from your desktop):

```sh
# any SD card: copy photos and videos to the USB disk, then eject
gadgetry rules add --kind card --id '*' --name "SD card" \
  --task import:dest=/mnt/photos --task eject
# Grandma's phone (adb serial from `gadgetry devices`): back up messages, calls and contacts
gadgetry rules add --kind phone --id R5CT00ABCDE --connection adb --name "Grandma's phone" \
  --task backup:only=messages,calls,contacts,dest=/mnt/backups
# any GoPro: set its clock, copy everything
gadgetry rules add --kind gopro --id '*' --name GoPro --task set_clock --task import:dest=/mnt/photos
gadgetry rules list
gadgetry rules test ID --device card:TEST --path /some/folder   # preview without a device
```

Check a rule on a real device without changing anything: `gadgetry rules test ID` with the device plugged in,
or run the whole service in preview mode once: `gadgetry daemon --headless -n`.

## 5. The LED

`led-hook.example.sh` in this folder drives a red/green or RGB LED with `gpioset` (libgpiod v1 or v2). Install it
and point the service at it:

```sh
sudo install -m 755 led-hook.example.sh /usr/local/bin/gadgetry-led
```

```json
"indicator": {"command": "/usr/local/bin/gadgetry-led", "state_file": null}
```

(in `~/.config/gadgetry/automations.json`, next to `"rules"`), then `systemctl --user restart gadgetry-daemon`
and try every colour: `gadgetry indicator test working`, `... done`, `... error`, `... attention`, `... idle`.

The hook gets the state as its last argument and `GADGETRY_STATE`, `GADGETRY_DEVICE`, `GADGETRY_MESSAGE` in its
environment. It runs without a shell, a short moment (0.4 s) after the last of a burst of changes, and the
previous run is stopped first, so a hook may loop to blink. Anything else works the same way: a buzzer, an
e-paper display, a message to your phone. Scripts can also read the one-line JSON state in
`~/.local/share/gadgetry/autorun-state.json`, or a path of your choice in `"state_file"`.

### Wiring (untested)

- **Separate LEDs or a common-cathode RGB LED:** each GPIO pin → a **330 Ω** resistor (220 Ω to 1 kΩ is fine) →
  the LED's anode (long leg); the cathode (or the RGB LED's common leg) → a GND pin. Keep it under about 8 mA per
  pin; never connect an LED without its resistor.
- **Common-anode RGB LED:** the common leg goes to 3.3 V (pin 1), each colour through its resistor to its GPIO,
  and set `GADGETRY_LED_ON=0` in the hook (low = on).
- Default pins (BCM numbering): red GPIO17 (physical pin 11), green GPIO27 (pin 13), blue GPIO22 (pin 15), GND on
  pin 9 or 14. Change `RED`, `GREEN`, `BLUE` at the top of the script; `BLUE=""` for a two-colour LED (yellow is
  then red + green).
- Check the chip name with `gpiodetect` (`gpiochip0` on current Raspberry Pi kernels, including the Pi 5).

## 6. What it can't do unattended

Automations only run tasks from an allow-list: import, backup, set_clock, gopro_preset, screenshot, apk_backup,
gpx, merge_chapters and eject. Formatting, image restores, debloating or uninstalling apps, settings pushes,
reboots and wipes are refused when the rules are loaded. Deleting photos from a device after importing them
needs `"verify": true` on the import task **and** `"allow_delete_after": true` on the rule, and even then only
verified copies are deleted. Everything is in the run log (`gadgetry runs`) and the device histories
(`gadgetry undo list`).
