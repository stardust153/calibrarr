# Calibrarr

Connect your Sonarr/Radarr instances, mark shows/movies (down to individual
seasons/episodes for Sonarr) as `scan` or `ignore`, and let Calibrarr
periodically recalculate each quality tier's min/max/preferred size **from the
files you actually have** — instead of static values from a guide. Files that
sit far outside a tier's normal range get flagged so you can review them
before they skew anything.

Every behavior is configurable **per instance**:
- Auto-apply (push changes straight to Sonarr/Radarr) vs. a review queue you approve/reject from
- Default flag (`scan`/`ignore`) for newly discovered movies/shows
- Buffer % applied to the final min/max (with optional per-quality-tier overrides)
- Scan interval
- Minimum sample size before a tier is touched at all

## How the numbers work

For each file, Calibrarr computes **MB per minute of actual runtime** (the
same unit Sonarr/Radarr use for `minSize`/`maxSize`) — pulled from each file's
own measured `mediaInfo.runTime`, not the show/movie's nominal runtime, so a
double-length premiere/finale doesn't get miscounted as a bitrate anomaly.
Files are grouped by quality tier, using only files belonging to `scan`-flagged
movies/shows (or the specific episodes, for Sonarr).

**Outlier detection** grows a "normal" core outward from the standard Q1/Q3
range: a file just past either edge gets absorbed into the core if the gap to
it is small relative to the core's own internal spacing, and the core's stats
get recomputed each time it grows, repeating until nothing more gets absorbed.
Anything left outside is flagged. This scales naturally with library size —
a quality tier with hundreds of files needs a wider tolerance than one with a
dozen, and this falls out of the method rather than a fixed formula.

**Min/max** is anchored to the tier's own largest/smallest *considered* file —
scan-eligible files, minus active outliers, plus anything you've explicitly
dismissed — padded by a margin based on the core's spread, then your buffer %
on top. This is deliberately independent of the outlier-detection margin, so
widening what counts as "normal" doesn't also inflate the min/max range.

**Preferred** (Radarr only — Sonarr's API doesn't currently expose it) is the
mean of the plain fence-based core, unaffected by dismissed outliers.

On the Outliers page:
- **Dismiss** stops flagging a specific file again, but keeps it fully in the
  pool — it can still define the min/max going forward. Reversible from the
  "Previously dismissed" list.
- **Set to ignore** excludes the episode/movie entirely from every
  calculation. Reversible from the Movies/Shows page.

For Sonarr, Movies/Shows is a fold-out Show → Season → Episode tree. Flags
inherit downward (episode ← season ← show) unless overridden; setting a flag
at the show or season level clears every override beneath it.

## Running it

```bash
git clone https://github.com/<your-username>/calibrarr.git
cd calibrarr
docker compose up -d --build
```

Then open `http://<host>:8730`, add your Sonarr/Radarr instance(s) (name, base
URL, API key — found under Settings → General in each app), and configure the
per-instance settings. Data is stored in SQLite under `./data`.

No auth is included by default (meant for a LAN alongside the rest of your
*arr stack) — put it behind your reverse proxy / VPN if you expose it
externally.

### TrueNAS SCALE

Since 24.10, TrueNAS SCALE apps run on plain Docker, so you can build locally
without a registry:

```bash
# on the TrueNAS host, in the cloned project folder
sudo docker build -t calibrarr:latest .
```

Then in the UI: **Apps → Discover Apps → ⋮ → Install via YAML**, using:

```yaml
services:
  calibrarr:
    image: calibrarr:latest
    container_name: calibrarr
    ports:
      - "8730:8730"
    volumes:
      - /mnt/<pool>/apps/calibrarr/data:/data
    restart: unless-stopped
```

## Using this alongside Recyclarr

Safe to run both, as long as your Recyclarr config for that instance doesn't
include a `quality_definition:` block — [Recyclarr's docs are explicit that
without one, it never touches quality
definitions](https://recyclarr.dev/reference/configuration/quality-definition/)
at all. If you do have that block (common in TRaSH-guide starter configs),
every `recyclarr sync` will overwrite what Calibrarr calculates. Recyclarr's
custom formats / quality profiles are unaffected either way — Calibrarr only
touches the size (`minSize`/`maxSize`/`preferredSize`) side of things.

## Upgrading from ArrSize

This project was previously called ArrSize. Existing data is picked up
automatically — `CALIBRARR_DATA_DIR` falls back to `ARRSIZE_DATA_DIR` if set,
and an existing `arrsize.db` is used in place if a fresh `calibrarr.db` isn't
already present. No manual migration needed.

## Notes / limitations

- Quality definitions in Sonarr/Radarr are global lists (per quality tier),
  not per quality-profile — that's the granularity this edits.
- Custom Formats / scoring (the "prefer x265", "avoid CAM" side of things) is
  out of scope — pair this with Recyclarr/Profilarr/TRaSH Guides for that (see
  above for how they coexist).
- Outlier detection and min/max are size/bitrate-based only; it doesn't
  currently split a quality tier by codec, so a tier with a real mix of e.g.
  x265 and AV1 could still have its range influenced by the codec mix. Codec
  is shown on flagged outliers to help you spot this manually.
- No built-in authentication — this is meant to sit on a trusted LAN next to
  the rest of your *arr stack.

## Contributing

Issues and PRs welcome. This started as a personal tool built through a lot of
back-and-forth tuning against a real library, so if a calculation looks wrong
for your setup, an issue with the actual numbers involved (sample counts,
what you expected vs. got) is the most useful kind of report.

## License

MIT — see [LICENSE](LICENSE).
