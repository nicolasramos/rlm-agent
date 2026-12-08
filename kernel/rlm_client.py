"""Shared RLM client — persistent kernel process + context lake.

Both pieces are editor-agnostic: the kernel speaks JSON-lines over stdio
(kernel/kernel.py) and the lake is a per-project JSONL file. This module is
imported by the MCP adapter (Claude Code, Codex, Copilot) and can be reused by
any other Python-based adapter so lake semantics never drift between editors.

Layout (override the root with RLM_HOME):

  ~/.rlm/lake/<project-hash>.jsonl     one lake per project, shared by every editor
  ~/.rlm/state/<project-hash>/         kernel snapshot + state summary per project
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

DEFAULT_TIMEOUT = 120
HARD_TIMEOUT_MS = 300_000
LAKE_GET_MAX_CHARS = 50_000


# ─── Locations ────────────────────────────────────────────────────────────────

def rlm_home() -> Path:
    env = os.environ.get("RLM_HOME")
    return Path(env).expanduser() if env else Path.home() / ".rlm"


# ─── Private state ────────────────────────────────────────────────────────────
# The lake and the kernel snapshot hold the user's namespace in clear text: every
# token or credential that reached a cell ends up on disk here. Inside the state
# root RLM therefore tightens what it creates — 0700 for directories, 0600 for
# files — with a chmod after creation, which is what makes the mode hold under a
# permissive umask (000) and what repairs state an older version left loose.
#
# Outside the state root the rule is strict: **RLM never changes the mode of a path
# it did not create.** `RLM_LAKE_FILE` can point at a directory RLM does not own (a
# shared lake, a volume mount) and `lake/` can hold a symlink into someone else's
# tree, so chmodding there would reach files belonging to other users. Outside the
# root RLM only creates: `create_private()` makes a new file with mode 0600 and an
# existing one keeps the mode it already had.

DIR_MODE = 0o700
FILE_MODE = 0o600


def _chmod_quietly(path: Any, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _is_link(path: Any) -> bool:
    try:
        return os.path.islink(path)
    except OSError:
        return False


def _is_shared_inode(path: Any) -> bool:
    """True when `path` shares its inode with another name (a hardlink).

    A hardlink inside `lake/` is as good as a symlink for this rule: chmodding it
    re-permissions the other name too, which may live outside the state root.
    """
    try:
        return os.stat(path).st_nlink > 1
    except OSError:
        return False


def _inside_root(path: Any) -> bool:
    """True when `path` is the state root or lives under it.

    Compared on *resolved* paths: `<root>/lake` is textually inside the root even
    when `lake` is a symlink into someone else's tree, and chmodding it would
    follow the link. `rlm_home()` may itself be a symlink, so both sides resolve.
    """
    root = Path(os.path.realpath(rlm_home()))
    resolved = Path(os.path.realpath(str(path)))
    return resolved == root or root in resolved.parents


def make_private_dir(path: Any) -> Path:
    """mkdir -p `path`; tighten it (0700) only when it is inside the state root."""
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    if _inside_root(p):
        _chmod_quietly(p, DIR_MODE)
        _chmod_quietly(rlm_home(), DIR_MODE)
    return p


def tighten(path: Any) -> None:
    """chmod 0600 a file RLM wrote.

    Only inside the state root, and never through a symlink: the link may point at
    a file RLM has no business re-permissioning.
    """
    if _is_link(path) or _is_shared_inode(path) or not _inside_root(path):
        return
    _chmod_quietly(path, FILE_MODE)


def create_private(path: Any, flags: int = os.O_WRONLY | os.O_CREAT | os.O_APPEND) -> None:
    """Pre-create `path` with mode 0600 if it does not exist yet.

    This is how a lake placed outside the state root (``RLM_LAKE_FILE``) stays
    private without RLM ever chmodding a path it did not create: the mode is set at
    creation time, and an existing file — or a symlink — is left exactly as it was.
    """
    p = str(path)
    # lexists, not exists: a dangling symlink must not be followed into a tree
    # RLM does not own (same guard kernel.py uses).
    if os.path.lexists(p):
        return
    try:
        fd = os.open(p, flags | os.O_CREAT, FILE_MODE)
    except OSError:
        return
    os.close(fd)


def tighten_snapshot(path: Any) -> None:
    """Tighten a snapshot the kernel process just wrote.

    kernel.py is standalone and never chmods (see its Private state note), so the
    adapter that asked for the snapshot tightens both artefacts: the pickle and
    the JSON manifest next to it.
    """
    p = Path(path)
    tighten(p)
    tighten(str(p) + ".json")


_swept = False


def ensure_private_state_root() -> None:
    """Create and tighten the shared directories under the state root.

    The first call in a process also sweeps what an older version left loose
    (0644 lake entries and snapshots): a user who upgrades must not have to
    reopen every project for their state to become private again.
    """
    global _swept
    root = rlm_home()
    for sub in ("", "lake", "state", "run"):
        d = root / sub if sub else root
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        # A `lake` or `state` entry that is a symlink belongs to whoever created
        # the link: chmodding it would reach through into their tree.
        if not _is_link(d):
            _chmod_quietly(d, DIR_MODE)
    if _swept:
        return
    _swept = True
    for sub in ("lake", "state"):
        d = root / sub
        if _is_link(d) or not d.is_dir():
            continue
        for p in d.rglob("*"):
            if _is_link(p):
                continue
            if not p.is_dir() and _is_shared_inode(p):
                continue  # a hardlink shares its inode with a name we do not own
            try:
                os.chmod(p, DIR_MODE if p.is_dir() else FILE_MODE)
            except OSError:
                pass


def project_key(project_dir: str) -> str:
    """Stable 16-char hash of a project directory (symlinks resolved)."""
    resolved = str(Path(project_dir).expanduser().resolve()).rstrip("/")
    return hashlib.sha256(resolved.encode()).hexdigest()[:16]


def lake_file_for(project_dir: str) -> Path:
    env = os.environ.get("RLM_LAKE_FILE")
    if env:
        return Path(env).expanduser()
    return rlm_home() / "lake" / f"{project_key(project_dir)}.jsonl"


def state_dir_for(project_dir: str) -> Path:
    return rlm_home() / "state" / project_key(project_dir)


def python_bin() -> str:
    env = os.environ.get("RLM_KERNEL_PYTHON")
    if env:
        return env
    for c in ("python3", "/usr/bin/python3", "/opt/homebrew/bin/python3"):
        try:
            if subprocess.run([c, "--version"], capture_output=True).returncode == 0:
                return c
        except Exception:
            continue
    return "python3"


def kernel_path() -> Path:
    """Find kernel.py: env override, next to this file, then known installs."""
    env = os.environ.get("RLM_KERNEL")
    if env:
        return Path(env).expanduser()
    here = Path(__file__).resolve().parent
    candidates = [
        here / "kernel.py",                                        # copied next to the client
        here.parent / "kernel" / "kernel.py",                       # repo layout
        Path.home() / ".hermes" / "plugins" / "rlm" / "kernel.py",
        Path.home() / ".config" / "opencode" / "rlm-kernel" / "kernel.py",
        Path.home() / ".pi" / "agent" / "rlm-kernel" / "kernel.py",
    ]
    for c in candidates:
        if c.exists():
            return c
    return candidates[0]


# ─── Kernel process ────────────────────────────────────────────────────────────

class Kernel:
    """Client for one kernel.py subprocess (JSON-lines protocol)."""

    def __init__(self, cwd: str):
        self.cwd = cwd
        # Private state before anything writes: the lake and the kernel snapshot
        # hold the user's namespace in clear text (see "Private state" above).
        ensure_private_state_root()
        make_private_dir(lake_file_for(cwd).parent)
        self.proc = subprocess.Popen(
            [python_bin(), str(kernel_path())],
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "RLM_LAKE_FILE": str(lake_file_for(cwd))},
        )
        self.stdout_accum: Dict[str, List[str]] = {}
        self.stderr_accum: Dict[str, List[str]] = {}
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.next_id = 0
        self.closed = False
        self.stderr_tail: List[str] = []
        self._lock = threading.Lock()
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self._handle_line(line.decode("utf-8", "replace"))

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self.stderr_tail.append(line.decode("utf-8", "replace"))
            if len(self.stderr_tail) > 20:
                self.stderr_tail.pop(0)

    def _handle_line(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            ev = json.loads(line)
        except Exception:
            return
        event_type = ev.get("event")
        rid = ev.get("id")
        if event_type in ("stdout", "stderr") and rid is not None:
            with self._lock:
                accum = self.stdout_accum if event_type == "stdout" else self.stderr_accum
                accum.setdefault(rid, []).append(ev.get("text", ""))
            return
        if event_type in ("result", "error", "names"):
            with self._lock:
                fut = self.pending.pop(rid, None)
            if fut:
                fut["value"] = ev
                fut["event"].set()

    def _request(self, req_type: str, payload: Optional[dict] = None,
                 timeout_ms: int = HARD_TIMEOUT_MS) -> dict:
        if self.closed:
            raise RuntimeError("kernel is not running")
        with self._lock:
            self.next_id += 1
            rid = f"k{self.next_id}"
            fut: Dict[str, Any] = {"event": threading.Event(), "value": None}
            self.pending[rid] = fut
        body = {"id": rid, "type": req_type, **(payload or {})}
        try:
            assert self.proc.stdin is not None
            self.proc.stdin.write((json.dumps(body) + "\n").encode())
            self.proc.stdin.flush()
        except Exception as exc:
            with self._lock:
                self.pending.pop(rid, None)
            raise RuntimeError(f"kernel write failed: {exc}")
        if not fut["event"].wait(timeout_ms / 1000):
            with self._lock:
                self.pending.pop(rid, None)
            raise RuntimeError(f"kernel request timed out after {timeout_ms}ms")
        return fut["value"]

    def execute(self, code: str, timeout: int = DEFAULT_TIMEOUT) -> dict:
        ev = self._request("execute", {"code": code, "timeout": timeout})
        rid = str(ev.get("id") or "")
        with self._lock:
            stdout_text = "".join(self.stdout_accum.pop(rid, [])) if rid else ""
            stderr_text = "".join(self.stderr_accum.pop(rid, [])) if rid else ""
        return {
            "ok": ev.get("event") == "result" and ev.get("ok") is not False,
            "result": ev if ev.get("event") == "result" else None,
            "error": ev if ev.get("event") == "error" else None,
            "stdout": stdout_text,
            "stderr": stderr_text,
        }

    def list_names(self) -> List[dict]:
        return self._request("list_names").get("names", [])

    def snapshot(self, file: str) -> dict:
        return self._request("snapshot", {"path": file})

    def restore(self, file: str) -> dict:
        return self._request("restore", {"path": file})

    def shutdown(self) -> None:
        if self.closed:
            return
        try:
            assert self.proc.stdin is not None
            self.proc.stdin.write(
                (json.dumps({"id": f"k{self.next_id + 1}", "type": "shutdown"}) + "\n").encode()
            )
            self.proc.stdin.flush()
        except Exception:
            pass
        try:
            self.proc.kill()
        except Exception:
            pass
        self.closed = True

    def stderr_tail_text(self) -> str:
        return "".join(self.stderr_tail)[-2000:]


# ─── The shared kernel broker ─────────────────────────────────────────────────
# `adapters/cli/rlm.py` owns one broker daemon per project: it holds the kernel
# process and answers one JSON request per connection over
# ~/.rlm/run/<project-hash>.sock. Every adapter that needs a namespace which
# outlives it talks to that daemon instead of spawning a kernel of its own.
#
# Why: an MCP server is a child of the editor and editors recycle it (Claude Code
# does it routinely, see NRA-5680 CA-6/CA-12). A kernel owned by the server dies
# with it and the session's variables go too. The broker is started on first use,
# outlives every client and stops itself when idle.

BROKER_START_TIMEOUT = 8.0
BROKER_READ_TIMEOUT = 180.0


def run_dir() -> Path:
    # make_private_dir() tightens `run` to 0700 — but only when it really is
    # inside the state root: a `run` that is a symlink belongs to whoever linked
    # it, and chmodding it would reach into their tree.
    return make_private_dir(rlm_home() / "run")


def socket_path(project: str) -> Path:
    return run_dir() / f"{project_key(project)}.sock"


def log_path(project: str) -> Path:
    return run_dir() / f"{project_key(project)}.log"


def _broker_connect(project: str, timeout: float) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(str(socket_path(project)))
    return sock


def broker_alive(project: str, wait: float) -> bool:
    """True when a broker answers within `wait` seconds (stale socket files do not)."""
    deadline = time.time() + wait
    while True:
        try:
            _broker_connect(project, 0.5).close()
            return True
        except OSError:
            if time.time() >= deadline:
                return False
            time.sleep(0.05)


def unlink_socket_if_ours(path: str, srv: socket.socket) -> None:
    """Remove the socket only when it is still the one this process bound."""
    try:
        if os.stat(path).st_ino == os.fstat(srv.fileno()).st_ino:
            os.unlink(path)
    except OSError:
        pass


def ensure_broker(project: str, spawn: Callable[[str], List[str]]) -> None:
    """Start the project's broker unless one is already answering.

    Serialized with a lock, and the probe inside the lock retries for a moment on
    purpose: a connection can be refused for a few milliseconds while a broker
    another process just spawned finishes binding, and spawning on that first
    refusal is exactly how two kernels end up writing the same snapshot.
    """
    import fcntl

    lock_file = socket_path(project).with_suffix(".lock")
    make_private_dir(lock_file.parent)
    with open(lock_file, "w") as fh:
        tighten(lock_file)
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            if broker_alive(project, 1.5):
                return  # another process started it while we waited
            log_path(project).touch()
            tighten(log_path(project))  # the broker's stderr: it can name paths
            with open(log_path(project), "ab") as log:  # the child keeps its own fd
                subprocess.Popen(
                    spawn(project),
                    cwd=project,
                    stdin=subprocess.DEVNULL,
                    stdout=log, stderr=log,
                    start_new_session=True,
                    env=dict(os.environ),
                )
            if not broker_alive(project, BROKER_START_TIMEOUT):
                raise RuntimeError(f"kernel broker did not start; see {log_path(project)}")
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def broker_request(project: str, payload: dict, autostart: bool = True,
                   read_timeout: float = BROKER_READ_TIMEOUT,
                   spawn: Optional[Callable[[str], List[str]]] = None) -> dict:
    """One request to the project's broker, starting it when nothing answers."""
    try:
        conn = _broker_connect(project, BROKER_START_TIMEOUT)
    except OSError:
        if not autostart or spawn is None:
            raise RuntimeError("RLM kernel is not running for this project")
        ensure_broker(project, spawn)
        conn = _broker_connect(project, BROKER_START_TIMEOUT)
    with conn:
        conn.settimeout(read_timeout)
        conn.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
    line = buf.split(b"\n", 1)[0]
    if not line:
        raise RuntimeError("kernel broker closed the connection")
    return json.loads(line.decode("utf-8"))


