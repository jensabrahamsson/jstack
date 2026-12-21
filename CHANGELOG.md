# Changelog

## 2.1.0 - 2026-12-21

### Changed
- The project is renamed from J-stack to Makeitso, because the old name and its `jstack` command collide with the JDK's `jstack` tool. Docs, skills, templates, Cockpit and the site use the new name; the site moves to makeitso.se.
- The command is now `delivery-graph/makeitso` (`makeitso --version` prints `makeitso 2.1.0`). `delivery-graph/jstack` stays as an alias with identical output; when stderr is a terminal it prints a one-line note to stderr. The alias will be removed in 3.0.
- The safety hook prefixes its messages with `makeitso guard:`; its rules are unchanged. The MCP server reports itself as `makeitso`, and `version --json` names the project `makeitso`.
- Machine identifiers keep their `jstack` names, so plans, policies, locks and heartbeats from 2.0.0 keep working: `JSTACK_*` environment variables, the `jstack-graph` plan block, `.jstack/quality.json`, `.jstack/quality.proposed.json` and `~/.jstack/allow-once`, `~/.local/share/jstack/`, `*.jstack.lock` files, `com.jstack.heartbeat.*` labels, the `jstack_*` MCP tool names and the Python module names.
- Machine-readable values that did change: the MCP `serverInfo.name` is `makeitso` (was `jstack`), `version --json` reports `"name": "makeitso"` (was `"jstack"`), and printed or proposed commands (dispatch, `quality next`) start with `makeitso`.
- Upgrading: an existing `~/jstack` clone and its skill symlinks keep working after `git pull`. Put `delivery-graph/makeitso` on `PATH` (or a symlink to it) next to any existing `jstack` one, because printed commands now say `makeitso`.

## 2.0.0 - 2026-12-20

First stable 2.0 release. It consolidates 2.0.0-rc1 to rc5 (entries below) and the review fixes made after rc5. The final test plan is [TESTING-2.0.0.md](TESTING-2.0.0.md).

### Added
- Everything from the release candidates: project-configurable quality checks and `jstack quality` (policy, preflight, gate, `next`, `advance`, readiness with `required_checks` and `bind_run`), candidate verification in a clean checkout (`run-verification --candidate-worktree`) with shared candidate evidence, the external-enforcer result contract, the Cockpit quality view and run timeline, and `jstack cockpit --open`, `--stop` and `--poll-seconds`.
- J-stack website (`site/`, Astro) and a 2.0.0 test plan. The site's release label is derived from the version string.
- Cockpit shows quota meters and lamps only for vendors that appear in the project's runs and return subscription quota data. Other used vendors show a Cost row; the Codex cost row names `openai-usage` as its source. A used `muse` or `agy` vendor whose quota collection failed is shown as quota unknown, never as API billing.

### Changed
- Cockpit no longer promises a future version ("in v1", "in v2") in user-facing text; a regression test enforces it.
- The quality gate fails closed on more inputs:
  - Revisions that look like command options are refused, and `--task` is refused in CI mode, which always evaluates the whole graph.
  - A CI review counts only when it cites a registered reviewer run that exited with code 0, declared the required skill and reviewed the same revision. One run backs one review.
  - One planning-scoped task constrains the whole combined diff, and readiness tasks must exist in the trusted base plan.
  - CI compares the work tree before and after rerunning commands, including untracked files, the content of modified files and initialised submodules. If any part of that state cannot be read, the gate blocks.
- Reruns of policy commands keep Python bytecode in a fresh directory per check, outside the repository. Python run with `-I`, `-E` or `env -i` gets the same protection through `-B -X pycache_prefix=...` in the executed command only; recorded commands and hashes are unchanged. A check that sets its own `-X pycache_prefix` is refused.
- `runs` refuses more secret-like paths: directories with `secret` or `secrets` as a separate name part, and file names that contain `password` or have `token` or `tokens` as a separate part (trailing digits allowed). Look-alikes such as a `secretary-notes` directory or `tokenizer.md` are accepted.
- `openai-usage` deduplicates cumulative records per file, round-trips records faithfully, escapes backslashes first, validates attribution entries and records dropped non-scalar entries as a coverage gap.

### Fixed
- **Guard fail-open closures.** The optional guard (`delegated-autonomy/hooks/guard.py`) now checks text that reaches an interpreter: heredocs, wrappers, stdin-as-code, literal pipes, Python stdin arguments, `xargs` replace options, subshell and function bodies, group and pipeline output, `<(...)` feeds, `echo` escapes (`\xHH`, octal, `\c`), normalised stdin paths, positional parameters (`"$@"`, `shift`), `cat <(...)`, output sent to `>(sh)`, and directory or variable changes made by a called function. A separately budgeted second pass tries single execution paths through conditional code and loops, including the bash and zsh readings of `local`, `declare -g`, `set --` and `$@`, and a coprocess as a subshell; it can only add a block for a concrete forbidden command. Known inputs that crashed the guard, and so let the command through, are fixed. Unresolvable feeds warn by default and block in strict mode.
- **Heartbeat rollback.** Installation rolls back on plan errors, `OSError`, any bootstrap or graph exception, and `KeyboardInterrupt`/`SystemExit` (re-raised unchanged). Codex config is isolated, a corrupt or invalid pid is rejected or tolerated explicitly, and the lock restore revalidates its claim. Reinstalling the same configuration checks that the job is loaded and loads it if it is not; a failing query refuses without changes. Without `fcntl` it fails closed.
- Cockpit, the scheduler and the MCP server tolerate malformed plan, run and request fields instead of crashing.

### Limits
- Agents are not launched automatically. The coordinator writes the briefs, launches agents, assigns repairs and runs the commands.
- The guard is an optional best-effort safety net that reads shell text, not a sandbox. Anything it cannot resolve is at most warned about unless strict mode is on, and an unexpected internal error allows the command with a warning.
- The guard reads conditional code and loops approximately. The second pass tries only some execution paths (loops run three rounds or none, one branch differs from the default at a time) within its own budget, so a command hidden behind a path it did not try is not noticed. When the budget runs out, only the main walk's answer counts.
- An allow-once line is matched once per source command. In rare constructs, such as one `sh -c "$x"` or `eval "$x"` inside a function called twice with different values, one line can allow both commands; a command after a line that was already used can still be blocked.
- The heartbeat sandbox is verified for `claude` only; it is best effort for `agy` and `codex`. A portable plan does not guarantee equivalent sandboxing across hosts.
- The external publisher owns signature verification, expiry and revocation of readiness reports; protect its report store independently.
- Reruns do not analyse Python started inside `sh -c "..."` or by an unknown wrapper, and changes inside an untracked nested Git repository are not detected. See `delivery-graph/reference/quality-policy.schema.md`.
- Detached Cockpit mode is POSIX-only.
- The website stays a noindex preview (`PREVIEW = true`); indexing it is a later step, not part of this release.

