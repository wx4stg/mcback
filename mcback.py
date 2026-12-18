#!/usr/bin/env python3
"""mcback: incremental SFTP backups of a hosted Minecraft server, with tiered retention.

Each backup run:
  1. (optional) tells the server to flush and pause world saves via RCON,
  2. syncs the remote server files into a local mirror over SFTP, downloading
     only files whose size or modification time changed,
  3. packs the mirror into a timestamped .tar.gz archive,
  4. prunes the archive down to the retention policy.

Retention (calendar periods use the configured local time zone):
  * the newest backup overall
  * the newest backup in each of the last 24 hours
  * the newest backup on each of the last 7 days (today plus the 6 before it)
  * the newest backup of last week and of the week before (weeks start on Monday)
  * the newest backup of last month

Run `python mcback.py --help` for commands.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import fnmatch
import getpass
import hashlib
import json
import logging
import logging.handlers
import os
import plistlib
import re
import shutil
import signal
import socket
import stat
import struct
import sys
import tarfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path, PurePosixPath
from typing import Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import paramiko
from dotenv import dotenv_values
from alive_progress import alive_bar

log = logging.getLogger("mcback")

HERE = Path(__file__).resolve().parent
DEFAULT_ENV = HERE / ".env"
ARCHIVE_PREFIX = "mcback-"
ARCHIVE_SUFFIX = ".tar.gz"
STAMP_FMT = "%Y%m%dT%H%M%SZ"
ARCHIVE_RE = re.compile(rf"^{ARCHIVE_PREFIX}(\d{{8}}T\d{{6}}Z){re.escape(ARCHIVE_SUFFIX)}$")
MIRROR_NAME = ".mirror"
MANIFEST_NAME = ".mirror-manifest.json"
LAST_ARCHIVE_NAME = ".last-archive.json"
PART_SUFFIX = ".mcback-part"
LAUNCHD_LABEL = "local.mcback"
DAEMON_TICK = 30  # seconds between wall-clock checks while the daemon waits
RETRY_AFTER_FAILURE = 300  # retry a failed backup this soon instead of waiting a full interval


class BackupError(Exception):
    """A failure that should abort the current run with a clear message."""


# --------------------------------------------------------------------------- config


def system_zone() -> tzinfo:
    """The system's IANA time zone, so daylight-saving changes are handled.

    datetime.now().astimezone() only gives a fixed UTC offset, which is wrong for half
    the year. Linux and macOS both point /etc/localtime at a zoneinfo file
    (macOS: /var/db/timezone/zoneinfo/<Area/City>), so the zone name can be read off it.
    """
    candidates = []
    tz_env = os.environ.get("TZ", "").lstrip(":")
    if tz_env:
        candidates.append(tz_env)
    for resolve in (os.readlink, os.path.realpath):
        try:
            candidates.append(resolve("/etc/localtime"))
        except OSError:
            pass
    for value in candidates:
        m = re.search(r"zoneinfo(?:\.default)?/(.+)$", value)
        name = m[1] if m else value
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return datetime.now().astimezone().tzinfo


@dataclass
class Config:
    sftp_host: str
    sftp_user: str
    sftp_password: str = field(default="", repr=False)
    sftp_key_file: str = ""
    sftp_port: int = 2022
    sftp_remote_dir: str = "/"
    sftp_timeout: int = 60
    known_hosts: Path = HERE / "known_hosts"
    backup_dir: Path = HERE / "backups"
    exclude: list[str] = field(default_factory=list)
    compress_level: int = 6
    interval_minutes: int = 60
    tz: tzinfo = field(default_factory=lambda: system_zone())
    rcon_host: str = ""
    rcon_port: int = 25575
    rcon_password: str = field(default="", repr=False)

    @property
    def mirror_dir(self) -> Path:
        return self.backup_dir / MIRROR_NAME

    @property
    def manifest_path(self) -> Path:
        return self.backup_dir / MANIFEST_NAME

    @property
    def last_archive_path(self) -> Path:
        return self.backup_dir / LAST_ARCHIVE_NAME


def check_secret_permissions(path: Path) -> None:
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        log.warning(
            "%s is readable by other users (mode %o); run: chmod 600 %s", path, mode, path
        )


def load_config(env_file: Path) -> Config:
    """Read settings from the .env file. Real environment variables take precedence."""
    values: dict[str, str | None] = {}
    if env_file.is_file():
        check_secret_permissions(env_file)
        values.update(dotenv_values(env_file))
    elif env_file != DEFAULT_ENV:
        raise BackupError(f"env file not found: {env_file}")
    values.update({k: v for k, v in os.environ.items() if k.startswith("MCBACK_")})

    def get(key: str, default: str = "") -> str:
        v = values.get(f"MCBACK_{key}")
        return default if v is None else v.strip()

    missing = [k for k in ("SFTP_HOST", "SFTP_USER") if not get(k)]
    if not (get("SFTP_PASSWORD") or get("SFTP_KEY_FILE")):
        missing.append("SFTP_PASSWORD")
    if missing:
        raise BackupError(
            "missing settings: "
            + ", ".join(f"MCBACK_{k}" for k in missing)
            + f" (run `python mcback.py setup` or edit {env_file})"
        )

    def local_path(value: str) -> Path:
        p = Path(value).expanduser()
        return p if p.is_absolute() else env_file.resolve().parent / p

    tz_name = get("TIMEZONE")
    try:
        tz = ZoneInfo(tz_name) if tz_name else system_zone()
    except (ZoneInfoNotFoundError, ValueError):
        raise BackupError(f"unknown MCBACK_TIMEZONE: {tz_name!r}") from None
    key_file = get("SFTP_KEY_FILE")
    # Accept the address as panels often show it: sftp://host:port
    m = re.fullmatch(r"(?:sftp://)?([^:/\s]+)(?::(\d+))?/?", get("SFTP_HOST"))
    if not m:
        raise BackupError(f"MCBACK_SFTP_HOST is not a host name: {get('SFTP_HOST')!r}")
    host, url_port = m.groups()

    try:
        return Config(
            sftp_host=host,
            sftp_user=get("SFTP_USER"),
            sftp_password=get("SFTP_PASSWORD"),
            sftp_key_file=str(local_path(key_file)) if key_file else "",
            sftp_port=int(url_port or get("SFTP_PORT", "2022")),
            sftp_remote_dir=str(PurePosixPath("/") / get("SFTP_REMOTE_DIR", "/")),
            sftp_timeout=int(get("SFTP_TIMEOUT", "60")),
            known_hosts=local_path(get("KNOWN_HOSTS", "known_hosts")),
            backup_dir=local_path(get("BACKUP_DIR", "backups")),
            exclude=[p.strip().strip("/") for p in get("EXCLUDE").split(",") if p.strip()],
            compress_level=int(get("COMPRESS_LEVEL", "6")),
            interval_minutes=int(get("INTERVAL_MINUTES", "60")),
            tz=tz,
            rcon_host=get("RCON_HOST"),
            rcon_port=int(get("RCON_PORT", "25575")),
            rcon_password=get("RCON_PASSWORD"),
        )
    except ValueError as e:
        raise BackupError(f"invalid setting in {env_file}: {e}") from e


# --------------------------------------------------------------------------- RCON


class Rcon:
    """Minimal Source/Minecraft RCON client."""

    AUTH, EXEC = 3, 2

    def __init__(self, host: str, port: int, password: str, timeout: float = 15):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self._id = 0
        req_id, _ = self._request(self.AUTH, password)
        if req_id == -1:
            self.close()
            raise BackupError("RCON authentication failed (check MCBACK_RCON_PASSWORD)")

    def _recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("RCON connection closed")
            buf += chunk
        return buf

    def _request(self, kind: int, body: str) -> tuple[int, str]:
        self._id += 1
        payload = struct.pack("<ii", self._id, kind) + body.encode("utf-8") + b"\x00\x00"
        self.sock.sendall(struct.pack("<i", len(payload)) + payload)
        (length,) = struct.unpack("<i", self._recv_exact(4))
        data = self._recv_exact(length)
        req_id, _kind = struct.unpack("<ii", data[:8])
        return req_id, data[8:-2].decode("utf-8", "replace")

    def command(self, cmd: str) -> str:
        _, text = self._request(self.EXEC, cmd)
        return text

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


@contextmanager
def saves_paused(cfg: Config) -> Iterator[None]:
    """Flush the world to disk and pause autosave while files are copied."""
    if not (cfg.rcon_host and cfg.rcon_password):
        log.info("RCON not configured: copying the live world without pausing saves")
        yield
        return
    try:
        rcon = Rcon(cfg.rcon_host, cfg.rcon_port, cfg.rcon_password)
    except (OSError, BackupError) as e:
        # A copy without pausing beats no copy at all, so carry on.
        log.warning("RCON unavailable (%s): copying without pausing saves", e)
        rcon = None
    if rcon is None:
        yield
        return
    try:
        log.info("RCON: save-off / save-all flush")
        rcon.command("save-off")
        rcon.command("save-all flush")
        time.sleep(2)  # older servers return before the flush finishes
        yield
    finally:
        try:
            rcon.command("save-on")
            log.info("RCON: save-on")
        except (OSError, ConnectionError):
            # Reconnect once: a long sync can outlive the first connection.
            try:
                rcon.close()
                rcon = Rcon(cfg.rcon_host, cfg.rcon_port, cfg.rcon_password)
                rcon.command("save-on")
                log.info("RCON: save-on (reconnected)")
            except Exception:
                log.error("could not re-enable saves: run `save-on` on the server console!")
        rcon.close()


# --------------------------------------------------------------------------- SFTP


@dataclass
class Entry:
    name: str
    is_dir: bool
    size: int
    mtime: str  # opaque change marker from the server


def fingerprint(key: paramiko.PKey) -> str:
    """OpenSSH-style SHA256 fingerprint, as shown by `ssh-keygen -lf`."""
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


class _HostKeyPolicy(paramiko.MissingHostKeyPolicy):
    """Unknown host key: ask the user once (interactive runs) or refuse (unattended runs)."""

    def __init__(self, known_hosts: Path, interactive: bool):
        self.known_hosts = known_hosts
        self.interactive = interactive

    def missing_host_key(self, client, hostname, key):
        fp = fingerprint(key)
        if not self.interactive:
            raise BackupError(
                f"unknown SFTP host key for {hostname} ({key.get_name()} {fp}); "
                "run `python mcback.py check` interactively to review and trust it"
            )
        print(f"\nThe SFTP server {hostname} presented a host key this machine hasn't seen:")
        print(f"  {key.get_name()} {fp}")
        print("If you can, compare it with the fingerprint shown in your hosting panel.")
        if input("Trust this key and remember it? [y/N] ").strip().lower() not in ("y", "yes"):
            raise BackupError("host key not trusted; nothing was downloaded")
        host_keys = paramiko.HostKeys()
        if self.known_hosts.exists():
            host_keys.load(str(self.known_hosts))
        host_keys.add(hostname, key.get_name(), key)
        self.known_hosts.parent.mkdir(parents=True, exist_ok=True)
        host_keys.save(str(self.known_hosts))
        client.get_host_keys().add(hostname, key.get_name(), key)
        log.info("saved host key to %s", self.known_hosts)


class Remote:
    """SFTP connection that reconnects and retries on transient errors."""

    RETRIES = 3
    # The server says the file is gone or unreadable: retrying won't help.
    PERMANENT = (FileNotFoundError, PermissionError)
    # Network trouble, dropped sessions, timeouts: reconnect and retry.
    TRANSIENT = (paramiko.SSHException, EOFError, OSError)

    def __init__(self, cfg: Config, interactive: bool = False):
        self.cfg = cfg
        self.interactive = interactive
        self.client: paramiko.SSHClient | None = None
        self.sftp: paramiko.SFTPClient | None = None

    def connect(self) -> None:
        cfg = self.cfg
        client = paramiko.SSHClient()
        client.load_system_host_keys()  # ~/.ssh/known_hosts, if present
        if cfg.known_hosts.exists():
            client.load_host_keys(str(cfg.known_hosts))
        client.set_missing_host_key_policy(_HostKeyPolicy(cfg.known_hosts, self.interactive))
        try:
            client.connect(
                cfg.sftp_host,
                port=cfg.sftp_port,
                username=cfg.sftp_user,
                password=cfg.sftp_password or None,
                key_filename=cfg.sftp_key_file or None,
                passphrase=cfg.sftp_password or None,  # used if the key is encrypted
                timeout=cfg.sftp_timeout,
                banner_timeout=cfg.sftp_timeout,
                auth_timeout=cfg.sftp_timeout,
                allow_agent=False,
                look_for_keys=False,
            )
        except paramiko.BadHostKeyException as e:
            client.close()
            raise BackupError(
                f"SFTP host key for {e.hostname} CHANGED (got {fingerprint(e.key)}, expected "
                f"{fingerprint(e.expected_key)}). This can mean the connection is being "
                f"intercepted. If the host really changed its key, remove the old entry "
                f"from {cfg.known_hosts} and run `python mcback.py check`."
            ) from None
        except paramiko.AuthenticationException as e:
            client.close()
            raise BackupError(f"SFTP login failed for {cfg.sftp_user}: {e}") from None
        except BaseException:
            client.close()
            raise
        sftp = client.open_sftp()
        sftp.get_channel().settimeout(cfg.sftp_timeout)
        self.client, self.sftp = client, sftp

    def close(self) -> None:
        for thing in (self.sftp, self.client):
            if thing is not None:
                try:
                    thing.close()
                except Exception:
                    pass
        self.client = self.sftp = None

    def __enter__(self) -> "Remote":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _retry(self, what: str, fn, *args):
        for attempt in range(1, self.RETRIES + 1):
            try:
                if self.sftp is None:
                    self.connect()
                return fn(*args)
            except self.PERMANENT:
                raise
            except self.TRANSIENT as e:
                self.close()
                if attempt == self.RETRIES:
                    raise
                delay = 2**attempt
                log.warning("%s failed (%s); retrying in %ds", what, e or type(e).__name__, delay)
                time.sleep(delay)

    # -- listing

    def listdir(self, path: str) -> list[Entry]:
        return self._retry(f"listing {path}", self._listdir, path)

    def _listdir(self, path: str) -> list[Entry]:
        assert self.sftp is not None
        entries = []
        for attr in self.sftp.listdir_attr(path):
            mode = attr.st_mode or 0
            if stat.S_ISDIR(mode):
                entries.append(Entry(attr.filename, True, 0, str(attr.st_mtime or "")))
            elif stat.S_ISREG(mode):
                entries.append(
                    Entry(attr.filename, False, attr.st_size or 0, str(attr.st_mtime or ""))
                )
            # symlinks, sockets, etc. are skipped
        return entries

    def walk(self, root: str, excluded) -> Iterator[tuple[str, Entry]]:
        """Yield (relative posix path, entry) for every dir and file under root."""
        stack = [""]
        while stack:
            rel_dir = stack.pop()
            remote_dir = str(PurePosixPath(root) / rel_dir) if rel_dir else root
            for entry in self.listdir(remote_dir):
                if entry.name in (".", "..") or "/" in entry.name or "\\" in entry.name:
                    continue
                rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                if excluded(rel):
                    continue
                yield rel, entry
                if entry.is_dir:
                    stack.append(rel)

    # -- download

    def download(
        self, remote_path: str, local_path: Path, callback=None, mtime: int | None = None
    ) -> None:
        self._retry(
            f"downloading {remote_path}", self._download, remote_path, local_path, callback, mtime
        )

    def _download(self, remote_path: str, local_path: Path, callback, mtime) -> None:
        assert self.sftp is not None
        local_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = local_path.with_name(local_path.name + PART_SUFFIX)
        try:
            with open(tmp, "wb") as f:
                # pipelined (prefetching) transfer; callback(bytes_so_far, total)
                self.sftp.getfo(remote_path, f, callback=callback)
            if mtime is not None:
                # Keep the server's timestamp: lets an interrupted run recognise files it
                # already has, and restores keep the original times.
                os.utime(tmp, (mtime, mtime))
            os.replace(tmp, local_path)
        finally:
            tmp.unlink(missing_ok=True)


# --------------------------------------------------------------------------- progress


def _human_duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


class Progress:
    """An alive-progress bar on a terminal; a log line every LOG_EVERY seconds otherwise.

    Without a terminal (daemon, launchd/systemd, piped or captured output) an animated
    bar would just fill the log with control codes, so it reports in plain lines.
    """

    LOG_EVERY = 30

    def __init__(self, desc: str, total: float | None, unit: str = "B"):
        self.desc, self.total, self.unit = desc, total or None, unit
        self.n = 0  # handled so far, including skipped
        self.transferred = 0  # actually processed: drives the speed and time estimate
        self.tty = sys.stderr.isatty()
        self.started = self.last_log = time.monotonic()
        self._cm = self._bar = None

    def __enter__(self) -> "Progress":
        if self.tty:
            opts = dict(
                title=self.desc,
                file=sys.stderr,
                enrich_print=False,  # else "on 123:" prefixes end up in mcback.log
            )
            if self.unit == "B":
                opts.update(unit="B", scale="IEC", precision=1)
            else:
                opts.update(unit=f" {self.unit}")
            self._cm = alive_bar(self.total, **opts)
            self._bar = self._cm.__enter__()
        return self

    def __exit__(self, *exc) -> None:
        if self._cm is not None:
            self._cm.__exit__(*exc)

    def update(self, amount: float) -> None:
        self.n += amount
        self.transferred += amount
        if self._bar is not None:
            self._bar(amount)
        self._maybe_log()

    def skip(self, amount: float) -> None:
        """Count work as done without it affecting speed (e.g. a file that vanished)."""
        if amount <= 0:
            return
        self.n += amount
        if self._bar is not None:
            self._bar(amount, skipped=True) if self.total else self._bar(amount)

    def note(self, text: str) -> None:
        if self._bar is not None:
            self._bar.text = text

    def _fmt(self, n: float) -> str:
        return _human(n) if self.unit == "B" else f"{int(n)} {self.unit}"

    def _maybe_log(self) -> None:
        if self.tty:
            return
        now = time.monotonic()
        if now - self.last_log < self.LOG_EVERY:
            return
        self.last_log = now
        if not self.total:
            log.info("%s: %s so far", self.desc, self._fmt(self.n))
            return
        elapsed = now - self.started
        rate = self.transferred / elapsed if elapsed else 0
        eta = (self.total - self.n) / rate if rate else 0
        log.info(
            "%s: %s / %s (%.0f%%), %s/s, about %s left",
            self.desc, self._fmt(self.n), self._fmt(self.total),
            100 * self.n / self.total, _human(rate), _human_duration(eta),
        )


def _short(rel: str, width: int = 40) -> str:
    return rel if len(rel) <= width else "…" + rel[-(width - 1):]


# --------------------------------------------------------------------------- sync


def make_excluder(patterns: list[str]):
    def excluded(rel: str) -> bool:
        return any(fnmatch.fnmatch(rel, p) for p in patterns)

    return excluded


def _save_manifest(path: Path, manifest: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(manifest, indent=0, sort_keys=True))
    os.replace(tmp, path)


def _unchanged(local: Path, entry: Entry, manifest_key) -> bool:
    """True if the mirror already holds this version of the file."""
    if not entry.mtime:
        return False  # server gave no timestamp: can't tell, so download
    try:
        st = local.stat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size != entry.size:
        return False
    # The manifest records what was downloaded; the local mtime (set from the server's)
    # also covers files fetched after the last manifest save of an interrupted run.
    return manifest_key == [entry.size, entry.mtime] or str(int(st.st_mtime)) == entry.mtime


MANIFEST_SAVE_EVERY = 30  # seconds


def sync_mirror(cfg: Config, remote: Remote) -> dict[str, int]:
    """Bring the local mirror up to date with the server. Returns statistics."""
    mirror = cfg.mirror_dir
    mirror.mkdir(parents=True, exist_ok=True)
    try:
        manifest: dict[str, list] = json.loads(cfg.manifest_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        manifest = {}

    stats = dict(files=0, downloaded=0, bytes=0, skipped=0, deleted=0)
    seen: set[str] = set()
    failures: list[str] = []
    root = cfg.sftp_remote_dir

    # 1. Scan the server, so the download has a known total.
    files: list[tuple[str, Entry]] = []
    with Progress("scanning", None, unit="files") as scan:
        for rel, entry in remote.walk(root, make_excluder(cfg.exclude)):
            seen.add(rel)
            local = mirror / rel
            if entry.is_dir:
                if local.exists() and not local.is_dir():
                    local.unlink()
                local.mkdir(parents=True, exist_ok=True)
                continue
            if local.is_dir():
                shutil.rmtree(local)
            files.append((rel, entry))
            scan.update(1)
    todo = [(rel, e) for rel, e in files if not _unchanged(mirror / rel, e, manifest.get(rel))]
    stats["files"] = len(files)
    todo_bytes = sum(e.size for _, e in todo)
    log.info(
        "server has %d files (%s); %d new or changed (%s) to download",
        len(files), _human(sum(e.size for _, e in files)), len(todo), _human(todo_bytes),
    )
    todo_rels = {rel for rel, _ in todo}
    for rel, entry in files:  # already current: record them so the manifest is complete
        if rel not in todo_rels and entry.mtime:
            manifest[rel] = [entry.size, entry.mtime]

    # 2. Download what changed.
    last_save = time.monotonic()
    with Progress("downloading", todo_bytes) as bar:
        for i, (rel, entry) in enumerate(todo, 1):
            bar.note(f"{i}/{len(todo)} {_short(rel)}")
            done = [0]

            def on_bytes(transferred, _total, done=done):
                if transferred > done[0]:  # a retry restarts at 0: don't count twice
                    bar.update(transferred - done[0])
                    done[0] = transferred

            mtime = int(entry.mtime) if entry.mtime.isdigit() else None
            try:
                remote.download(str(PurePosixPath(root) / rel), mirror / rel, on_bytes, mtime)
            except Remote.PERMANENT as e:
                # The file vanished or is unreadable: not worth failing the whole backup.
                log.warning("skipping %s: %s", rel, e)
                manifest.pop(rel, None)
                seen.discard(rel)
                stats["skipped"] += 1
                bar.skip(entry.size - done[0])
                continue
            except Remote.TRANSIENT as e:
                log.error("failed to download %s: %s", rel, e)
                failures.append(rel)
                bar.skip(entry.size - done[0])
                continue
            if entry.size > done[0]:  # the callback can stop short of the final chunk
                bar.update(entry.size - done[0])
            manifest[rel] = [entry.size, entry.mtime]
            stats["downloaded"] += 1
            stats["bytes"] += entry.size
            if time.monotonic() - last_save >= MANIFEST_SAVE_EVERY:
                _save_manifest(cfg.manifest_path, manifest)  # keep progress if interrupted
                last_save = time.monotonic()

    # 3. Remove local files and dirs that no longer exist on the server (deepest first).
    for path in sorted(mirror.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        rel = path.relative_to(mirror).as_posix()
        if rel in seen or rel in failures:
            continue
        if path.is_dir() and not path.is_symlink():
            if not any(path.iterdir()):
                path.rmdir()
        else:
            path.unlink()
            if not path.name.endswith(PART_SUFFIX):
                stats["deleted"] += 1
        manifest.pop(rel, None)
    for rel in [r for r in manifest if r not in seen]:
        manifest.pop(rel)

    _save_manifest(cfg.manifest_path, manifest)
    if failures:
        raise BackupError(
            f"{len(failures)} file(s) failed to download (e.g. {failures[0]}); no archive made"
        )
    return stats


# --------------------------------------------------------------------------- archives


def archive_name(stamp: datetime) -> str:
    return f"{ARCHIVE_PREFIX}{stamp.astimezone(timezone.utc).strftime(STAMP_FMT)}{ARCHIVE_SUFFIX}"


def list_archives(backup_dir: Path) -> dict[datetime, Path]:
    found = {}
    if backup_dir.is_dir():
        for p in backup_dir.iterdir():
            m = ARCHIVE_RE.match(p.name)
            if m and p.is_file():
                found[datetime.strptime(m[1], STAMP_FMT).replace(tzinfo=timezone.utc)] = p
    return found


class _CountingReader:
    """File wrapper that reports bytes as tarfile reads them, for archive progress."""

    def __init__(self, f, progress: Progress):
        self.f, self.progress = f, progress

    def read(self, size=-1):
        data = self.f.read(size)
        self.progress.update(len(data))
        return data


def make_archive(cfg: Config, stamp: datetime) -> Path:
    final = cfg.backup_dir / archive_name(stamp)
    tmp = final.with_name(final.name + PART_SUFFIX)
    mirror = cfg.mirror_dir
    paths = sorted(mirror.rglob("*"))
    total = sum(p.stat().st_size for p in paths if p.is_file() and not p.is_symlink())
    try:
        with Progress("archiving", total) as bar, tarfile.open(
            tmp, "w:gz", compresslevel=cfg.compress_level
        ) as tar:
            tar.add(mirror, arcname="server", recursive=False)
            for path in paths:
                info = tar.gettarinfo(path, arcname=f"server/{path.relative_to(mirror).as_posix()}")
                if info.isreg():
                    bar.note(_short(path.relative_to(mirror).as_posix()))
                    with open(path, "rb") as f:
                        tar.addfile(info, _CountingReader(f, bar))
                else:
                    tar.addfile(info)
        os.replace(tmp, final)
    finally:
        tmp.unlink(missing_ok=True)
    return final


# --------------------------------------------------------------------------- retention


def plan_retention(
    stamps: list[datetime], now: datetime, tz: tzinfo
) -> dict[datetime, list[str]]:
    """Decide which backups to keep. Returns {stamp: [reasons]}; anything absent is pruned.

    Every rule keeps the *newest* backup inside its window, so "end of last week" is the
    last backup taken before the week rolled over, even if the job missed a few runs.
    """
    keep: dict[datetime, list[str]] = {}
    if not stamps:
        return keep

    def newest_per(label: str, buckets: dict) -> None:
        for bucket, members in buckets.items():
            keep.setdefault(max(members), []).append(label.format(bucket))

    def group(pairs) -> dict:
        out: dict = {}
        for stamp, bucket in pairs:
            out.setdefault(bucket, []).append(stamp)
        return out

    local = {s: s.astimezone(tz) for s in stamps}
    today = now.astimezone(tz).date()

    def week_start(d: date) -> date:
        return d - timedelta(days=d.weekday())

    this_week = week_start(today)
    this_month = today.replace(day=1)
    last_month = (this_month - timedelta(days=1)).replace(day=1)

    for s in stamps:
        if s > now:
            keep.setdefault(s, []).append("future timestamp (clock skew?)")

    keep.setdefault(max(stamps), []).append("latest")

    # Hourly buckets in UTC so DST changes don't merge or split hours.
    newest_per(
        "hourly {:%Y-%m-%d %H:00} UTC",
        group(
            (s, s.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0))
            for s in stamps
            if now - timedelta(hours=24) < s <= now
        ),
    )
    newest_per(
        "daily {}",
        group(
            (s, local[s].date())
            for s in stamps
            if today - timedelta(days=6) <= local[s].date() <= today and s <= now
        ),
    )
    newest_per(
        "end of week starting {}",
        group(
            (s, week_start(local[s].date()))
            for s in stamps
            if week_start(local[s].date()) in (this_week - timedelta(weeks=1), this_week - timedelta(weeks=2))
        ),
    )
    newest_per(
        "end of month {:%Y-%m}",
        group(
            (s, last_month)
            for s in stamps
            if local[s].date().replace(day=1) == last_month
        ),
    )
    return keep


def prune(cfg: Config, now: datetime, dry_run: bool = False) -> list[Path]:
    archives = list_archives(cfg.backup_dir)
    keep = plan_retention(list(archives), now, cfg.tz)
    removed = []
    for stamp, path in sorted(archives.items()):
        if stamp in keep:
            continue
        if dry_run:
            log.info("would delete %s", path.name)
        else:
            path.unlink()
            log.info("deleted %s", path.name)
        removed.append(path)
    return removed


# --------------------------------------------------------------------------- commands


@contextmanager
def run_lock(backup_dir: Path) -> Iterator[None]:
    backup_dir.mkdir(parents=True, exist_ok=True)
    with open(backup_dir / ".lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError("another mcback run is already in progress") from None
        yield


def _human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def _mirror_fingerprint(cfg: Config) -> str:
    """Hash of the manifest (sorted size and mtime of every mirrored file)."""
    return hashlib.sha256(cfg.manifest_path.read_bytes()).hexdigest()


def _archive_matching(cfg: Config, fingerprint: str) -> Path | None:
    """The last archive written, if the mirror hasn't changed since and it still exists."""
    try:
        last = json.loads(cfg.last_archive_path.read_text())
        archive = cfg.backup_dir / last["archive"]
        if last["fingerprint"] == fingerprint and archive.is_file():
            return archive
    except (FileNotFoundError, json.JSONDecodeError, KeyError, TypeError):
        pass
    return None


