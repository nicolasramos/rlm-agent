#!/usr/bin/env python3
"""Permission tests for the RLM state tree (NRA-5680, security blocker).

The context lake and the kernel snapshot hold the user's namespace in clear
text: every token, credential or secret that reached a cell is on disk there.
So everything RLM creates under its state root must be private *by
construction* — not private because the ambient umask happens to be 022 and
the home directory happens to be 0750. This package is published on npm and
runs on machines that look like neither.

Measured on main (a113be4) with umask 022, after `rlm exec`, `rlm store` and
`rlm snapshot`:

    drwxr-xr-x  ~/.rlm                     drwxr-xr-x  ~/.rlm/lake
    drwxr-xr-x  ~/.rlm/state               drwxr-xr-x  ~/.rlm/state/<hash>
    -rw-r--r--  ~/.rlm/lake/<hash>.jsonl   -rw-r--r--  .../kernel-state.pkl
    -rw-r--r--  .../kernel-state.pkl.json  -rw-r--r--  .../summary.json
    -rw-r--r--  ~/.rlm/run/<hash>.log      -rw-r--r--  ~/.rlm/run/<hash>.lock
    -rw-r--r--  ~/.rlm/run/<hash>.snap

Only `~/.rlm/run` (0700) and the broker socket (0600) were already private.
With a permissive umask (000) the same tree comes out world-*writable*.

    python3 tests/test_state_permissions.py
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "adapters" / "cli" / "rlm.py"
SERVER = ROOT / "adapters" / "mcp" / "server.py"
HERMES = ROOT / "adapters" / "hermes" / "__init__.py"

DIR_MODE = 0o700
FILE_MODE = 0o600


# ─── Helpers ──────────────────────────────────────────────────────────────────

def mode_of(path: Path) -> int:
    return stat.S_IMODE(Path(path).stat().st_mode)


def violations(root: Path) -> list[str]:
    """Every path under `root` whose mode is not the private one for its kind."""
    root = Path(root)
    if not root.exists():
        return [f"{root}: missing"]
    bad = []
    paths = [(root, True)] + [(p, p.is_dir()) for p in sorted(root.rglob("*"))]
    for p, is_dir in paths:
        want = DIR_MODE if is_dir else FILE_MODE
        got = mode_of(p)
        if got != want:
            try:
                name = p.relative_to(root)
            except ValueError:
                name = p
            bad.append(f"{name}: {got:#o}, want {want:#o}")
    return bad


def exec_via_umask(cmd: list[str], umask: int | None) -> list[str]:
    """Re-exec `cmd` from a process that set `umask` first (None = inherit)."""
    if umask is None:
        return cmd
    pre = (
        "import os, sys; "
        f"os.umask({umask:#o}); "
        f"os.execv(sys.executable, {cmd!r})"
    )
    return [sys.executable, "-c", pre]


def short_tmpdir() -> str | None:
    """A shallow temp root.

    The broker socket lives at <RLM_HOME>/run/<hash>.sock and macOS caps a
    Unix socket path at 104 bytes, so a deep TMPDIR (CI sandboxes, some agent
    harnesses) makes `srv.bind()` fail with `AF_UNIX path too long` before any
    permission is ever measured. /tmp keeps the path short everywhere.
    """
    return "/tmp" if Path("/tmp").is_dir() else None


class PermissionsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(dir=short_tmpdir())
        base = Path(self.tmp.name)
        self.home = base / "rlm-home"
        self.project = base / "project"
        self.project.mkdir(parents=True)
        self.env = {**os.environ, "RLM_HOME": str(self.home)}
        self.env.pop("RLM_LAKE_FILE", None)

    def tearDown(self) -> None:
        self.run_cli(["stop"])
        self.tmp.cleanup()

    def run_cli(self, args: list[str], umask: int | None = None, **kw):
        cmd = exec_via_umask([sys.executable, str(CLI), *args], umask)
        return subprocess.run(
            cmd, cwd=str(self.project), capture_output=True, text=True,
            env=self.env, timeout=180, **kw,
        )

    # ── the tree a real session leaves behind ────────────────────────────────
    def populate(self, umask: int | None = None) -> None:
        """One cell, one lake entry and one snapshot: every artefact RLM writes."""
        first = self.run_cli(["exec", "-c", "secret = 'tok_abc123'"], umask)
        self.assertEqual(first.returncode, 0, first.stderr)
        stored = self.run_cli(["store", "logs/build", "--text", "lake secret"], umask)
        self.assertEqual(stored.returncode, 0, stored.stderr)
        snap = self.run_cli(["snapshot"], umask)
        self.assertEqual(snap.returncode, 0, snap.stderr)


class CliStatePermissions(PermissionsTestCase):
    def test_state_tree_is_private_with_default_umask(self) -> None:
        self.populate()
        self.assertTrue((self.home / "lake").exists(), "the lake was never written")
        bad = violations(self.home)
        self.assertEqual(bad, [], "world-accessible state:\n  " + "\n  ".join(bad))

    def test_state_tree_is_private_with_permissive_umask(self) -> None:
        # umask 000 is what a loose service unit or a container init leaves
        # behind; without explicit modes every artefact comes out 0666/0777.
        self.populate(umask=0o000)
        bad = violations(self.home)
        self.assertEqual(bad, [], "world-writable state under umask 000:\n  " + "\n  ".join(bad))

    def test_snapshot_and_lake_files_are_owner_only(self) -> None:
        # Named assertions: these two hold the user's namespace and secrets.
        self.populate()
        lake = next((self.home / "lake").glob("*.jsonl"))
        pkl = next(self.home.rglob("kernel-state.pkl"))
        for f in (lake, pkl, Path(str(pkl) + ".json")):
            self.assertTrue(f.exists(), f"{f} missing")
            self.assertEqual(mode_of(f), FILE_MODE, f"{f.name} is {mode_of(f):#o}")
        self.assertIn("tok_abc123", pkl.read_bytes().decode("latin-1"))

    def test_broker_socket_and_run_dir_are_owner_only(self) -> None:
        self.run_cli(["exec", "-c", "x = 1"])
        run = self.home / "run"
        self.assertEqual(mode_of(run), DIR_MODE, f"run dir is {mode_of(run):#o}")
        socks = list(run.glob("*.sock"))
        self.assertTrue(socks, "the broker never bound a socket")
        for s in socks:
            self.assertTrue(stat.S_ISSOCK(s.stat().st_mode), f"{s} is not a socket")
            self.assertEqual(mode_of(s), 0o600, f"socket is {mode_of(s):#o}")

    def test_loose_state_from_an_older_version_is_tightened(self) -> None:
        # Users who installed before this fix already have 0755/0644 state.
        # Running the CLI must tighten what it owns, not only what it creates.
        loose = self.home / "lake"
        loose.mkdir(parents=True)
        os.chmod(self.home, 0o755)
        os.chmod(loose, 0o755)
        entry = loose / "pre-existing.jsonl"
        entry.write_text('{"key":"old","content":"secret"}\n')
        os.chmod(entry, 0o644)

        self.populate()
        bad = violations(self.home)
        self.assertEqual(bad, [], "pre-existing state left loose:\n  " + "\n  ".join(bad))
        self.assertEqual(mode_of(entry), FILE_MODE)


class StateRootContainment(PermissionsTestCase):
    """The tightening must not escape the state root (NRA-5680, round 2).

    `RLM_LAKE_FILE` can point at a directory RLM does not own — a shared lake on
    a volume mount — and `lake/` can hold a symlink into someone else's tree.
    chmodding either re-permissions files belonging to other users, which is the
    exact opposite of what the README promises. Outside the root RLM only
    *creates*: a new file is born 0600, an existing one keeps its mode.
    """

    def test_lake_directory_outside_the_root_is_left_alone(self) -> None:
        outside = Path(self.tmp.name) / "shared-lake"
        outside.mkdir()
        os.chmod(outside, 0o755)  # a directory RLM does not own
        self.env["RLM_LAKE_FILE"] = str(outside / "team.jsonl")

        r = self.run_cli(["store", "team/logs", "--text", "shared secret"])
        self.assertEqual(r.returncode, 0, r.stderr)

        self.assertEqual(
            mode_of(outside), 0o755,
            f"RLM chmodded a directory outside its state root: {mode_of(outside):#o}",
        )
        created = outside / "team.jsonl"
        self.assertTrue(created.exists(), "the external lake was never written")
        self.assertEqual(
            mode_of(created), FILE_MODE,
            f"a lake RLM created must be owner-only: {mode_of(created):#o}",
        )

    def test_symlinked_lake_file_is_not_followed(self) -> None:
        # The sweep that repairs loose state walks lake/ — it must skip links
        # instead of chmodding whatever they point at.
        lake = self.home / "lake"
        lake.mkdir(parents=True)
        target = Path(self.tmp.name) / "elsewhere" / "secret.jsonl"
        target.parent.mkdir()
        target.write_text('{"key":"theirs","content":"not ours"}\n')
        os.chmod(target, 0o644)
        (lake / "linked.jsonl").symlink_to(target)

        self.populate()

        self.assertEqual(
            mode_of(target), 0o644,
            f"RLM chmodded through a symlink in lake/: {mode_of(target):#o}",
        )

    def test_symlinked_lake_directory_is_not_followed(self) -> None:
        outside = Path(self.tmp.name) / "shared-lake"
        outside.mkdir()
        os.chmod(outside, 0o755)
        other = outside / "other.jsonl"
        other.write_text('{"key":"theirs","content":"not ours"}\n')
        os.chmod(other, 0o644)
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "lake").symlink_to(outside, target_is_directory=True)

        r = self.run_cli(["store", "team/logs", "--text", "shared secret"])
        self.assertEqual(r.returncode, 0, r.stderr)

        self.assertEqual(
            mode_of(outside), 0o755,
            f"RLM chmodded a symlinked lake directory: {mode_of(outside):#o}",
        )
        self.assertEqual(
            mode_of(other), 0o644,
            f"RLM chmodded a file inside a symlinked lake: {mode_of(other):#o}",
        )


class LakeRewriteContract(PermissionsTestCase):
    """`rlm forget` rewrites the whole lake through a temp file and a rename.

    The README promises that outside the state root RLM never changes the mode of
    a path it did not create, and that an existing symlink keeps its nature. A
    rename over the lake breaks both promises: it installs the temp file's 0600
    over a pre-existing lake, and it replaces a symlink with a regular file.
    A hardlink is the same problem inside the root — it shares an inode with a
    file RLM does not own.
    """

    def _store_then_forget(self) -> None:
        stored = self.run_cli(["store", "keep/me", "--text", "kept"])
        self.assertEqual(stored.returncode, 0, stored.stderr)
        dropped = self.run_cli(["forget", "drop/"])
        self.assertEqual(dropped.returncode, 0, dropped.stderr)

    def test_forget_keeps_the_mode_of_an_existing_external_lake(self) -> None:
        outside = Path(self.tmp.name) / "shared"
        outside.mkdir()
        os.chmod(outside, 0o755)
        lake = outside / "team.jsonl"
        lake.write_text('{"key":"drop/me","content":"x"}\n')
        os.chmod(lake, 0o644)  # a lake that was there before RLM ran
        self.env["RLM_LAKE_FILE"] = str(lake)

        self._store_then_forget()

        self.assertEqual(
            mode_of(lake), 0o644,
            f"forget re-permissioned a lake RLM did not create: {mode_of(lake):#o}",
        )
        self.assertIn("keep/me", lake.read_text(), "the rewrite lost the new entry")
        self.assertNotIn("drop/me", lake.read_text(), "the rewrite did not drop the entry")
        self.assertEqual(list(outside.glob("*.tmp")), [], "left a temp file behind")

    def test_forget_does_not_replace_a_symlinked_lake(self) -> None:
        outside = Path(self.tmp.name) / "shared"
        outside.mkdir()
        os.chmod(outside, 0o755)
        real = outside / "real.jsonl"
        real.write_text('{"key":"drop/me","content":"x"}\n')
        os.chmod(real, 0o644)
        link = Path(self.tmp.name) / "team-link.jsonl"
        link.symlink_to(real)
        self.env["RLM_LAKE_FILE"] = str(link)

        self._store_then_forget()

        self.assertTrue(os.path.islink(link), "forget replaced the symlink with a regular file")
        self.assertIn("keep/me", real.read_text(), "the rewrite did not reach the link target")

    def test_hardlinked_lake_entry_is_not_tightened(self) -> None:
        lake = self.home / "lake"
        lake.mkdir(parents=True)
        foreign = Path(self.tmp.name) / "foreign.jsonl"
        foreign.write_text('{"key":"theirs","content":"not ours"}\n')
        os.chmod(foreign, 0o644)
        os.link(foreign, lake / "hard.jsonl")  # same inode, two names

        r = self.run_cli(["store", "mine/x", "--text", "m"])
        self.assertEqual(r.returncode, 0, r.stderr)

        self.assertEqual(
            mode_of(foreign), 0o644,
            f"RLM tightened an inode it shares with a file outside the root: {mode_of(foreign):#o}",
        )


class McpServerStatePermissions(PermissionsTestCase):
    """The MCP server (Claude Code, Codex, Copilot) writes the same tree."""

    def _drive(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, str(SERVER)], cwd=str(self.project),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=self.env, text=True, bufsize=1,
        )
        assert proc.stdin and proc.stdout

        def send(msg: dict) -> dict:
            proc.stdin.write(json.dumps(msg) + "\n")  # type: ignore[union-attr]
            proc.stdin.flush()  # type: ignore[union-attr]
            while True:
                line = proc.stdout.readline()  # type: ignore[union-attr]
                if not line:
                    raise RuntimeError("server closed the pipe")
                line = line.strip()
                if not line:
                    continue
                ev = json.loads(line)
                if ev.get("id") == msg.get("id"):
                    return ev

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {}}})
        for rid, tool, args in (
            (2, "ipython", {"code": "secret = 'tok_abc123'"}),
            (3, "rlm_store", {"key": "logs/build", "content": "lake secret"}),
            (4, "rlm_snapshot", {}),
        ):
            res = send({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                        "params": {"name": tool, "arguments": args}})
            self.assertIn("result", res, f"{tool} failed: {res}")
        try:
            send({"jsonrpc": "2.0", "id": 5, "method": "shutdown"})
        except Exception:
            pass
        proc.terminate()
        proc.wait(timeout=30)

    def test_mcp_server_state_tree_is_private(self) -> None:
        self._drive()
        bad = violations(self.home)
        self.assertEqual(bad, [], "world-accessible state from the MCP server:\n  "
                         + "\n  ".join(bad))


class HermesStatePermissions(PermissionsTestCase):
    """Hermes keeps its own state tree under ~/.hermes/rlm-state — same rule."""

    def test_hermes_lake_is_private(self) -> None:
        fake_home = Path(self.tmp.name) / "hermes-home"
        fake_home.mkdir()
        script = (
            "import importlib.util, sys;"
            f"spec = importlib.util.spec_from_file_location('hermes_rlm', {str(HERMES)!r});"
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m);"
            f"lake = m.ContextLake({str(self.project)!r});"
            "lake.store('logs/build', 'lake secret');"
            "print('stored')"
        )
        env = {**os.environ, "HOME": str(fake_home)}
        env.pop("RLM_LAKE_FILE", None)
        res = subprocess.run([sys.executable, "-c", script], capture_output=True,
                             text=True, env=env, timeout=120)
        self.assertEqual(res.returncode, 0, res.stderr)
        state = fake_home / ".hermes" / "rlm-state"
        self.assertTrue(state.exists(), "the hermes lake was never written")
        bad = violations(state)
        self.assertEqual(bad, [], "world-accessible hermes state:\n  " + "\n  ".join(bad))


if __name__ == "__main__":
    unittest.main(verbosity=2)