## 2.0.0-rc5 - 2026-12-19

Release candidate. Optional `readiness[].required_checks` binds readiness to mandatory strict candidate commands and the rules they must cover; CI requires exactly one result per selected mandatory command (missing, repeated, unknown or inconsistent results are rejected); optional `result.bind_run` passes a fresh `JSTACK_INVOCATION` that the report must echo, so replayed output from an earlier run is rejected. Also includes commit-object and checkout checks, duplicate JSON key rejection and consistent task readiness when required policy is missing. Details in `delivery-graph/reference/quality-policy.schema.md`.

## 2.0.0-rc4 - 2026-12-18

Release candidate. Quality guards after rc3: strict JSON command results (exact PASS verdict, no blockers, explicit required assessments), the latest task run counts for strict checks, exact-path tests-only scopes, CI reads committed policies directly, and a warning when no policy is configured (`--require-policy` blocks). Details in `delivery-graph/reference/quality-policy.schema.md`.

## 2.0.0-rc3 - 2026-12-18

Builds on the completed rc2 changes below. See [the rc3 test plan](TESTING-2.0.0-rc3.md).

### Added
- Optional readiness rules check an externally verified report, three human decisions, task coverage and current artifacts at a pinned Git revision.
- `quality next --wave --json` groups independent starts and distinct commands. Local `quality advance` unblocks eligible tasks and optionally runs bounded policy checks.
- Structured failure classes separate code, review, infrastructure, integration and readiness. Human review priority is advisory.
- Cockpit shows active agents, an animated run timeline, filterable schedule, risk signals and keyboard-accessible detail views. An offline fictional demo is included.

### Limits
- The external publisher owns signature verification, expiry and revocation. Protect its report store independently.
- Agent launch, repair assignment and integration diagnosis remain with the coordinator.

## 2.0.0-rc2 - 2026-12-18

Release candidate. Builds on 2.0.0-rc1; its test plan (`TESTING-2.0.0-rc1.md`) still applies.

### Added
- **`run-verification --candidate-worktree PATH`.** Runs a task's verification in an existing clean checkout of the combined integration candidate. HEAD must equal `candidate_sha`, the candidate must contain the task's recorded tip, the checkout must belong to the same repository (a separate clone is refused even when it shares objects), and with `--check-id` only candidate-stage checks run and the candidate's policy must match the repository's. A relative path resolves from the repository root. Every refusal leaves the plan unchanged; a command that fails after launch records failure evidence at the candidate revision. Evidence goes stale when `candidate_sha` moves.
- **Shared candidate evidence in the gate (`candidate_verifications`).** An optional graph-level list of candidate runs, each bound to a verification context key (candidate, check definition hash, argv, timeout, policy hash, sources, platform, runner, expected tasks with tips and reviewed SHAs, and a `covers` map from tasks to criteria). One passing run can satisfy a candidate-stage check and its criteria for every covered task; it is re-validated at read time and goes stale per task when that task's tip moves, and for all tasks when the candidate, policy, check, sources, platform or runner change. A failed shared run blocks every covered task and names the run. The CI gate ignores it. Record with `run-verification --candidate --check-id ID`. The machine lock spans execution and two plan snapshots. See [the rc2 test plan](TESTING-2.0.0-rc2.md).
- **`jstack quality next [--task T] [--json]`.** A read-only planner listing the next mandatory action per task with the exact command: run a check, register and run a reviewer, repair within the budget, escalate to the operator when the budget is spent, answer a blocking question (kept apart from code defects), verify the candidate, start, transition or wait. Independent tasks are listed as parallel. Exit 0 nothing required, 1 actions remain, 2 error.
- **Result contract for external enforcer tools.** A command check may carry a `result` block: an `exit_codes` map (pass, fail, missing, invalid), `format: "json"` assessments and `require` rule ids from the base policy. The check passes only when the exit code maps to pass and every required rule has exactly one passing assessment; missing, duplicate or contradictory assessments, malformed JSON and oversized output fail closed. The gate re-evaluates the stored output against the policy; CI treats weakening of `result` as policy weakening.
- **Cockpit quality view.** Per task: mandatory and advisory checks with state and reason, the reviewed revision and reviewer run, failed verification count, review rounds and repairs, and a "blocked because ... / next: ..." line; candidate state; live runs with profile, model and effort. Data comes from the gate's own functions. The `--all` overview shows a quality-blocker count. Without a policy nothing changes.

### Changed
- **Cockpit interface is English.**
- **Command evidence binds requirement and decision sources at its own revision**, not the repository HEAD. A requirements edit on the main line after a task-stage run no longer marks that evidence stale; a new revision carrying the edit does.

### Known issues (in addition to rc1)
- A free command recorded at a candidate (no `--check-id`) is attestation-level and can count toward acceptance coverage.
- A task that changes the quality policy needs the repository working tree updated before candidate verification with `--check-id`.
- A copy of jstack without `quality.py` rejects plans that contain `candidate_verifications` (fail closed).

## 2.0.0-rc1 - 2026-12-18

Release candidate. Test plan for reviewers: `TESTING-2.0.0-rc1.md` (includes known issues).

### Added
- **Project-configurable quality checks.** Opt-in `.jstack/quality.json` policy (v1 schema in `delivery-graph/reference/quality-policy.schema.md`, design trace in `delivery-graph/reference/quality-checks-design.md`): `jstack quality policy|preflight|answer|add-run-check|record-review|gate` plus `run-verification --check-id`. Preflight is a read-only resolved-plan preview (interactive only on a TTY; required questions block only dependent tasks, optional ones never stall CI). Mandatory evidence binds revision, policy hash/version, check or skill version, criteria and runner; declared/loaded/attempted reviews and attested records never satisfy mandatory checks, and stale evidence is rejected at integration, candidate and landing transitions. The CI gate exits 1 with `--json` blockers, detects policy weakening against `--base`, and can rerun deterministic commands. Projects without a policy behave exactly as before. Fictional Markdown formatter example with a deterministic fake reviewer under `delivery-graph/examples/md-table/`.
  - Hardening: diff listings include both sides of renames and unquoted non-ASCII paths; `run-verification --check-id` runs exactly the policy argv; `record-review` requires a finished reviewer run of the task with the required `name@version` skill and `--head` equal to the reviewed SHA, used for one review only, and gated transitions re-check it; `protected_paths` (tests, shadowable modules) need a covering passing review in CI, example commands run `python3 -I`; CI takes task authorization from the base plan, refuses a dirty work tree and, in the combined mode, a writable evidence dir; finding severities are a fixed list (`blocker`, `major`, `minor`, `advisory`, `info`); every answer path binds task and policy context; `add-run-check --propose-policy` writes `.jstack/quality.proposed.json`; builder briefs name sources with revision and hash. `run register --head SHA` records a reviewer run's reviewed commit, and declared skills may carry `@version`.