class BrokerKernel:
    """The shared broker seen through the `Kernel` interface.

    The four calls an adapter already makes — `execute`, `list_names`,
    `snapshot`, `restore` — answered by the daemon that owns the kernel rather
    than by a process of our own, so the namespace survives the client.

    `shutdown()` is deliberately a no-op: the broker is shared with every other
    adapter and with the next editor session, and stopping it here would recreate
    exactly the state loss this class exists to prevent. It stops on its own when
    idle, or with `rlm stop`.
    """

    def __init__(self, project: str, spawn: Optional[Callable[[str], List[str]]] = None):
        self.project = project
        self.spawn = spawn
        self.closed = False

    def _ask(self, payload: dict) -> dict:
        res = broker_request(self.project, payload, spawn=self.spawn)
        error = res.get("error")
        # A transport-level failure answers with a message; a cell that raised
        # answers with the kernel's own error object and is a normal result.
        if isinstance(error, str):
            raise RuntimeError(error)
        return res

    def execute(self, code: str, timeout: int = DEFAULT_TIMEOUT) -> dict:
        res = self._ask({"op": "exec", "code": code, "timeout": timeout, "snapshot": True})
        error = res.get("error") if not res.get("ok") else None
        return {
            "ok": bool(res.get("ok")),
            "result": None if error else {"event": "result", "repr": res.get("repr")},
            "error": None if not error else {
                "event": "error",
                "ename": error.get("name"),
                "evalue": error.get("value"),
                "traceback": [error.get("traceback") or ""],
            },
            "stdout": res.get("stdout") or "",
            "stderr": res.get("stderr") or "",
        }

    def list_names(self) -> List[dict]:
        return self._ask({"op": "names"}).get("names") or []

    def snapshot(self, file: str) -> dict:
        res = self._ask({"op": "snapshot"})
        return {
            "event": "error" if not res.get("ok") else "snapshot",
            "names": [],
            "count": int(res.get("names") or 0),
            "evalue": res.get("error"),
        }

    def restore(self, file: str) -> dict:
        res = self._ask({"op": "restore", "path": file})
        variables = res.get("variables") or []
        return {
            "event": "error" if not res.get("ok") else "restore",
            "names": [{"name": v, "type": "", "repr": ""} for v in variables],
            "count": len(variables),
            "evalue": res.get("error"),
        }

    def shutdown(self) -> None:
        """Leave the broker running: it is not ours to stop."""
        self.closed = True


