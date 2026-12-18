"""Tests for mcback. Run with: micromamba run -n mcback pytest -q"""

import logging
import os
import plistlib
import socket
import struct
import sys
import tarfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import paramiko

import mcback

NY = ZoneInfo("America/New_York")
UTC = timezone.utc


# --------------------------------------------------------------------------- retention


def simulate(start: datetime, end: datetime, step: timedelta, tz) -> set[datetime]:
    """Take a backup every `step` and prune after each one, like the daemon does."""
    kept: set[datetime] = set()
    t = start
    while t <= end:
        kept.add(t)
        plan = mcback.plan_retention(list(kept), t + timedelta(seconds=30), tz)
        kept = set(plan)
        t += step
    return kept


def test_rolling_hourly_backups_settle_on_policy():
    # Thursday 2026-12-17 14:00 New York. Covers the Nov 1 DST change too.
    now = datetime(2026, 12, 17, 14, 0, tzinfo=NY).astimezone(UTC)
    kept = simulate(now - timedelta(days=75), now, timedelta(hours=1), NY)
    plan = mcback.plan_retention(list(kept), now + timedelta(seconds=30), NY)
    local = sorted(s.astimezone(NY) for s in kept)

    # newest of last month (November): the 23:00 backup on Nov 30
    assert datetime(2026, 11, 30, 23, 0, tzinfo=NY) in local
    # end of last week (Mon Dec 7 - Sun Dec 13) and of the week before (Nov 30 - Dec 6)
    assert datetime(2026, 12, 13, 23, 0, tzinfo=NY) in local
    assert datetime(2026, 12, 6, 23, 0, tzinfo=NY) in local
    # one per day for today and the 6 days before (Dec 11..17)
    for day in range(11, 17):
        assert datetime(2026, 12, day, 23, 0, tzinfo=NY) in local
    # every hour of the last 24
    for h in range(24):
        assert now - timedelta(hours=h) in kept
    # and nothing else. Overlaps: Dec 16 23:00 is within the last 24h, and the end of
    # last week (Dec 13) is one of the 7 daily backups.
    expected = {now - timedelta(hours=h) for h in range(24)} | {
        datetime(2026, m, d, 23, 0, tzinfo=NY).astimezone(UTC)
        for m, d in [(12, 11), (12, 12), (12, 13), (12, 14), (12, 15), (12, 6), (11, 30)]
    }
    assert kept == expected
    assert all(plan[s] for s in kept)


def test_irregular_backups_keep_newest_in_each_window():
    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    stamps = [
        datetime(2026, 11, 3, 9, tzinfo=UTC),
        datetime(2026, 11, 20, 9, tzinfo=UTC),   # end of last month (server was down after)
        datetime(2026, 12, 8, 1, tzinfo=UTC),
        datetime(2026, 12, 9, 1, tzinfo=UTC),    # end of last week
        datetime(2026, 12, 2, 5, tzinfo=UTC),    # end of 2 weeks ago
        datetime(2026, 12, 1, 5, tzinfo=UTC),
        datetime(2026, 12, 17, 11, 10, tzinfo=UTC),
        datetime(2026, 12, 17, 11, 40, tzinfo=UTC),  # same hour: only this one stays
    ]
    keep = mcback.plan_retention(stamps, now, UTC)
    assert set(keep) == {stamps[1], stamps[3], stamps[4], stamps[7]}
    assert "latest" in keep[stamps[7]]


def test_future_and_empty():
    assert mcback.plan_retention([], datetime.now(UTC), UTC) == {}
    now = datetime(2026, 12, 17, tzinfo=UTC)
    future = now + timedelta(days=3)
    assert future in mcback.plan_retention([future], now, UTC)


# --------------------------------------------------------------------------- end to end


class FakeRcon(threading.Thread):
    def __init__(self, password):
        super().__init__(daemon=True)
        self.password = password
        self.commands: list[str] = []
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                try:
                    while True:
                        (n,) = struct.unpack("<i", conn.recv(4, socket.MSG_WAITALL))
                        data = conn.recv(n, socket.MSG_WAITALL)
                        rid, kind = struct.unpack("<ii", data[:8])
                        body = data[8:-2].decode()
                        if kind == 3:
                            rid = rid if body == self.password else -1
                            out = struct.pack("<ii", rid, 2) + b"\x00\x00"
                        else:
                            self.commands.append(body)
                            out = struct.pack("<ii", rid, 0) + b"ok\x00\x00"
                        conn.sendall(struct.pack("<i", len(out)) + out)
                except (struct.error, OSError):
                    pass


