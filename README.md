# Leech Bot

Telegram leech bot (no torrents): direct links via aria2, video sites via yt-dlp, fast multi-session upload.

## Files you edit
- `config.envx` is the SAMPLE (kept in the repo). On your server copy it to `config.env` and edit that file:
  `config.env` is git-ignored, so your secrets never get pushed and `git pull` never overwrites it.
- Railway variables with the same name always override `config.env`.

## /start (everybody)
Shows `ST_TEXT` and two buttons from `ST_BUTTON_1` / `ST_BUTTON_2` (format `Text:URL`).
Every other command does nothing for users who are not authorized. Authorized users and authorized groups
(`AUTHORIZED_CHATS`, `/a`, `/ua`) can use everything; the owner is never limited.

## Commands  (add `COMMAND_SUFFIX=1` to get /leech1 /l1 /us1 /st1 ... , `/start` never changes)
| Command | What |
|---|---|
| `/leech link [-z] [-e] [-n name] [-t thumb_link]` (`/l`) | leech |
| `/usetting` (`/us`) | personal settings |
| `/status` (`/s`) | live status. A new task always posts a fresh status message |
| `/cancel` (`/c`), `/c_ID`, `/cancelall` (`/ca`) | cancel |
| `/stats` (`/st`) | Bot Stats, OS Stats, Repo Stats, Bot Limits |
| `/botsettings` (`/bs`) | **owner only** - change limits live |
| `/restart` (`/r`) | **owner only** - restart the bot and update it from GitHub |
| `/authorize` (`/a`), `/unauthorize` (`/ua`) | **owner only** |

## Limits (config.env or /botsettings, 0 = unlimited, owner never limited)
`USER_MAX_TASKS`, `BOT_MAX_TASKS`, `LEECH_LIMIT`, `DIRECT_LIMIT`, `YTDLP_LIMIT` (GB), `DAILY_TASK_LIMIT`,
`UPLOAD_PARALLEL`. When a limit is reached the new task is refused immediately.

## Upload queue
`UPLOAD_QUEUE` (default `1`, `0` = off) is how many tasks of ONE user may upload at the same time. Extra tasks still
download / extract / zip / split at once, then wait in line and upload one after another in the order they were sent (task 1, 2, 3 ...)
(status shows `Queued Upload (#2 in line)`). `OWNER_UPLOAD_QUEUE=false` lets the owner skip the queue. Both can be
changed live in `/botsettings` (Upload Queue, Owner Queue). `TASK_MSG_DELETE` (default `20`, `0` = keep) deletes the
"Task Started" PM after that many seconds (button: Task Msg Delete).

## Status
Shows every task at once: Download -> Extract -> Archive -> Split -> Upload, each with its own progress.
Upload shows one overall progress for all files of the task.

## Settings (`/us`)
- Universal: YT-DLP Options, Daily Tasks, Last Bot Used, MediaInfo Mode, User Bot PM (forced)
- Mirror: RClone
- Leech: Send As Media/Document, Thumbnail, Split Size, Equal Splits, Prefix, Suffix, Remove, Replace,
  Caption, Caption Font, Auto Rename, Screenshots

Remove: `Love|Power|R:www\.example\.com[\s_-]*` (case-sensitive, `R:` = regex, `\|` = literal bar)
Replace (one rule per line): `OLD|NEW|CASE|TIMES` e.g. `.| |0` / `Cinemas|` / `HD|FullHD|1|1`
Caption variables: `{filename} {size} {duration} {quality} {languages} {subtitles} {md5_hash}`, `\s`, `\|`,
and after the first `|` replacements `key:new_key:count`. Prefix / Suffix / Caption accept HTML tags.
Auto Rename placeholders: `{name} {year} {season} {episode} {quality} {resolution} {audio} {lib} {ott}
{languages} {subtitles} {shortlang} {shortsub} {duration} {extension} {raw_name} {file_name} {file_caption}`.
Order applied to a file name: Auto Rename -> underscores to spaces -> Remove -> Replace -> Prefix / Suffix.
A name given with `-n` is used exactly as typed.

