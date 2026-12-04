# guitar-tab-sync-service

Turns a tab into a Guitar Pro file or [Music Pack](https://cgarst.github.io/MusicPackSpec/) synced to YouTube audio,
through a web UI or REST API. It runs
[teaqu/guitar-pro-youtube-sync](https://github.com/teaqu/guitar-pro-youtube-sync).

## What you get

One job makes each of these files that it can:

| Level | File | Contents | Needs |
|---|---|---|---|
| 5 | `<name> (stems).mpak` | Tab and six stems (vocals, drums, bass, guitar, keys, other), which together are the full audio | [StemDeck](https://github.com/stemdeckapp/stemdeck) |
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
connection. If the song already has a finished full download, the Level 1 pack is added to it. For the other files, select **Download** next to one on the job page. A full download offers its Level 1 pack as soon as it has
the tab and sync points, before the audio and stems are ready.

## Install the desktop app

The desktop app runs on Windows (x64) and macOS (Apple Silicon and Intel), and only your computer can reach it.

1. From [releases](https://github.com/cgarst/guitar-tab-sync-service/releases), download the `.exe` for Windows or the
   `.dmg` for macOS (`aarch64` for Apple Silicon, `x64` for Intel).
2. Run the installer. The Windows installer is unsigned, so if SmartScreen warns you, select **More info**, then
   **Run anyway**.
3. **Optional:** For stems, select **Install StemDeck** or **Open StemDeck** on the front page.

Files you download from a job go to `Downloads/Tab Sync`. To change that folder, set a YouTube proxy, delete old jobs
automatically, change the **Open in** button, or change the port or access token, select **Settings**. Quitting the app
stops running jobs, but StemDeck stays open until you quit it. To check for updates or change the release channel (stable,
beta, or alpha), select **Updates**.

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

   # Pinned versions. Set either one to latest to follow new releases.
   # GPYTSYNC_VERSION=v1.2.2   (used only when GPYTSYNC_BRANCH is empty)
   # STEMDECK_VERSION=0.21.0

   # Use another tab and audio downloader repo, and/or track one of its branches instead of a release (overrides GPYTSYNC_VERSION;
   # each start installs the branch's newest commit).
   # GPYTSYNC_REPO=cgarst/guitar-pro-youtube-sync
   # GPYTSYNC_BRANCH=raw-flag

   # Send YouTube downloads through a proxy. YouTube blocks datacenter addresses ("Sign in to confirm you're not a bot"), so
   # point this at a proxy on a home connection, e.g. http://user:password@home.example:18888. The tab source and StemDeck are
   # reached directly. Treat the value as a secret.
   # YOUTUBE_PROXY_URL=

   # Set to 0 to skip stems: the bundled StemDeck container is not started.
   # STEMDECK_ENABLED=1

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

`STEMDECK_URL` (default `http://stemdeck:8000`) points the service at another StemDeck.

## REST API

[`/openapi.json`](app/openapi.json) describes every route, parameter, and response. For the desktop app, copy the
address and token from **Integrations**. For Docker, add `token=<token>` to each request if you set one.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/search?q=<text>` | Search for songs. |
| `POST` | `/api/jobs` | Start a job. |
| `GET` | `/api/get?q=<text>` | Start a job with a plain GET. |
| `GET` | `/api/jobs` | List recent jobs. |
| `GET` | `/api/job?id=<id>` | Get job status. Add `log=1` for the log. |
| `POST` | `/api/job/stop?id=<id>` | Stop a queued or running job and delete the files it made. |
| `DELETE` | `/api/job?id=<id>` | Delete a finished or failed job and its files. |
| `GET` | `/api/job/file?id=<id>` | Download the main file. Add `name=<file>` for another. |
| `POST` | `/api/job/stems?id=<id>` | Make the stems for a finished job that has none, from the audio it kept. |
| `POST` | `/api/job/make?id=<id>&output=<kind>` | Make a missing file for a finished job. |
| `GET` | `/healthz` | Check that the service is running. |

To start a job, send `song` (a song ID, song page URL, or search text). Search text returns `409` with a list of matches;
send the `song` ID you want, or add `first=1` to take the first match. To rerun a song, add `force=1`.

`file_url` names the best file the job made. To ask for one kind, add `output=stems` (Level 5), `output=backing` (4),
`output=band` (3), `output=gp` (2), or `output=lite` (1). If the job couldn't make that file, it reports `failed` with the reason. When you start a job,
`output=lite` also makes it a Level 1 download, which fetches no audio.

```sh
curl -X POST -d song=23063 localhost:8080/api/jobs
curl localhost:8080/api/job?id=23063-ab12cd
curl -OJ localhost:8080/api/job/file?id=23063-ab12cd
```

## Use with MajesticTab

In [MajesticTab](https://github.com/cgarst/majestictab), go to **Settings**, then **Search providers**, and add one of
these addresses. Replace `<address>` with the service address, such as `http://localhost:8080`. If you use a token,
append `&token=$token`.

- **Automatic:** `<address>/api/get?q=$s`. In **Tools**, open **Fill in missing tabs** and select **Search**. To take the
  first match without being asked, append `&first=1`.
- **Review each song:** `<address>/get?q=$s`. In **Tools**, open **Fill in missing tabs**, select the arrow beside
  **Search**, and choose this provider. When the job finishes, select **Open in MajesticTab** (requires
  `OPEN_LINK_TEMPLATE` and `OPEN_LINK_LABEL`; see the [`.env` example](#run-with-docker)).

## Develop

### Build the desktop app

Run the script for your system. It installs missing build tools, builds the app, installs it, and starts it. Installing
closes a running Tab Sync, which stops its jobs.

```sh
scripts/build-macos.sh     # macOS
scripts/build-windows.sh   # x64 Windows, in Git Bash
```

To skip starting the app, add `--no-run`. To only build, add `--no-install`. On a Mac without the Xcode command line
tools, the script opens their installer; run the script again afterward. For signing and notarization settings, see
[`desktop/build.py`](desktop/build.py).

### Publish a release

Run `desktop/set_github_secrets.sh` once. A push to `main` that touches the app then publishes an alpha. To publish a
beta or stable release, run the [release workflow](.github/workflows/alpha.yml) by hand, then raise the version in
`desktop/src-tauri/tauri.conf.json`. Keep a copy of the updater key and its password, because installed apps accept only
updates signed with that key.

### Run tests

```sh
python3 tests/test_<name>.py
```

Most tests run offline. Pack validation in `test_mpak.py` needs git, Node 22 or later, npm, and network access.
`tests/smoke.sh [base-url] [song]` tests the API of a running service.