class _SSHServer(paramiko.ServerInterface):
    def check_auth_password(self, username, password):
        ok = (username, password) == ("mc", "s3cret")
        return paramiko.AUTH_SUCCESSFUL if ok else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


class _Handle(paramiko.SFTPHandle):
    def stat(self):
        return paramiko.SFTPAttributes.from_stat(os.fstat(self.readfile.fileno()))


class _ReadOnlySFTP(paramiko.SFTPServerInterface):
    """Serves a local directory read-only, like a panel's SFTP view of the server."""

    def __init__(self, server, *args, root, **kwargs):
        super().__init__(server, *args, **kwargs)
        self.root = root

    def _real(self, path):
        return os.path.join(self.root, self.canonicalize(path).lstrip("/"))

    def list_folder(self, path):
        real = self._real(path)
        try:
            out = []
            for name in os.listdir(real):
                attr = paramiko.SFTPAttributes.from_stat(os.lstat(os.path.join(real, name)))
                attr.filename = name
                out.append(attr)
            return out
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def stat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(os.stat(self._real(path)))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    lstat = stat

    def open(self, path, flags, attr):
        try:
            f = open(self._real(path), "rb")
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
        handle = _Handle(flags)
        handle.readfile = f
        return handle


class FakeSFTP(threading.Thread):
    def __init__(self, root: Path, host_key: paramiko.PKey):
        super().__init__(daemon=True)
        self.root, self.host_key = str(root), host_key
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.transports: list[paramiko.Transport] = []

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            t = paramiko.Transport(conn)
            t.add_server_key(self.host_key)
            t.set_subsystem_handler("sftp", paramiko.SFTPServer, _ReadOnlySFTP, root=self.root)
            self.transports.append(t)
            try:
                t.start_server(server=_SSHServer())
            except (paramiko.SSHException, EOFError, OSError):
                pass

    def stop(self):
        self.sock.close()
        for t in self.transports:
            t.close()


HOST_KEY = paramiko.RSAKey.generate(2048)


@pytest.fixture
def server(tmp_path):
    root = tmp_path / "remote"
    (root / "world" / "region").mkdir(parents=True)
    (root / "logs").mkdir()
    (root / "dir with space").mkdir()
    (root / "empty").mkdir()
    (root / "server.properties").write_text("motd=hi\n")
    (root / "world" / "region" / "r.0.0.mca").write_bytes(os.urandom(200_000))
    (root / "world" / "level.dat").write_bytes(b"level")
    (root / "logs" / "latest.log").write_text("noise")
    (root / "dir with space" / "ünïcode.txt").write_text("x")

    sftpd = FakeSFTP(root, HOST_KEY)
    sftpd.start()
    rcon = FakeRcon("rconpw")
    rcon.start()

    local = tmp_path / "local"
    local.mkdir()
    known = paramiko.HostKeys()
    known.add(f"[127.0.0.1]:{sftpd.port}", HOST_KEY.get_name(), HOST_KEY)
    known.save(str(local / "known_hosts"))
    env = local / ".env"
    env.write_text(
        f"MCBACK_SFTP_HOST=sftp://127.0.0.1:{sftpd.port}\nMCBACK_SFTP_USER=mc\n"
        f"MCBACK_SFTP_PASSWORD='s3cret'\nMCBACK_EXCLUDE=logs,*.log\n"
        f"MCBACK_RCON_HOST=127.0.0.1\nMCBACK_RCON_PORT={rcon.port}\nMCBACK_RCON_PASSWORD=rconpw\n"
    )
    env.chmod(0o600)
    yield root, env, rcon
    sftpd.stop()
    rcon.sock.close()


def archive_members(path: Path) -> dict[str, bytes]:
    with tarfile.open(path) as tar:
        return {
            m.name: (tar.extractfile(m).read() if m.isfile() else None) for m in tar.getmembers()
        }


