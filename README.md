# PhotoView

## Latest installer and update: 0.9.33.96

Download the clean installer or signed `.pvu` update from
[Releases](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/latest).
**Existing installations need a one-time public signing-key migration before
their first update from a version older than 0.9.33.95.** Follow the [migration guide](release-tools/README.md).
Fresh installers already include the new public key.

**Maintenance → Release signing keys** now includes a **Read me** guide for
adding public keys and updating existing Pis. This version also includes separate Email and WhatsApp Integration tabs with
setup guides, approval-only group upload links, photo sharing and Explorer-style
folders on Images and USB Import. See the [change notes](CHANGELOG.md) and
[application source](src/README.md).

Turn a Raspberry Pi and an HDMI screen into a family photo frame. Manage photos, videos, music, birthdays and people from a browser on your home network.

**New frame?** Start below. **Already running PhotoView?** Use **Maintenance → Updates**. No GitHub account or token is needed.

[Hardware and lightweight mode](#hardware-and-lightweight-mode) · [Troubleshooting](#troubleshooting) · [Backup and recovery](#backup-and-recovery) · [Version history](#version-history)

## 1. Prepare the Pi

Use a fresh SD card, a Raspberry Pi 5 with 4 GB or more, a suitable power supply, HDMI display and an internet connection. Allow at least 4 GiB free for setup plus space for your photos.

In [Raspberry Pi Imager](https://www.raspberrypi.com/software/), select **Raspberry Pi OS Lite (64-bit), Debian Trixie**. Writing the image erases the selected card. Check the drive before you start.

| Setting | Choose |
| --- | --- |
| Hostname | A unique name such as `familyframe` |
| First username | `raspberry` (the installer expects UID 1000) |
| Password | A strong password of your own for the Pi |
| Network | Ethernet or configure Wi-Fi and country |
| Time zone | Your local time zone for clocks and birthdays |
| SSH | Enable if you want to install remotely |

Connect HDMI and boot. Sign in at the Pi with a keyboard or open a terminal on your computer and run `ssh raspberry@familyframe.local`. Substitute your chosen hostname or the Pi’s IP address.

## 2. Install PhotoView

Run this line **in the Pi terminal** as `raspberry`. It downloads the [installer](install.py) and runs it. Only proceed if you trust this repository. The setup uses administrator privileges to install packages and configure services.

```bash
curl -fsSL https://raw.githubusercontent.com/Wilhelm-Integration/PhotoView-Updates/main/install.py -o install.py && python3 install.py
```

The installer displays the Pi model, memory and chosen mode. It downloads the newest stable release containing a full clean installer, checks the archive against GitHub’s SHA-256 digest and verifies the application signature during setup. An update-only release may be newer.

1. Enter your **Pi password** if prompted. Nothing appears while typing.
2. Keep the terminal open. Save the **temporary admin password** and certificate fingerprint shown during setup. Do not share them.
3. When installation finishes successfully, run `sudo reboot`.

## 3. Sign in and add photos

Open **https://familyframe.local** from a device on the same network. Use your chosen hostname or `https://` followed by the Pi’s IP address. The certificate is self-signed. Check its SHA-256 fingerprint against the one printed during setup before accepting a warning.

Sign in as **admin** with the temporary password and set your own. The new library is empty. Go to **Import → Upload**, select some photos and approve any pending items. In **Images**, tick the photos you want to show. **Playback** controls timing and transitions.

Keep PhotoView on your trusted local network. Avoid forwarding its ports to the internet.

## Hardware and lightweight mode

The installer requires 64-bit Trixie with Python 3.13. To inspect the hardware and available release without installing, download the script above and run `python3 install.py --check` instead of `python3 install.py`.

| Hardware | Automatic selection | Test status |
| --- | --- | --- |
| Pi 5, 4 GB or more | Standard | Installation and HDMI playback verified on a 4 GB Pi 5 |
| Pi 5, 2 GB | Lite | Experimental |
| Pi 4 or Pi 400, 2 GB or more | Lite | Experimental, no physical hardware test |
| Under 1,500 MiB usable RAM or 32-bit OS | Setup stops | Unsupported |

Lite mode limits Chromium renderer processes and disk cache, enables its low-end device mode, and starts with 30-second slides, simple cuts and automatic face scans off. It does not guarantee smooth video playback on older hardware. Face scanning requires additional free memory.

To force Lite **before a fresh installation**, replace the final `python3 install.py` in the command with `python3 install.py --mode lite`. Use `--mode standard` for the full defaults. Existing installations are protected from reinstallation.

## Updates

**Maintenance → Updates** checks GitHub daily. Choose **Save and check now** for an immediate check, then **Download and verify**. Review the version, enter `UPDATE` and choose **Apply and restart**. Sign in again and check the installed version. For offline updates use the signed `.pvu` file from [Releases](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases). The clean installer ZIP is for a fresh Pi.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Hostname does not open | Run `hostname -I` on the Pi and try its local IP over HTTPS. Give each frame a unique hostname. |
| Download fails | Check internet access and the Pi clock with `date`. Retry later if GitHub rate limits the request. Stop if verification fails. |
| Login screen on HDMI | Reboot after successful setup. Check `systemctl status photoview-display --no-pager` and the HDMI input. |
| Website unavailable | Run `systemctl status photoview nginx --no-pager`. Check free space with `df -h /`. |
| No photos | Check pending approvals and slideshow selections. A fresh installation has no family photos. |
| Download button disabled | Look for **Apply and restart** or **Cancel**. On older versions scroll below the USB controls. |
| Slow or frozen slides | Check **Maintenance → View health log**. Try simple cuts and disable automatic scanning in People. |
| Installer reports an existing installation | Stop. Use Maintenance for updates. For a partial installation preserve the error and any data before trying a fresh card. |

For recent service logs run `journalctl -u photoview -u photoview-display -n 60 --no-pager`. Remove personal data and credentials before sharing logs.

## Backup and recovery

1. Under **Maintenance → Full backup**, create an encrypted backup. Save the `.pvb` off the Pi and store the password separately. A lost backup password cannot be recovered.
2. On a replacement Pi, install a clean copy and sign in. Apply available updates first.
3. Open **Maintenance → Restore**, select the backup, enter its password and check the summary. **Restoring replaces the destination accounts, settings and library.** Back up the destination first.
4. Confirm with `RESTORE`. After restart use the restored account credentials. Check the hostname, network, time zone and HTTPS certificate separately.

Never upload a personal backup, token or signing key to GitHub.

## Version history

| Release | Changes |
| --- | --- |
| [v0.9.33.72](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.72) | GitHub download progress, verification messages and nearby install controls. Full clean installer available. |
| [v0.9.33.71](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.71) | First public signed update. Newly generated certificates use the Pi’s current network addresses. |

The installer on this page adds automatic hardware detection, release selection and optional Lite defaults independently of the installed app version.