def _record_archive(cfg: Config, archive: Path, fingerprint: str) -> None:
    tmp = cfg.last_archive_path.with_name(cfg.last_archive_path.name + ".tmp")
    tmp.write_text(json.dumps({"archive": archive.name, "fingerprint": fingerprint}))
    os.replace(tmp, cfg.last_archive_path)


def run_backup(cfg: Config, force: bool = False) -> Path | None:
    """Sync and archive. Returns the new archive, or None if nothing changed."""
    with run_lock(cfg.backup_dir):
        for stale in cfg.backup_dir.glob(f"*{PART_SUFFIX}"):
            stale.unlink()
        started = time.monotonic()
        log.info("backup started: %s:%s%s", cfg.sftp_host, cfg.sftp_port, cfg.sftp_remote_dir)
        with saves_paused(cfg), Remote(cfg) as remote:
            stats = sync_mirror(cfg, remote)
            stamp = datetime.now(timezone.utc).replace(microsecond=0)
        log.info(
            "synced %d files: %d downloaded (%s), %d deleted, %d skipped",
            stats["files"], stats["downloaded"], _human(stats["bytes"]),
            stats["deleted"], stats["skipped"],
        )
        # Skip only if this run changed nothing AND the mirror is exactly what the last
        # archive holds: a run that downloaded changes but died before archiving must
        # not leave those changes out of every later archive.
        fingerprint = _mirror_fingerprint(cfg)
        previous = _archive_matching(cfg, fingerprint)
        if previous and not force and not stats["downloaded"] and not stats["deleted"]:
            log.info("no changes since %s: skipping the archive", previous.name)
            archive = None
        else:
            archive = make_archive(cfg, stamp)
            _record_archive(cfg, archive, fingerprint)
            log.info("wrote %s (%s)", archive.name, _human(archive.stat().st_size))
        prune(cfg, datetime.now(timezone.utc))
        log.info("backup finished in %.0fs", time.monotonic() - started)
        return archive