## Premium 4GB (STRING_SESSION)
Put the string session of a **Telegram Premium** account in `STRING_SESSION`. Files bigger than 2GB are then uploaded
by that account and copied by the bot to the user. The account does not have to be admin of any channel; open the bot
with that account once. Without Premium (or without the variable) the 2GB bot limit stays.

## Log channels
`ALL_LOG_ID` is the default for all logs. `LINKS_LOG_ID` = every leech link + user, `LEECH_LOG_ID` = a copy of every
file, `MIRROR_LOG_ID` = reserved (no mirror in this bot). The bot must be admin of those channels.

## Data storage
`DATABASE_URL` (MongoDB) stores settings, thumbnails, authorized users, limits and the bot login, so nothing is lost
on Railway without a volume. Without it `/data` (a volume) is used.

## Deploy on Railway
1. Upload all files of this folder to the root of your GitHub repo (replace old ones, see the list in the chat).
2. Railway -> Deploy from GitHub repo (the Dockerfile is detected).
3. Variables: `API_ID`, `API_HASH`, `BOT_TOKEN`, `OWNER_ID` (the rest is optional).
4. Attach a Volume with mount path `/data` so settings and thumbnails survive redeploys.

## Deploy on a VPS (Docker)
```
git clone <repo-url> bot
cd bot
cp config.envx config.env
nano config.env          # fill API_ID, API_HASH, BOT_TOKEN, OWNER_ID ... then CTRL+O, ENTER, CTRL+X
docker compose up -d --build && docker compose logs -f
```
Settings and thumbnails are kept in the Docker volume `data`. Update later:
`git pull && docker compose up -d --build`. After editing `config.env` run the same `up -d --build`.

## v1.6.0 notes
- **HD cover**: videos always get an HD cover (`video_cover`, the wzgram name). Priority: `-t link` > your saved thumbnail > a frame from the video.
- **Names**: underscores are always turned into spaces before upload (also for `-n` names).
- **Leech Metadata** in `/us` -> Leech Settings: `key=value|key=value` with variables `{basename} {filename} {name} {year} {season} {episode} {resolution}` plus Video / Audio / Subtitle stream metadata. Done with a fast ffmpeg remux (no re-encoding).
- **Limits**: every limit is unlimited by default (`0`). Change them live with `/bs`.
- **Repo Stats**: `UPSTREAM_REPO` defaults to your repo and the latest version is read from `version.py` on GitHub, so `/stats` shows the update status without any setup. Bump `version.py` when you release.
- `/start` and `/help` differ like WZML-X; `/a` and `/ua` answer with a short message.

## v1.7.0 notes
- `/leech` without a link shows the WZML-X style usage with one button per argument.
- `/mirror` (`/m`) with `-pd`: same download pipeline, but the files go to **PixelDrain** (`/m link -pd`) (no 2GB limit, no split). Set your key in `/us` -> Mirror Settings -> PixelDrain Tools (or `PIXELDRAIN_KEY` for everybody). Results are sent as links.
- Log channels use the WZML-X message format. `LINKS_LOG_ID` = leech started, `MIRROR_LOG_ID` = uphoster started / done, `LEECH_LOG_ID` = copy of every leeched file. The user also gets "Task Started" in the bot PM.
- Metadata: a value can be empty (`title=` clears that tag). New **Remove Metadata** switch (default OFF): ON strips all metadata and ignores the values.
- `/us` panels use the WZML-X layout.

## Force subscribe
Set `FSUB_IDS=-1001234567890 @mychannel` (bot must be admin there). Users who have not joined get an "Access Denied" message with Join buttons and a **Try Again** button. The owner is never checked, `/start` always works.

