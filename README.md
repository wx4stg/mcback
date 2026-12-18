# mcback

[![tests](https://github.com/wx4stg/mcback/actions/workflows/tests.yml/badge.svg)](https://github.com/wx4stg/mcback/actions/workflows/tests.yml)

Automatic backups of a hosted Minecraft server (such as GGservers) over SFTP, with rotating `.tar.gz` archives.

Each backup run:

1. If RCON is configured, it flushes the world to disk and pauses autosaving.
2. It syncs the server's files into a local mirror over SFTP, downloading only the files that changed.
3. It packs the mirror into a timestamped archive, unless nothing has changed since the last archive.
4. It deletes archives the [retention policy](#retention-policy) no longer needs.

## Contents

- [Installation](#installation)
- [Quick start](#quick-start)
- [Commands](#commands)
- [Settings](#settings)
- [Retention policy](#retention-policy)
- [Running automatically](#running-automatically)
- [Files and folders](#files-and-folders)
- [Restoring a backup](#restoring-a-backup)
- [Security](#security)
- [Troubleshooting](#troubleshooting)
- [Tests](#tests)

## Installation

Works on **Linux** and **macOS** (Intel and Apple silicon). Requires [micromamba](https://mamba.readthedocs.io/); on macOS you can install it with `brew install micromamba`. Everything runs inside the `mcback` environment, so nothing is installed system-wide.

```sh
micromamba create -f environment.yml
micromamba activate mcback
```

`environment.yml` installs Python 3.13, `paramiko` (SFTP), `python-dotenv` (settings), `alive-progress` (progress bars) and `pytest` (tests only).

To pick up later changes to `environment.yml`:

```sh
micromamba env update -n mcback -f environment.yml
```

## Quick start

```sh
micromamba activate mcback
python mcback.py setup     # enter the SFTP details from your hosting panel
python mcback.py check     # test the login and confirm the server's host key
python mcback.py backup    # take a first backup
python mcback.py list      # see what's in the archive
python mcback.py install-service   # back up every hour in the background, from login
```

## Commands

```
python mcback.py [--env FILE] [-v] COMMAND [options]
```

### Global options

| Option | Default | Description |
|---|---|---|
| `--env FILE` | `.env` next to `mcback.py` | Settings file to read. Relative paths inside it are resolved from that file's folder. |
| `-v`, `--verbose` | off | Debug-level logging. |
| `-h`, `--help` | | Show help (works per command too, e.g. `python mcback.py prune -h`). |

### `setup`

Interactively creates or updates the settings file. It asks for:
- the SFTP host, port, username, password and remote directory
- an optional RCON host; the RCON port and password are only asked for if you enter a host

How it behaves:
- Passwords are typed without being echoed.
- Press Enter to keep the value shown in brackets. Secret fields show `[keep existing]`.
- If the settings file doesn't exist yet, the defaults come from `.env.example`.
- Settings that aren't asked about, such as `MCBACK_EXCLUDE`, are kept as they are.
- The file is written with owner-only permissions (`600`).

### `check`

Tests the configuration without backing anything up:

- logs in over SFTP, and prints the server's SSH version and host key fingerprint
- lists the top level of `MCBACK_SFTP_REMOTE_DIR`, so you can confirm it points at the server folder
- if RCON is configured, logs in and runs `list`

The first time you connect to a server, `check` shows its host key fingerprint and asks whether to trust it (see [Security](#security)). Run `check` in a terminal before any unattended backups.

### `backup [--force]`

Runs one backup, then applies the retention policy. Use this from cron, or to take a backup on demand.

| Option | Description |
|---|---|
| `--force` | Write an archive even if nothing changed. |

**If nothing changed, no archive is written.** When the sync downloads and deletes nothing, and the mirror is exactly what the last archive contains, the run logs `no changes since mcback-....tar.gz: skipping the archive` and stops after pruning. That archive already holds the current state, so a copy would only use disk space. The check compares the list of files with their sizes and modification times against a record saved with the last archive (`backups/.last-archive.json`). So if a run downloads changes but fails before archiving, the next run still archives them, even though it has nothing new to download. Daemon runs skip the same way.

A running Minecraft server rewrites some files at every autosave (such as `level.dat`, and region files where chunks are loaded), so runs are skipped mostly while the server is stopped or paused with no players online. Recent versions pause an empty server after 60 seconds (`pause-when-empty-seconds` in `server.properties`).

It reports progress through three stages:

1. **scanning:** lists every file on the server and counts them.
2. **downloading:** fetches only new or changed files. It first logs a summary such as `server has 3066 files (5.1 GiB); 212 new or changed (310.4 MiB) to download`.
3. **archiving:** compresses the mirror into the archive.

In a terminal each stage shows an animated bar with the amount done, speed, time remaining and current file:

```
downloading |██████████████▌                         | ▃▅▇ 1.9GiB/5.1GiB [37%] in 15:42 (2.1MiB/s, eta: 26:10) 1204/3066 world/region/r.-3.-5.mca
```

When output isn't a terminal (the daemon under launchd or systemd, cron, piped output, or a `!` command in Claude Code), it logs a progress line every 30 seconds instead:

```
2026-12-17 22:10:41 INFO    downloading: 1.9 GiB / 5.1 GiB (37%), 2.1 MiB/s, about 26m10s left
```

**The first backup downloads the whole server**, which can take a long time; at 2 MB/s, 5 GB takes about 40 minutes. Later runs download only what changed. If a run is interrupted, nothing is lost: the next run skips every file it already has and continues from there.

### `prune [--dry-run]`

Applies the retention policy without taking a backup.

| Option | Description |
|---|---|
| `--dry-run` | Only list the archives that would be deleted. |

### `list`

Lists every archive, newest first, with its local time, its size and the reason it's kept (or `(will be pruned)`). It ends with a total.

```
2026-12-17 14:00 EST     1.2 GiB  latest, hourly 2026-12-17 19:00 UTC, daily 2026-12-17
2026-12-17 13:00 EST     1.2 GiB  hourly 2026-12-17 18:00 UTC
...
2026-11-30 23:00 EST     1.1 GiB  end of month 2026-11
31 backups, 37.4 GiB total, in /home/you/mcback/backups
```

### `daemon [--wait]`

Runs until stopped, taking a backup every `MCBACK_INTERVAL_MINUTES`.

- **Start:** it takes a backup right away, unless you pass `--wait`.
- **Timing:** runs fall on even multiples of the interval. With 60 that's the top of every hour; with 30, `:00` and `:30`.
- **Failures:** a failed backup is logged and retried after 5 minutes, or at the next scheduled time if that comes sooner. This covers the usual failure just after waking from sleep, when the network isn't back yet.
- **Sleep:** if the computer was asleep when a backup was due, it runs within 30 seconds of waking. Missed runs aren't repeated: one backup catches up.
- **Stopping:** `SIGTERM` or `Ctrl+C` stops it once the current backup finishes.

To keep the daemon running in the background, use [`install-service`](#install-service---print).

| Option | Description |
|---|---|
| `--wait` | Skip the backup at startup and wait for the first scheduled time. |

### `install-service [--print]`

Sets up a per-user background service that runs `daemon` at login and restarts it if it crashes:

| Platform | Writes | Log of the service itself |
|---|---|---|
| macOS | launchd agent `~/Library/LaunchAgents/local.mcback.plist` | `~/Library/Logs/mcback.log` |
| Linux | systemd user unit `~/.config/systemd/user/mcback.service` | `journalctl --user -u mcback` |

The file points at the Python of the environment you run it with, at this copy of `mcback.py`, and at the settings file (`--env`). There's nothing to edit by hand. Run it again after moving the project or recreating the environment; it replaces the old file.

It only writes the file. It then prints the commands that start the service (`launchctl bootstrap ...` or `systemctl --user enable --now mcback`), so you decide when it starts. See [Running automatically](#running-automatically).

On macOS it also warns if the project, the settings file or `MCBACK_BACKUP_DIR` is somewhere macOS doesn't let background services read (see [below](#macos-protected-folders)).

| Option | Description |
|---|---|
| `--print` | Print the service file instead of writing it. |

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | The backup or connection failed: a download error, a login failure, a host key problem, or another run already in progress |
| `2` | Settings are missing or invalid, or `install-service` couldn't run |

## Settings

Settings are read from the `.env` file (or the file given with `--env`). Any environment variable with the same `MCBACK_*` name overrides the file. `.env.example` is a commented template.

Values may be quoted (`'...'` or `"..."`). Quote passwords that contain `#`, spaces or quotes. `setup` quotes everything for you.

### SFTP connection

| Setting | Default | Description |
|---|---|---|
| `MCBACK_SFTP_HOST` | *(required)* | SFTP server host name. You can paste it as `sftp://host:port`; a port given this way overrides `MCBACK_SFTP_PORT`. |
| `MCBACK_SFTP_PORT` | `2022` | SFTP port. GGservers and other Pterodactyl-based panels usually use 2022. |
| `MCBACK_SFTP_USER` | *(required)* | SFTP username, often in the form `name.serverid`. Copy it from the panel. |
| `MCBACK_SFTP_PASSWORD` | *(required unless a key file is set)* | SFTP password, usually your panel password. If `MCBACK_SFTP_KEY_FILE` is set, it's also used as the key's passphrase, and as a fallback login if the key is rejected. |
| `MCBACK_SFTP_KEY_FILE` | *(empty)* | Optional path to a private SSH key to log in with instead of a password. Relative paths are resolved from the settings file's folder. |
| `MCBACK_SFTP_REMOTE_DIR` | `/` | Folder on the server to back up. `/` is the server's root folder on most panels. Relative values are treated as relative to `/`. |
| `MCBACK_SFTP_TIMEOUT` | `60` | Seconds to wait when connecting and logging in, and how long a stalled transfer may hang before it's retried. |
| `MCBACK_KNOWN_HOSTS` | `known_hosts` | File holding the server host keys you've trusted. `~/.ssh/known_hosts` is also consulted. Relative paths are resolved from the settings file's folder. |

### RCON (optional)

RCON lets mcback pause world saving while it copies files, so the world in the backup is consistent. Without it, a region file can be copied while the server is halfway through writing it.

To use it, set `enable-rcon=true`, `rcon.port` and `rcon.password` in `server.properties`. The RCON port must also be reachable from this machine; some hosts need you to allocate or open it in the panel.

| Setting | Default | Description |
|---|---|---|
| `MCBACK_RCON_HOST` | *(empty: RCON off)* | RCON host, usually the same as the game server's address. |
| `MCBACK_RCON_PORT` | `25575` | Must match `rcon.port` in `server.properties`. |
| `MCBACK_RCON_PASSWORD` | *(empty: RCON off)* | Must match `rcon.password` in `server.properties`. Both the host and the password are needed to turn RCON on. |

During a backup mcback:
1. sends `save-off`, then `save-all flush`
2. waits 2 seconds
3. copies the files
4. sends `save-on`

`save-on` is sent even if the copy fails. If the RCON connection dropped, mcback reconnects once to send it. If RCON can't be reached or the password is wrong, the backup still runs, without pausing saves, and a warning is logged.

### Local storage

| Setting | Default | Description |
|---|---|---|
| `MCBACK_BACKUP_DIR` | `backups` | Where archives, the mirror and the log are kept. Relative paths are resolved from the settings file's folder. |
| `MCBACK_EXCLUDE` | *(empty: nothing excluded)* | Comma-separated patterns for files and folders to skip. See below. `.env.example` suggests `logs,crash-reports,cache,debug,*.log,*.log.gz`. |
| `MCBACK_COMPRESS_LEVEL` | `6` | gzip level for archives, from `1` (fastest, largest) to `9` (slowest, smallest). |

#### How exclude patterns match

Each pattern is matched against the path relative to `MCBACK_SFTP_REMOTE_DIR`, such as `world/region/r.0.0.mca`. Patterns use shell-style wildcards (`*`, `?`, `[abc]`).

- In these patterns `*` also matches `/`, so `*.log` matches `.log` files in every folder.
- When a folder matches, it is skipped along with everything in it.
- A pattern with no wildcard matches only that exact path: `logs` skips the top-level `logs` folder, and `*/logs` skips `logs` folders nested anywhere deeper.
- Leading and trailing `/` are ignored.

Examples:

| Pattern | Skips |
|---|---|
| `logs` | the top-level `logs/` folder |
| `*.log` | every `.log` file, in any folder |
| `world/data/*.dat_old` | old `.dat` copies in `world/data/` |
| `plugins/dynmap/web/tiles` | a large plugin cache |
| `*.jar` | server and plugin jars, if you'd rather re-download them than back them up |

If you add an exclusion later, the matching files are removed from the mirror on the next run. Archives you already have are not changed.

### Schedule and time zone

| Setting | Default | Description |
|---|---|---|
| `MCBACK_INTERVAL_MINUTES` | `60` | How often `daemon` backs up. Values that divide evenly into an hour or a day (15, 30, 60, 120, ...) keep runs at predictable clock times. This doesn't affect the `backup` command, whose schedule is set by whatever runs it. |
| `MCBACK_TIMEZONE` | *(system time zone)* | IANA time zone used to decide where days, weeks and months begin for retention, e.g. `America/New_York`. When blank, the system's zone is read from `TZ` or `/etc/localtime` on both Linux and macOS, so daylight-saving changes are handled. |

## Retention policy

After every backup (and on `prune`), mcback keeps:

| Rule | Which archive is kept |
|---|---|
| Latest | the newest archive, always |
| Hourly | the newest archive in each hour of the last 24 hours |
| Daily | the newest archive on each of the last 7 days (today plus the 6 days before it) |
| End of last week | the newest archive from last week |
| End of 2 weeks ago | the newest archive from the week before last |
| End of last month | the newest archive from the previous calendar month |

All other archives are deleted.

- Weeks start on Monday. Days, weeks and months use `MCBACK_TIMEZONE`. Hours use UTC, so daylight-saving changes don't merge or split hours.
- Every rule keeps the newest archive in its period. If the machine was off at the end of a week, the last backup it did take that week is kept instead.
- One archive can count for several rules. For example, the end of last week is usually also one of the 7 daily archives. With hourly backups the archive settles at about **31 archives**.
- Archives with timestamps in the future (from clock changes) are kept, never deleted.
- Only files named `mcback-YYYYMMDDTHHMMSSZ.tar.gz` are managed. Any other file in the backup folder is never touched.

Use `python mcback.py list` to see why each archive is kept, and `prune --dry-run` to preview deletions.

## Running automatically

The backup only runs while something keeps mcback going. The simplest way is a background service that runs `daemon`.

### macOS: launchd agent

```sh
python mcback.py install-service
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.mcback.plist
```

- It runs while you're logged in, starts at every login, and restarts if it crashes.
- **Status:** `launchctl print gui/$(id -u)/local.mcback | head -20`
- **Log:** `tail -f ~/Library/Logs/mcback.log` (also `backups/mcback.log`).
- **Stop and remove:** `launchctl bootout gui/$(id -u)/local.mcback`, then delete the plist.
- **After changing `.env`:** run the `bootout` and `bootstrap` commands again to restart.

A sleeping Mac doesn't run backups. When it wakes, the backup that came due runs within 30 seconds, and a failed attempt is retried after 5 minutes. To back up through the night, keep the Mac awake while plugged in: on a laptop, turn on *Prevent automatic sleeping on power adapter when the display is off*; on a desktop, *Prevent automatic sleeping when the display is off*. Both are in System Settings > Displays > Advanced, or System Settings > Energy.

#### macOS protected folders

macOS doesn't let background services read **Desktop**, **Documents**, **Downloads** or **iCloud Drive** unless you allow it. If the project, `.env` or `MCBACK_BACKUP_DIR` is in one of them, the agent can't read them. Depending on the folder and macOS version it either fails with `Operation not permitted`, or hangs silently while macOS waits for someone to answer an "allow access" prompt on the Mac's screen: `launchctl print` shows the job as running, but its log stays empty and no backups appear. Clicking **Allow** unblocks it, but the permission is tied to that exact Python binary, so it can come back after the environment is rebuilt. More durable fixes:

- move the project somewhere like `~/mcback` (and run `install-service` again), or
- in System Settings > Privacy & Security > Full Disk Access, add the Python that `install-service` names, e.g. `~/micromamba/envs/mcback/bin/python3.13`. Press `Cmd+Shift+G` in the file picker to type the path.

### Linux: systemd user service

```sh
python mcback.py install-service
systemctl --user daemon-reload
systemctl --user enable --now mcback
loginctl enable-linger "$USER"          # keep it running while you're logged out
```

- **Status:** `systemctl --user status mcback`
- **Log:** `journalctl --user -u mcback -f` (also `backups/mcback.log`).
- **Stop and remove:** `systemctl --user disable --now mcback`, then delete the unit file.
- **After changing `.env`:** `systemctl --user restart mcback`

### Alternative: cron

Instead of the daemon, cron can run a single backup on a schedule. Call the environment's Python directly:

```cron
0 * * * * $HOME/micromamba/envs/mcback/bin/python $HOME/Desktop/projects/mcback/mcback.py backup
```

A lock file stops a slow run from overlapping the next one; the second run exits with code 1. On macOS, cron skips runs while the Mac sleeps and is subject to the same protected-folder rules, so prefer the launchd agent there.

### In a terminal

```sh
micromamba run -n mcback python mcback.py daemon
```

## Files and folders

| Path | Description |
|---|---|
| `mcback.py` | The script. |
| `environment.yml` | The micromamba environment definition. |
| `.env` | Your settings and secrets. Gitignored, mode `600`. |
| `.env.example` | Commented settings template. Safe to commit. |
| `known_hosts` | SFTP server host keys you've trusted. Not secret, but gitignored because it's specific to this machine and names your server. |
| `test_mcback.py` | Test suite. |
| `backups/mcback-YYYYMMDDTHHMMSSZ.tar.gz` | Backup archives. The timestamp in the name is in UTC; `list` shows local time. |
| `backups/.mirror/` | Uncompressed copy of the server from the last run, used to download only what changed. Safe to delete; the next run downloads everything again. |
| `backups/.mirror-manifest.json` | Size and modification time of each mirrored file, used to detect changes. Saved every 30 seconds during a download. Mirrored files also keep the server's modification times, so even if this file is lost, files already downloaded aren't fetched again. |
| `backups/.last-archive.json` | Name of the last archive written and a fingerprint of the mirror at that time, used to skip runs when nothing changed. Safe to delete; the next run just writes an archive. |
| `backups/mcback.log` | Log file. Rotates at 2 MB and keeps 3 old copies. |
| `backups/.lock` | Stops runs from overlapping. |
| `*.mcback-part` | Unfinished downloads and archives. They're cleaned up automatically. |

Disk space needed is roughly one uncompressed copy of the server for the mirror, plus about 31 compressed archives.

## Restoring a backup

1. Pick an archive with `python mcback.py list`.
2. Extract it. Each archive contains a single `server/` folder that mirrors the remote directory:
   ```sh
   mkdir restore && tar -xzf backups/mcback-20261217T190000Z.tar.gz -C restore
   ```
3. **Stop the Minecraft server** in the panel.
4. Upload the contents of `restore/server/` to the server with any SFTP client, replacing the existing files. To roll back only the world, upload just the world folder.
5. Start the server.

Excluded paths (such as `logs/`) aren't in the archives, so restoring leaves those files on the server as they are.

## Security

- **Secrets** are stored only in `.env`.
  - `setup` creates it with owner-only permissions (`600`), and mcback warns if other users can read it.
  - It's listed in `.gitignore`.
  - For a secret manager or CI, leave the secrets out of the file and set them as `MCBACK_*` environment variables instead.
- **Host key verification.** Every SFTP connection checks the server's SSH host key against `known_hosts` (and `~/.ssh/known_hosts`):
  - **Unknown key:** `check` shows its SHA256 fingerprint and asks before trusting it. `backup` and `daemon` refuse to connect and tell you to run `check`.
  - **Changed key:** every command refuses to connect and shows the old and new fingerprints. Your password is never sent to a server that fails this check. If the host really did change its key (for example, after migrating your server to another node), delete the old line from `known_hosts` and run `check` again.
- **SFTP is encrypted.** **RCON is not:** the RCON password and commands cross the network in plain text. That's a limitation of the Minecraft RCON protocol. Use a strong, unique RCON password, different from your panel password.
- **Paths:** file names from the server that are `.` or `..`, or that contain `/` or `\`, are ignored, so the server can't make mcback write files outside the mirror.

## Troubleshooting

| Message | Cause and fix |
|---|---|
| `missing settings: ...` | Run `python mcback.py setup`, or fill in the named settings in `.env`. |
| `... is readable by other users` | Run `chmod 600 .env`. |
| `unknown SFTP host key ...` | Run `python mcback.py check` in a terminal and confirm the fingerprint. |
| `SFTP host key ... CHANGED` | See [Security](#security). Don't just delete the entry without checking with your host first. |
| `SFTP login failed` | Wrong username or password. Copy them from the panel's SFTP details; the username often includes a server ID suffix. |
| `RCON unavailable ...` | The RCON port isn't reachable or the password is wrong. Backups still run, without pausing saves. Check `server.properties` and whether your host opens the RCON port. |
| `N file(s) failed to download ... no archive made` | Network trouble persisted through 3 attempts. The mirror keeps what did download, so the next run finishes faster. |
| Nothing seems to happen for a long time | The first backup downloads the whole server. Run it in a terminal to see the progress bar; elsewhere, progress lines appear every 30 seconds. An interrupted run resumes where it left off. |
| `skipping <file>: ...` | A file disappeared or couldn't be read during the copy (usually a temporary file). It's left out and the backup continues. |
| `another mcback run is already in progress` | A previous run is still going. If none is, a stale lock can't block you; this message only appears while a real run holds the lock. |
| `could not re-enable saves` | Run `save-on` in the server console. Until you do, the server won't save the world. |
| `Operation not permitted` (macOS, in `~/Library/Logs/mcback.log`), or the agent is running but its log stays empty | The agent can't read a protected folder. See [macOS protected folders](#macos-protected-folders). |
| `no changes since ...: skipping the archive` | Normal: the server's files are identical to the last archive. Use `backup --force` to make one anyway. |

Add `-v` to any command for more detail. The full history is in `backups/mcback.log`.

## Tests

```sh
micromamba run -n mcback pytest -q
```

GitHub Actions runs the suite on Ubuntu and macOS for every push to `main` and every pull request (`.github/workflows/tests.yml`). The environment is built from `environment.yml`, so CI checks the same packages you install locally. You can also start a run by hand from the repository's Actions tab.

The suite simulates 75 days of hourly backups, including a daylight-saving change, to check the retention policy. It also runs full backups against a local SFTP server and a fake RCON server, covering:
- changed, deleted and new files
- names with spaces and non-ASCII characters
- exclusions
- unknown and changed host keys
- wrong passwords
- an unreachable RCON server