- **`jstack cockpit --open` and `--stop`: "Show Cockpit" in one action.** `--open` reuses a running cockpit only when its `/healthz` identity proves it serves the requested project (or the machine-wide overview with `--all --open`). Otherwise it starts a detached loopback server (port 7654 preferred, an OS-chosen port when it is taken), opens the browser after the server responds, prints the URL and exits. `--stop` signals only identity-proven pids recorded in the cockpit state file. Detached mode is POSIX-only. Foreground `cockpit` is unchanged without `--open`, and `--html` exports never open a server or poll.
- **`jstack cockpit --poll-seconds N`.** Browser refresh interval, validated (1 to 86400 s; default 120, 300 for occasional monitoring). It sets page cadence only and never forces the git (45 s) or quota (5 min) cache lifetimes. `--open` prints a note when a reused server polls at a different interval than the one requested.
- **`/healthz` identity.** `/healthz` now returns JSON (service, mode, pid, plan or registry, poll interval) instead of plain `ok`, so `--open` and `--stop` can verify a server.
- **Docs.** README gains a Cockpit section. The delivery-graph and delegated-autonomy skills document the real executable path, `--open`, `--all --open`, `--poll-seconds`, `--stop`, the read-only state files and the POSIX-only detached mode.

### Changed
- **Cockpit refresh: one interval.** `POLL_SECONDS` is now 120 s (was 10 s). The snapshot's `poll_seconds` drives both the Python side and the browser timer; the hard-coded `POLL_MS` is gone. The page pauses while hidden and, on return, fetches once if the data is stale or due. One request is in flight at a time, a manual refresh restarts the countdown, and after a failure the last good data stays visible with a stale banner and the time of the last successful update.
- **Repository.** `.handoff/` (builder reports) is git-ignored.

### Fixed
- **Cockpit page script.** The agents panel was missing a `+` in its string concatenation, a bug in the page script that has been there since 1.1.0.
- **CLI help.** `jstack session stop` and `jstack session status` had no help text; they now have one.

## 1.1.0 - 2026-12-18