## Update from GitHub / `/restart`
Every start (and every `/restart`) runs `update.py` first: it pulls the newest code of `UPSTREAM_REPO`/`UPSTREAM_BRANCH`
(default: this repo, `main`) over the files in the container, installs new packages if `requirements.txt` changed,
and then starts the bot. So the flow is: push your update to GitHub -> send `/restart` -> done, no rebuild.
With `COMMAND_SUFFIX=1` the command is `/restart1` / `/r1`.
- Private repo: set `GITHUB_TOKEN` (a token with read access). `AUTO_UPDATE=false` turns it off.
- A change to the `Dockerfile` (new system packages) still needs a rebuild/redeploy.
- `config.env` is never touched by the update.

## Deploy on Heroku (personal or team app, worker dyno)
Heroku wipes its disk on every restart, so set `DATABASE_URL` (MongoDB) to keep settings and the bot login.
1. Install the Heroku CLI and log in: `heroku login`
2. In this repo folder: `heroku create YOUR-APP --stack container` (team app: add `--team YOUR-TEAM`).
   For an existing app: `heroku stack:set container -a YOUR-APP`
3. Set the variables (or use the Settings -> Config Vars page):
   `heroku config:set API_ID=... API_HASH=... BOT_TOKEN=... OWNER_ID=... DATABASE_URL=... UPSTREAM_REPO=owner/repo -a YOUR-APP`
4. Deploy: `git push heroku main` (builds `Dockerfile` through `heroku.yml`; the bot runs as a `worker`, there is no web process).
5. Start it: `heroku ps:scale worker=1 -a YOUR-APP`, watch it with `heroku logs -t -a YOUR-APP`.
You can also connect the GitHub repo in the app's Deploy tab (it uses `heroku.yml` too). Heroku restarts a dyno about
once a day: the bot then updates itself from GitHub like `/restart` does.

## `-ar`: one-time Auto Rename
`-ar` is an Auto Rename format for that task only (like `-t` for a thumbnail), e.g.
`/l link -e -t thumb_link -ar {name} {season}{episode} [{resolution}]{extension} -n name.zip`.
It is used even when no Auto Rename is saved in `/us` and it does not change the saved one.
`-n new name` stays the plain exact name (for the download / archive); `-n` never switches your saved Auto Rename off: it still renames the final files.

## Google Drive and RClone (leech and mirror)
**Leech / mirror FROM Google Drive**: just send the Drive link (file or folder). The bot tries, in this order: your own `token.pickle`, the Drive remote of your own `rclone.conf`, the bot's token (`GDRIVE_SHARED=1`), and finally the plain public link. Private files work as soon as you set a token or an rclone config.
- Google Docs / Sheets / Slides are exported as `.docx` / `.xlsx` / `.pptx`, shortcuts are followed, folders keep their structure.
- `-n new name` works for a single file, `-e` / `-z` work like for every other link.

**Mirror TO Google Drive / RClone** with `/m` (`/mirror`):
- `/m link -up gd` uploads to Google Drive (your token, folder = `GDrive ID`, default `GDRIVE_ID` or your My Drive).
- `/m link -up rcl` or `/m link -up gdrive:Mirror` uploads with rclone (path = `RClone Path` in `/us`).
- `/m link -pd` still uploads to PixelDrain. `/m link` alone uses **Default Upload** (button in Mirror Settings, `Auto` = the first service that is set up).
- One file gives you its link, several files go into one folder named like the task.

