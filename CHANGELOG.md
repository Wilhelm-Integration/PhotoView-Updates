# Changes

## 0.9.33.125

- Playback > Settings now includes newly approved photos and videos in the slideshow by default. Turn this off to select future approvals manually in Images. Existing unticked files stay unticked. This applies to single and bulk approvals and automatically approved uploads, email and Drive imports.
- Light mode creates full-resolution PNG previews for local HEIC and HEIF files using heif-convert. Originals stay in place. Files already converted to JPEG remain JPEG.
- Startup preserves approved filenames with duplicate-name suffixes so playlist links survive a restart.

## 0.9.33.124

- Google Drive imports MP4 and MOV under the configured video limit and converts HEIC and HEIF to JPEG. Activity shows totals and skipped filenames with reasons. You can retry imports and choose whether unlinking removes local data.
- The storage bar shows Pi disk usage. Maintenance supports encrypted backups to writable USB drives and mounted NAS shares. Personal Google Drive backups use separate OAuth setup and still need a live account test.
- Playback adds image quality choices. Images has per-video audio controls and an Online videos icon. Background music pauses for videos with sound.
- Security defaults to a 30-minute idle sign-out. Set it to 0 to disable the timeout.
- System Status returns TRACE to INFO after 15, 30 or 60 minutes (default 30). Routine successful requests are filtered by default. HTTP errors remain visible. Activity storage, category clearing and separate HTTP and general retention controls are available. Both retention periods default to keeping history.

## 0.9.33.123

- Integration now includes Google Drive with Connection, Folders and Activity tabs. Link a shared folder by URL. Choose direct slideshow import or pending approval for each folder.
- Images shows a Google Drive icon and the original folder name. The Folders tab links to Drive, the local album once available and the shared approval queue with a per-folder count.
- Maintenance saves GitHub preferences automatically. Check now starts an immediate check. Restart PhotoView sits above the grouped notes. Empty downloads are hidden.

## 0.9.33.122

- A yellow badge beside Import shows Admins and Photo managers how many submissions need approval. It refreshes every 10 seconds while the page is visible and disappears when the queue is empty.
- Maintenance → Updates now separates GitHub and USB updates. Full backup shows a centred prompt for missing passwords. Maintenance fields ask LastPass to skip autofill. Sign-in is unchanged.
- Admins can set the video limit under Maintenance from 1 to 5120 MB (5 GB) per file. The default remains 500 MB. Import sends large videos in 8 MB chunks. Leave the page open and allow enough free storage. Light accepts MP4. Standard also converts MOV to MP4 and needs extra space for conversion. Photos remain limited to 25 MB.

## 0.9.33.121

Maintenance now shows Updates, Full backup, Restore, Clean install and Signing keys in one compact horizontal row. On narrow screens, scroll sideways to reach all five tabs. The controls and confirmation steps are unchanged.

## 0.9.33.120

Admins and Photo managers can review email attachments, signed-in uploads and local link submissions under **Import → Pending approval**. Import opens this tab when items are waiting unless you follow a direct link to another tab. The badge counts pending photos and videos and refreshes every 10 seconds while Import is visible.

Choose **Approve** to add an item to Images or **Block** to reject it. Admins can also choose **Approve ALL**. View only accounts cannot see the queue.

## 0.9.33.119

Drop or choose one or more files in **Import → Upload** to start uploading immediately. You can add more files while the queue is running. Keep the page open until the results appear. For a single file, enter an optional name before choosing it.

PhotoView assigns uploads to the signed-in account. Accounts without a valid email use an account-specific folder. Existing approval settings and guest upload checks still apply. File limits appear below the upload log and pending approvals. The shared local access footer has been removed without changing network access.

## 0.9.33.118

- At startup the HDMI display waits for an Ethernet or Wi-Fi IPv4 address, then shows the IP address, hostname and installed version for 15 seconds. Both addresses appear if both are ready. The card works with photos, videos, YouTube, live streams and empty playlists.

## 0.9.33.117

- Online video now sits between Upload and Logs in Import. Playback retains Settings and Music. Old Playback bookmarks redirect to the new tab. Images keeps the shared library, including saved links, event assignments and slideshow selections.

## 0.9.33.116

- Save YouTube video and live stream links from Playback or Images. Tick links for the normal slideshow, schedule them in Seasonal events, or use Play now (solo) until you resume the slideshow.
- Image Preview shows HDMI progress, five-second snapshots and an optional muted browser player. The playing link also gets snapshots on its card. YouTube requires internet and embedding permission. On 1 GB Pis, streaming performance depends on the video and network.
- Filter logs by multiple categories, including HTTP requests, heartbeat and network status. Integration now labels the local upload link Local URL. The account menu includes Change password and the permissions guide is collapsed below Accounts.

**Existing installations** can install the signed update through Maintenance → Updates. For five-second HDMI snapshots, run the following once in PuTTY if grim is missing. Fresh Standard and Light installers include it. Without capture support the video cover remains available.

