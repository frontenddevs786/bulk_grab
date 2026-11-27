# Deploying on Railway

## How it works on the server
* **Files never touch the server's disk.** When a file is saved, the server opens it at the source site and passes the
  bytes on to the visitor's browser *while they arrive*. The browser writes the file straight into the **Downloads
  folder of the visitor's own device** (phone, tablet or computer). No size limit from the server's storage, no
  clean-up job, no Volume needed for files.
* **History lives in SQLite** (`bulk_grab.sqlite`): the links, file names, sizes, status and errors of every batch.
  Only this small database is stored on the server. Each visitor (identified by a cookie) sees only their own history.
  History older than `BULK_GRAB_HISTORY_DAYS` (default 90) is deleted automatically. Each history row has
  **Download again**, which puts the links back into the downloader.
* Each file has **Save / Retry** next to it. A scanned web page (many images, CSS, JS) is sent as **one ZIP that is built
  on the fly**; **Save all (ZIP)** does the same for a whole batch.
* If the connection to the source drops half way, the server reconnects and continues from the last byte; the visitor's
  download just pauses for a moment. If the browser itself loses the download, its **Resume** button works too (the
  server supports HTTP Range for direct files).
* No visitor can pick a server folder, stop the server or change server settings. Links to private / internal addresses
  (and redirects to them) are refused.

## Steps
1. Put the project in a (private) GitHub repository. Keep `Dockerfile`, `railway.json` and `requirements-server.txt`.
2. Railway -> **New Project -> Deploy from GitHub repo**. It builds the `Dockerfile` (ffmpeg and yt-dlp are installed).
3. Service -> **Settings -> Networking -> Generate Domain**. Open the address: that is your site.
4. Service -> **Variables** (all optional):

| Variable | What it does |
|---|---|
| `BULK_GRAB_PASSWORD` | Everybody must enter this password (any user name). **Recommended**, otherwise anybody who finds the address can use your server and your bandwidth. |
| `BULK_GRAB_MAX_CONCURRENT` | Files being sent at the same time on the whole server (default 3). Each one uses a little memory and bandwidth, no disk. |
| `BULK_GRAB_HISTORY_DAYS` | Days of history kept in SQLite (default 90, `0` = keep for ever). |
| `BULK_GRAB_COOKIES` | Contents of a `cookies.txt` (Netscape format) for sites that need a login. |

5. **Volume (optional, only to keep the history):** Service -> right-click canvas -> **Volume** -> mount path `/data`.
   The app puts the SQLite database there automatically, so history survives redeploys. The smallest volume is plenty:
   downloaded files are never stored. Without a volume everything works the same, but the history starts empty after
   every redeploy.

## Good to know
* **Bandwidth is what you pay for.** Every byte comes in from the source site and goes out to the visitor, so a 1 GB
  video uses about 1 GB of the server's traffic (Railway bills outgoing traffic). Set `BULK_GRAB_PASSWORD`.
* **Keep the page open** while files are being started: the page starts the next files as the previous ones finish. Once a
  file has started, the browser's own download carries on even if you close the page. A batch whose page was closed
  is closed automatically after 30 minutes; files that were never started are marked "Not saved".
* **Very long downloads:** a proxy in front of the app may cut a single request that stays open for a very long time.
  If that happens the browser shows the download as interrupted: press its **Resume** button, or **Retry** in the table.
* **Videos that need joining** (YouTube's separate video and audio) are joined on the fly into a *fragmented MP4*. It plays
  everywhere, but some players do not show the total length or allow seeking. Their size is not known in advance, so
  the browser shows no percentage for them. Audio is converted to MP3 on the fly (uses some CPU).
* **YouTube** often refuses servers in data centres ("Sign in to confirm you are not a bot"). Export your YouTube cookies
  with a browser extension (e.g. "Get cookies.txt LOCALLY") and paste the whole file into `BULK_GRAB_COOKIES`.
* Pages built with JavaScript and Cloudflare-protected pages need the optional browser add-on (Playwright). It is not in
  the Docker image to keep it small.
* gofile.io links work: a guest login is created automatically.
* Browsers may ask once to allow "multiple downloads". Allow it, or turn off "Start saving to this device
  automatically" and use the Save buttons.
* Pausing is done in the browser's own download list. In the table you can **Stop** a file that is being sent, or
  **Skip** one that has not started.
* **Upgrading from an older version:** that version kept a copy of every file on the server. On start-up the new version
  deletes those leftover copies (`downloads/users/...`) and marks the old history rows "Files removed".
* Run locally as before with `python app.py`: on your own computer files are still saved into the folder you choose.
  Other devices on your network get the streaming behaviour described above. Set `BULK_GRAB_SERVER_MODE=1` to try the
  server behaviour on your own computer.

## Railway Free plan ($1 monthly credit, 0.5 GB RAM)
* **Storage is no longer a limit.** Big files work, because nothing is stored: the limit is your credit (traffic, memory,
  CPU).
* Keep `BULK_GRAB_MAX_CONCURRENT` low (1-3). Joining a video's streams uses almost no CPU, MP3 conversion some.
* **Sleeping:** in Settings turn on *Serverless / App Sleeping* so the service only runs (and only uses credit) while someone
  uses it. If the service restarts while files are being sent, those downloads stop; the app then marks them as failed
  ("The server was restarted...") and you press **Retry** or add the link again.
* **Credit:** outgoing data, memory and CPU all use the $1. Set `BULK_GRAB_PASSWORD` so nobody else spends it.
