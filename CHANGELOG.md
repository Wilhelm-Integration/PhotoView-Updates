# Changes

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