def test_backup_end_to_end(server, caplog):
    root, env, rcon = server
    caplog.set_level(logging.INFO)
    backups = env.parent / "backups"

    assert mcback.main(["--env", str(env), "backup"]) == 0
    (first,) = backups.glob("mcback-*.tar.gz")
    files = archive_members(first)
    assert files["server/world/region/r.0.0.mca"] == (root / "world/region/r.0.0.mca").read_bytes()
    assert files["server/dir with space/ünïcode.txt"] == b"x"
    assert "server/empty" in files
    assert not any("logs" in n or n.endswith(".log") for n in files)
    assert rcon.commands == ["save-off", "save-all flush", "save-on"]
    assert "4 downloaded" in caplog.text

    # Change one file, delete one, add one: only the changed/new ones are downloaded.
    caplog.clear()
    time.sleep(1.1)  # new second -> new archive name, and new mtime on the server
    (root / "server.properties").write_text("motd=changed\n")
    (root / "world" / "level.dat").unlink()
    (root / "world" / "new.dat").write_bytes(b"new")
    assert mcback.main(["--env", str(env), "backup"]) == 0
    assert "2 downloaded" in caplog.text and "1 deleted" in caplog.text
    second = max(backups.glob("mcback-*.tar.gz"))
    files = archive_members(second)
    assert files["server/server.properties"] == b"motd=changed\n"
    assert "server/world/level.dat" not in files
    assert files["server/world/new.dat"] == b"new"
    # Two backups in the same hour: retention keeps only the newer one.
    if first.name[:-13] == second.name[:-13]:  # same YYYYmmddTHH
        assert list(backups.glob("mcback-*.tar.gz")) == [second]
    assert mcback.main(["--env", str(env), "list"]) == 0


def test_unchanged_server_skips_archive(server, monkeypatch, caplog):
    root, env, rcon = server
    caplog.set_level(logging.INFO)
    backups = env.parent / "backups"
    archives = lambda: sorted(backups.glob("mcback-*.tar.gz"))

    assert mcback.main(["--env", str(env), "backup"]) == 0
    (first,) = archives()

    # Nothing changed on the server: no new archive.
    caplog.clear()
    time.sleep(1.1)
    assert mcback.main(["--env", str(env), "backup"]) == 0
    assert f"no changes since {first.name}: skipping the archive" in caplog.text
    assert archives() == [first]
    assert rcon.commands[-1] == "save-on"  # saves still resumed

    # --force archives anyway.
    caplog.clear()
    assert mcback.main(["--env", str(env), "backup", "--force"]) == 0
    assert "skipping the archive" not in caplog.text
    assert archives()[-1] != first  # a new one (retention may drop `first`: same hour)

    # A change is downloaded but archiving fails: the next run finds nothing new to
    # download, yet must still archive, or that change would never be backed up.
    time.sleep(1.1)
    (root / "server.properties").write_text("motd=lost?\n")

    def broken(cfg, stamp):
        raise mcback.BackupError("disk full")

    real = mcback.make_archive
    monkeypatch.setattr(mcback, "make_archive", broken)
    assert mcback.main(["--env", str(env), "backup"]) == 1
    monkeypatch.setattr(mcback, "make_archive", real)
    caplog.clear()
    assert mcback.main(["--env", str(env), "backup"]) == 0
    assert "0 downloaded" in caplog.text and "skipping the archive" not in caplog.text
    assert archive_members(archives()[-1])["server/server.properties"] == b"motd=lost?\n"

    # A deleted file counts as a change too.
    caplog.clear()
    time.sleep(1.1)
    (root / "world" / "level.dat").unlink()
    assert mcback.main(["--env", str(env), "backup"]) == 0
    assert "1 deleted" in caplog.text and "skipping the archive" not in caplog.text


def test_unknown_host_key_refused_then_trusted(server, monkeypatch, caplog):
    _, env, _ = server
    known = env.parent / "known_hosts"
    known.unlink()
    monkeypatch.setattr(paramiko.SSHClient, "load_system_host_keys", lambda self: None)

    # Unattended run: refuses and points at `check`.
    assert mcback.main(["--env", str(env), "backup"]) == 1
    assert "unknown SFTP host key" in caplog.text and "check" in caplog.text
    assert not (env.parent / "backups" / ".mirror" / "server.properties").exists()

    # Interactive check: shows the fingerprint, user says no, nothing saved.
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    assert mcback.main(["--env", str(env), "check"]) == 1
    assert not known.exists()

    # User says yes: key saved, and unattended backups now work.
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    assert mcback.main(["--env", str(env), "check"]) == 0
    assert mcback.fingerprint(HOST_KEY) in caplog.text
    assert known.exists()
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert mcback.main(["--env", str(env), "backup"]) == 0