```bash
sudo apt-get update && sudo apt-get install -y grim
```

## 0.9.33.115

- Playback now has Settings and Music tabs styled like Events, with keyboard navigation and deep links. Tab switching keeps controls and pending automatic saves intact.
- Removed idle Changes save automatically labels from Playback and Music while retaining saving/error/retry feedback. Moved the lightweight-mode note below Playback tab content. Existing role restrictions are unchanged.

## 0.9.33.114

- New Photo manager and View only accounts use photos as the temporary password and retain the first-sign-in password-change requirement. Admin creation and resets keep generated passwords; existing accounts are unchanged.
- Accounts rows follow Username, Role, Alerts, Status, Email address, with a wide email field and Save/Reset password beneath. Responsive stacking and accessible control labels are included; account actions safely handle quoted names.

## 0.9.33.113

- New standard/light installers disable hardware video decoding while retaining GPU compositing. This avoids the bcm2835 decoder-driver crash seen on .36. Software decoding may need lower-resolution video on slower Pis.
- Signed updates prepare a one-time local setup helper for existing Pis. Run the documented sudo command once to preserve current kiosk flags and apply the protected service change; the app updater does not gain administrator privileges. Added Admin-only configured/running decoder status and Read me instructions to Display & Sensors.

## 0.9.33.112

- Automatic HDMI video recovery in both profiles: skip after 30 seconds without playback progress, including startup hangs. Healthy videos retain their full duration; files remain in the library.
- Recovery attempts are logged as video_stalled_skipped in system activity and rotating playback logs. Stale playback callbacks cannot skip the next item; photos, greetings and existing decoder-error handling retain their timing.

## 0.9.33.111

- Added a separate Seasonal events tab with multi-day inclusive schedules, photos/videos/folders, per-event Mix or Take over, yearly repeat and overlap priorities. Existing occasions remain separate.
- Runtime playback uses scheduled collections without overwriting normal settings; deduplicates mixed media, returns to normal afterward, follows file renames/moves and logs seasonal mode changes. Empty events fall back safely; seasonal takeovers suppress normal birthday/anniversary greetings. Admin-only editing is enforced on the server.

## 0.9.33.110

- Regular accounts can choose passwords of at least six characters; Admin retains twelve. Added My account, role-specific first-login forms and forced password change on promotion to Admin.
- Added Photo manager for media/folder management, approval and playback; existing View only remains available. Added an Accounts permissions table and server-side restrictions on system/account pages and APIs. Existing account roles/passwords are preserved.

## 0.9.33.109

- Added rotating playback/HDMI/browser logs, minute heartbeat summaries, missing/restored player reports, non-advancing video warnings, browser/script/media errors and display-service changes. Important faults also enter System logs.
- Added category, text and Problems only filters to System logs and the new diagnostics viewer.
- Added automatically saved native-HDMI mirroring with output detection, compatible mode selection, single-output hardware messaging and layout rollback on failed verification. New installers include wlr-randr; existing dual-output Pis need that package once.

## 0.9.33.108

- Update-check interval dropdown saves immediately, retains its choice after page navigation, and shows saving/saved/error feedback. Failed saves restore the previous value. Saving only the interval preserves other settings and last-check time, and does not contact GitHub.

## 0.9.33.107

- Added saved GitHub check intervals: 30 minutes, 1 hour, 6 hours, 1 day and 1 week, plus the next scheduled check time. Existing installations keep the daily default.
- Completed updates enter System Status logs with previous/new builds after recovery confirms startup; results are logged once. Verification failures, restores and rollbacks have distinct events.

## 0.9.33.106

- Moved Release signing keys, public-key controls and the Read me guide into a dedicated Signing keys tab alongside the existing Maintenance tabs. Update and backup controls stay within their respective tabs.

## 0.9.33.105

- Verified GitHub downloads now honour saved automatic-install settings, including downloads initiated from Maintenance. Only matching newer verified GitHub jobs are automatically applied; local/USB updates and restores keep confirmation.
- Added accessible Maintenance tabs with keyboard navigation, selected-tab styling and a labelled task panel. Progress stays with the selected operation; the page refreshes after an automatic restart.

## 0.9.33.104

- Added Show time/date background: switch the HDMI clock panel between its existing box and transparent text with a light shadow.

- Added independent Show time, Show day and Show date checkboxes. Time on/off is separate from the 12/24-hour dropdown. Hidden time keeps the selected format, and its format/size controls disable until time is enabled.
- Preserved legacy clock visibility and existing settings; playback changes continue to save automatically.

## 0.9.33.103

- Network reports missing Wi-Fi hardware, disabled radio and hardware block separately; added a confirmed on/off control that only changes Wi-Fi, plus adapter-aware scanning. New installers include the updated restricted service; older Pis need the documented one-time service setup.
- Playback separates Show day and Show date into their own rows and settings. Existing combined day/date displays retain both when migrated; day-only/date-only display is supported. Changes still save automatically.

## 0.9.33.102

