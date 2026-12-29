# PhotoView 0.9.33.115 application source

This source adds the Pi 3 low-memory profile. Clean setup and signature checks passed on the Pi 3; HDMI playback and sustained stability are pending. Use the signed installer or update under Releases for other
devices, following the installation steps in the repository root.

Automatic HDMI video recovery skips videos after 30 seconds without playback progress in both profiles and records the file and recovery action in the logs. It does not remove the file.

New installers use software video decoding. Existing signed updates provide a local one-time system setup helper and Admin-only decoder status; see the root README for the sudo command.

New regular accounts start with temporary password `photos` and first-sign-in password change. Administrator creation and resets remain generated. The Accounts row follows Username, Role, Alerts, Status and Email, with actions beneath.

Playback has Settings and Music tabs, quiet idle save labels and a bottom lightweight-mode note. Automatic saving and permissions are preserved.

Files:

- `photoview.py`: application and web pages, version 0.9.33.115.
- `group_sharing.py`: Integration tabs, guest upload links, photo sharing and
  the Email/WhatsApp Read me guides. This module must accompany the application.
- `photoview-wifi.py`: restricted Wi-Fi control service for hardware/radio status, on/off, scanning and joining networks; see the root README for older-install setup.
- `maintenance.py`: maintenance and automatic update support.
- `recovery.py`: service startup and recovery hooks.
- `requirements.txt`: application dependencies; existing installations may also
  require their established system packages, face worker and installer kit.

The Email guide explains IMAP setup, Gmail app passwords, automatic checks,
approval choices, supported attachments and troubleshooting. The WhatsApp guide
explains creating and sharing upload links, reviewing submissions, expiry and
revocation, limits, network access and sharing photos back to a group.

Guest upload links are restricted to the network/VPN where PhotoView is
reachable. Public tunnelling is not enabled. Guest uploads always await approval.
The connection shares an upload link through WhatsApp; it does not automatically
read WhatsApp conversations or send messages in the background.

The signed update format still contains only `photoview.py` and `maintenance.py`.
The release builder embeds the sharing module to keep that format compatible.
The development source here retains it as a separate module. Release signing
now uses the 2026-12 key; only its public key is published. Older installations
need the [one-time migration](../release-tools/README.md) before their first
new-key update. Maintenance then provides controls for future additional
public verification keys. No private keys, accounts, settings databases or
personal media are included here.

- `display_health.py`: bounded display/playback diagnostics, filtered logs and optional native HDMI mirroring; embedded in signed updates.

- `seasonal_events.py`: separate Events tabs, calendar date ranges, media collections and mix/takeover playback; embedded in signed updates.

- `video_decoder.py`: signed-update setup-helper preparation, decoder status and explicit system setup CLI. Embedded in the two-file update and included as `kit/photoview-video-setup.py` in clean installers.