def test_changed_host_key_and_bad_password(server, caplog):
    _, env, _ = server
    known = env.parent / "known_hosts"
    port = int(env.read_text().split("127.0.0.1:")[1].split()[0])
    other = paramiko.RSAKey.generate(2048)
    hk = paramiko.HostKeys()
    hk.add(f"[127.0.0.1]:{port}", other.get_name(), other)
    hk.save(str(known))
    assert mcback.main(["--env", str(env), "backup"]) == 1
    assert "CHANGED" in caplog.text

    known.unlink()
    good = paramiko.HostKeys()
    good.add(f"[127.0.0.1]:{port}", HOST_KEY.get_name(), HOST_KEY)
    good.save(str(known))
    env.write_text(env.read_text().replace("'s3cret'", "'wrong'"))
    caplog.clear()
    assert mcback.main(["--env", str(env), "backup"]) == 1
    assert "login failed" in caplog.text


def test_host_parsing(tmp_path):
    env = tmp_path / ".env"
    env.write_text("MCBACK_SFTP_HOST=sftp://node1.example.net:2222/\nMCBACK_SFTP_USER=u\nMCBACK_SFTP_PASSWORD=p\n")
    env.chmod(0o600)
    cfg = mcback.load_config(env)
    assert (cfg.sftp_host, cfg.sftp_port) == ("node1.example.net", 2222)
    env.write_text("MCBACK_SFTP_HOST=node1.example.net\nMCBACK_SFTP_USER=u\nMCBACK_SFTP_PASSWORD=p\n")
    cfg = mcback.load_config(env)
    assert (cfg.sftp_host, cfg.sftp_port, cfg.known_hosts) == ("node1.example.net", 2022, tmp_path / "known_hosts")


def test_missing_secrets_and_bad_rcon(tmp_path, server, caplog):
    env = tmp_path / "bad.env"
    env.write_text("MCBACK_SFTP_HOST=x\n")
    env.chmod(0o644)
    assert mcback.main(["--env", str(env), "list"]) == 2
    assert "MCBACK_SFTP_PASSWORD" in caplog.text and "chmod 600" in caplog.text

    # Wrong RCON password: backup still runs, without pausing saves.
    _, good_env, _ = server
    good_env.write_text(good_env.read_text().replace("RCON_PASSWORD=rconpw", "RCON_PASSWORD=nope"))
    caplog.clear()
    assert mcback.main(["--env", str(good_env), "backup"]) == 0
    assert "RCON unavailable" in caplog.text


# --------------------------------------------------------------------------- daemon / service


def test_sleep_until_survives_system_sleep(monkeypatch):
    """Event.wait's clock pauses during sleep; the wall clock doesn't. Simulate a laptop
    that sleeps for 8 hours during the first wait: the due backup must not be delayed."""
    clock = [1_000_000.0]
    monkeypatch.setattr(mcback.time, "time", lambda: clock[0])
    waits = []

    class FakeStop:
        def is_set(self):
            return False

        def wait(self, timeout):
            waits.append(timeout)
            clock[0] += 8 * 3600 if len(waits) == 1 else timeout

    mcback.sleep_until(FakeStop(), clock[0] + 1800)
    assert waits == [mcback.DAEMON_TICK]  # woke within one tick of the lid opening


def test_next_slot_is_aligned():
    assert mcback.next_slot(3600 * 5 + 1, 3600) == 3600 * 6
    assert mcback.next_slot(3600 * 5, 3600) == 3600 * 6
    assert mcback.next_slot(1800 * 3 + 7, 1800) == 1800 * 4


def test_daemon_retries_soon_after_failure(server, monkeypatch):
    _, env, _ = server
    cfg = mcback.load_config(env)
    cfg.interval_minutes = 1440  # next regular slot is up to a day away
    monkeypatch.setattr(mcback.signal, "signal", lambda *a: None)

    def fail(_cfg):
        raise mcback.BackupError("network unreachable")

    monkeypatch.setattr(mcback, "run_backup", fail)
    targets = []

    def fake_sleep(stop, when):
        targets.append(when - time.time())
        stop.set()

    monkeypatch.setattr(mcback, "sleep_until", fake_sleep)
    mcback.cmd_daemon(cfg, type("A", (), {"wait": False})())
    assert len(targets) == 1 and abs(targets[0] - mcback.RETRY_AFTER_FAILURE) < 5


def test_launchd_agent(tmp_path):
    env = tmp_path / "my settings" / ".env"
    env.parent.mkdir()
    env.write_text("x")
    path, content, commands = mcback.service_definition(env, "darwin")
    plist = plistlib.loads(content)
    assert path == Path.home() / "Library/LaunchAgents/local.mcback.plist"
    assert plist["Label"] == "local.mcback"
    assert plist["ProgramArguments"][-3:] == ["--env", str(env.resolve()), "daemon"]
    assert plist["ProgramArguments"][0] == sys.executable
    assert plist["RunAtLoad"] is True and plist["KeepAlive"] == {"SuccessfulExit": False}
    assert any("launchctl bootstrap" in c for c in commands)