### Fixed
- **`jstack init` is discoverable.** The delegated-autonomy skill description now triggers on setting up jstack in a repository, and section 2 opens with a "Start here" step (dry run, init, ignore `ops/`, fill the mandate, confirm), so an agent finds `init` without first loading the delivery-graph skill.
- **Heartbeat re-pin.** `heartbeat install` with the same configuration now compares the pinned `jstack_cli.py`/`heartbeat.py` with the current jstack and re-pins them in place when they differ ("pinned code updated"), instead of reporting "nothing changed" while ticks keep running old code.
- **Machine lock release by a live pid.** `jstack lock release --pid N` without `--pid-start` now probes the live pid's start time and releases when it matches the recorded holder, so a holder that let `acquire` probe its start (no `--pid-start` given) can release itself. A dead or reused pid still refuses, now with a hint (pass `--pid-start`, or let the next acquire reclaim a dead holder).
- **Plan without a graph.** The `no ```jstack-graph block found` error now points at `delegated-autonomy/templates/PLAN.md` and `jstack validate`, so `heartbeat install` on a plan without a graph says what to add.
- **Vendored copies.** The two plugin-boundary tests that read the jstack repo root (README, surface owners) skip in a vendored copy of the skills instead of failing.

### Added
- **`jstack init`.** One-step project setup: plan with an empty graph and the mandate block/object from `--until`/`--delivery-boundary`, log with a first line and requirements, all from the delegated-autonomy templates; never overwrites (an existing file is kept, an existing plan without a graph needs `--add-graph`), warns when plan or log is not git-ignored, optional `--heartbeat EVERY` install, `--dry-run`.
- **`jstack start --adopt`.** Records a branch that was built before its task was started (its head may be ahead of `--base`): refuses unless `--base` is an ancestor of the head and every file changed since `--base` lies within scope and artifacts; records `tip_sha`. Exclusive with `--create`. A plain `start` on such a branch now hints at `--adopt`.
- **`jstack dispatch --dry-run`.** Per ready task: the `start --create` command, whether `start` would accept it now, the compiled agent argv rooted in the new worktree, and the machine-lock lines; flags ready tasks with overlapping scopes (`serialize:`), and `--json` for tools. Starts nothing and writes nothing; without `--dry-run` it refuses.
- **`JSTACK_LOCK_DIR`.** Environment default for the machine-lock directory, so sandboxed builders that cannot write under `~/.local/share/jstack` can share one heavy-work lock with the coordinator. An explicit `--lock-dir`/home still wins.
- **Real shell parser in the guard (T24).**
  - `delegated-autonomy/hooks/guard.py` now tokenizes and parses the command as a shell tree (simple commands, assignments, redirections, subshells, brace groups, function definitions, pipelines, `if`/`while`/`for`/`case`/`[[` flattened) and walks it in source order instead of splitting on separators. Literal assignments resolve through the walk (`X=git; $X push` blocks, including via `export`/`declare` and chained `Y=$X`), and the walker recurses into command and process substitutions, subshell and function bodies, and literal `eval`/`sh -c` strings (exact, clustered `-ec`, or fused `-cSTRING`), so `echo $(git push)`, ``echo `git stash` ``, `(git push)`, `f() { rm -rf ~; }` and `cat <(cat ~/.ssh/id_rsa)` block. The rule set, escape hatch, heredoc pre-pass and fail-open-on-internal-error behaviour are unchanged, and every previous BLOCK/PASS case keeps its outcome.
  - A command word that cannot be resolved literally (unknown variable, substitution in command position, glob command word, non-literal or over-depth `eval`/`sh -c` string) is *unresolvable*: default mode prints one `warning: unresolvable command` line and allows; with `JSTACK_GUARD_STRICT=1` in the operator's shell env it blocks, as do parse errors. Default-mode parse errors fall back to the old segment splitting plus one warning line. The escape hatch (`JSTACK_ALLOW`, allow-once) covers unresolvable commands on raw or resolved segment text, but not parse errors. Round 2 review fixes: substitutions nested inside `${...}` and `$((...))` (including array subscripts) are recursed into; unquoted resolved values are word-split on the default IFS before rule checking (`"$X"` stays one token, and any `IFS` assignment in the command makes a resolved unquoted expansion unresolvable instead); one shared token/node/record budget covers every nested parse and walk, and input over 64 KiB is refused before heredoc stripping or the fallback scan; `$'...'` ANSI-C quoting is decoded and `$"..."` treated as a double-quoted word; `builtin`, `exec -a NAME` (also skipping `-c`/`-l`) and a literal shell here-string (`bash <<< '...'`) are recognised as execution surfaces; `eval` shares the caller's environment, and variables assigned by `for`, `read`, `mapfile`/`readarray` or inside a called function become unknown afterwards; `{`/`}` are operators only in reserved-word position and C-style `for ((...))` / arithmetic commands parse as data with substitutions recursed; a fused `-cSTRING` no longer mistakes the following `$0` word for code. Round 3: variable names assigned by a function body are cached per definition so repeated calls are cheap, resolved-value characters are charged to the shared budget (65536 total and per value) and word splitting is linear, so value blowups fail fast as parse errors; `IFS` is tracked during the walk instead of a text pre-scan (quoted `IFS=` is data, and `printf -v IFS` / `read -p '? ' IFS` now count); a literal here-string or heredoc piped upstream into a shell with no `-c` is parsed as code for that shell; and a `local` assignment inside a called function no longer invalidates the outer variable. Round 4: a name is subtracted as a function local only when every assignment in the body is `local`/`declare` without `-g`, so a plain assignment, `read`, `printf -v`, `for` or `export` of the same name keeps it unknown after a call; `IFS` changed between a function definition and its call makes the call unresolvable when the body has an unquoted expansion; `printf -v NAME` (also fused `-vNAME`) invalidates `NAME` like a `read` target; a piped here-string is lifted out of subshell and brace pipeline elements too, while a shell with a script-file argument does not read stdin as code; and each resolved word is charged once against the resolved-character budget. Round 5: `+...` shell options (with `+o`/`+O` values) and `--rcfile`/`--init-file` values no longer count as a script file, so a shell given only those still reads its here-string as code; `printf -v` is recognised only before the format string; a lifted subshell/brace here-string is unresolvable when the element carries more than one here-string or reassigns a variable the here-string uses; and `command printf -v` inside a function body invalidates its target like `builtin printf -v`. Round 6: one shared shell-option scanner parses short clusters letter by letter, so an `o` or `O` anywhere in a cluster consumes its value word, a `c` anywhere takes the next non-option word as code, and an `s` anywhere means stdin is code and no later word is a script file, so clustered-option and `-s` here-string forms block while a named script file still passes; collection steps over `-p` and `--` after `command` and `--` after `builtin`; and a pipeline element containing an `eval` makes its lifted here-string unresolvable. Round 7: `c` and `s` count in `+` clusters exactly as in `-` clusters, a code word after `--` is still the `-c` string, an empty word is a non-option word, a command word resolving to `eval` (or unresolvable) in a lifted pipeline element makes it unresolvable, and nested `command`/`builtin` wrappers are stripped when collecting assignments; a fused `-cSTRING` word is read conservatively, not exactly as Bash does it. Inputs are bounded (64 KiB, 4096 tokens, 2048 nodes, 4096 records, 65536 resolved characters, nesting depth 8) across the whole invocation, with no subprocesses, keeping the 0.25 s budget including interpreter start. Remaining limits: only literal values resolve (arithmetic values are not evaluated and a custom IFS is not split); sourced files and scripts on disk are not followed.
- **Operational edges: log rotation, lock fallback, systemd paths (T25).**
  - The heartbeat log (`heartbeat.log`) is capped at 1 MiB (`HEARTBEAT_LOG_MAX_BYTES` in `heartbeat.py`) with at most 3 rotated generations (`.1` newest, `HEARTBEAT_LOG_GENERATIONS`). Size check, rotation and append happen together under the run mutex; a single line larger than the cap is still recorded once and rotated away by the next append. Round 2: the log never follows a symlink (`lstat` before the size check and before the append, `O_NOFOLLOW` on open, non-regular files refused, rotated names discarded rather than followed); a failed rotation rename reports on stderr and keeps the line instead of aborting the tick; rotated generations above the cap are pruned.
  - Where `fcntl` is unavailable (Windows), `plan_lock` in `jstack_cli.py` no longer falls back to no lock: it takes an `O_CREAT|O_EXCL` lockfile recording pid, process start time, a random token and `acquired_at`. A lock is recovered only when that identity proves the holder gone (dead pid with a provable timestamp, or a start-time mismatch showing pid reuse), by rename-to-grave compare-and-swap; release removes only the holder's own token, and the wait is bounded by `PLAN_LOCK_FALLBACK_TIMEOUT_SECONDS` (default 60s). Tests force the path via `JSTACK_FORCE_FALLBACK_LOCK=1` or the `_FORCE_FALLBACK_LOCK` seam. Round 2: the fallback lockfile has its own name (`<plan>.jstack.fallback.lock`), distinct from the flock sentinel so a leftover empty flock file cannot block it; stale recovery is serialized under an `O_EXCL` recovery mutex, re-verifies the judged identity right before the rename, and restores a wrongly moved lock with `os.link` (never a blind rename); the acquire write loops until complete and removes its own file on error; an empty or partial record is stale only after `PLAN_LOCK_FALLBACK_PARTIAL_STALE_SECONDS`; release is rename-then-verify so it cannot unlink a successor's lock; on Windows a killed holder is not recovered and the timeout text says so, naming the lock file and a manual removal step.
  - Systemd units for repo paths with spaces (or `%`, `$`, quotes or backslashes) still refuse with exactly the previous text; the unit is now rendered, and refused, before install writes anything, so a refusal leaves no config, pinned code, wrapper or unit behind. Generating quoted units was not claimed correct without following systemd.syntax precisely. The Windows part waits for a real Windows user and is not implemented. Round 2: a proven same-config (idempotent) reinstall keeps its original success order and is exempt from the pre-render refusal.
- **Vendor-neutral plugin core boundary (T20).**
  - `jstack --version`, `jstack version` and `jstack version --json` are the documented start/version surface every host plugin (T21-T23) calls the same way. `CORE_VERSION` in `jstack_cli.py` is the single source for the release version; `mcp_server.SERVER_VERSION` imports it, so CLI and MCP `serverInfo` cannot drift. The JSON capabilities output names every surface with its owner module and its own version (core version, graph/registry schema versions, MCP protocol) and marks vendor-specific entry points as adapters. It loads no plan and writes nothing.
  - The README now draws the boundary: the core is the CLI, the run and project registries, the message queue, the machine lock, the cockpit server and the MCP server, with no host installed needed; per-host plugins are thin packaging (skill texts, host hooks/commands, read-only MCP registration pointing at the core) whose manifest details T21-T23 fix against current host help text, not guessed here; and today's skill install straight from the repo keeps working unchanged. A surface table names every host surface with owner module, version, and core-or-adapter kind, pinned by a test against the machine-readable output.
  - `delivery-graph/tests/test_plugin_core_boundary.py` proves T20-AC1: with a temporary empty HOME and a PATH containing only git (no claude/codex/muse/agy binary), `validate`, `status`, `run list`, `msg list`, `cockpit --html` and an MCP read (initialize reports the core version; `jstack_validate` answers) all succeed, and no host directory (`.claude`, `.codex`, `.gemini`) is created. Adapter modules (`agents.py`, `agy_adapter.py`, `heartbeat.py`, the cockpit quota/agy instruments, `guard.py`, `openai_usage.py`) are documented as adapters in their module docstrings where that was not already explicit. No files moved, no new dependency, no lockfile.
- **Agy observed-context adapter (T16).**
  - `delivery-graph/agy_adapter.py` is a stdlib-only, read-only reader for agy's local SQLite conversation store (`mode=ro&immutable=1`, bounded file/blob/row counts and protobuf nesting, no network). For a run registered with vendor `agy` it extracts only the instruments the reverse-engineering report verifies — model, workspace/cwd, start/end times, conversation status derived from termination reason plus last step status, tool calls, files read/edited by file tools, skills loaded, and token usage — and reports everything else as unknown. Skills invoked were not found in agy storage, so they stay unknown; loaded skills are shown separately and never merged with invoked skills. Legacy `.pb` files stay unknown.
  - Conversation text can never reach the cockpit: the adapter whitelists protobuf fields by number and takes only Path/Cwd from tool arguments. A canary test plants a unique string in every non-whitelisted text field of a synthetic database and asserts its absence from the observation, the cockpit snapshot, its JSON and the rendered HTML. A schema/`user_version` mismatch, malformed blob or missing file fails closed to unknown and never raises into the page.
  - The cockpit caches each conversation by mtime/size signature in the existing tiered refresh (no re-parse per poll; manual refresh re-parses), escapes all values in the existing nonce-CSP page with no inline styles, and keeps declared context separate from agy observed context. The storage directory defaults to `~/.gemini` and is overridable via `JSTACK_AGY_DIR`; tests use synthetic fixtures in temp directories only.
- **Read-only MCP server over stdio (T19).**
  - `delivery-graph/mcp_server.py` is a hand-written, stdlib-only JSON-RPC 2.0 server (newline-delimited over stdio, no network transport) implementing `initialize`, `ping`, `tools/list` and `tools/call`, with notifications ignored. It is also reachable as `jstack mcp [--role R]` through a lazy dispatch in `jstack_cli.py`.
  - Only read tools exist, at every role: `jstack_validate`, `jstack_ready`, `jstack_status`, `jstack_check`, `jstack_run_list`, `jstack_run_show`, `jstack_project_list`, `jstack_msg_list` and `jstack_msg_show`. Each call runs the equivalent CLI argv through `jstack_cli.main` and returns its stdout as text content, so MCP and CLI output are byte-identical for the same input; a failing read returns the CLI text with `isError: true`. No write tool is registered at any role, so a write attempt is a structured unknown-tool error (`-32602`) that writes nothing.
  - The role is set only at server start (`--role`, never a tool argument); an unknown role falls back to the read role. The heartbeat never uses the server, the server holds no lock between calls, input lines are bounded at 1 MiB, and malformed JSON, oversized lines, unknown methods and invalid (including flag-smuggling) arguments return structured JSON-RPC errors without crashing. Results never include environment values.
  - Registration in an MCP client is documented in `delivery-graph/SKILL.md` only; nothing is installed or registered by jstack.
- **Scope artifacts and out-of-scope file check (T12).**
  - Optional per-task `artifacts` list names shared files (a lockfile, a generated schema) that count as scope overlap in the start guard, using the same prefix and glob rules as `scope`: two tasks listing the same artifact (or one task's artifact overlapping the other's scope or artifacts) cannot both be in flight, and `start` refuses before writing anything, including before `--create`. `validate` only warns about a shared artifact; malformed paths (absolute, `..`, empty, duplicates, non-list) are validate errors. Plans without the field behave exactly as before.
  - `jstack check` reports files changed from `base_sha` to `tip_sha` (or the branch head) outside `scope` plus `artifacts` before review, exiting 1 for tasks not yet integrated; a diff that cannot be read is reported as `unknown`, and already-integrated tasks only get a warning so their merged proof stays the gate.
  - Round 2 hardening: the diff uses `git diff -z` (with `core.quotePath=false`) split on NUL, so non-ASCII paths match their scope; T12 comparisons normalise paths with `posixpath.normpath` (`./x`, `a//b` and `a/./b` match the plain spelling) without rewriting stored strings, and artifacts that normalise to `.`, empty, or outside the repository are refused; each malformed artifact is reported once and shared-artifact warnings are deduplicated per task pair.
- **Candidate tree equality and squash landings (T11).**
  - `verified -> done` compares `candidate_sha^{tree}` with the landing commit's tree when the graph records a candidate: equal trees carry the candidate's verification to the landing, differing trees require passing verifications at the landing revision (which `run-verification` at that revision produces) and refuse with a message naming the candidate, the landing and the missing coverage. Only validated full commit SHAs reach `git rev-parse --verify`; an unprovable candidate or unreadable tree fails closed, and a plan with no candidate keeps the previous behavior.
  - A squash landing whose tree equals the tip tree is accepted after the branch is deleted; a deleted-branch squash with a differing tree fails closed. All previous landed-record guards stay: real commits, base containment, tip not the base, branch head equals tip while the branch exists, and case-insensitive SHAs (verification revisions now also match case-insensitively when both are full SHAs). Fast-forward and deleted-branch merge landings are unchanged.
  - Round 2 hardening: the candidate-tree fallback is removed from `is_merged`, so a deleted-branch landing counts only through tip-tree equality plus the existing guards. In the done gate the candidate tree is compared only when the candidate is tied to the task (it contains the recorded tip or reviewed SHA and builds on the recorded base); an untied candidate is refused. A tip whose tree equals the base tree is refused on the tree-equality path, refusal wording names the case that failed, and `_commit_tree` resolves `<sha>^{commit}` before `<sha>^{tree}`.
- **`run-verification`: CLI-run verifications behind the machine lock (T10).**
  - `jstack run-verification T --criteria AC1 [--timeout S] [--lock-timeout S] [--lock-dir D] [--env K=V ...] -- CMD ARG...` runs CMD itself (argv list, never a shell string) in the task's recorded worktree with the machine lock (T4) outermost and the plan lock inside it, held across the checks, the run, the revision capture and the plan write through `save_plan`. It writes the record itself (`kind: cli-run`, `attested: false`): `pass` only at exit code 0 (a nonzero or timed-out run records `fail` with its exit code or a timeout marker and exits 1), `revision` equal to the worktree `HEAD` at run time, `started_at`/`ended_at`, `output_sha256` and byte count of the full combined output, and a 1024-character `output_tail`. `validate` refuses a cli-run `pass` whose `exit_code` is not 0.
  - The child environment is cleaned (only `PATH`, `HOME`, `TMPDIR`, `LANG`, `LC_ALL`, `TZ` plus explicit `--env` values), so parent secrets never reach the command; explicit `--env` values are scrubbed from the stored tail. The tail stays short because the command's own output may still contain secrets it read itself.
  - Refusals write nothing and never run the command: a held machine lock (after `--lock-timeout`), a missing, non-worktree or dirty recorded worktree, an unexecutable command, an empty argv, or a non-finite/non-positive timeout. Two heavy verifications therefore never run at the same time, even for different projects.
  - `record-verification` remains for external systems: its records now carry `attested: true` / `kind: attested` (records predating the distinction count as attested) and are shown as `(attested)` in `render`/`status` and as attested ("intygad") in the cockpit, where cli-run records instead show their exit code and output hash. The cockpit projection keys off the record itself (never a pid) and every new field follows the existing HTML escaping, with no inline styles. Gates and transitions are unchanged: both kinds count for coverage exactly as before.
  - Round 2 hardening: HEAD and worktree cleanliness are re-checked after the run (a worktree changed during the run records `fail` with the reason, never `pass`); output is streamed into the hash with only a bounded tail kept in memory; exec failures and out-of-range timeouts (finite, at most 86400 seconds) are clean refusals; `validate` requires every builder field on cli-run records and `ended_at` not before `started_at`; render and the cockpit show a cli-run-labelled record as CLI-run only when it passes full validation, otherwise as invalid; the recorded worktree must share the `--repo` git common directory and a failing `git status` refuses; command arguments are stored verbatim (documented in the skill: never pass secrets as argv).
- **`start --create`: proven branch and worktree (T9).**
  - `jstack start ... --create` runs `git worktree add -b <branch> -- <worktree> <base>` under the plan lock, writes the plan only after the creation succeeds, and rolls the creation back (worktree removed, branch deleted) when the plan write fails. An existing worktree path or branch is refused before anything is written, so a double start on the same path writes nothing.
  - Without `--create`, `start` proves the given worktree is a registered worktree of the repo, holds the given branch, and that the branch head is exactly the given base. Branch names and worktree paths are validated first (dash-leading values refused, invalid ref names refused, `--` used for the worktree path), and relative worktree paths resolve against the repo.
  - Both modes refuse a worktree that has a live run in the T1 run registry (`runs.run_liveness`, never a pid alone); finished and unknown-liveness runs do not block.
  - Round 2 hardening: ref-ambiguous branch names (`refs/...`, `heads/...`, `tags/...`, `remotes/...`, `HEAD`) are refused; the plan records the resolved absolute worktree path; rollback only removes a path the same call created, never falls back to recursive deletion, and reports any remainder with a non-zero exit; prove mode warns on a dirty worktree and a run-registry read failure prints a one-line warning.
- **Agent profiles compiled to vendor argv (T7).**
  - `delivery-graph/agents.py` compiles each (`observe`, `read`,
    `review`, `build`) x (`claude`, `codex`, `muse`, `agy`) pair to an
    exact headless argv from flags verified against the installed
    CLIs' `--help`, or refuses it with a named reason (exit 1, writes
    nothing). `local` refuses for every profile: it is a registry
    label, not a CLI.
  - `jstack agent argv|profiles` exposes the compiler. The vendor
    binary must be an absolute path, and the finished argv is audited
    so no profile — `read` and `observe` above all — ever carries a
    permission-bypass flag (`--dangerously-*`, `--yolo`,
    `--disable-sandbox`, `danger-full-access`, ...).
  - `build` may write the shared `.git` only with an explicit
    `--allow-commit`, and the output then says `commit: explicitly
    allowed`. Vendors that cannot deny `.git` writes separately
    (codex, muse, agy) refuse a no-commit build; `review` with named
    test commands compiles only for claude, the others having no
    named-command flag.
  - Nothing is live-probed in T7: every pair is labelled `unproven`
    (`live_probed: false`) except claude `observe` compiled through
    `heartbeat.agent_command` with an explicit state dir outside the
    worktree (byte-identical to the heartbeat argv). T8 adds the probes. The skill
    texts no longer imply that a worktree is a sandbox.
  - Round 2 hardening: caller `--settings` is refused outside claude
    `observe` (and validated equal-or-stronger there) so it can never
    disable the sandbox under a proven claim; dash-leading prompts
    (and codex subcommand-word prompts) are refused; `state_dir`
    never defaults to the worktree; named test commands are
    allowlist-validated with basename git detection; muse emits
    `--disable-web-tools`, agy is marked network-unenforced,
    `--binary` must be absolute (no PATH lookup), and codex always
    gets `-C` with the caller-set working directory documented.
  - Round 3 hardening (fail closed): caller `--settings` is refused
    for every profile and vendor (file or inline), the validator gone;
    jstack embeds generated settings inline, except the verified
    heartbeat-proven claude `observe` form whose
    `<state-dir>/settings.json` is read back and checked equal to
    `heartbeat.claude_settings` before the label is granted (missing
    or weakened file: `unproven`, inline JSON). Wrapper git test
    commands (`env`, assignments, `sh -c`) refuse, with the sandbox
    `.git` deny documented as the boundary; rule-metacharacter checks
    cover `jstack_python`/`jstack_cli` and resolved paths; the limits
    field is now `network_expressed`, not `network_enforced`.
  - Round 4 hardening: the heartbeat settings file is compared with
    strict canonical JSON equality (numbers 1/1.0 no longer pose as
    booleans; duplicate keys refused) before `heartbeat-proven` is
    granted; an empty caller `--settings ""` refuses like any other
    value; claude `observe` with no state dir embeds the generated
    settings inline so its reported sandbox limits are expressed.
- **Machine-readable mandate and mandate lamp (T6).**
  - A graph may carry an optional top-level `mandate` object (`until`
    with timezone, optional `delivery_boundary`, optional
    `advance_allowed`); `jstack validate` checks its shape and refuses
    unknown fields. Plans without the object validate unchanged.
  - `jstack heartbeat install` refuses a `--until` past the mandate
    end (and any install under an invalid mandate), naming heartbeat
    end and mandate end separately and writing nothing.
  - `jstack status` prints `MANDATE EXPIRED` past the mandate end.
  - The cockpit mandate lamp and gauge are now real: grey when the
    mandate is absent or invalid, green when valid, amber within 24
    hours of the end, red when expired; heartbeat expiry stays a
    separate autopilot gauge with its own label and value.
- **Message queue on registry identity (T5).**
  - `jstack msg send|list|show|ack` queues one immutable JSON file per
    message under `<git-common-dir>/jstack/messages/` (override with
    `--msg-dir`), visible from every linked worktree; an ack is a separate
    `<id>.ack.json` file. Writes are atomic under one queue lock hold.
  - The sender is its registered run (`--from-run`): unknown or finished
    runs, run/task or role mismatches, unknown tasks, bad SHAs, unknown
    reply targets, role/type matrix violations and bodies over 16384
    UTF-8 bytes exit 1 and write no file. A corrupt queue file is skipped
    and counted, never fatal.
  - The queue carries messages, never authority: no `msg` command takes
    the plan lock or changes plan bytes, and a `done-claim` changes no
    status, review, tip or verification. Bodies are stored as data and
    shown escaped, never executed.
- **Machine-wide heavy-work lock (T4).**
  - `jstack lock acquire|show|release` serialises heavy tests and GPU
    work across all jstack projects on one machine: one heavy job at
    a time per machine, not per repo. The holder record (project,
    run_id, pid, pid start time where capturable, label, acquisition
    time) lives at `~/.local/share/jstack/heavy-lock.json`.
  - Check-and-take, check-and-release and stale cleanup run in one
    critical section under a guard flock, so racing processes cannot
    both take the lock or lose an update. A second acquire waits up
    to `--timeout`, then refuses naming the holder.
  - A dead holder is replaced only after the pid probe and the
    acquisition-time check both prove it dead, or after a recorded
    process start time proves the pid was reused; a live or unknown
    holder is never replaced and a corrupt record is never silently
    overwritten. Release is only as the recorded holder. No lock
    command touches any plan file. The CLI never records its own
    short-lived pid by default.

### Fixed
- **Machine-wide heavy-work lock review round 3:**
  - The outside-guard start-time probe cache is now bound to the full
    probed holder identity (pid, recorded pid start and acquisition
    time): after a holder turnover that reuses the same pid, the
    cached value is not applied to the new holder, so a waiter can
    no longer steal the lock from a live holder. Injected probes
    follow the same outside-guard path. `--timeout -inf` written
    with a space now gives the finite-timeout refusal, like
    `--timeout=-inf`.
- **Machine-wide heavy-work lock review round 2:**
  - An acquire with neither `--run-id` nor `--pid` is now refused: such
    a holder could never be released or proven stale and would brick
    the machine lock.
  - Non-finite `--timeout` values (`nan`, `inf`) are refused instead of
    waiting forever, and a queued acquire now stamps `acquired_at` at
    grant time inside the critical section.
  - A pid-only release must present the recorded pid start time
    whenever one is recorded, so a reused pid does not inherit release
    rights. Release identity is documented as a cooperative check,
    not a secret, because `show --json` prints every identity field.
  - Without `fcntl` the guard now fails closed with a clear error
    instead of silently running unguarded, and the pid probe never
    calls `os.kill(pid, 0)` on Windows. The `ps` start-time probe is
    bounded to 1 second and runs outside the guard.
- **Projects registry and machine-wide cockpit review round 2:**
  - Registry registration and unregistration now hold one advisory
    lock across the whole read-modify-write, so concurrent processes
    no longer lose each other's projects.
  - A placeholder token in snapshot text (a task title or project
    name) no longer breaks the cockpit page: static tokens are
    replaced before the snapshot JSON is inserted.
  - A broken duplicate entry can no longer poison a healthy project's
    id: the first healthy entry wins its id and losers get a synthetic
    broken id. A relative `plan_path` now reads as broken.
  - A broken entry's own page now shows an unknown graph lamp,
    matching its UNKNOWN card. The worst-lamp word for the green
    level is `OK`, as in the design, and `--registry` alone is
    documented as implying `--all`.
- **The delivery record now survives cleanup.**
  - `done` and `check` no longer reject a landed task after its branch has been deleted. The CLI asks for that deletion right after integration.
  - A task landed by fast-forward is also accepted; its branch head equals the target's.
  - The landed record (`landing_sha` is an ancestor of the target) now takes precedence over the "branch not found" and zero-own-commits guards. A moved tip still fails while the branch exists.
- **Delivery proofs are tied to the task's own commits** (review findings on the first fix):
  - A landed record must use full SHAs of real commits, compared case-insensitively (`"main"` is refused). It needs a `tip_sha` that is not the base, and its landing must build on `base_sha` when one is recorded.
  - After branch deletion, the landing must contain the recorded tip. A squash landing needs its branch until `done`.
  - A reviewed commit counts only if it builds on a recorded `base_sha`, differs from it, and equals the recorded tip (and the branch head while the branch exists), so unreviewed commits after the review are not hidden.
  - Malformed records (non-string SHAs, a non-object `landed`) fail closed instead of crashing.
  - A branch with no commits beyond `base_sha` is never merged by the git heuristics.
  - `verified -> done` refuses without a git repository.
  - `check` refuses a `done` task without a landed record.
  - `validate` requires a full 40-hex review SHA.
- **`check` no longer prints `ok` for an unmerged task.** It exits 1 when an integrated, verified or done task is not merged into its target, and also when no git repository is available to prove it. A task with no landed record counts as merged when its reviewed commit is in the target. This is the proof the `integrated` transition already accepts, and it survives branch cleanup and fast-forward.

### Added
- **Machine-wide projects registry and cockpit (T3).**
  - `jstack project register|list|unregister` maintains
    `~/.local/share/jstack/projects.json` (schema version 1). Registering
    writes that file only, is idempotent per plan, and refuses invalid
    plan paths (missing, directory, unreadable) with exit 1 and no
    write; a corrupt registry is never silently overwritten. Reads are
    tolerant: broken entries are flagged and counted, never fatal. The
    registry is discovery only — each project's plan and CLI gates still
    decide its status, and the run registry stays per repo.
  - `jstack cockpit --all [--registry FILE]`: one read-only cockpit
    server on the one loopback port (7654) for every registered project.
    `/` is an air-traffic-control overview with one card per project
    showing its worst lamp (red over amber over unknown over green),
    live agents, blockers, open questions, reserved decisions, progress
    and next heartbeat tick; a card or the project switcher opens that
    project's cockpit at `/p/<registry-id>/`. Quota is per account, so
    all projects share one quota cache (vendor quota commands run once
    per five-minute window); git is serialised across projects under one
    lock on top of each project's 45-second TTL. A broken entry shows as
    a grey UNKNOWN card and never fails the overview or other projects.
    All single-project security properties carry over: literal
    `127.0.0.1` bind, `GET`/`HEAD` only, strict `Host`, no CORS,
    nonce-based CSP with no inline style attributes, exact path
    allowlist with project selection by registry id only, read-only,
    grey `okänt` for anything unknown.
- `jstack cockpit [--port 7654]` and `cockpit --html FILE`: a read-only
  loopback cockpit for one project (eleven shape-plus-colour-plus-word
  warning lamps, SVG dependency graph with table, autopilot and captain
  panels with a locked lever, agents, git/worktrees, quota gauges and
  attested evidence). Binds literal `127.0.0.1`, `GET`/`HEAD` only,
  strict `Host`, no CORS, CSP `default-src 'self'`; never writes the
  plan or registry. Tiered cached refresh (10 s hidden-tab-aware
  polling; plan/registry/heartbeat by mtime, git at most every 45 s or
  on manual refresh, quota every 5 min; source ages shown), unknown
  shown as grey "okänt", never 0 or green.
- `jstack run register|bind|touch|finish|list|show|attribution`: a per-repo
  run registry at `<git-common-dir>/jstack/runs/` (one atomic JSON record per
  agent run, visible from every worktree). Records carry claims only, store
  hashes (never contents or secrets), and never touch the plan file; a corrupt
  run file is skipped and counted. Attribution is emitted in openai-usage form
  with `source: none` for unmeasurable runs.
- `jstack validate` and `status` warn (never error) when a task has more
  acceptance criteria than `limits.max_acceptance_criteria` (default 5), and
  `status` warns when a task's `review_rounds` (incremented by each failed
  `record-review`) reaches `limits.max_review_rounds` (default 4). Both
  fields are optional; existing plans validate unchanged.
