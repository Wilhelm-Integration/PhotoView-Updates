# PhotoView


## Latest installer and update: 0.9.33.125

Download the clean installer or signed `.pvu` update from
[Releases](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/latest).
**Existing installations need a one-time public signing-key migration before
their first update from a version older than 0.9.33.95.** Follow the [migration guide](release-tools/README.md).
Fresh installers already include the new public key.

## Changes in 0.9.33.125

- Playback > Settings now includes newly approved photos and videos in the slideshow by default. Turn this off to select future approvals manually in Images. Existing unticked files stay unticked. This applies to single and bulk approvals and automatically approved uploads, email and Drive imports.
- Light mode creates full-resolution PNG previews for local HEIC and HEIF files using heif-convert. Originals stay in place. Files already converted to JPEG remain JPEG.
- Startup preserves approved filenames with duplicate-name suffixes so playlist links survive a restart.

## Changes in 0.9.33.124

- Google Drive imports MP4 and MOV under the configured video limit and converts HEIC and HEIF to JPEG. Activity shows totals and skipped filenames with reasons. You can retry imports and choose whether unlinking removes local data.
- The storage bar shows Pi disk usage. Maintenance supports encrypted backups to writable USB drives and mounted NAS shares. Personal Google Drive backups use separate OAuth setup and still need a live account test.
- Playback adds image quality choices. Images has per-video audio controls and an Online videos icon. Background music pauses for videos with sound.
- Security defaults to a 30-minute idle sign-out. Set it to 0 to disable the timeout.
- System Status returns TRACE to INFO after 15, 30 or 60 minutes (default 30). Routine successful requests are filtered by default. HTTP errors remain visible. Activity storage, category clearing and separate HTTP and general retention controls are available. Both retention periods default to keeping history.

## Changes in 0.9.33.123

- Integration now includes Google Drive with Connection, Folders and Activity tabs. Link a shared folder by URL. Choose direct slideshow import or pending approval for each folder.
- Images shows a Google Drive icon and the original folder name. The Folders tab links to Drive, the local album once available and the shared approval queue with a per-folder count.
- Maintenance saves GitHub preferences automatically. Check now starts an immediate check. Restart PhotoView sits above the grouped notes. Empty downloads are hidden.

## Google Drive photo imports