**RClone sources**: `/l remote:path/file.mkv` or `/l mrcc:remote:path` (your own `rclone.conf`; without `mrcc:` the bot's `rclone.conf` is used first).

**Setup** (`/us` -> Mirror Settings): `Token Pickle` (send `token.pickle` or `token.json`), `GDrive ID`, `RClone` (send `rclone.conf`), `RClone Path`, `PixelDrain Tools`, `Default Upload`.
Owner: put `token.pickle` / `rclone.conf` in the repo root (or the data folder), or set your own token in `/us` and keep `GDRIVE_SHARED=1` so everybody without a token uses yours. `GDRIVE_ID` is the default folder id. The token file is only read as data (nothing inside it is executed).
**Redeploy with a Docker rebuild**: the Dockerfile now installs `rclone`.

## Reply to a file, and Mega
- Reply to any Telegram file (video, document, audio, photo ...) with `/l` or `/m` (all the usual arguments work) and the bot downloads that file, like WZML-X. A reply to a message that contains a link still uses the link.
- `mega.nz` file and folder links are downloaded with `megatools`. **Rebuild the Docker image** (the Dockerfile installs `megatools`). Mega's own free transfer quota applies.
- `/restart` does a full refresh without a rebuild: new code from GitHub, `pip` requirements, and `rclone` / `megatools` are installed at start-up when the image does not have them. A real rebuild is only needed for system packages (it makes the start faster and works on Heroku's non-root dynos).
- **Mega** has its own fast client now (`mega.py`, needs the `cryptography` package from `requirements.txt`, installed on every start/restart): the file name and size are shown at once, the file is fetched over 8 connections in 8 MiB pieces and decrypted while it downloads. Public file and folder links, old `#!` links too. `megatools` stays as a fallback.

## Disk balance (v1.16.0)
- Files go out one by one and each file / part is **deleted from the disk right after it is uploaded** (Telegram, PixelDrain, Google Drive, RClone). Splitting a big file also happens one file at a time, so the disk holds only one file's parts.
- When the disk is full because of other tasks, a new task shows **Waiting for Disk Space** and starts by itself when the other tasks have freed space (up to one hour) instead of failing. A single file that is bigger than the whole disk still fails with a clear message.
- Free space already promised to other running downloads is counted, so two big downloads cannot fill the disk together.
- The download folder is wiped on every start, so a restart always begins with a clean disk.
- `-n` keeps your own extension only when it is a real one (`.mkv`, `.zip` ...). `Show.S01E01.1080p` or `Title.(Group).NC` get the file's extension added (before, `.NC` was taken as an extension and the real one was lost).

## WZML-X style arguments (v1.17.0)

Works with `/l` and `/m`. Tap the buttons under `/l` or `/m` without a link for the details.

| Argument | What it does |
|---|---|
| `-i N` | Multi: the replied message and the next N-1 messages (links or Telegram files) become one task each, with the same arguments. |
| `-b [start:end]` | Bulk: reply to a message or a `.txt` file with one link per line. Each line may carry its own arguments. |
| `-m folder` | Same folder: all links with the same folder name are downloaded into one folder and processed together (zip / extract / upload as one task). |
| `-au user -ap pass` | HTTP login for direct links. |
| `-h Key: value ...` | Custom request headers for this task. |
| `-doc` / `-med` | Upload as document / media for this task only. |

Examples:

    /l -i 5 -z                 (reply to the first link)
    /l -b                      (reply to a list of links)
    /m -b -z -m Season1 -up gd (one zipped folder in Google Drive)

Up to 25 links per `-i` / `-b` command (no limit for the owner). Redeploy only, no Docker rebuild needed.

## v1.18.0

- `/status` shows the tasks of every chat (all groups and PMs), like WZML-X.
- `-i` and `-b` have no limit any more (`MULTI_LIMIT=N` in config sets one, 0 = none). `-i` only takes YOUR messages after the replied one (bot replies in between are skipped). `-b` alone takes every line, `-b 2:5` / `-b :5` are optional.
- pixeldrain.com `/u/ID` and `/l/ID` links: the real file name and size show at once (API) and the file is downloaded directly.
- Until the real name is known the status shows the last part of the link, never the site name.
- Files with a missing or odd extension that are really archives (zip, rar, 7z, gz, bz2, xz) are now extracted with `-e`.
- Premium split size is 4000 MiB again (like WZML-X, set `PREMIUM_SPLIT_MB` to lower it). If Telegram refuses a huge file (`FILE_PART_LENGTH_INVALID`), it is sent again as 1900 MiB parts instead of failing.

## v1.19.0: /leech is aria2, yt-dlp has its own commands (like WZML-X)

- `/l` and `/m` download links with **aria2 only** (fast, direct). A web page link is refused with a hint instead of being sent to yt-dlp, and a failed aria2 download shows aria2's own error.
- `/yl` (`/ytdlleech`) leeches and `/y` (`/ytdl`) mirrors (like WZML-X; `/ytl` and `/yd` still work) links of yt-dlp supported sites (YouTube and 1000+ more). They take the same arguments as `/l` and `/m` (`-n -z -e -t -i -b -m -up -pd ...`).
- Both are in `/help` and in the bot's command menu.

## v1.20.0: String Session button in /botsettings

`/bs` -> **String Session**: send the Pyrogram string session of a Premium account and the bot switches to 4 GB uploads at once (no restart, no config var). Your message is deleted immediately and the session is stored encrypted (key derived from the bot token) in MongoDB (or `/data/user_session.enc` without a database). It is never shown again; `/bs` only says "set / not set". Send `-` to remove it (restart to apply). A `STRING_SESSION` config var still works and wins when both exist.

Note: anyone who can deploy code or read your Heroku config / MongoDB URL can still reach the session, this only keeps it out of the config list and out of the chat.

## v1.21.0: cookies.txt for yt-dlp (/ytl, /yd)

`/us` -> Universal Settings -> **Cookies**: send your `cookies.txt` (Netscape format, exported from your browser). It is used for `/ytl` and `/yd` (YouTube "confirm you are not a bot", private videos, age limits). Stored in MongoDB, so it survives Heroku restarts. The owner's cookies are the default for every user who has none of their own (like WZML-X); a `cookies.txt` next to the bot works too. Use a spare account for the cookies, not your main one.

## v1.22.0: WZML-X yt-dlp commands and cookie mode

- Commands are now `/yl` (leech) and `/y` (mirror) like WZML-X. The old `/ytl` and `/yd` still work.
- `/us` -> Universal Settings -> **Use OWNER Cookie / Use YOUR Cookie** toggle (like WZML-X `USE_DEFAULT_COOKIE`). With "YOUR" (default) your own cookies are used if you uploaded them, otherwise the owner's.
- The log now shows which cookies file yt-dlp uses. The YouTube "Sign in to confirm you're not a bot" error now tells you to upload fresh cookies.

## v1.22.1: bulk with a thumbnail link

- `/l -b -e -t image_link` (reply to a message with one link per line) now keeps the thumbnail link: before, every link typed in the command was dropped in bulk / multi mode, so `-t image_link` was lost.
- `-n` and `-ar` now stop at a link, so `-n name` can no longer swallow the link that follows it.

## v1.22.2: stuck upload watchdog

- A task whose upload moves no byte for `UPLOAD_STALL` seconds (default 600, 0 = off) is stopped with a clear message instead of hanging at 0% for ever.
- ffmpeg / ffprobe / mediainfo calls now have a timeout and are killed when stuck.
- The log shows `upload starts: <name> (<size>)` so you can see exactly where a task stopped.

## v1.22.3: Telegram refused a part (FILE_PART_LENGTH_INVALID)

- When Telegram answers `FILE_PART_LENGTH_INVALID` / `FILE_PARTS_INVALID` after an upload, the SAME file is now sent again with the normal library uploader (the fast uploader is paused for 10 minutes) before the task fails. Files over 1900 MiB are still split as the last step.

## v1.23.0: Auto Rename counter {n}

Works in `-ar` and in the saved Auto Rename (`/us`). The files of the task are numbered in natural order (E1, E2 ... E10):

| Format | Result |
|---|---|
| `{n}` | 1, 2, 3 ... 99, 100 |
| `{nn}` | 01, 02 ... 99, 100 |
| `{nnn}` | 001, 002 ... 099, 100 |
| `{32n}` | starts at 32: 32, 33, 34 ... |
| `{05nn}` | starts at 5, two digits: 05, 06, 07 ... |
| `{5n}` | 5, 6, 7 ... |

Example: `/l link -e -t thumb_link -ar Naruto S01E{nn} [1080p] [Multi].mkv` -> `Naruto S01E01 [1080p] [Multi].mkv`, `Naruto S01E02 [1080p] [Multi].mkv` ...
It can be combined with the other placeholders and with `-n Naruto.zip`. If the format ends with its own extension (`.mkv`) that extension is used.

## v1.23.1: Auto Rename {an} (number from the original file name)

`{an}` reads the number written in each ORIGINAL file name (E001, E01, E1, Ep 5, " - 07", "[03]") so you do not need a start number:

| Format | Result for `... Naruto E003 ...` |
|---|---|
| `{an}` | 3 |
| `{2an}` | 03 |
| `{3an}` | 003 |

Example: `/l link -e -t thumb_link -ar Naruto S01E{2an} [1080p] [Multi].mkv -n Naruto S01.zip`
`Naruto E001 ...mkv` -> `Naruto S01E01 [1080p] [Multi].mkv`, `Naruto E002 ...` -> `Naruto S01E02 ...`.
Resolutions, years, codecs, bit depth, audio channels and sizes are ignored when the number is searched. If a name has no number, the position of the file (1, 2, 3 ...) is used. Works with the `{n}` counter formats of v1.23.0 and in the saved Auto Rename of `/us`.

## v1.23.2: stall watchdog no longer stops tasks that only wait for another upload

Telegram transfers of one account run one after another. A task that was queued behind a long (4 GB) upload moved no byte of its own and was stopped by the v1.22.2 watchdog ("Upload stalled") although nothing was wrong. Now the watchdog only stops a task when no upload of the bot moves any byte for `UPLOAD_STALL` seconds (default 600).

## v1.23.3: big extractions no longer freeze the bot

7-Zip / unrar / ffmpeg now yield CPU to the bot when it needs it (`EXTRACT_NICE`, default 10, 0 = off). They run at full speed when the CPU is free. On a small dyno (Heroku Basic) a 3-4 GB RAR extraction used all CPU for minutes, the bot could not answer Telegram (log: "System clock is off", "Request timed out", "Connection closed by the server") and running uploads stopped.

## v1.23.4

`EXTRACT_NICE` (default 10, 0 = off) sets how much the extraction yields to the bot. It does not slow the extraction down while the bot is idle.

## v1.24.9: direct links answering 429 (too many requests)

When a direct link answers HTTP 429 / 503 (rate limit), the download now waits and retries up to 3 times with fewer connections (4, 2, 1) instead of failing at once. The file name check sends a 1-byte Range request and never reports an error page as "This link is a web page".

## v1.24.8: self-healing bot login

If Telegram answers `AUTH_KEY_DUPLICATED` / `AUTH_KEY_UNREGISTERED` for the bot login stored in MongoDB, the bot now deletes that stored login and starts again once, logging in fresh with `BOT_TOKEN`, instead of staying offline.

## v1.24.7: /encinfo with a link

`/encinfo https://site/file.mkv` (or reply to a message that contains a direct link) reads only the first 24 MB of the link (HTTP Range) and gives the same report. If the track list is at the end of the file, ffprobe reads it from the link directly.

## v1.24.6: /encinfo

Reply to a video / file with `/encinfo` (`/ei`): the bot reads the first 24 MB of it (the whole file only when the track list is at the end) and sends a text file with the full encoding info: codec, profile, resolution, fps, bit depth, bitrates, audio / subtitle tracks, x264 / x265 encoder settings, plus the full mediainfo and ffprobe output.

## v1.24.5: FFmpeg / Metadata progress

While `-ff` FFmpeg commands or Metadata run, the status message now shows the real percent, processed size, speed and ETA (from ffmpeg `-progress`), a `(2/5)` count for several files, and the tasks are counted under FFmpeg in /status.

## v1.24.4: FFmpeg Cmds menu

The long FFmpeg guide shows only after tapping Set (the menu itself is short), time limit 60 s like WZML-X. Commands may end with extra options like `-y -del` after the output (WZML-X style).

## v1.24.3: FFmpeg commands (`-ff`, like WZML-X)

`/us` -> Universal Settings -> **FFmpeg Cmds**: save a dict of ffmpeg command lists, for example `{"convert": ["-i mltb.audio -c:a libmp3lame -q:a 2 mltb.mp3"]}`. Use it in `/l`, `/m`, `/yl`, `/y` with `-ff convert` (several keys: `-ff key1 key2`, or a list of commands directly). `mltb` is the file (`mltb.mkv` only mkv, `mltb.video` all videos, `mltb.audio` all audios), `-del` deletes the original after the command ran. Commands run after download/extract and before zip, rename and upload. Inputs other than `mltb` and files outside the task are blocked. New variable `FFMPEG_TIMEOUT` (default 7200 s per file). Also `/us -s ffcmds <dict>`.

## v1.24.2: WZML-X style restart message

After `/restart` the bot sends "Bot Restarted!" (date, time, timezone, branch, version) with an "Incomplete Tasks!" list to every chat that had a running task, mentioning each user with links to their stopped tasks. New variable `TIMEZONE` (default `Asia/Dhaka`).

## v1.24.1: Playable split for big videos (like WZML-X)

With `/us` -> Send As Media, a video bigger than the split limit is now cut with ffmpeg into playable parts (`name.part001.mkv`, `name.part002.mkv`, ...) and every part is uploaded as a video. With Send As Document the file is still split by bytes (`.001`, `.002`) and sent as documents. If ffmpeg cannot split a file, the old byte split is used as a fallback.

## v1.24.0: Leech Dump chats (like WZML-X)

`/us` -> Leech Settings -> **Leech Dump**. Send the chat ID (`-1001234567890`) or `@username` of your channel / group (one per line for several, up to 5). The bot must already be an **admin** there. The chat name is read automatically and shown in the list; each chat has its own "Remove" button.
Every file you leech is uploaded as before (your PM) and a copy is sent to all your dump chats. The "Leech Completed" message lists the dump chats, and warns when a copy could not be delivered.

## v1.24.10: Force Start

- `/forcestart` (short `/fs`, with suffix `/fs1` ... `/fs4`): lists your queued uploads like `/cancel` does. Tap `/fs_ID` to start that upload now. With only one queued task it starts directly.
- `/status` shows a **Force Start** link on every queued task.
- `-f` argument: `/l link -f` or `/m link -f` makes only that task skip the upload queue.
- Added to /help, the `/l` and `/m` usage buttons and the bot command menu.

## v1.24.17

Removed the `/get` command and everything added for sharer.pw (cleanup, nothing else changed).

## v1.24.19: Delete Links (replaces the v1.24.18 Auto Delete Cmd)

Like WZML-X `DELETE_LINKS`: when on, your command (for example `/leech link -e`) and the message it replies to are deleted as soon as the task starts. **Off by default.**
`DELETE_LINKS=true` in config.envx / Heroku vars, or the **Delete Links** button in `/botsettings`. A file you leech by replying to it (or sending it with the command as caption) is deleted as soon as the bot has downloaded it into its own storage.
In a group the bot needs the **Delete messages** admin right. Once the command is gone the bot's replies no longer quote it.

## v1.24.20

/botsettings: Owner Queue and Delete Links now open a small panel with **On** / **Off** buttons (like WZML-X) instead of flipping on every tap.

## v1.24.21: Auto Delete Files

`AUTO_DELETE_FILES` (seconds, `0` = off, default) or **Auto Delete Files** in `/botsettings`. After a task ended (done, failed or cancelled), the leeched files and the task messages ("Leech Completed", "Failed", "Stopped") are deleted from the **group** after that many seconds. Your PM copy and the dump chats are never touched, so send the files to your PM / dump chat and nothing stays in the group. In a group the bot needs the **Delete messages** admin right.

## v1.24.22

Delete Links also deletes the source file message (reply / caption leech) right after the bot has downloaded it.

## v1.24.23

Login self-heal also handles `SESSION_REVOKED` / `SESSION_EXPIRED` (stored bot login dropped, logs in again with BOT_TOKEN).

## v1.24.24: mirror / GDrive fixes

- **RClone Path is optional.** Without it `/mirror` uploads to the root of the first remote of your rclone.conf.
- **Mirror finished message** is short now (WZML-X style: size, time, modes, type, path, buttons). No file list any more.
- **Google Drive leech / mirror:** public files AND public folders download without any token or rclone (tried first). A private link gets a clear "private" message. The file / folder name shows at once.
- Downloads from Google Drive write the file in a thread so a slow disk can not freeze the bot.

## v1.24.25

Google Drive links: the task never shows "view" (the last part of the link) as the name any more; the real file / folder name from Drive is shown during the download.

## v1.24.26: -t without a link = no thumbnail

`-t` alone (or `-t none`, like WZML-X) uploads that task without any thumbnail: your saved thumbnail and the auto frame are both skipped. `-t link` still sets a thumbnail from the link.

## v1.24.27

Google Drive folder name: a Google "Sign-in" page title is never used as the name any more. The name comes from the folder list page, or from your Drive account when you have one.

## v1.24.28

Google Drive folder name, tried in this order: your token.pickle, the login inside your rclone.conf, then the public folder page (og:title with a browser identity). A "Sign-in" title is never used.

## v1.24.29

Status / finished messages: the Out Mode shows ` (Zip)` or ` (Unzip)` when you used `-z` / `-e`, like WZML-X (`#Leech (Unzip)`).

## v1.24.30: zip

- **Auto Rename before zip:** with `-z`, your saved Auto Rename (or `-ar`) renames every file first, then the files are zipped.
- **No extra folder in the zip:** a downloaded folder (Google Drive folder link ...) is zipped from the inside, so its files sit at the root of the zip. Only `-m name` keeps its folder.
- `-n name` on a Google Drive link shows that name from the start and names the zip.

## v1.24.31: mirror finished message

The PixelDrain / GDrive / RClone finished message is now a clean WZML-X style block (name, Task Size, Time Taken, In Mode, Out Mode, Type, Files, Path, Task By). It is also copied to your bot PM when the command was used in a group, and sent to the mirror log chat.

## v1.24.32: Auto Rename + 4 GB parts

When a big video is split into parts (Premium session, 4 GB):
- **Caption** always shows the FULL name (before, a name cut to 64 characters showed in the caption of the parts).
- Auto Rename with `{part}` (or `{2part}` = 01, `{3part}` = 001): the part number goes where you wrote it, e.g. `{name} {year} {resolution} Part {part}{extension}`. A file that is not split gets no part text.
- Auto Rename without `{part}`: the parts get no part text.
- No Auto Rename: `name.part001.mkv` like before.
The file name on Telegram is still cut to 64 characters; the caption keeps the full name.

## v1.24.33: Split status

While a video bigger than the upload limit is cut into parts, the status shows `Split` instead of `Upload 0%`.

## v1.24.34: full name in "Leech Completed"

The finished message (and its file links) shows the FULL file name, like /status does, not the name cut to 64 characters for Telegram.

## v1.24.35: /broadcast (owner)

Like WZML-X: reply to any message with `/broadcast` (short `/bc`, with your command suffix, e.g. `/bc2`) and the bot sends it to every PM user of THIS bot.
- `-f` forward with the tag, `-q` quiet (no notification): `/bc -q -f`
- the result shows Total / Success / Blocked / Deleted / Unsuccess and a **Broadcast ID**
- `/bc ID -e` (reply to the edited message) edits the sent messages, `/bc ID -d` deletes them (only until the next restart; forwarded messages can only be deleted)
- needs `DATABASE_URL` (the PM user list is saved there). Everybody who writes to the bot in PM is added to the list automatically; blocked or deleted accounts are removed. Users from before this update join the list when they message the bot again (users with saved /us settings are included at once).
- every bot has its own list, so run the command on each bot.
