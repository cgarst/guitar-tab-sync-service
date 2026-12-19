# guitar-tab-sync-service

Turns a tab into a Guitar Pro file or [Music Pack](https://cgarst.github.io/MusicPackSpec/) synced to YouTube audio,
through a web UI or REST API. It runs
[teaqu/guitar-pro-youtube-sync](https://github.com/teaqu/guitar-pro-youtube-sync).

## What you get

One job makes each of these files that it can:

| Level | File | Contents | Needs |
|---|---|---|---|
| 5 | `<name> (AI stems).mpak` | Tab and six stems (vocals, drums, bass, guitar, keys, other), which together are the full audio | The built-in [stem separator](#stems) |
| 4 | `<name> (full band + backing).mpak` | Tab, full band audio, and backing track, each with its own sync points | A backing video for the song |
| 3 | `<name> (full band).mpak` | Tab and full band audio | |
| 2 | `<name>_synced.gp` | Guitar Pro file with embedded full band audio | |
| 1 | `<name> (lite).mpak` | Tab and every YouTube video the source has (full band, backing, solo, and others), each with its own sync points. No audio files. | |

If a pack can't be made, the job logs a warning and keeps the other files. To add a missing level to a finished job, select
**Make** next to it on the job page. Level 1 downloads no audio, and Level 5 uses the audio the job kept, if it has it.
Otherwise the song is downloaded again. On a CPU, separation takes minutes per song. To cancel a queued or running job,
select **Stop**.

To leave out the stems, search for the song, open the arrow next to **Download** on a result, and select
**Skip Stems**. To get only Level 1, select **Skip Audio + Stems**. It downloads no audio and
makes no stems, and it doesn't wait for other jobs. Playing a Level 1 pack needs a reader that plays YouTube sources, and a
connection. If the song already has a finished full download, the Level 1 pack is added to it. For the other files, select **Download** next to one on the job page.

## Install the desktop app

The desktop app runs on Windows (x64) and macOS (Apple Silicon, 13.4 or newer), and only your computer can reach it.

1. From [releases](https://github.com/cgarst/guitar-tab-sync-service/releases), download the `.exe` for Windows or the
   `.dmg` for macOS.
2. Run the installer. The Windows installer is unsigned, so if SmartScreen warns you, select **More info**, then
   **Run anyway**.

Files you download from a job go to `Downloads/Tab Sync`. To change that folder, set a YouTube proxy, delete old jobs
automatically, change the **Open in** button, or change the port or access token, select **Settings**. Saving with the token cleared turns it off. Quitting the app
stops running jobs. To check for updates or change the release channel (stable, beta, or alpha), select **Updates**.

## Install the Android app

The app needs Android 10 or newer on an arm64 device with 8 GB of memory or more, and does everything on the device. Download the
`.apk` from [releases](https://github.com/cgarst/guitar-tab-sync-service/releases) and open it. Downloaded files go to
`Downloads/Tab Sync`, from where you can open them in MajesticTab. A finished job also has an **Open in MajesticTab** button. Stems take a few minutes for each song, and keep going with
the screen off.

To check for updates or change the release channel (stable, beta, or alpha), select **Updates**. The app checks at start and
every few hours, and installs only when you select **Install**. The first time, Android asks you to allow installs from
Tab Sync; allow them, go back, and select **Install** again. Open the app again after it updates. Installing stops running jobs.

## Stems

The stems are made on your computer by the [`htdemucs_6s`](https://github.com/facebookresearch/demucs) model, running on
[ONNX Runtime](https://onnxruntime.ai). The first job that makes stems downloads the model (75 MB) from this
repository's releases and keeps it. Songs are separated one at a time; other jobs that need stems wait their turn.

| System | Separates on |
|---|---|
| macOS | The GPU and Neural Engine, through Core ML. The first separation also prepares the model, which takes about half a minute. |
| Windows | The GPU, through WebGPU |
| Docker | The CPU |

If the GPU fails, the CPU separates the song instead. To always use the CPU, set **Separate stems on** to **CPU** in
**Settings** (desktop app). Allow about 4 GB of free memory, and 2 GB of free disk space for a long song.

## Use your own stems

If you have a song's parts as separate YouTube videos or audio files, you can pack those in place of separated stems.
On a finished job with a full band pack, select **Add** next to **Level 6**. Enter one YouTube address on each line,
choose audio files, or both, and select **Add stems**. The job makes `<name> (custom stems).mpak`.

- **Instruments** come from each video's title or file's name ("Drums Only", `Bass.flac`). The page lists the files you
  choose, and you can set or change the instrument of each. To set one for a video, start its line with it:
  `guitar: https://youtu.be/...`. If an instrument can't be told, nothing is downloaded and the job says which one.
- **Drum kit pieces** (kick, snare, toms, cymbals, hi-hat, overheads) are mixed into one drum stem, together with any
  stem that is only called drums.
- **All the stems must start together**, as the parts of one recording do. They are aligned to the song's full band
  audio as a whole, so their intro or speed may differ from it. A stem that is a few milliseconds out of step with the
  song is moved into place, when it can be checked on its own. Where that amount changes along the song, each stretch
  of the stem is moved by its own, with short crossfades between them.
- **Extra silence** that all the stems have before the song's audio starts is cut. Anything audible there is kept.
- **The pack** holds the tab and your stems, on their own timeline with the sync moved to match. The stems are AAC
  `.m4a` files at 192 kbit/s; an AAC `.m4a` that needs no change is copied as it is. It has no full mix and
  no YouTube video, so a part you supply no stem for is not heard.
- **Volumes** are set to the balance of the full band audio: stems are only turned down, so nothing clips, and the pack
  may play quieter than the full mix. The job lists each change. Volumes are left as they are if the stems don't add up
  to the song, for example when an instrument is missing. To keep your files' own volumes, clear **Match stem volumes
  to the song** before you select **Add stems**.
- Adding stems again replaces the pack. A different performance or edit of the song is refused.

## Run with Docker

1. Create a `.env` file next to `docker-compose.yml`. Only the essentials are active:

   ```sh
   # --- Essentials ---

   # Access token required on every request. Generate one with: openssl rand -hex 32
   # Leave empty only if nobody else can reach the port.
   AUTH_TOKEN=

   # The address clients use to reach this service (include a proxy path prefix if you use one).
   PUBLIC_BASE_URL=http://localhost:8080

   # --- Optional ---

   # Host port to publish.
   # GPSYNC_PORT=8080

   # The tab and audio downloader's release is pinned in app/downloader-pin.json. Set GPYTSYNC_VERSION to another release tag,
   # or to latest to follow new releases (used only when GPYTSYNC_BRANCH is empty).

   # Use another tab and audio downloader repo, and/or track one of its branches instead of a release (overrides GPYTSYNC_VERSION;
   # each start installs the branch's newest commit).
   # GPYTSYNC_REPO=cgarst/guitar-pro-youtube-sync
   # GPYTSYNC_BRANCH=raw-flag

   # Send YouTube downloads through a proxy. YouTube blocks datacenter addresses ("Sign in to confirm you're not a bot"), so
   # point this at a proxy on a home connection, e.g. http://user:password@home.example:18888. The tab source and the
   # separation model are reached directly. Treat the value as a secret.
   # YOUTUBE_PROXY_URL=

   # The highest level to offer, 1 to 6 (see "What you get"; 6 is your own stems). Levels above it are not made, shown, or
   # served. For example, 3 stops at the full band Music Pack.
   # MAX_LEVEL=6

   # Offer one level as the only download, without level numbers (1 to 6; MAX_LEVEL is then ignored). With 6, a job gets the
   # song ready and you add your stems on its page.
   # ONLY_LEVEL=

   # Set to 0 to make no stems.
   # STEMS_ENABLED=1

   # CPU threads for separating stems (empty: chosen for you).
   # STEMS_THREADS=

   # Delete a finished job's files / its record and log this many minutes after it finished (0 = keep forever).
   # FILE_TTL_MINUTES=0
   # JOB_TTL_MINUTES=0

   # The "Open in" button on a finished job. {url} is the URL-encoded file address, {url_raw} is not.
   # Both are empty by default, which means no button.
   # OPEN_LINK_TEMPLATE=majestictab://open?url={url}
   # OPEN_LINK_LABEL=MajesticTab
   ```

2. Start the service:

   ```sh
   docker compose up -d --build
   ```

3. Open `http://localhost:8080`. If you set a token, open `http://localhost:8080/?token=<token>` once.

## REST API

[`/openapi.json`](app/openapi.json) describes every route, parameter, and response. For the desktop app, copy the
address and token from **Integrations**. For Docker, add `token=<token>` to each request if you set one.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/search?q=<text>` | Search for songs. |
| `POST` | `/api/jobs` | Start a job. |
| `GET` | `/api/get?q=<text>` | Start a job with a plain GET. |
| `GET` | `/api/audio?q=<link or text>` | Get a video's audio as an `.m4a`. |
| `GET` | `/api/jobs` | List recent jobs. |
| `GET` | `/api/job?id=<id>` | Get job status. Add `log=1` for the log. |
| `POST` | `/api/job/stop?id=<id>` | Stop a queued or running job and delete the files it made. |
| `DELETE` | `/api/job?id=<id>` | Delete a finished or failed job and its files. |
| `GET` | `/api/job/file?id=<id>` | Download the main file. Add `name=<file>` for another. |
| `POST` | `/api/job/stems?id=<id>` | Make the stems for a finished job that has none, from the audio it kept. |
| `POST` | `/api/job/make?id=<id>&output=<kind>` | Make a missing file for a finished job. |
| `POST` | `/api/job/stem-upload?id=<id>&name=<file name>` | Send an audio file, as the body, to use as a stem. |
| `POST` | `/api/job/custom-stems?id=<id>` | Make a pack with your own stems. Send `stems`: one `[instrument:] address` or `upload:<id>` on each line. |
| `GET` | `/healthz` | Check that the service is running. |

To start a job, send `song` (a song ID, song page URL, or search text). Search text returns `409` with a list of matches;
send the `song` ID you want, or add `first=1` to take the first match. To rerun a song, add `force=1`.

`file_url` names the best file the job made. To ask for one kind, add `output=stems` (Level 5), `output=backing` (4),
`output=band` (3), `output=gp` (2), or `output=lite` (1). If the job couldn't make that file, it reports `failed` with the reason. When you start a job,
`output=lite` also makes it a Level 1 download, which fetches no audio.

`/api/audio` takes a YouTube video link or search text. A link starts a job whose file is the video's audio. Search text
returns `409` with a list of matches; send the `url` you want as `q`. Playlists and live streams are not supported.

```sh
curl -X POST -d song=23063 localhost:8080/api/jobs
curl localhost:8080/api/job?id=23063-ab12cd
curl -OJ localhost:8080/api/job/file?id=23063-ab12cd
```

## Use with MajesticTab

In [MajesticTab](https://github.com/cgarst/majestictab), go to **Settings**, then **Search providers**, and add one of
these addresses. Replace `<address>` with the service address, such as `http://localhost:8080`. If you use a token,
append `&token=<token>` with your token in it. The token then syncs and is backed up with your search providers.

- **Automatic:** `<address>/api/get?q=%s`. In **Tools**, open **Fill in missing tabs** and select **Search**. To take the
  first match without being asked, append `&first=1`.
- **Review each song:** `<address>/get?q=%s`. In **Tools**, open **Fill in missing tabs**, select the arrow beside
  **Search**, and choose this provider. When the job finishes, select **Open in MajesticTab** (requires
  `OPEN_LINK_TEMPLATE` and `OPEN_LINK_LABEL`; see the [`.env` example](#run-with-docker)).

Either address also lets MajesticTab get a song's audio from this service, from the tab's **Sound** menu. There is
nothing else to add.

## Develop

### Build the desktop app

Run the script for your system. It installs missing build tools, builds the app, installs it, and starts it. Installing
closes a running Tab Sync, which stops its jobs.

```sh
scripts/build-macos.sh      # macOS on Apple Silicon
scripts\build-windows.cmd   # x64 Windows
```

The Windows build needs the Visual Studio 2026 C++ build tools.

To skip starting the app, add `--no-run`. To only build, add `--no-install`. On a Mac without the Xcode command line
tools, the script opens their installer; run the script again afterward. For signing and notarization settings, see
[`desktop/build.py`](desktop/build.py).

The desktop build bundles the release of the tab and audio downloader pinned in
[`app/downloader-pin.json`](app/downloader-pin.json). To bundle the newest commit of another repository or branch
instead, create `scripts/upstream.conf`, which Git ignores, with one address in it:

```
https://github.com/OWNER/NAME/tree/BRANCH
```

Leave off `/tree/BRANCH` for the default branch. Lines starting with `#` are comments.

### Build the Android app

```sh
android/build.sh
```

It needs the Android SDK with NDK 27.2.12479018, JDK 21 (`JAVA_HOME`), Python 3.13 (`BUILD_PYTHON` or `python3.13`), and
Rust with the `aarch64-linux-android` target. It makes a debug APK, or a signed release APK when the signing variables in
[`android/build.sh`](android/build.sh) are set.

### Publish a release

Run `desktop/set_github_secrets.sh` and `android/set_github_secrets.sh` once. A push to `main` that touches the app then publishes an alpha. To publish a
beta or stable release, run the [release workflow](.github/workflows/alpha.yml) by hand, then raise the version in
`desktop/src-tauri/tauri.conf.json`. Keep a copy of the updater key and its password, because installed apps accept only
updates signed with that key. The same goes for the Android key, which is also MajesticTab's. To try an Android build
without releasing, run the workflow by hand on another branch.

### Run tests

```sh
python3 tests/test_<name>.py
(cd separator && cargo test --release)
```

The Python tests need no Rust or model. To change the separator, also change its version in `separator/Cargo.toml` and
`app/stems.py`. [`tools/export_model.py`](tools/export_model.py) makes the model from the official Demucs checkpoint. To
test with it, set `STEMS_REAL_MODEL` to its path.

Most tests run offline. Pack validation in `test_mpak.py` needs git, Node 22 or later, npm, and network access.
`tests/smoke.sh [base-url] [song]` tests the API of a running service.

## License

[MIT](LICENSE). The project it runs,
[guitar-pro-youtube-sync](https://github.com/teaqu/guitar-pro-youtube-sync), and the
[Demucs](https://github.com/facebookresearch/demucs) model are MIT too, each with its own copyright holder.
