"""The container entrypoint gives /data to PUID:PGID, drops root and starts the
bot. os calls are stubbed so the tests run anywhere, Windows included."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

import docker_entrypoint as ep


class Calls:
    """Records the privilege and exec calls main() makes, in order."""

    def __init__(self):
        self.log: list[tuple] = []


@pytest.fixture
def calls(monkeypatch):
    c = Calls()
    for var in ("PUID", "PGID", "DATA_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(os, "setgroups", lambda g: c.log.append(("setgroups", list(g))), raising=False)
    monkeypatch.setattr(os, "setgid", lambda g: c.log.append(("setgid", g)), raising=False)
    monkeypatch.setattr(os, "setuid", lambda u: c.log.append(("setuid", u)), raising=False)
    monkeypatch.setattr(os, "execvp", lambda f, a: c.log.append(("execvp", f, list(a))))
    monkeypatch.setattr(ep, "fix_ownership",
                        lambda d, u, g: c.log.append(("chown", d, u, g)) or 0)
    return c


def test_root_start_fixes_data_then_drops_to_99_100_and_runs_the_bot(calls):
    ep.main()
    assert calls.log == [
        ("chown", "/data", 99, 100),
        ("setgroups", []),
        ("setgid", 100),
        ("setuid", 99),
        ("execvp", "python", ["python", "-m", "bot"]),
    ]


def test_puid_and_pgid_pick_the_user(calls, monkeypatch):
    monkeypatch.setenv("PUID", "1000")
    monkeypatch.setenv("PGID", "1001")
    ep.main()
    assert ("chown", "/data", 1000, 1001) in calls.log
    assert ("setgid", 1001) in calls.log and ("setuid", 1000) in calls.log


def test_data_dir_env_names_the_folder_to_fix(calls, monkeypatch):
    monkeypatch.setenv("DATA_DIR", "/srv/usher")
    ep.main()
    assert calls.log[0] == ("chown", "/srv/usher", 99, 100)


def test_group_is_dropped_before_user(calls):
    ep.main()
    order = [c[0] for c in calls.log]
    assert order.index("setgid") < order.index("setuid")


def test_non_root_start_skips_chown_and_drop_and_still_runs_the_bot(calls, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1234, raising=False)
    ep.main()
    assert calls.log == [("execvp", "python", ["python", "-m", "bot"])]


def test_puid_zero_stays_root_with_a_warning(calls, monkeypatch, capsys):
    monkeypatch.setenv("PUID", "0")
    ep.main()
    assert calls.log == [("execvp", "python", ["python", "-m", "bot"])]
    assert "running as root" in capsys.readouterr().err


@pytest.mark.parametrize("var,value", [
    ("PUID", "nobody"), ("PGID", "-5"), ("PUID", "1.5"),
    ("PUID", "99999999999"), ("PGID", "4294967295")])
def test_unusable_id_exits_before_any_change_and_names_the_variable(
        calls, monkeypatch, capsys, var, value):
    monkeypatch.setenv(var, value)
    with pytest.raises(SystemExit) as exc:
        ep.main()
    assert exc.value.code == 2
    assert calls.log == []
    assert var in capsys.readouterr().err


def test_blank_ids_use_the_defaults(calls, monkeypatch):
    monkeypatch.setenv("PUID", "  ")
    monkeypatch.setenv("PGID", "")
    ep.main()
    assert ("setuid", 99) in calls.log and ("setgid", 100) in calls.log


class FakeFs:
    """A tiny tree: path -> (uid, gid), walked and chowned through stubs."""

    def __init__(self, tree):
        self.tree = dict(tree)
        self.chowned: list[tuple] = []
        self.links: dict[str, str] = {}
        self.fail: dict[str, OSError] = {}

    def install(self, monkeypatch):
        monkeypatch.setattr(os, "lstat", self._lstat)
        monkeypatch.setattr(os.path, "lexists", lambda p: p in self.tree)
        monkeypatch.setattr(os.path, "realpath", lambda p: self.links.get(p, p))
        monkeypatch.setattr(os, "lchown", self._lchown, raising=False)
        monkeypatch.setattr(os, "walk", self._walk)
        monkeypatch.setattr(os.path, "join", lambda a, b: a + "/" + b)

    def _lstat(self, p):
        if p in self.fail and p.endswith("/stat-fails"):
            raise self.fail[p]
        return SimpleNamespace(st_uid=self.tree[p][0], st_gid=self.tree[p][1])

    def _lchown(self, p, u, g):
        if p in self.fail:
            raise self.fail[p]
        self.chowned.append((p, u, g))
        self.tree[p] = (u, g)

    def _walk(self, top):
        yield top, ["sub"], ["settings.json"]
        yield top + "/sub", [], ["mappings.sqlite"]


def _tree(owner):
    return {"/data": owner, "/data/sub": owner, "/data/settings.json": owner,
            "/data/sub/mappings.sqlite": owner}


def test_fix_ownership_hands_root_owned_data_to_the_user(monkeypatch):
    fs = FakeFs(_tree((0, 0)))
    fs.install(monkeypatch)
    assert ep.fix_ownership("/data", 99, 100) == 4
    assert sorted(p for p, _, _ in fs.chowned) == sorted(fs.tree)
    assert all((u, g) == (99, 100) for _, u, g in fs.chowned)


def test_fix_ownership_leaves_correctly_owned_entries_alone(monkeypatch):
    tree = _tree((99, 100))
    tree["/data/settings.json"] = (0, 0)
    fs = FakeFs(tree)
    fs.install(monkeypatch)
    assert ep.fix_ownership("/data", 99, 100) == 1
    assert fs.chowned == [("/data/settings.json", 99, 100)]


def test_fix_ownership_fixes_a_wrong_group_alone(monkeypatch):
    fs = FakeFs(_tree((99, 0)))
    fs.install(monkeypatch)
    assert ep.fix_ownership("/data", 99, 100) == 4


def test_fix_ownership_on_a_missing_folder_changes_nothing(monkeypatch):
    fs = FakeFs({})
    fs.install(monkeypatch)
    assert ep.fix_ownership("/data", 99, 100) == 0
    assert fs.chowned == []


def test_fix_ownership_never_calls_chmod(monkeypatch):
    fs = FakeFs(_tree((0, 0)))
    fs.install(monkeypatch)
    monkeypatch.setattr(os, "chmod", lambda *a, **k: pytest.fail("chmod called"))
    ep.fix_ownership("/data", 99, 100)


def test_fix_ownership_warns_and_carries_on_when_a_chown_is_refused(monkeypatch, capsys):
    fs = FakeFs(_tree((0, 0)))
    fs.fail["/data/settings.json"] = PermissionError(1, "Operation not permitted")
    fs.install(monkeypatch)
    assert ep.fix_ownership("/data", 99, 100) == 3
    err = capsys.readouterr().err
    assert "/data/settings.json" in err and "Operation not permitted" in err
    assert ("/data/sub/mappings.sqlite", 99, 100) in fs.chowned


def test_fix_ownership_warns_and_carries_on_when_an_entry_vanishes(monkeypatch, capsys):
    tree = _tree((0, 0))
    tree["/data/stat-fails"] = (0, 0)
    fs = FakeFs(tree)
    fs.fail["/data/stat-fails"] = FileNotFoundError(2, "No such file")
    fs._walk = lambda top: iter([(top, ["sub"], ["settings.json", "stat-fails"])])
    fs.install(monkeypatch)
    assert ep.fix_ownership("/data", 99, 100) == 3
    assert "/data/stat-fails" in capsys.readouterr().err


def test_fix_ownership_caps_the_warning_lines_and_counts_the_rest(monkeypatch, capsys):
    names = [f"f{i}" for i in range(8)]
    tree = {"/data": (99, 100)}
    tree.update({f"/data/{n}": (0, 0) for n in names})
    fs = FakeFs(tree)
    for n in names:
        fs.fail[f"/data/{n}"] = PermissionError(1, "denied")
    fs._walk = lambda top: iter([(top, [], names)])
    fs.install(monkeypatch)
    assert ep.fix_ownership("/data", 99, 100) == 0
    lines = capsys.readouterr().err.strip().splitlines()
    assert len(lines) == 6
    assert "3 more" in lines[-1]


def test_fix_ownership_resolves_a_symlinked_data_folder(monkeypatch):
    fs = FakeFs(_tree((0, 0)))
    fs.links["/link"] = "/data"
    fs.install(monkeypatch)
    assert ep.fix_ownership("/link", 99, 100) == 4
    assert ("/data", 99, 100) in fs.chowned


def test_dropping_root_points_home_at_a_writable_folder(calls, monkeypatch):
    monkeypatch.setenv("HOME", "/old-home")
    ep.main()
    assert os.environ["HOME"] == "/tmp"


def test_non_root_start_leaves_home_alone(calls, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1234, raising=False)
    monkeypatch.setenv("HOME", "/other-home")
    ep.main()
    assert os.environ["HOME"] == "/other-home"
