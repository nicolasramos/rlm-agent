#!/usr/bin/env node
/**
 * Installer tests for the MCP-based editors (NRA-5680, UX blocker).
 *
 * The contract under test: the installer may only tell the user that an editor
 * is activated when the editor was actually told about the server. Claude Code
 * reads its MCP servers from the user config written by `claude mcp add`; a
 * copy of files under ~/.claude/rlm/ activates nothing on its own. So when the
 * registration does not happen — or cannot be confirmed — the output must say
 * so instead of printing the usual "Restart … to activate".
 *
 * The editor CLIs are replaced by a stub on PATH, so these run in CI without
 * Claude Code or Codex installed.
 *
 *     node tests/test_installer.mjs
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync, chmodSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const INSTALL = join(ROOT, "install.js");

const results = [];
function test(name, fn) {
  try {
    fn();
    results.push([true, name, ""]);
    console.log(`PASS ${name}`);
  } catch (e) {
    results.push([false, name, e.message]);
    console.log(`FAIL ${name}\n     ${e.message.split("\n")[0]}`);
  }
}

/** A stub editor CLI: records `mcp add`, replays a canned `mcp list`. */
function stubCli(bin, dir, env) {
  const path = join(dir, bin);
  writeFileSync(path, [
    "#!/bin/sh",
    `log="${env.logFile}"`,
    `listFile="${env.listFile}"`,
    'if [ "$1" = "mcp" ] && [ "$2" = "add" ]; then',
    '  printf "%s\\n" "$*" >> "$log"',
    '  exit "${RLM_TEST_ADD_RC:-0}"',
    "fi",
    'if [ "$1" = "mcp" ] && [ "$2" = "list" ]; then',
    '  [ -f "$listFile" ] && cat "$listFile"',
    "  exit 0",
    "fi",
    "exit 0",
    "",
  ].join("\n"));
  chmodSync(path, 0o755);
  return path;
}

function run(args, { env = {}, path } = {}) {
  return spawnSync(process.execPath, [INSTALL, ...args], {
    encoding: "utf-8",
    env: { ...process.env, ...env, ...(path ? { PATH: path } : {}) },
    timeout: 60000,
  });
}

function listing(...names) {
  return names.map((n) => `${n}: python3 /somewhere/server.py - - Healthy`).join("\n") + "\n";
}

function treeFiles(dir) {
  const out = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const p = join(dir, entry.name);
    if (entry.isDirectory()) out.push(...treeFiles(p).map((f) => `${entry.name}/${f}`));
    else out.push(entry.name);
  }
  return out.sort();
}

// ─── Claude Code ─────────────────────────────────────────────────────────────