- Skill guidance from a 14-round review: split tasks above about five
  criteria or that mix code with production data, dry-run on a copy of the
  real data after the first build round and review the diff report before
  the next, and require an every-output-path leak sweep in the first brief
  of any task on a protection boundary (BUILDER_BRIEF updated).
- `jstack status` and `check` warn when an integrated, verified or done task
  still has its worktree or branch, so merged worktrees are removed right
  after landing and never reused for another task.

## 1.0.0 - 2026-12-05

First stable release. Claude Code, Codex and Gemini (agy) are supported
targets.

### Added
- Skills: `delegated-autonomy` (mandate, durable context, decisions, SHA
  binding, coordinator and sub-agents, gates, memory hygiene), `delivery-graph`
  (task graph, integration branch, recovery) and `openai-usage` (token usage
  and list-price cost with explicit coverage).
- `jstack` CLI (`delivery-graph/jstack`): `validate`, `ready`, `check`,
  `status`, `start`, `transition`, `render`, `set-tip`, `record-review`,
  `record-verification`, `record-attempt`, `heartbeat`, `session`.
- Durable heartbeats and session lock (details below).
- Optional safety hook `delegated-autonomy/hooks/guard.py`: a Claude Code
  PreToolUse hook for Bash that blocks a short list of forbidden commands,
  including `allow-once` writes in any spelling, `-n` used as an option value,
  `rm -rf *`/`.`/`..`/`$PWD`, secret reads by `<` redirection, and heredoc
  bodies fed to a shell. Opt-in; jstack works without it.
