# Changelog

## Unreleased

**Before updating:** back up the data folder, and consider turning auto-apply off
for the first scan.

### Changed behaviour
- Auto-apply now queues changes over a per-instance review threshold
  (default 10%). This includes any change from a live value of 0 or unlimited.
- Dismissing recalculates that tier immediately and clears other files that fit
  the new limit. A dismissal belongs to one file, not to a movie/episode slot.
  Existing dismissals are tied to whatever file is there at the next scan.
- Rejected changes are no longer re-proposed unless the values move by more than
  the minimum difference.
- "Clear queue" keeps past changes in History.
- Manual scans run in the background. The Sonarr show page lists files as of the
  last scan.
- The container drops from root to `PUID:PGID` (default 1000).

### Added
- Minimum difference setting (MB/min or %)
- Change history with revert and "Allow again"
- Optional hard max per tier; reset for tier buffer overrides
- Editing an instance's name, URL and API key
- Pages update in place; stacked layout on narrow screens
- Sonarr v5 detection (instances are grayed out and left untouched)
- Image published to `ghcr.io`, healthcheck, tests

### Fixed
- Deleting an instance now removes all of its data (and leftovers from earlier
  deletions are cleaned up at startup)
- Multi-episode files without a measured runtime use the combined runtime
- Scans and writes for one instance can no longer overlap
- Restarting no longer postpones scheduled scans
- Approving a stale or already-handled change is refused with a message
- Settings are validated on the server; cross-site form posts are blocked
- Values are limited to what Sonarr/Radarr accept

### Not done yet
- Sonarr v5 support
- Login/authentication
- Outlier method changes (codec grouping, median/MAD, higher minimum sample)
