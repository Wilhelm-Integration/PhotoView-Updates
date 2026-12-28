# PhotoView 0.9.33.96: installer, updates and signing-key instructions

Version 0.9.33.96 adds a Read me guide under Maintenance → Release signing keys.
Pis already on 0.9.33.95 can update normally; they already trust this key.

The public verification key has fingerprint:

```text
SHA256:XGKss6k6fVvDkYj9OwJvy4ZV5cMGMnqMzB3WoEjxFfU
```

The private signing key stays on the maintainer's PC. It is never needed on a
Pi and must never be entered in the website. The public key is downloadable as
`PhotoView-release-key-2026-12.pub`.

## Fresh Pi

Use the clean installer `PhotoView-clean-0.9.33.96.zip`, or the repository's
normal `install.py` installer, which selects the newest stable clean installer.
Use Raspberry Pi OS Lite Trixie 64-bit, Python 3.13, and the first account named
`raspberry` (UID 1000). The ZIP is an application installer, not a bootable SD
image. Extract into a new directory and run `bash kit/install.sh` as that user.
The installer needs internet for system packages. It creates one admin account
with a unique temporary password and an empty library. Follow `START HERE.txt`.

Fresh installations already trust the new public key. Pi 5 / 4 GB is tested;
older Pi models and the lightweight mode retain the compatibility limitations
described in the main setup guide.

## Existing Pi: one-time migration before the first new-key update

Older PhotoView versions trust the previous release key and will correctly
reject an update signed only by this new key. They need this explicit,
one-time addition of the new public key. The old key is retained for existing
signed releases and backups; verification is never switched off.

1. Make and save a backup before updating. Use the maintainer's trusted
   repository/release page for the migration script and compare the public
   fingerprint above with the maintainer's published fingerprint.
2. Sign in to the Pi terminal as the PhotoView service user (`raspberry` on
   standard installs, or `pi` on the separately prepared development Pi).
3. Download and review `PhotoView-trust-release-key-2026-12.py` from this release.
   It contains only a public key. It backs up `maintenance.py` and adds the key
   without replacing accounts, photos, settings or signature checks.
4. Run the following, adjusting the script path if you downloaded elsewhere:

```bash
sudo systemctl stop photoview
python3 PhotoView-trust-release-key-2026-12.py --app "$HOME/photoview" --accept-fingerprint 'SHA256:XGKss6k6fVvDkYj9OwJvy4ZV5cMGMnqMzB3WoEjxFfU'
sudo systemctl start photoview
```

Always start the service again, even if the migration reports an error. If the
script reports an unexpected key or a pending operation, stop and resolve that
issue rather than modifying verification by hand. Running the migration again
after success is harmless.

5. Open **Maintenance → Updates**, download/verify the release from GitHub or
   choose `PhotoView-0.9.33.96.pvu`, then confirm `UPDATE` and apply it. Check the
   version after restart. Normal automatic installation can resume after the
   public-key migration; a previously failed automatic attempt can be retried
   manually through Maintenance.

The migration is a manual trust decision because the original private signing
key is unavailable. It cannot be delivered as an old-key signed automatic
update. Do not reinstall over an existing PhotoView installation.

## Future key changes through the website

Version 0.9.33.95 adds **Maintenance → Release signing keys**. An administrator
can paste an additional **public** `ssh-ed25519` key, select **Check public
key**, compare its fingerprint with the trusted maintainer's fingerprint, then
select **Trust this public key**. Private keys are rejected. Up to ten extra
public keys can be trusted per Pi. Additional keys can be removed; built-in
keys remain available for existing release/backup compatibility.

Only trust keys from your maintainer: adding a key authorizes updates signed
by its matching private key. Finish any staged update, restore or upload before
changing trusted keys. These extra trust settings are device-local; record
public keys separately when planning recovery on another device.

## Release checks

The release preserves the existing two-file `.pvu` format by embedding sharing
support into the application. Existing accounts, sessions, settings and media
are retained during a normal update. Both installer and update signatures are
verified using OpenSSH Ed25519 signatures. Download checksums are supplied in
`SHA256SUMS`.