def cmd_backup(cfg: Config, args) -> None:
    run_backup(cfg, force=args.force)


def cmd_prune(cfg: Config, args) -> None:
    with run_lock(cfg.backup_dir):
        removed = prune(cfg, datetime.now(timezone.utc), dry_run=args.dry_run)
    if not removed:
        log.info("nothing to prune")


def cmd_list(cfg: Config, args) -> None:
    archives = list_archives(cfg.backup_dir)
    keep = plan_retention(list(archives), datetime.now(timezone.utc), cfg.tz)
    if not archives:
        print("no backups yet in", cfg.backup_dir)
        return
    total = 0
    for stamp, path in sorted(archives.items(), reverse=True):
        size = path.stat().st_size
        total += size
        reasons = ", ".join(keep.get(stamp, ["(will be pruned)"]))
        print(f"{stamp.astimezone(cfg.tz):%Y-%m-%d %H:%M %Z}  {_human(size):>11}  {reasons}")
    print(f"{len(archives)} backups, {_human(total)} total, in {cfg.backup_dir}")


def cmd_check(cfg: Config, args) -> None:
    with Remote(cfg, interactive=sys.stdin.isatty()) as remote:
        remote.connect()
        transport = remote.client.get_transport()
        log.info(
            "SFTP login OK: %s, host key %s",
            transport.remote_version, fingerprint(transport.get_remote_server_key()),
        )
        entries = remote.listdir(cfg.sftp_remote_dir)
        log.info(
            "%s contains: %s", cfg.sftp_remote_dir,
            ", ".join(sorted(e.name + ("/" if e.is_dir else "") for e in entries)) or "(empty)",
        )
    if cfg.rcon_host and cfg.rcon_password:
        rcon = Rcon(cfg.rcon_host, cfg.rcon_port, cfg.rcon_password)
        log.info("RCON OK: %s", rcon.command("list").strip())
        rcon.close()
    else:
        log.info("RCON not configured (optional)")