- Recorded plan text may contain code fences (backticks are escaped in the
  graph block); the start guard's scope-overlap check also covers tasks in
  `review` and `repairing`.
- `openai-usage` counts sessions under `--codex-home` that the attribution
  file does not list as `unattributed` (with a coverage note), skips and
  counts session lines over 8 MiB, and reports bad turn ids and unreadable
  session files as gaps instead of aborting.
- Heartbeat run lock: stale-lock recovery is compare-and-swap, release only
  removes the caller's own lock, and file writes never follow symlinks.
- Standard-library test suites for all three areas, run by `sh run_tests.sh`.

### Heartbeats and session lock
- `jstack heartbeat install|status|uninstall|run` (delivery-graph): durable
  heartbeats via a launchd job (macOS) or systemd user timer (Linux), with a
  per-repo atomic-mkdir lock, one heartbeat per plan, reinstall updates,
  rollback on failed bootstrap, `--dry-run`, optional `--log` and
  `--caffeinate`, `--plan` accepted before or after the subcommand,
  mandate-expiry self-uninstall (the stricter of the wrapper-baked and
  `heartbeat.json` expiry; `status` reports `EXPIRED`), `uninstall --purge`,
  and a `heartbeat` record in the jstack-graph that `jstack status` reports.
- `jstack session start|stop|status`: coordinator session lock that makes
  heartbeat ticks skip while a session is live.