test("claude: a confirmed registration reports success and the restart hint", () => {
  const tmp = mkdtempSync(join(tmpdir(), "rlm-install-"));
  try {
    const dir = join(tmp, "claude");
    mkdirSync(dir, { recursive: true });
    const bin = join(tmp, "bin");
    mkdirSync(bin, { recursive: true });
    const logFile = join(tmp, "calls.log");
    const listFile = join(tmp, "list.txt");
    writeFileSync(listFile, listing("rlm"));
    stubCli("claude", bin, { logFile, listFile });

    const r = run(["--editor", "claude", "--dir", dir], {
      env: { RLM_TEST_FAKE: "1", HOME: tmp },
      path: `${bin}:${process.env.PATH}`,
    });
    assert.equal(r.status, 0, `installer exited ${r.status}: ${r.stderr}`);
    assert.match(r.stdout, /registered with claude/, "no confirmation of registration");
    // The stub already lists rlm, so the installer must not call `mcp add`.
    assert.equal(existsSync(logFile), false, "re-ran `mcp add` although the server was listed");
    assert.match(r.stdout, /Restart Claude Code/, "no restart hint after a good install");
    assert.doesNotMatch(r.stdout, /✗/, "reported a failure that did not happen");
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test("claude: no claude on PATH says the tools will not appear, and drops the restart promise", () => {
  const tmp = mkdtempSync(join(tmpdir(), "rlm-install-"));
  try {
    const dir = join(tmp, "claude");
    mkdirSync(dir, { recursive: true });

    const r = run(["--editor", "claude", "--dir", dir], {
      env: { HOME: tmp },
      // An empty bin dir plus the system dirs: `sh` and python3 resolve, but
      // neither a real nor a stubbed `claude` is reachable.
      path: `${join(tmp, "empty-bin")}:/usr/bin:/bin`,
    });
    assert.equal(r.status, 0, `installer exited ${r.status}: ${r.stderr}`);
    assert.match(r.stdout, /✗|not registered|NOT active/, "no explicit failure for the user");
    assert.doesNotMatch(
      r.stdout,
      /Restart Claude Code/,
      "promised activation although Claude Code was never told about the server",
    );
    // The manual command is the only way out, so it has to be printed.
    assert.match(r.stdout + r.stderr, /claude mcp add/, "no manual registration command");
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test("claude: add exits 0 but the server is not listed warns instead of claiming success", () => {
  const tmp = mkdtempSync(join(tmpdir(), "rlm-install-"));
  try {
    const dir = join(tmp, "claude");
    mkdirSync(dir, { recursive: true });
    const bin = join(tmp, "bin");
    mkdirSync(bin, { recursive: true });
    const logFile = join(tmp, "calls.log");
    const listFile = join(tmp, "list.txt");
    writeFileSync(listFile, "sentry: https://sentry.io - - Healthy\n");  // rlm absent
    stubCli("claude", bin, { logFile, listFile });

    const r = run(["--editor", "claude", "--dir", dir], {
      env: { HOME: tmp },
      path: `${bin}:${process.env.PATH}`,
    });
    assert.equal(r.status, 0, `installer exited ${r.status}: ${r.stderr}`);
    assert.equal(readFileSync(logFile, "utf-8").trim().split("\n").length, 1,
      "the stub was never asked to add the server");
    assert.match(r.stdout, /⚠|could not confirm|not confirmed/, "no warning for an unconfirmed registration");
    assert.doesNotMatch(r.stdout, /✓ registered with claude/, "claimed success without confirmation");
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test("claude: installing twice leaves the same files and registers once", () => {
  const tmp = mkdtempSync(join(tmpdir(), "rlm-install-"));
  try {
    const dir = join(tmp, "claude");
    mkdirSync(dir, { recursive: true });
    const bin = join(tmp, "bin");
    mkdirSync(bin, { recursive: true });
    const logFile = join(tmp, "calls.log");
    const listFile = join(tmp, "list.txt");
    writeFileSync(listFile, listing("rlm"));
    stubCli("claude", bin, { logFile, listFile });
    const env = { HOME: tmp, PATH: `${bin}:${process.env.PATH}` };

    const first = run(["--editor", "claude", "--dir", dir], { env });
    assert.equal(first.status, 0, first.stderr);
    const afterFirst = treeFiles(dir);

    const second = run(["--editor", "claude", "--dir", dir], { env });
    assert.equal(second.status, 0, second.stderr);
    assert.deepEqual(treeFiles(dir), afterFirst, "a second install changed the file set");
    assert.equal(existsSync(logFile), false, "`mcp add` ran again although rlm was already listed");

    // settings.json hooks must not be duplicated by the second run.
    const settings = JSON.parse(readFileSync(join(dir, "settings.json"), "utf-8"));
    for (const event of ["SessionStart", "PreCompact", "PostToolUse"]) {
      const flat = JSON.stringify(settings.hooks[event] || []);
      assert.equal(flat.split("claude_hook.py").length - 1, 1,
        `${event} hook registered more than once`);
    }
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test("claude: the watch guard is wired to PostToolUse, not only to the session hooks", () => {
  const tmp = mkdtempSync(join(tmpdir(), "rlm-install-"));
  try {
    const dir = join(tmp, "claude");
    mkdirSync(dir, { recursive: true });
    const bin = join(tmp, "bin");
    mkdirSync(bin, { recursive: true });
    const listFile = join(tmp, "list.txt");
    writeFileSync(listFile, listing("rlm"));
    stubCli("claude", bin, { logFile: join(tmp, "calls.log"), listFile });

    const r = run(["--editor", "claude", "--dir", dir], {
      env: { RLM_TEST_FAKE: "1", HOME: tmp },
      path: `${bin}:${process.env.PATH}`,
    });
    assert.equal(r.status, 0, `installer exited ${r.status}: ${r.stderr}`);
    const settings = JSON.parse(readFileSync(join(dir, "settings.json"), "utf-8"));
    const post = settings.hooks.PostToolUse || [];
    assert.equal(post.length, 1, "PostToolUse is not registered — the guard never runs");
    assert.match(JSON.stringify(post), /claude_hook\.py/, "PostToolUse does not run the rlm hook");
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

// ─── Codex ───────────────────────────────────────────────────────────────────

/** Count `[mcp_servers.rlm]` table headers — two of them is invalid TOML. */
function rlmTomlTables(text) {
  return (text.match(/^[ \t]*\[[ \t]*mcp_servers[ \t]*\.[ \t]*rlm[ \t]*\][ \t]*$/gm) || []).length;
}

const NO_CODEX = (tmp) => ({ env: { HOME: tmp, CODEX_HOME: "" }, path: `${join(tmp, "empty-bin")}:/usr/bin:/bin` });

test("codex: without the codex CLI it falls back to config.toml and says so", () => {
  const tmp = mkdtempSync(join(tmpdir(), "rlm-install-"));
  try {
    mkdirSync(join(tmp, "empty-bin"), { recursive: true });
    // No `--dir`: the default (~/.codex) is the config Codex actually reads, so
    // the fallback is a real registration. Installing twice must stay at one table.
    const opts = NO_CODEX(tmp);
    for (let i = 0; i < 2; i++) {
      const r = run(["--editor", "codex"], opts);
      assert.equal(r.status, 0, `installer exited ${r.status}: ${r.stderr}`);
      const toml = readFileSync(join(tmp, ".codex", "config.toml"), "utf-8");
      assert.equal(rlmTomlTables(toml), 1, `run ${i + 1}: ${rlmTomlTables(toml)} [mcp_servers.rlm] tables`);
      assert.match(toml, /command = /, "the fallback table has no command");
      assert.match(r.stdout, /config\.toml/, "the config.toml write was not reported");
      assert.doesNotMatch(r.stdout, /✗/, "the config.toml fallback is a real registration, not a failure");
    }
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test("codex: a config.toml that already declares rlm is left alone, not duplicated", () => {
  const tmp = mkdtempSync(join(tmpdir(), "rlm-install-"));
  try {
    mkdirSync(join(tmp, "empty-bin"), { recursive: true });
    mkdirSync(join(tmp, ".codex"), { recursive: true });
    // Registered by hand (or by a previous `codex mcp add`), outside our markers.
    const file = join(tmp, ".codex", "config.toml");
    writeFileSync(file, 'model = "gpt-5-codex"\n\n[mcp_servers.rlm]\ncommand = "/usr/bin/python3"\nargs = ["/old/server.py"]\n');

    const r = run(["--editor", "codex"], NO_CODEX(tmp));
    const toml = readFileSync(file, "utf-8");
    assert.equal(rlmTomlTables(toml), 1, `duplicate [mcp_servers.rlm]: Codex would refuse to start\n${toml}`);
    assert.match(toml, /gpt-5-codex/, "the user's own config was dropped");
    assert.match(toml, /\/old\/server\.py/, "the existing registration was rewritten");
    assert.doesNotMatch(r.stdout, /✓ \[mcp_servers\.rlm\] written/, "claimed a write that must not happen");
    assert.match(r.stdout, /⚠|already/, "the untouched table was not reported");
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test("codex: a --dir Codex never reads is reported as NOT active, with no decoy config", () => {
  const tmp = mkdtempSync(join(tmpdir(), "rlm-install-"));
  try {
    mkdirSync(join(tmp, "empty-bin"), { recursive: true });
    const elsewhere = join(tmp, "not-codex-home");
    mkdirSync(elsewhere, { recursive: true });

    const r = run(["--editor", "codex", "--dir", elsewhere], NO_CODEX(tmp));
    const out = r.stdout + r.stderr;
    assert.match(out, /✗|NOT active/, `a decoy config.toml was reported as activation:\n${out}`);
    assert.doesNotMatch(out, /Restart Codex/, "promised activation for a directory Codex does not read");
    assert.equal(existsSync(join(elsewhere, "config.toml")), false, "wrote a config.toml Codex never opens");
    assert.match(out, /\.codex\/config\.toml/, "the hint does not say where Codex really reads");
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test("codex: a foreign table next to our own managed block is reported, not blessed", () => {
  const tmp = mkdtempSync(join(tmpdir(), "rlm-install-"));
  try {
    mkdirSync(join(tmp, "empty-bin"), { recursive: true });
    mkdirSync(join(tmp, ".codex"), { recursive: true });
    // The exact state an older installer could leave behind: a table written by
    // hand plus the managed block. Two tables is invalid TOML and Codex will not
    // start, so replacing our block and printing "✓ written" would be a lie.
    const file = join(tmp, ".codex", "config.toml");
    const before = [
      'model = "gpt-5-codex"',
      "",
      "[mcp_servers.rlm]",
      'command = "/usr/bin/python3"',
      'args = ["/old/server.py"]',
      "",
      "# rlm-agent:start — managed by rlm-agent; this block is replaced on reinstall",
      "[mcp_servers.rlm]",
      'command = "/usr/bin/python3"',
      'args = ["/new/server.py"]',
      "# rlm-agent:end",
      "",
    ].join("\n");
    writeFileSync(file, before);

    const r = run(["--editor", "codex"], NO_CODEX(tmp));
    const out = r.stdout + r.stderr;
    assert.doesNotMatch(out, /✓ \[mcp_servers\.rlm\] written/, `blessed a config it left duplicated:\n${out}`);
    assert.doesNotMatch(out, /Restart Codex/, "promised activation on a config Codex refuses to load");
    assert.match(out, /✗|NOT active/, `the duplicate table was not reported:\n${out}`);
    assert.equal(readFileSync(file, "utf-8"), before, "the invalid config was modified instead of reported");
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test("an option without its value is a usage error, not a Node stack trace", () => {
  const tmp = mkdtempSync(join(tmpdir(), "rlm-install-"));
  try {
    const cases = [
      { argv: ["--editor", "codex", "--dir"], flag: "--dir" },
      { argv: ["--editor", "codex", "--project"], flag: "--project" },
      { argv: ["--editor"], flag: "--editor" },
    ];
    for (const { argv, flag } of cases) {
      const r = run(argv, { env: { HOME: tmp } });
      const out = r.stdout + r.stderr;
      assert.notEqual(r.status, 0, `\`${flag}\` with no value must not exit 0`);
      assert.doesNotMatch(out, /TypeError|node:internal|at main/, `leaked a stack trace for ${flag}:\n${out}`);
      assert.match(out, new RegExp(`${flag} needs a value`), `the missing value was not named for ${flag}`);
      if (flag === "--editor") {
        // --editor takes an editor name, not a path: the example must fit it.
        assert.doesNotMatch(out, /<path>/, `the --editor example asks for a path:\n${out}`);
      } else {
        assert.match(out, /<path>/, `the ${flag} example does not mention a path`);
      }
    }
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

// ─── Shared contract ─────────────────────────────────────────────────────────

test("an unknown editor exits non-zero and lists claude and codex", () => {
  const tmp = mkdtempSync(join(tmpdir(), "rlm-install-"));
  try {
    const r = run(["--editor", "cursor", "--dir", tmp], { env: { HOME: tmp } });
    assert.notEqual(r.status, 0, "an unknown editor must not exit 0");
    const out = r.stdout + r.stderr;
    for (const key of ["claude", "codex"]) {
      assert.match(out, new RegExp(`\\b${key}\\b`), `"${key}" missing from the valid editor list`);
    }
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

const failed = results.filter(([ok]) => !ok);
console.log(`\nResults: ${results.length - failed.length} passed, ${failed.length} failed out of ${results.length}`);
process.exit(failed.length === 0 ? 0 : 1);