- Positioned the installed version immediately below the sign-in card, centered with it as one block, in standard and light profiles.
- Fresh installations now configure the public repository with daily checking and automatic signed-update installation enabled before background threads start. Existing settings, including disabled updates, are retained.

## 0.9.33.101

- Added green ticks for confirmed uploads in the batch list and upload log, including uploads awaiting approval. Uploading, failed and unconfirmed files have distinct indicators.
- A full transfer bar alone never marks a file received; the server must confirm receipt. Existing upload-history entries also show received/failed indicators.

## 0.9.33.100

- Sign-in page displays the installed build version for standard and light profiles.
- Fresh installations use admin / admin and require a password of at least 12 characters at first sign-in. Application APIs are blocked until the initial password is replaced. Updates preserve existing passwords.
- Show password remains on sign-in and password-change screens.

## 0.9.33.99

- Added Show password to the first-login password screen in standard and light profiles. Passwords start hidden and hide again on save or when returning to the page.
- Fresh installations generate a unique temporary admin password, printed during setup. No fixed password is embedded in the installer. Reusing the generated temporary password remains allowed.
- First-run setup refuses an existing database; normal application updates preserve existing accounts and passwords.

## 0.9.33.98

- Added persistent Pi 3 / 1 GB profile, displayed as `0.9.33.98-light`: bounded 720p photo display copies, serialized thumbnails, a smaller thumbnail cache and Chromium low-memory settings. Originals are preserved.
- Disabled face scanning and HEIC/MOV conversion in Pi 3 mode; JPEG and 720p H.264 MP4 are recommended. Existing standard installations retain their profile.
- Installer auto-selects Pi 3 mode for 1 GB devices and supports the first Linux user, including `pi` and `raspberry`. README gives separate installation commands for standard and Pi 3 modes.
- Three profile/image/build-label tests and seven playback/session checks passed. Clean Pi 3 first-run, bundled dependencies and signed release verification passed on hardware. HDMI playback and long-running stability remain unverified; the target Pi reports undervoltage.
- Matching clean installer and signed update use the existing release key. No additional key migration is needed from 0.9.33.95 or 0.9.33.96.

## 0.9.33.96

- Added a Read me button under Maintenance → Release signing keys, with public
  key setup, fingerprint checks, existing-Pi updates, the one-time migration
  for older versions, troubleshooting and links to the guide and downloads.
- Supplied matching signed update and clean-installer assets using the same
  2026-12 signing key as 0.9.33.95. Pis already running 0.9.33.95 do not need
  another key migration.
- The guide's opening, closing and focus return were verified on the running
  development Pi. The release package retains signature verification and the
  existing two-file update format.

## 0.9.33.95

- Published a signed clean installer and a signed update, with sharing support
  embedded to preserve the established two-file update format.
- Rotated to a new Ed25519 release-signing key. Fresh installers trust it;
  older installations require the documented one-time public-key migration.
  The previous public key is retained for existing releases and backups.
- Added Maintenance → Release signing keys: administrators can inspect public
  key fingerprints and trust or remove additional Ed25519 public keys. Private
  keys are rejected, built-in keys are retained, and active/staged maintenance
  blocks key changes.
- Fixed Linux line endings in installer scripts, preserved hidden-cursor
  defaults and enabled the application's managed restart hooks in the kit.
- Validated signatures, rejection of tampered files/signatures, public-key
  management, additive/idempotent migration and automatic updates in 18 tests.
  The clean installer passed a first-run check on Pi hardware with bundled
  dependencies, a fresh admin, empty media and a verified release. The current
  development Pi was upgraded through the signed package and recovery hooks.
- See [upgrade and key-rotation instructions](release-tools/README.md) before
  applying this update to an older installation.

## 0.9.33.94

- Added an Email Read me guide covering mailbox setup, Gmail app passwords,
  IMAP/SSL settings, automatic inbox checks, approval, attachment limits,
  troubleshooting and official help links.
- Added separate Email and WhatsApp tabs under Integration, a WhatsApp logo,
  keyboard tab navigation and remembered tab selection.
- Added WhatsApp Read me instructions, guest upload links with expiry and
  revocation, and photo sharing through the device's share menu or download.
  Guest submissions always enter Pending approval.
- Applied matching Explorer-style yellow folder icons, blue highlights and
  compact rows to Images and USB Import.
- Includes the earlier application improvements for USB drive selection,
  browsing, previews, import progress and cancellation; folder creation and
  moving multiple files; automatic settings saving; session persistence;
  custom annual events; and application restart from Maintenance.

Validation: application modules compile on the Pi; the application and HDMI
display services remain active after installation. WhatsApp link validation,
expiry, revocation, quota enforcement, pending submission behavior and library
path isolation passed seven isolated functional checks. The WhatsApp Read me
dialog was checked opening and closing in the live browser. The Email tab and
its Read me button were confirmed present in the live browser; further browser
automation was blocked by another Chrome extension's open UI.

This is an application source snapshot. A new signed installer/update release
requires the established signing key and a compatible package containing the
sharing module.