1. Enable [Google Drive API](https://console.cloud.google.com/apis/library/drive.googleapis.com) in the same project as a dedicated [service account](https://console.cloud.google.com/iam-admin/serviceaccounts). Leave project roles empty. Create a JSON key under Keys.
2. As an administrator on a trusted HTTPS connection, open **Integration → Google Drive → Connection** and select the JSON file. Keep it private. The Pi stores a local copy for unattended access. Disconnect removes that copy. Revoke unused keys in Google Cloud.
3. Share only the intended folders with the service account as **Viewer**. Under **Folders**, paste each folder link and choose **Needs approval** or **Straight to slideshow**. The first check includes existing photos. Changes to approval mode apply to future imports.
4. Use **Activity → Check now** or wait for the five-minute check. Review submissions under **Import → Pending approval**. The queue includes all sources.

Both profiles check up to 25 new files per folder per pass. Subfolders are skipped. Photos have a 25 MB limit. HEIC and HEIF conversion requires heif-convert. MP4 and MOV use the video limit in Maintenance. Import history prevents duplicates. Review the removal choices before unlinking. For backups, use the separate Google Drive backup tab in Maintenance. The import service account only needs Viewer access.

## Previous upload and maintenance improvements

- A yellow badge beside Import shows Admins and Photo managers how many submissions need approval. It refreshes every 10 seconds while the page is visible and disappears when the queue is empty.
- Maintenance → Updates now separates GitHub and USB updates. Full backup shows a centred prompt for missing passwords. Maintenance fields ask LastPass to skip autofill. Sign-in is unchanged.
- Admins can set the video limit under Maintenance from 1 to 5120 MB (5 GB) per file. The default remains 500 MB. Import sends large videos in 8 MB chunks. Leave the page open and allow enough free storage. Light accepts MP4. Standard also converts MOV to MP4 and needs extra space for conversion. Photos remain limited to 25 MB.

## Maintenance tabs

Maintenance now shows Updates, Full backup, Restore, Clean install and Signing keys in one compact horizontal row. On narrow screens, scroll sideways to reach all five tabs. The controls and confirmation steps are unchanged.

## Reviewing submissions

Admins and Photo managers can review email attachments, signed-in uploads and local link submissions under **Import → Pending approval**. Import opens this tab when items are waiting unless you follow a direct link to another tab. The badge counts pending photos and videos and refreshes every 10 seconds while Import is visible.

Choose **Approve** to add an item to Images or **Block** to reject it. Admins can also choose **Approve ALL**. View only accounts cannot see the queue.

## Uploading photos and videos

Drop or choose one or more files in **Import → Upload** to start uploading immediately. You can add more files while the queue is running. Keep the page open until the results appear. For a single file, enter an optional name before choosing it.

PhotoView assigns uploads to the signed-in account. Accounts without a valid email use an account-specific folder. Existing approval settings and guest upload checks still apply. File limits appear below the upload log. The shared local access footer has been removed without changing network access.

## Finding your Pi

At startup the HDMI display waits for an Ethernet or Wi-Fi IPv4 address, then shows the IP address, hostname and installed version for 15 seconds. Both addresses appear if both are ready. The card works with photos, videos, YouTube, live streams and empty playlists.

## Online video and diagnostics

- Save YouTube video and live stream links from **Import → Online video** or **Images → Online videos**. Tick links for the normal slideshow, schedule them in Seasonal events, or use Play now (solo) until you resume the slideshow.
- Image Preview shows HDMI progress, five-second snapshots and an optional muted browser player. The playing link also gets snapshots on its card. YouTube requires internet and embedding permission. On 1 GB Pis, streaming performance depends on the video and network.
- Filter logs by multiple categories, including HTTP requests, heartbeat and network status. Integration now labels the local upload link Local URL. The account menu includes Change password and the permissions guide is collapsed below Accounts.

**Existing installations** can install the signed update through Maintenance → Updates. For five-second HDMI snapshots, run the following once in PuTTY if grim is missing. Fresh Standard and Light installers include it. Without capture support the video cover remains available.

```bash
sudo apt-get update && sudo apt-get install -y grim
```

**Playback (0.9.33.115):** separate Settings and Music tabs use the Events tab style. Settings contains folder selection, order, timing, transitions and HDMI time/date options; Music contains the music controls and uploads. Automatic saving remains enabled with saving/saved/error feedback, while the idle “Changes save automatically” labels are removed. The lightweight-mode note appears below the tab content. Switching tabs preserves control values and pending saves.


**Accounts (0.9.33.114):** new Photo manager and View only accounts start with temporary password `photos` and are prompted for a password change at first sign-in. Newly created Admin accounts and password resets still use generated temporary passwords. Existing accounts and the fresh-install admin setup are unchanged. Accounts rows now show Username, Role, Alerts, Status and a wide Email address field, with Save and Reset password underneath; smaller screens stack the fields.


**Video decoder reliability (0.9.33.113):** new standard and light installations disable hardware video decoding to avoid the Raspberry Pi decoder-driver crash observed on .36. GPU display compositing stays enabled. The workaround completed all 14 test videos at least four times on a Pi 4 / 1 GB over 31 minutes without stalls or driver crashes. This does not establish overnight stability or Pi 3 performance. Software decoding uses more CPU; 720p H.264 is recommended on 1 GB Pis.

**Existing Pis need one system setup step after updating.** The signed app update prepares a local setup helper but cannot change protected system service settings. In PuTTY, signed in as the usual PhotoView Linux user, run:

```bash
sudo python3 "$HOME/photoview/kit/photoview-video-setup.py"
```

This preserves the existing kiosk flags and restarts only the display. If the hardware decoder has already crashed, run `sudo reboot` once afterward. The setting survives future app updates and reboots. Check **Display & Sensors → Video decoder reliability** for configured/running status and the Read me instructions. The web app remains unprivileged. A Pi such as .36 that already has the software-decoding override needs no additional change.


**Automatic video recovery:** on HDMI playback, a video that makes no progress for 30 seconds is skipped automatically. This covers videos stuck loading as well as those that freeze partway through. Healthy videos still play to the end. Recovery is enabled in both standard and light profiles; each skip is recorded as `video_stalled_skipped` in system activity and playback logs. The file is kept and can play again on a later loop. Recovery requires the browser to remain responsive; it cannot fix a complete operating-system freeze or power loss.

**Included features:** Events has separate Birthdays & occasions and Seasonal events tabs. Schedule date ranges with selected photos/videos/folders, choosing Mix with normal slideshow or Take over the display per event. Optional yearly repeat, priority for overlaps and automatic return to normal playback are included. Regular accounts can choose passwords of 6+ characters; administrators retain a 12-character minimum. Added a Photo manager role for photo/folder management, approval and playback, with account/system settings restricted to Admin. My account lets each user change their own password, and Accounts includes a permissions table. Existing account roles/passwords stay unchanged. Added playback, heartbeat, HDMI and browser diagnostics, a filtered log viewer, and hardware-aware second-HDMI mirroring. Display & Sensors has an automatically saved mirror switch. Both screens use one player and a common supported mode up to 1080p (720p in light mode); single-HDMI Pis show that mirroring is unavailable. Existing installations need `sudo apt-get update && sudo apt-get install -y wlr-randr` once for mirroring; new installers include it. The update-check interval saves automatically as soon as you change its dropdown, with saving/saved/error feedback. Choose automatic update checks every 30 minutes, 1 hour, 6 hours, 1 day or 1 week in Maintenance → Updates. Existing schedules default to 1 day. Completed updates appear in System Status logs with previous/new versions; verification failures and rollbacks are recorded separately. Maintenance uses Updates, Full backup, Restore, Clean install and Signing keys tabs across the top. The Signing keys tab contains trusted public keys, add-key controls and its Read me guide. With automatic installation enabled, a GitHub download verifies and installs without typing UPDATE. USB/local updates and restores still require confirmation. A Show time/date background checkbox can remove the box behind the HDMI clock overlay. HDMI time, day and date each have a Show checkbox; the time-format dropdown contains only 12-hour and 24-hour choices. Network shows Wi-Fi hardware/radio status and an on/off control. Playback has separate Show day and Show date rows and independent display settings. The installed version sits immediately below the sign-in card. New standard and light installations connect to this GitHub repository and enable daily checks plus automatic installation of verified stable updates by default. Existing update preferences are preserved. Confirmed uploads get a green tick, with separate indicators for uploading, failed and unconfirmed files; indicators also appear in the upload log. The sign-in page shows the installed build (including `-light`). New installations use **admin / admin** and require a new password of at least 12 characters at first sign-in. Normal application APIs stay locked until that change. Existing passwords are preserved by updates. Show password remains available. Includes a Pi 3 / 1 GB lightweight profile, shown in the application as **0.9.33.125-light**. Standard mode shows **0.9.33.125**. Standard and Pi 3 modes use the same signed release and update files; choose the mode during installation. Pi 3 first-run and signature checks passed on hardware; HDMI playback and long-running stability are still awaiting testing.

**Maintenance → Release signing keys** includes a **Read me** guide for
adding public keys and updating existing Pis. This version also includes separate Email and WhatsApp Integration tabs with
setup guides, approval-only group upload links, photo sharing and Explorer-style
folders on Images and USB Import. See the [change notes](CHANGELOG.md) and
[application source](src/README.md).

Turn a Raspberry Pi and an HDMI screen into a family photo frame. Manage photos, videos, music, birthdays and people from a browser on your home network.

**New frame?** Start below. **Already running PhotoView?** Use **Maintenance → Updates**. No GitHub account or token is needed.

[Hardware and lightweight mode](#hardware-and-lightweight-mode) · [Troubleshooting](#troubleshooting) · [Backup and recovery](#backup-and-recovery) · [Version history](#version-history)

## 1. Prepare the Pi

Use a fresh SD card, a Raspberry Pi 5 with 4 GB or more for standard mode, or a Raspberry Pi 3 with 1 GB for the experimental Pi 3 profile. You also need a suitable power supply, HDMI display and internet connection. Allow at least 4 GiB free for setup plus space for your photos.

In [Raspberry Pi Imager](https://www.raspberrypi.com/software/), select **Raspberry Pi OS Lite (64-bit), Debian Trixie**. Writing the image erases the selected card. Check the drive before you start.

| Setting | Choose |
| --- | --- |
| Hostname | A unique name such as `familyframe` |
| First username | `pi` or `raspberry` (the first account, UID 1000) |
| Password | A strong password of your own for the Pi |
| Network | Ethernet or configure Wi-Fi and country |
| Time zone | Your local time zone for clocks and birthdays |
| SSH | Enable if you want to install remotely |

Connect HDMI and boot. Sign in at the Pi with a keyboard or open a terminal on your computer and run `ssh pi@familyframe.local`. Substitute your chosen username, hostname or the Pi’s IP address. In PuTTY, enter the Pi’s IP address, select SSH, and sign in as that first user.

## 2. Install PhotoView

**Fresh installations only:** choose one command below and paste it into **PuTTY or the Pi terminal**, signed in as your first Linux user (`pi` or `raspberry`), without `sudo`. Each command downloads the [installer](install.py) and installs the latest stable release for the selected profile. Existing installations should use **Maintenance → Updates**. Only proceed if you trust this repository. The setup uses administrator privileges to install packages and configure services.

### Standard 0.9.33.125 — Pi 5 with 4 GB or more

```bash
curl -fsSL https://raw.githubusercontent.com/Wilhelm-Integration/PhotoView-Updates/main/install.py -o install.py && python3 install.py --mode standard
```

### Lightweight 0.9.33.125-light — Pi 3 with 1 GB RAM

```bash
curl -fsSL https://raw.githubusercontent.com/Wilhelm-Integration/PhotoView-Updates/main/install.py -o install.py && python3 install.py --mode pi3
```

Pi 3 mode displays photo copies at up to **1280 × 720**, preserves originals,
serializes thumbnail processing and reduces Chromium/cache usage. Face scanning
and HEIC/MOV conversion are disabled. Use JPEG photos and H.264 MP4 videos;
720p video is recommended. USB import, events, Email/WhatsApp upload links and
approval remain available. Smooth video playback is not guaranteed.

Alternatively, `python3 install.py` selects the mode automatically. A 1 GB Pi
selects `pi3`; Pi 5 with 4 GB or more selects `standard`; supported 2 GB models
select `lite`. These are profiles of one application, with one clean ZIP and
one signed update, rather than separate applications. Release tags and asset filenames keep the numeric version `0.9.33.125` for updater compatibility; `-light` identifies the running Pi 3 build. Use the bootstrap above
to select Pi 3 mode; directly running an extracted ZIP's `kit/install.sh` uses
its standard configuration and does not select the Pi 3 safeguards.

The Pi 3 profile remains selected across application updates. Installing a
`.pvu` update on an existing standard installation does not switch its profile.
The installer refuses existing installations; use Maintenance for updates.

The installer displays the Pi model, memory and chosen mode. It downloads the newest stable release containing a full clean installer, checks the archive against GitHub’s SHA-256 digest and verifies the application signature during setup. An update-only release may be newer.

1. Enter your **Pi password** if prompted. Nothing appears while typing.
2. Keep the terminal open. Note the certificate fingerprint. New installations use username **admin** and password **admin**; you must replace that password at first sign-in.
3. When installation finishes successfully, reboot the Pi:

```bash
sudo reboot
```

After reboot, open `https://` followed by the Pi’s IP address. On a new installation, sign in with **admin / admin** and choose a new password when prompted. Daily checking and automatic installation of verified updates are enabled by default in both profiles.

## 3. Sign in and add photos

Open **https://familyframe.local** from a device on the same network. Use your chosen hostname or `https://` followed by the Pi’s IP address. The certificate is self-signed. Check its SHA-256 fingerprint against the one printed during setup before accepting a warning.

Sign in as **admin** with password **admin** and choose a new password of at least 12 characters. This default applies only to new installations; updates keep your current login. The new library is empty. Go to **Import → Upload**, select some photos and approve any pending items. In **Images**, tick the photos you want to show. **Playback** controls timing and transitions.

Keep PhotoView on your trusted local network. Avoid forwarding its ports to the internet.

## Hardware and lightweight mode

The installer requires 64-bit Trixie with Python 3.13. To inspect the hardware and available release without installing, download the script above and run `python3 install.py --check` instead of `python3 install.py`.

| Hardware | Automatic selection | Test status |
| --- | --- | --- |
| Pi 5, 4 GB or more | Standard | Installation and HDMI playback verified on a 4 GB Pi 5 |
| Pi 5, 2 GB | Lite | Experimental |
| Pi 4 or Pi 400, 2 GB or more | Lite | Experimental, no physical hardware test |
| Pi 3, 1 GB (at least 768 MiB usable) | Pi 3 | Experimental: first-run/signature checks passed on Pi 3; HDMI playback and sustained memory/stability testing pending |
| Under 768 MiB usable RAM or 32-bit OS | Setup stops | Unsupported |

Lite mode limits Chromium renderer processes and disk cache, enables its low-end device mode, and starts with 30-second slides, simple cuts and automatic face scans off. It does not guarantee smooth video playback on older hardware. Face scanning requires additional free memory.

Use a reliable power supply before testing the Pi 3. Undervoltage can cause throttling and freezes regardless of profile; use a powered hub for power-hungry USB drives.

For supported 2 GB devices, replace `--mode standard` with `--mode lite` in the standard installation command above. Use `--mode standard` for the full defaults. Existing installations are protected from reinstallation.

## Updates

Fresh standard and Pi 3 installations enable **Check automatically for stable releases** and **Automatically install verified updates**, using `Wilhelm-Integration/PhotoView-Updates`. New verified releases install automatically and restart PhotoView. You can turn either option off in Maintenance. Updating an existing Pi keeps its saved preferences.

**Maintenance → Updates** lets you choose checks every **30 minutes, 1 hour, 6 hours, 1 day or 1 week**. The interval saves automatically when changed. GitHub preferences save automatically. Choose **Check now** for an immediate check. Scheduled checks run while PhotoView is running, within about five minutes of their due time. Existing and new installations default to **1 day**. With **Automatically install verified updates** enabled, newer signed GitHub releases install and restart PhotoView automatically. If it is disabled, choose **Download and verify**, enter `UPDATE` and select **Apply and restart**. Successful updates appear in **System Status → System logs** with the previous and installed build; verification failures and rollbacks have separate entries. For offline updates use the signed `.pvu` file from [Releases](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases). The clean installer ZIP is for a fresh Pi.

<a id="wifi-control"></a>
## Wi-Fi control

The Network page distinguishes **no Wi-Fi adapter detected**, **Wi-Fi off**, **Wi-Fi on**, and **hardware blocked**. An administrator can turn the Wi-Fi radio on or off without removing saved networks. Turning it off requires confirmation because Wi-Fi connections will close; use Ethernet or local access to turn it back on if your browser disconnects. Ethernet is not switched off.

Fresh installers include the updated Wi-Fi service. Existing installations need a one-time service update to use the new switch; the normal signed application update cannot replace this protected system file. In PuTTY as the Pi's first user, download and review the service from this trusted repository, then install it:

```bash
curl -fsSL https://raw.githubusercontent.com/Wilhelm-Integration/PhotoView-Updates/main/src/photoview-wifi.py -o photoview-wifi.py
python3 -m py_compile photoview-wifi.py
sudo install -m 644 photoview-wifi.py /usr/local/lib/photoview-wifi.py
```

Refresh the Network page afterward. This setup step does not turn Wi-Fi on or off and needs no Pi reboot. If NetworkManager is unavailable or a driver/adapter is not detected, the page reports that rather than treating it as an empty scan.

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
| [v0.9.33.125](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.125) | Automatic playlist inclusion and Light HEIC previews |
| [v0.9.33.124](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.124) | Drive media, backups, playback, session and log controls |
| [v0.9.33.123](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.123) | Google Drive photo imports and Maintenance improvements |
| [v0.9.33.122](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.122) | Import badge, configurable video limits and Maintenance improvements. |
| [v0.9.33.121](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.121) | Compact horizontal Maintenance tabs. |
| [v0.9.33.120](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.120) | Pending approval tab with a live count and automatic selection. |
| [v0.9.33.119](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.119) | Automatic multi-file uploads and signed-in account attribution. |
| [v0.9.33.118](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.118) | Startup IP address, hostname and version on HDMI for 15 seconds. |
| [v0.9.33.117](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.117) | Online video moved from Playback to Import. |
| [v0.9.33.116](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.116) | Online videos, HDMI snapshots, log filters and account navigation. |
| [v0.9.33.115](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.115) | Playback Settings/Music tabs, quieter idle save feedback and bottom mode note. |
| [v0.9.33.114](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.114) | New regular-user temporary password photos and updated Accounts row layout. |
| [v0.9.33.113](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.113) | Software decoder defaults, existing-install setup helper and live decoder status. |
| [v0.9.33.112](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.112) | Automatic recovery from stalled HDMI videos with persistent skip logs. |
| [v0.9.33.111](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.111) | Seasonal date-range events with mixed or takeover playback. |
| [v0.9.33.72](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.72) | GitHub download progress, verification messages and nearby install controls. Full clean installer available. |
| [v0.9.33.71](https://github.com/Wilhelm-Integration/PhotoView-Updates/releases/tag/v0.9.33.71) | First public signed update. Newly generated certificates use the Pi’s current network addresses. |

The installer on this page adds automatic hardware detection, release selection and optional Lite defaults independently of the installed app version.

### Display diagnostics and two screens

Open **Display & Sensors** to see HDMI connection state and enable **Mirror the same image and video on a second HDMI screen**. Connect and power both screens first. The change saves automatically and applies within about 15 seconds. Only native HDMI outputs detected by the Pi are supported; a single-output Pi 3 cannot mirror a second HDMI screen. The Pi 5 on .35 was tested with both screens showing the same output at 1920×1080.

On existing dual-output installations, install the helper once if the page requests it:

```bash
sudo apt-get update && sudo apt-get install -y wlr-randr
```

**System Status** and **Display & Sensors** link to **View and filter playback / HDMI / browser logs**. Playback starts/ends, image/video errors, browser script errors, missing/restored heartbeats, stalled video position, HDMI state and display-service restarts are recorded. Routine heartbeats are summarized once per minute in a rotating log capped at about 4 MB; notable failures also appear in System logs. Both log viewers offer category, text search and Problems only filters. Playback log times are UTC and include boot/elapsed-time markers. A lost heartbeat means the player stopped reporting, not proof of a browser crash; HDMI connected state cannot prove a television is visibly displaying its picture.

### Account roles

| Permission | View only | Photo manager | Admin |
| --- | --- | --- | --- |
| Minimum chosen password | 6 characters | 6 characters | 12 characters |
| Browse photos/videos and view events | Yes | Yes | Yes |
| Submit uploads while signed in | Yes | Yes | Yes |
| Approve/block submitted photos | No | Yes | Yes |
| Create folders, rename/move/delete media | No | Yes | Yes |
| Change slideshow selection, order, timing, appearance and music | No | Yes | Yes |
| Edit people/events or run face scanning / USB imports | No | No | Yes |
| Manage accounts, network, integrations, system logs, updates or display hardware | No | No | Yes |
| Change own password under My account | Yes | Yes | Yes |

Choose **Photo manager** in **Accounts → Role** for a regular user who should manage the library and playback. Existing accounts retain their assigned role; updating does not upgrade View only accounts automatically or reset passwords. Newly created accounts still receive a generated temporary password and must change it at first sign-in. Promoting a regular account to Admin forces a new password of at least 12 characters. View only retains its existing ability to submit uploads; it cannot approve them. Administrator-configured normal web upload auto-approval remains a separate setting; WhatsApp guest uploads always require approval.

### Seasonal events

Open **Events → Seasonal events** as an administrator. Enter a name, inclusive start/end dates, choose **Mix with normal slideshow** or **Take over the display**, then tick folders or individual photos/videos and select **Save event**. Whole-folder selections include subfolders and future additions; no media is moved or copied. File selections follow normal library renames/moves. Existing birthdays, anniversaries and other occasions remain in their own tab.

For media that should appear only during its event, leave those folders/files unchecked in normal Playback; event selections work independently of normal ticks. Media already selected normally may also appear outside event dates.

Mix combines active seasonal media with the saved normal playlist without duplicates. Take over temporarily replaces normal media and birthday/anniversary greetings. If takeovers overlap, the highest priority wins; ties use the oldest event. Missing/empty takeover media falls back to other available playback. Normal playback settings are never overwritten and resume when the schedule ends. Runtime seasonal changes enter the System activity log.

Dates use the Pi's local calendar and include the entire end date. For New Year, choose an end date in the next year. **Repeat yearly** repeats the month/day range from the initial start year onward; February 29 becomes February 28 in non-leap years. Easter dates should be entered for the appropriate year rather than repeating fixed dates. Changes are picked up by the running player within about five seconds and may interrupt the current video. Events share normal playback timing, transition, order and music preferences. Photo managers and View only accounts can view seasonal schedules; only Admin can edit them.
