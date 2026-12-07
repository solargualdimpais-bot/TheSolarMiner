# SolarMiner Gateway 0.6.312

- Prevents remote update verification from hitting Nginx's generic 65-second API timeout while the signed Debian package is downloaded and verified.
- Extends the bounded package-download inactivity timeout to tolerate slower home connections.
- Gives the update activation and PWA status monitor a consistent 40-minute deadline so systemd does not terminate a recoverable update before the UI wait ends.
- Adds regression coverage for the proxy deadline, package download timeout, update service limit and PWA wait limit.