def test_systemd_unit_quotes_paths(tmp_path):
    env = tmp_path / "my settings" / ".env"
    env.parent.mkdir()
    env.write_text("x")
    path, content, _ = mcback.service_definition(env, "linux")
    text = content.decode()
    assert path == Path.home() / ".config/systemd/user/mcback.service"
    assert f'"{env.resolve()}" daemon' in text
    with pytest.raises(mcback.BackupError):
        mcback.service_definition(env, "win32")


def test_install_service_writes_file_and_warns_about_protected_folders(server, monkeypatch, tmp_path, capsys):
    _, env, _ = server
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    assert mcback.main(["--env", str(env), "install-service", "--platform", "darwin"]) == 0
    plist = home / "Library/LaunchAgents/local.mcback.plist"
    assert plistlib.loads(plist.read_bytes())["Label"] == "local.mcback"
    assert (home / "Library/Logs").is_dir()
    assert "WARNING" not in capsys.readouterr().out  # tmp_path isn't under ~/Desktop

    assert mcback._macos_protected([home / "Desktop/projects/x", home / "mcback", Path("/opt/x")]) == [
        home / "Desktop/projects/x"
    ]


def test_system_zone(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Berlin")
    assert mcback.system_zone() == ZoneInfo("Europe/Berlin")
    monkeypatch.setenv("TZ", ":/usr/share/zoneinfo/Asia/Tokyo")
    assert mcback.system_zone() == ZoneInfo("Asia/Tokyo")
    # macOS style /etc/localtime target
    monkeypatch.setenv("TZ", "/var/db/timezone/zoneinfo/America/Denver")
    assert mcback.system_zone() == ZoneInfo("America/Denver")


# --------------------------------------------------------------------------- progress / resume


def test_resume_without_manifest_and_progress_lines(server, monkeypatch, caplog):
    root, env, _ = server
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(mcback.Progress, "LOG_EVERY", 0)  # log every update (no terminal here)
    assert mcback.main(["--env", str(env), "backup"]) == 0
    assert "server has 4 files" in caplog.text and "4 new or changed" in caplog.text
    assert "downloading: " in caplog.text and "(100%)" in caplog.text
    assert "archiving: " in caplog.text and "scanning: " in caplog.text

    # Server timestamps are kept on mirrored files and inside the archive.
    remote_mtime = int((root / "world/level.dat").stat().st_mtime)
    archive = max((env.parent / "backups").glob("mcback-*.tar.gz"))
    with tarfile.open(archive) as tar:
        assert tar.getmember("server/world/level.dat").mtime == remote_mtime

    # An interrupted run may not have saved its manifest: files already in the mirror
    # with the server's size and mtime must not be downloaded again.
    (env.parent / "backups" / ".mirror-manifest.json").unlink()
    (env.parent / "backups" / ".mirror" / "world" / "junk.mcback-part").write_bytes(b"x")
    caplog.clear()
    time.sleep(1.1)
    assert mcback.main(["--env", str(env), "backup"]) == 0
    assert "0 new or changed" in caplog.text and "0 downloaded" in caplog.text
    assert "0 deleted" in caplog.text  # the stray partial file is removed but not counted
    assert not (env.parent / "backups" / ".mirror" / "world" / "junk.mcback-part").exists()


def test_progress_reports_eta_ignoring_skipped(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(mcback.Progress, "LOG_EVERY", 0)
    clock = [100.0]
    monkeypatch.setattr(mcback.time, "monotonic", lambda: clock[0])
    with mcback.Progress("downloading", 4 * 1024**3) as bar:
        bar.skip(1024**3)  # a 1 GiB file vanished: done, but not part of the speed
        clock[0] += 512
        bar.update(1024**3)  # 1 GiB in 512 s = 2 MiB/s; 2 GiB left -> 1024 s
    assert "downloading: 2.0 GiB / 4.0 GiB (50%), 2.0 MiB/s, about 17m04s left" in caplog.text


def test_progress_bar_on_a_terminal(monkeypatch, capsys):
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True, raising=False)
    with mcback.Progress("downloading", 3 * 1024**2) as bar:
        assert bar._bar is not None
        bar.note("1/2 world/region/r.0.0.mca")
        bar.update(2 * 1024**2)
        bar.skip(1024**2)
    err = capsys.readouterr().err
    assert "downloading" in err and "100%" in err
