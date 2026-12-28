# PhotoView 0.9.33.94 application source

This is the application source currently deployed and health-checked on the
development Pi. It is not a fresh Pi installer or a signed maintenance update.
Keep the existing installation steps in the repository root for fresh devices.

Files:

- `photoview.py`: application and web pages, version 0.9.33.94.
- `group_sharing.py`: Integration tabs, guest upload links, photo sharing and
  the Email/WhatsApp Read me guides. This module must accompany the application.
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

Release maintainers: the established signed update format contains only
`photoview.py` and `maintenance.py`. Do not publish these files as a drop-in
two-file signed update without also packaging `group_sharing.py` through a
compatible, tested release process. Use the original signing key for update
assets so installed devices continue to verify them. No private keys, accounts,
settings databases or personal media are included in this source snapshot.
