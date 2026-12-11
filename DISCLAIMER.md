# Disclaimer

**Read this before installing or running Gadgetry. By using, copying, modifying or distributing this software
you acknowledge and accept everything below.**

## How it was made

The idea, the design and the planning are mine: what Gadgetry should do, how it stays safe, and what it should
refuse to do. Much of the implementation, tests and documentation was written with AI coding agents (Anthropic's
Claude), working to that design. I directed and reviewed the changes and tested the results.

Testing has been thorough, but it is limited to the devices I own or have access to. There are about 450
automated tests, which run against fake versions of each device, and I've used Gadgetry on my own phones, GoPro
and SD cards on Linux. Other phone models, cameras, card readers, and Windows or macOS may behave differently.
How deeply each device and feature has been tested, and what still needs checking on real hardware, is listed in
[docs/GUIDE.md](docs/GUIDE.md#platforms) (Platforms) and in
[Not verified on real hardware](docs/GUIDE.md#not-verified-on-real-hardware). If you try it on other hardware,
please share your results, and any bugs you find, as an
[issue](https://github.com/amolvenkataraman/gadgetry/issues/new/choose).

Before you use a feature that changes a device, look at what it will do. Use Preview mode, and review the code if
you can. Such features include removing or disabling apps, pushing settings, formatting or restoring cards,
deleting files after an import, and changing camera settings.

## No warranty

This software is provided **"AS IS"**, without warranty of any kind, express or implied. That includes, but is
not limited to, the implied warranties of merchantability, fitness for a particular purpose, accuracy and
non-infringement. The entire risk as to the quality, performance and results of using it is with you. Should it
prove defective, you assume the cost of all necessary servicing, repair or correction.

## Limitation of liability

To the maximum extent permitted by applicable law, in no event will the author(s) or contributors be liable to
you or anyone else for any damages of any kind. That includes direct, indirect, incidental, special, exemplary
or consequential damages, loss of data, lost photos or messages, corrupted backups, unusable or bricked devices,
voided warranties, or costs of substitute goods or services. This applies however the damage was caused and
under any theory of liability (contract, strict liability, tort including negligence, or otherwise), even if
advised of the possibility of such damage.

Sections 15 and 16 of the GNU General Public License v3 (see [LICENSE](LICENSE)) also apply and take precedence
where they offer broader protection.

## Your responsibilities

- **Authorisation.** Only use Gadgetry on devices you own, or with the informed consent of their owner.
  Accessing someone else's device or data without permission may be illegal where you live. See also
  [INTENDED_USE.md](INTENDED_USE.md).
- **Backups first.** Before you debloat a phone, push settings, format or restore a card, or turn on "delete from
  the device after import", make sure you have a backup you've checked. Preview mode shows what would happen,
  but it can't predict how a particular phone or card will react.
- **Removing apps.** Removing or disabling preinstalled apps can break features, stop updates or put a phone in a
  boot loop. Some removals can't be reversed without a factory reset, whatever the undo history says. Profiles
  and the community list are opinions, not guarantees.
- **Cards and drives.** Formatting, image restore and the capacity test erase or overwrite data. The system disk
  is excluded, but always check that the device shown is the one you mean.
- **Untested platforms and devices.** Gadgetry has been tested on a small number of phones, a GoPro and a
  few SD cards on Linux. Windows, macOS and other devices are untested.

## Not affiliated

This is an independent, unofficial project. It is not affiliated with, endorsed by, or supported by Google,
Samsung, GoPro, the SD Association, Microsoft, Apple, or the Gadgetbridge project. Android is a trademark of
Google LLC. GoPro, HERO and HiLight are trademarks of GoPro, Inc. Samsung, Galaxy and One UI are trademarks of
Samsung Electronics Co., Ltd. SD, SDHC and SDXC are trademarks of SD-3C, LLC. Other names are trademarks of their
respective owners and are used here only to describe compatibility.

## Third-party software

Gadgetry calls separate programs that you install yourself: adb, gvfs, UDisks2, gphoto2, scrcpy, ExifTool,
FFmpeg, exfatprogs, and optionally the Python `cryptography` package. It also reads the Universal Android
Debloater list if you choose to download it. These are separate projects under their own licences, maintained by
their own authors, and their disclaimers apply to their code. See [CREDITS.md](CREDITS.md).
