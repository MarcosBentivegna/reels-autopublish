# reels-autopublish

The publishing half of a pipeline that ran a faceless Instagram, TikTok and YouTube Shorts account on autopilot: one or more reels a day, generated, rendered, scheduled and cleaned up with no manual steps.

The account reached **11.1K Instagram followers** and **621,789 views in 90 days** (533K of them from reels). This repo holds the parts that are not tied to that account and can run any other one: the content generation (prompts, characters, visual style) stays private.

## What it does

```
 render reel ──► mux ──► buffer-upload ──► publish-reel ──► cleanup (next day)
                  │            │                │
            music track   Buffer asset ID   Instagram, TikTok, YouTube
            rotation

 preflight checks tools, state and credentials before the batch
```

| Command | What it does |
|---|---|
| `preflight` | Checks tools, disk, state files, a **real test upload to Drive** and that the saved Buffer channel ids still match the live account. Exit code 1 blocks the batch. |
| `mux` | Adds a background track to a silent video. Avoids the last N tracks, trims to the real video length with `ffprobe`, fades in and out, logs which track went into which reel. |
| `buffer-upload` | Uploads a local video directly to Buffer and prints an asset ID you can reuse across channels. |
| `upload` | Uploads files to Google Drive and returns a public download link for the configured media types. |
| `publish-reel` | Schedules a reel through Buffer from an asset ID or a public video URL, and logs `video → time → post ids` when you pass `--name`. `--draft` saves drafts for review. |
| `cleanup` | Deletes past days locally and moves their Drive copies to the trash (recoverable for 30 days). Decides by the date in the folder name, not file age. |

## Lessons the code encodes

Each of these broke something on a live account first. They are written down in the docstrings next to the code they shaped.

- **Check by writing, not by authenticating.** A Drive token can refresh fine and still lack write permission. Preflight uploads and deletes a probe file, because a failure at publishing time means the day's videos are already rendered for nothing.
- **Buffer's `editPost` is stricter than its schema.** Text, assets and metadata are marked optional, but a time-only edit of an Instagram post fails validation. And without an explicit `mode`, the call returns success while the scheduled time stays the same.
- **Never test an edit on a real queued post.** A test caption that is not reverted gets published as is. Test with `--draft`, then delete.
- **Custom cover images are rejected at runtime** even though the schema accepts them. The working option is a frame offset, only on Instagram and TikTok.
- **Retention by calendar date, not by age.** A daily job with a "24 hours old" rule keeps a reel rendered at 23:00 for an extra day.
- **Trash, do not delete,** in anything that runs unattended.
- **Why Buffer and not Metricool** for posting: the Metricool plan tested capped publications at 20 a month, below one reel a day on three networks.

## Setup

Requires Python 3.11+ and `ffmpeg`.

```bash
git clone https://github.com/MarcosBentivegna/reels-autopublish
cd reels-autopublish
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

In your content project:

```bash
cp reels.example.toml reels.toml   # every value is optional
mkdir -p secrets tracks
```

1. **Buffer.** Connect your channels, put an API key in `secrets/buffer_token.txt` and run `reels-autopublish buffer-channels`. Include `assets:write` when creating the key for direct uploads. By default, `buffer-channels` and `buffer-upload` use the first organization on the key. If you save channel IDs from another organization manually, pass that same organization to `buffer-upload --organization-id`.
2. **Google Drive (optional).** For Drive uploads and cleanup, create an OAuth client of type "Desktop app" in Google Cloud Console, enable the Drive API and save the JSON as `secrets/credentials.json`. While the consent screen is in testing mode, add your Google account as a test user. Then run `reels-autopublish drive-login` once.
3. Put your music in `tracks/`.

`secrets/` is gitignored as a whole.

## Daily run

Set `DUE_AT` to the desired UTC date and time in ISO 8601 format, including the `Z` suffix.

```bash
reels-autopublish preflight --skip drive || exit 1
VIDEO_DIR="output/$(date +%Y%m%d)/videos"
reels-autopublish mux "$VIDEO_DIR/silent.mp4" "$VIDEO_DIR/reel.mp4" || exit 1
ASSET_ID=$(reels-autopublish buffer-upload "$VIDEO_DIR/reel.mp4") || exit 1
reels-autopublish publish-reel --asset-id "$ASSET_ID" --title "Your reel title" \
  --caption-file "$VIDEO_DIR/reel.txt" \
  --due-at "${DUE_AT:?set the UTC publish time}" --cover-ms 4500 --name reel.mp4
```

`buffer-upload` accepts MP4, MOV, M4V, AVI and WebM files up to 100 MiB. Buffer keeps the asset while a scheduled post or draft uses it. For files hosted elsewhere, `publish-reel --video-url` accepts a direct public media URL. Keep that URL reachable until the post goes live. Buffer's help center lists Google Drive links as unsupported for this use. [Buffer media hosting](https://developers.buffer.com/guides/hosting-media.html) · [Buffer API troubleshooting](https://support.buffer.com/articles/troubleshooting-buffers-api-VgBuQXUCDI)

If one channel fails, `publish-reel` exits with code 1 and prints the confirmed post IDs as JSON on stdout. It names the failed channel and the channels it did not attempt on stderr. Check the failed channel's queue in Buffer before retrying, especially after a timeout. Reuse the same asset ID with `--networks` set to the channels that still need a post.

And once a day from cron or launchd:

```bash
reels-autopublish cleanup --local-only
```

If you also use Drive, run `preflight` and `cleanup` with their default options to include Drive. Cleanup uses the folder date, so schedule it after any jobs that still need the old files.

On macOS, keep the project outside `~/Documents`, `~/Desktop` and `~/Downloads`: launchd jobs get "Operation not permitted" there, and granting Full Disk Access did not fix it reliably.

## Tests

`pytest` covers config resolution, track rotation, the ffmpeg mux end to end (skipped without ffmpeg), every Buffer request shape against a fake transport, retention dates and the preflight checks. CI runs them on Python 3.11 to 3.13.

## License

MIT
