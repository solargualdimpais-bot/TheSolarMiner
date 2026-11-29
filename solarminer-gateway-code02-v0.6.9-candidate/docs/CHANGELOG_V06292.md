# SolarMiner Gateway CODE02 v0.6.292

- Generate a sunset-anchored 24/48-hour estimate immediately when no valid snapshot exists, rather than leaving the PWA blank until another sunset.
- Refresh an early recovery snapshot at that day's sunset, then retain the valid result until the following sunset.
- Show in the PWA when the displayed values are a recovery estimate awaiting the scheduled sunset refresh.