- Observe-and-record-only ticks: a tick reads local state and records
  findings as an uncommitted edit to the log only; the plan is
  denied (no commits, tests, builds, agents, network
  or production checks). Advancing work is not in 1.0.
- Agent boundaries:
  - `claude` (verified): `--permission-mode dontAsk`, `--setting-sources
    user`, a generated `--settings` Bash sandbox (no network; writes denied
    to `.git`, a linked worktree's shared `.git`, `.claude` and the
    heartbeat state dir; Linux install checks bubblewrap and socat),
    Read scoped to the repo with host secret dirs denied, Edit only on the
    log, `//`-absolute deny rules, a prompt that treats plan, log and repo
    text as data, a pinned read-only copy of
    jstack run by absolute path, and stdin from /dev/null. No explicit git
    allow rules are added; Claude's built-in read-only git (`git status`,
    `git log`) works.
  - `agy` (best effort, not a documented sandbox): runs `--mode plan -p`;
    refused unless `--allow-unenforced-sandbox` is passed, like codex.
  - `codex`: runs `-s read-only` (reply appended to the log) and is refused
    unless `--allow-unenforced-sandbox` is passed, because its sandbox is
    not reliably enforced.
- Manual live probe in `delivery-graph/tests/manual/live_probe.py` (default
  dry-run; `--live`, `--agent=claude|codex|agy`, `--keep`). It seeds a
  decoy secret and asserts each attack target exists, so a pass is not vacuous.