def sleep_until(stop: threading.Event, when: float) -> None:
    """Wait until wall-clock time `when` (or until stopped).

    Event.wait() counts on a clock that pauses while the computer sleeps (both macOS
    and Linux), so one long wait would wake hours late after a laptop's lid is opened.
    Waking every DAEMON_TICK seconds to compare against the wall clock avoids that:
    a backup that came due during sleep runs within DAEMON_TICK seconds of waking.
    """
    while not stop.is_set():
        remaining = when - time.time()
        if remaining <= 0:
            return
        stop.wait(min(remaining, DAEMON_TICK))


def next_slot(now: float, interval: int) -> float:
    """Next multiple of the interval, e.g. the top of the next hour."""
    return (now // interval + 1) * interval


def cmd_daemon(cfg: Config, args) -> None:
    stop = threading.Event()

    def on_signal(signum, _frame):
        log.info("received %s, stopping after the current step", signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    interval = cfg.interval_minutes * 60
    log.info("daemon started: backing up every %d minutes", cfg.interval_minutes)
    if args.wait:
        sleep_until(stop, next_slot(time.time(), interval))
    while not stop.is_set():
        try:
            run_backup(cfg)
            ok = True
        except Exception as e:  # keep the daemon alive and try again later
            log.error("backup failed: %s", e, exc_info=not isinstance(e, BackupError))
            ok = False
        next_run = next_slot(time.time(), interval)
        if not ok:
            # Often the network isn't back yet just after waking from sleep.
            next_run = min(next_run, time.time() + RETRY_AFTER_FAILURE)
        log.info(
            "next %s at %s", "backup" if ok else "attempt",
            datetime.fromtimestamp(next_run, cfg.tz).strftime("%H:%M"),
        )
        sleep_until(stop, next_run)


# --------------------------------------------------------------------------- service


def _systemd_quote(arg: str) -> str:
    if arg and not re.search(r'[\s"\'\\$%;]', arg):
        return arg
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def service_definition(env_file: Path, system: str) -> tuple[Path, bytes, list[str]]:
    """Build the per-user service that runs `daemon`: (path, file content, commands to enable)."""
    script = Path(__file__).resolve()
    argv = [sys.executable, str(script), "--env", str(env_file.resolve()), "daemon"]
    home = Path.home()
    if system == "darwin":
        path = home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        log_file = home / "Library" / "Logs" / "mcback.log"
        content = plistlib.dumps({
            "Label": LAUNCHD_LABEL,
            "ProgramArguments": argv,
            "WorkingDirectory": str(script.parent),
            "RunAtLoad": True,
            # Restart after a crash, but not after a clean stop (SIGTERM -> exit 0).
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 60,
            "StandardOutPath": str(log_file),
            "StandardErrorPath": str(log_file),
        })
        domain = f"gui/{os.getuid()}"
        commands = [
            f"launchctl bootout {domain}/{LAUNCHD_LABEL} 2>/dev/null  # only if already loaded",
            f"launchctl bootstrap {domain} '{path}'",
            f"launchctl print {domain}/{LAUNCHD_LABEL} | head -20   # status",
            f"tail -f '{log_file}'",
        ]
    elif system == "linux":
        path = home / ".config" / "systemd" / "user" / "mcback.service"
        content = (
            "[Unit]\n"
            "Description=mcback Minecraft server backups\n"
            "After=network-online.target\n"
            "Wants=network-online.target\n\n"
            "[Service]\n"
            f"WorkingDirectory={_systemd_quote(str(script.parent))}\n"
            f"ExecStart={' '.join(_systemd_quote(a) for a in argv)}\n"
            "Restart=on-failure\n"
            "RestartSec=60\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        ).encode()
        commands = [
            "systemctl --user daemon-reload",
            "systemctl --user enable --now mcback",
            "systemctl --user status mcback",
            "journalctl --user -u mcback -f",
            "loginctl enable-linger \"$USER\"   # keep running while logged out",
        ]
    else:
        raise BackupError(f"install-service supports macOS and Linux, not {system!r}")
    return path, content, commands


# macOS privacy protection (TCC) blocks background agents from these folders unless
# the Python binary is granted Full Disk Access.
_MACOS_PROTECTED = ("Desktop", "Documents", "Downloads", "Library/Mobile Documents")


def _macos_protected(paths: list[Path]) -> list[Path]:
    home = Path.home()
    hits = []
    for p in paths:
        try:
            rel = p.resolve().relative_to(home).as_posix()
        except ValueError:
            continue
        if any(rel == d or rel.startswith(d + "/") for d in _MACOS_PROTECTED):
            hits.append(p)
    return hits


def cmd_install_service(args) -> None:
    env_file: Path = args.env
    if not env_file.is_file():
        raise BackupError(f"{env_file} not found: run `python mcback.py setup` first")
    cfg = load_config(env_file)
    system = args.platform or sys.platform
    path, content, commands = service_definition(env_file, system)
    if args.print:
        sys.stdout.write(content.decode())
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    path.write_bytes(content)
    print(f"{'Replaced' if existed else 'Wrote'} {path}")
    if system == "darwin":
        (Path.home() / "Library" / "Logs").mkdir(parents=True, exist_ok=True)
        blocked = _macos_protected([Path(__file__), env_file, cfg.backup_dir])
        if blocked:
            print(
                "\nWARNING: macOS blocks background agents from Desktop, Documents, Downloads"
                "\nand iCloud Drive. These paths are in a protected folder:"
            )
            for p in blocked:
                print(f"  {p}")
            print(
                "Either move the project (and MCBACK_BACKUP_DIR) somewhere like ~/mcback, or"
                "\ngrant Full Disk Access to this Python in System Settings > Privacy & Security:"
                f"\n  {Path(sys.executable).resolve()}"
            )
    print("\nTo start it now and at every login, run:")
    for c in commands:
        print(f"  {c}")
    print("\nThe daemon uses the settings in", env_file.resolve())


SETUP_FIELDS = [
    ("SFTP_HOST", "SFTP host (without sftp:// or port)", "", False),
    ("SFTP_PORT", "SFTP port", "2022", False),
    ("SFTP_USER", "SFTP username", "", False),
    ("SFTP_PASSWORD", "SFTP password", "", True),
    ("SFTP_REMOTE_DIR", "Remote server directory", "/", False),
    ("RCON_HOST", "RCON host (blank to skip)", "", False),
    ("RCON_PORT", "RCON port", "25575", False),
    ("RCON_PASSWORD", "RCON password", "", True),
]


def cmd_setup(args) -> None:
    """Interactively write the .env file with owner-only permissions."""
    env_file: Path = args.env
    template = HERE / ".env.example"
    source = env_file if env_file.exists() else template if template.exists() else None
    current = {k: v or "" for k, v in dotenv_values(source).items()} if source else {}
    print(f"Writing settings to {env_file} (press Enter to keep the value in brackets)")
    answers = {}
    for key, prompt, default, secret in SETUP_FIELDS:
        full = f"MCBACK_{key}"
        if key.startswith("RCON_") and key != "RCON_HOST" and not answers.get("MCBACK_RCON_HOST"):
            answers[full] = current.get(full, default)
            continue
        existing = current.get(full, default)
        if secret:
            shown = "[keep existing]" if existing else ""
            value = getpass.getpass(f"{prompt} {shown}: ") or existing
        else:
            value = input(f"{prompt} [{existing}]: ").strip() or existing
        answers[full] = value
    # Keep any other settings that were already in the file.
    for k, v in current.items():
        answers.setdefault(k, v)

    lines = ["# mcback settings: contains secrets, keep private (chmod 600)"]
    for k, v in answers.items():
        escaped = v.replace("\\", "\\\\").replace("'", "\\'")
        lines.append(f"{k}='{escaped}'")
    fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(env_file, 0o600)
    print(f"Saved. Test it with: python {Path(sys.argv[0]).name} check")


# --------------------------------------------------------------------------- main


def setup_logging(cfg: Config | None, verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(level)
    for h in [h for h in root.handlers if getattr(h, "_mcback", False)]:
        root.removeHandler(h)
        h.close()
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if cfg is not None:
        cfg.backup_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                cfg.backup_dir / "mcback.log", maxBytes=2_000_000, backupCount=3
            )
        )
    for h in handlers:
        h.setFormatter(fmt)
        h._mcback = True
        root.addHandler(h)
    logging.getLogger("paramiko").setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--env", type=Path, default=DEFAULT_ENV, help="settings file (default: %(default)s)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup", help="interactively create/update the .env file")
    sub.add_parser("check", help="test the SFTP (and RCON) connection; trust the host key")
    p = sub.add_parser("backup", help="run one backup now, then prune")
    p.add_argument("--force", action="store_true", help="write an archive even if nothing changed")
    p = sub.add_parser("prune", help="apply the retention policy")
    p.add_argument("--dry-run", action="store_true", help="only show what would be deleted")
    sub.add_parser("list", help="list backups and why each is kept")
    p = sub.add_parser("daemon", help="run forever, backing up every MCBACK_INTERVAL_MINUTES")
    p.add_argument("--wait", action="store_true", help="wait for the first scheduled slot instead of backing up at start")
    p = sub.add_parser(
        "install-service",
        help="run the daemon at login: writes a launchd agent (macOS) or systemd user unit (Linux)",
    )
    p.add_argument("--print", action="store_true", help="print the service file instead of writing it")
    p.add_argument("--platform", choices=["darwin", "linux"], help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.command == "setup":
        setup_logging(None, args.verbose)
        cmd_setup(args)
        return 0
    if args.command == "install-service":
        setup_logging(None, args.verbose)
        try:
            cmd_install_service(args)
        except BackupError as e:
            log.error("%s", e)
            return 2
        return 0

    try:
        cfg = load_config(args.env)
    except BackupError as e:
        setup_logging(None, args.verbose)
        log.error("%s", e)
        return 2
    setup_logging(cfg, args.verbose)
    handlers = dict(backup=cmd_backup, prune=cmd_prune, list=cmd_list, check=cmd_check, daemon=cmd_daemon)
    try:
        handlers[args.command](cfg, args)
    except BackupError as e:
        log.error("%s", e)
        return 1
    except Remote.TRANSIENT as e:
        log.error("connection error: %s", e or type(e).__name__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