# ─── Context lake ─────────────────────────────────────────────────────────────

class ContextLake:
    """Per-project JSONL context lake (append-only writes, atomic forgets)."""

    def __init__(self, project_dir: str):
        ensure_private_state_root()  # also sweeps state an older version left loose
        self.file = lake_file_for(project_dir)
        self.entries: Dict[str, dict] = {}
        self.last_mtime = 0.0

    def _ensure_loaded(self) -> None:
        try:
            mtime = self.file.stat().st_mtime if self.file.exists() else 0.0
        except Exception:
            mtime = 0.0
        if self.last_mtime and mtime <= self.last_mtime:
            return
        self.last_mtime = mtime
        self.entries.clear()
        if not self.file.exists():
            return
        for line in self.file.read_text(errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                e = json.loads(line)
                if e.get("key"):
                    self.entries[e["key"]] = e
            except Exception:
                continue

    def _append(self, entry: dict) -> None:
        make_private_dir(self.file.parent)
        create_private(self.file)  # a lake RLM creates is 0600 from the first byte
        with open(self.file, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        tighten(self.file)

    def _rewrite(self, removed: Optional[List[str]] = None) -> None:
        """Merge with what is on disk, then drop the keys removed locally."""
        make_private_dir(self.file.parent)
        merged: Dict[str, dict] = {}
        if self.file.exists():
            for line in self.file.read_text(errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    e = json.loads(line)
                    if e.get("key"):
                        merged[e["key"]] = e
                except Exception:
                    continue
        for k, e in self.entries.items():
            merged[k] = e
        for k in removed or []:
            merged.pop(k, None)
        payload = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in merged.values())
        tmp = self.file.with_suffix(".tmp")
        # The temp copy holds the whole lake, so it must not be born world-readable
        # either — and outside the state root this creation-time mode is the only
        # lever RLM has (see the Private state rule above).
        create_private(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        tmp.write_text(payload, encoding="utf-8")
        tighten(tmp)  # the temp copy holds the whole lake too
        if self.file.is_symlink() or not _inside_root(self.file):
            # A rename would install the temp file's mode over a path RLM did not
            # create, and would replace a symlink with a regular file. Writing in
            # place follows the link and keeps the mode it already had — the same
            # contract `_append` keeps by opening with "a".
            try:
                with open(self.file, "w", encoding="utf-8") as f:
                    f.write(payload)
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass
        else:
            tmp.replace(self.file)  # atomic, and inside the root the file is ours
        self.last_mtime = 0.0

    def store(self, key: str, content: str, tags: Optional[List[str]] = None,
              source: str = "model") -> dict:
        self._ensure_loaded()
        now = int(time.time() * 1000)
        entry = {
            "key": key,
            "content": content,
            "tags": tags or [],
            "source": source,
            "created": self.entries.get(key, {}).get("created", now),
            "updated": now,
        }
        self.entries[key] = entry
        self._append(entry)
        return entry

    def get(self, key: str) -> Optional[dict]:
        self._ensure_loaded()
        return self.entries.get(key)

    def search(self, pattern: str, max_results: int = 10) -> List[dict]:
        self._ensure_loaded()
        try:
            re_ = re.compile(pattern, re.IGNORECASE)
        except Exception:
            re_ = re.compile(re.escape(pattern), re.IGNORECASE)
        out: List[dict] = []
        for e in self.entries.values():
            if (re_.search(e.get("content", "")) or re_.search(e.get("key", ""))
                    or any(re_.search(t) for t in e.get("tags", []))):
                out.append(e)
                if len(out) >= max_results:
                    break
        return out

    def find(self, text: str, max_results: int = 10) -> List[dict]:
        self._ensure_loaded()
        needle = text.lower()
        out: List[dict] = []
        for e in self.entries.values():
            if needle in e.get("content", "").lower() or needle in e.get("key", "").lower():
                out.append(e)
                if len(out) >= max_results:
                    break
        return out

    def forget(self, pattern: str) -> int:
        self._ensure_loaded()
        try:
            re_ = re.compile(pattern, re.IGNORECASE)
        except Exception:
            re_ = re.compile(re.escape(pattern), re.IGNORECASE)
        removed = 0
        removed_keys: List[str] = []
        for k in list(self.entries.keys()):
            e = self.entries[k]
            if re_.search(e.get("key", "")) or re_.search(e.get("content", "")):
                del self.entries[k]
                removed_keys.append(k)
                removed += 1
        if removed:
            self._rewrite(removed_keys)
        return removed

    def stats(self) -> dict:
        self._ensure_loaded()
        chars = sum(len(e.get("content", "")) for e in self.entries.values())
        return {"entries": len(self.entries), "chars": chars, "keys": list(self.entries.keys())}


def snippet(entry: dict, needle: str, width: int = 160) -> str:
    content = entry.get("content", "")
    idx = content.lower().find(needle.lower())
    if idx < 0:
        return content[:width]
    start = max(0, idx - width // 2)
    return ("…" if start > 0 else "") + content[start:start + width] + "…"
