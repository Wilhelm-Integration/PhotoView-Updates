# Publishing PhotoView updates

The maintenance PC has a `Publish-GitHub.ps1` script in the PhotoView workspace.
It prepares an explicit allowlist of application source and documentation, checks
for common secret patterns and whitespace errors, and pushes without force.
It does not upload the workspace, personal media, databases, certificates,
backups, saved passwords or release-signing keys.

The maintenance PC can also publish with the owner's saved GitHub token file.
The script reads it through a scoped Git credential prompt helper; the token
is never embedded in a Git command, project file or commit. The configured
token passed GitHub API authentication and a dry-run push on 2026-12-28.
Run the script under the owner's Windows account so the credential file is
accessible. An alternative file can be selected with `-TokenFile <path>`.
Token validity can change if it expires, is revoked or loses repository access.

Alternative one-time setup with Git Credential Manager:

```powershell
./Publish-GitHub.ps1 -Connect -PrepareOnly
```

Complete GitHub's device sign-in as an account with write permission to
`Wilhelm-Integration/PhotoView-Updates`. Git Credential Manager stores the
credential through the operating system's credential store; it is not saved
in project source. An organization may require additional authorization.

For later updates, after the user requests publishing:

```powershell
./Publish-GitHub.ps1 -PrepareOnly
./Publish-GitHub.ps1
```

Keep `README.md`, `CHANGELOG.md` and `src/README.md` consistent with the source
version before publishing. Review the staged diff and run checks appropriate
to the change. The script refuses unexpected staged files and divergent remote
history. If a push fails after committing, inspect the repository and retry the
push after resolving access or remote changes; do not force-push.

Publishing source does not itself produce a signed `.pvu` update or replace an
existing release. Version 0.9.33.95 uses the explicitly rotated 2026-12 signing
key and embeds the sharing module for the established update format. Fresh
installers include its public key; older devices need the documented one-time
public-key migration before verifying the new release. See
[release migration instructions](release-tools/README.md). Never put the private
signing key in this repository or disable verification to install an update.
