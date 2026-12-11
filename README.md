# DroidCanvas
Android Digital Creations Catalogue &amp; Community Platform

## Creation workflow

Sign in at `/accounts/login/`. Creators can manage their submissions at
`/creations/` and reviewers can process pending submissions at `/review/`.
Submission forms use the active fields configured for the selected category;
new submissions and edits are reviewed before their assets become public.
Administrators do not receive creation moderation access.

## Private creation uploads and APK scanning

Creation uploads are stored under `DROIDCANVAS_PRIVATE_MEDIA_ROOT` (default:
`private_uploads` in the project directory). This directory must not be exposed
by the web server or served as static/media content. Downloads must go through
the application asset endpoint, which checks approval status and APK scan
status.

Application APK uploads are limited to 100 MiB, parsed for Android manifest
and package metadata, and scanned by a local ClamAV `clamd` daemon. They remain
private unless the scan succeeds and the creation is Approved. A scanner
connection failure, timeout, malformed response, or detection leaves the APK
quarantined. Structural and malware checks reduce risk but do not prove an APK
is safe; uploaded APKs are never executed or installed by DroidCanvas.

Install and run ClamAV locally, then configure `clamd` to accept connections
only on loopback TCP `127.0.0.1:3310` or a local Unix socket. Configure
ClamAV's `StreamMaxLength`, `MaxFileSize`, and `MaxScanSize` to allow a complete
100 MiB APK scan, and set its scan limits and timeout appropriately for the
deployment. Do not expose the daemon port to public networks. Configure the application with:

- `DROIDCANVAS_CLAMD_HOST` (default `127.0.0.1`)
- `DROIDCANVAS_CLAMD_PORT` (default `3310`)
- `DROIDCANVAS_CLAMD_UNIX_SOCKET` (optional; takes precedence over TCP)
- `DROIDCANVAS_CLAMD_TIMEOUT` (seconds; default `60`)
- `DROIDCANVAS_PRIVATE_MEDIA_ROOT` (private filesystem storage location)

The application does not install ClamAV or send uploads to external scanning
services. Keep the daemon available before enabling APK submissions; when it
is unavailable, APKs are retained privately with a failed scan status and
cannot be approved for public access.

The automated tests use a simulated ClamAV protocol response. They do not
verify a running daemon; deployment must test against its configured `clamd`
instance before treating APK scanning as production-ready.
