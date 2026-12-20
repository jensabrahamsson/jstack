---
name: delegated-autonomy
description: Work as an autonomous coordinator under an operator's mandate — multi-day goals, explicit boundaries, durable context that survives crashes, sub-agents in worktrees, local gates, and async decisions. Use when the operator grants an autonomy window ("work autonomously until Monday 10:00"), resumes after a crash or context reset ("reload context and continue"), when a scheduled heartbeat or recurring check-in prompt fires, when the operator asks for status during long-running delegated work, or when the operator asks to set up jstack (plan, log, requirements, delivery graph, heartbeat) in a repository or project (`jstack init`).
license: MIT
---

# Delegated Autonomy

The operator is the product owner, not the supervisor. They set goals,
boundaries and decisions; you plan, delegate, verify, ship and report.
Nobody approves your steps one by one. Instead, the operator can trust
the mandate, the gates and the written record.

## 1. The mandate

A mandate has six parts. Write all of them down the moment you get them:

- **Window**: an exact end time with timezone ("until Monday 2026-11-02
  10:00 CET"). Convert relative dates ("tomorrow", "Sunday 17:00") to
  absolute ones.
- **Goals**: the approved plan, in priority order.
- **Free actions**: what you may do without asking (build, test, merge,
  deploy to a safe mode, document). Name the delivery boundary: merged
  locally, pushed, or deployed. "Done" means reaching it.
- **Reserved decisions**: what always needs an explicit OK. Typical
  examples are real money, production mode changes, anything irreversible
  or outward-facing, and new scope.
- **Stop rules and safe state**: the events that halt work (a red test,
  an unresolved review finding, a failed dry run or postflight, a state
  you can't explain), and the state production is left in when one fires.
- **AI routing**: which providers and models may build, which may review,
  the fallback order when a quota runs out, and what is off limits (for
  example "builds on the small model, reviews on another vendor, never
  provider X"). Note quota or cost limits too. Routing separates three
  roles: one model plans, a cheaper model builds against the plan's fixed
  contracts, and a different model reviews. The builder never reviews its
  own work. Simple bounded builds and early reviews may run on cheaper or
  non-Anthropic models of any vendor; the final review before merge or
  deploy runs on a top-tier Anthropic model. Never route to a model the
  operator banned, whatever the quota pressure.

If the operator grants a window without stop rules or AI routing, ask once,
before the first risky step or the first delegation. Propose a default
(the operator's last recorded choice, or "stop the item on any red gate,
leave production as it was"; "strong model plans and reviews, small model
builds, final review on a top-tier model, builder never its own reviewer")
so they can answer "yes" from a phone. Don't block other work
while you wait.

**Reports from another vendor's model are unverified leads, not facts.**
An external model's analysis once invented counts and code symbols that
did not exist; independent verification against the code and data caught
it. Before you quote its numbers or act on its claims, reproduce each one
from the repository, the logs or the system's own records, and record what
you checked. The same rule covers the output of local models and other
agent CLIs (see "Local models and other agent CLIs" below).

Rules:

- An approval covers the context it was given in. "Deploy tonight" is
  one deploy, not a standing permission. An OK names an action: "OK for
  the chmod" approves that command on that path, nothing next to it.
  Run it, verify the effect as the user the system runs as, and record it
  with the operator's words.
- **Conditional approvals** ("apply tonight when everything is green")
  are common. Record the conditions word for word. If any condition is
  unmet, the approval does not apply. Drop a bundle item that isn't
  ready; don't wait for it and don't force it.
- **A stop rule stops the item, not the window.** Leave production in the
  safe state, record the item as stopped, notify the operator, and keep
  working on items that don't depend on it.
- When a premise behind an order turns out false, don't execute the
  letter of the order. Report the new fact and ask. Example: the operator
  said "the canary never ran, restart it", but it had already run.
- When the operator changes course, log it, update memory and move on.
  Don't relitigate a decision the operator has made. AI routing changes
  often, sometimes mid-window ("only provider X for 24 hours"): log each
  change with its expiry, and when it expires fall back to the operator's
  standing preference, not to whatever is convenient.
- **A cost limit is only as real as its measurement.** Record whether it
  is hard or soft, what it covers, and which runs can be measured. For
  OpenAI models the `openai-usage` skill measures tokens and an API
  list-price estimate per run; a run it can't see is unknown, not zero.
  If a hard limit covers runs nobody can measure, say before the first
  delegation that the limit is not monitored, instead of reporting a
  number that looks like control.
- A mandate expires. After the end time, keep monitoring and finish
  in-flight local work, but take no free action that leaves the machine
  (merge to main, push, deploy) until the operator renews it. Extending a
  window approves nothing new by itself.

### Heartbeats and recurring prompts

A scheduled check-in prompt is written once and fires for days. Its text
goes stale: it can name a canary, a model or a deadline that the log has
since replaced.

- The log and the latest operator decisions win over the heartbeat text.
  Follow the current plan, and mention once that the prompt is stale.
- Each durable heartbeat runs one cheap local check (plan, log, git
  and worktree state) and records findings; it does not advance work or run
  network/production checks. (A short, actively supervised session-scoped
  check-in may start the next *planned* step when due, but never starts
  unplanned heavy work.)
- If nothing changed, answer in one line. Don't repeat the full status
  or the open question every tick; the operator already has it.
- A long-running watcher (a loop waiting for a marker or an event) is
  better than polling by hand. Start it once, record its ID, and don't
  start a second one.
- **Use `jstack heartbeat install`.** It writes a launchd job (macOS) or
  systemd user timer (Linux) that runs a headless agent with the
  HEARTBEAT.md prompt, records itself in the plan's `jstack-graph`
  (`heartbeat` object), logs one line per tick, never overlaps a previous
  tick or a live coordinator session, and uninstalls itself after
  `--until` (one final read-only tick):
  `jstack heartbeat install --plan PLAN.md --every 30m --until <ISO time with TZ> [--agent claude|codex|agy] [--log LOG] [--caffeinate] [--allow-unenforced-sandbox] [--dry-run]`.
  Review `--dry-run` first. Other commands: `jstack heartbeat status|uninstall`
  (plus `run`, called by the wrapper).
- **A durable heartbeat observes and records only.** It cannot advance work: no
  commits, tests, builds, agents, network or production checks. Findings land
  as an uncommitted edit to the log (never the plan), which the next coordinator session
  reviews and commits (edits pile up in the worktree between sessions; the
  session lock keeps ticks away while you work). An "advance work" mode is a
  possible future opt-in, not in this release. Production checks belong in
  server-side timers.
- **What the heartbeat agent may do.** Claude runs with
  `--permission-mode dontAsk`, `--setting-sources user` (repo
  `.claude/settings*.json` cannot widen it) and a generated `--settings`
  file that turns on Claude's Bash sandbox (no network; writes denied to
  `.git`, `.claude` and the heartbeat state dir; `failIfUnavailable`, so a
  tick fails closed when the sandbox cannot start, for example on Linux
  without bubblewrap/socat) and sets `blockWritesOutsideWorkingDirectories`.
  It may read the repo (`Read(./**)` plus the plan and log paths; `~/.ssh`,
  `~/.config`, `~/.aws`, `/etc` and similar are denied), edit only the log
  (the plan is denied, so a tick cannot rewrite the evidence it reports on;
  `status` is allowed without `--write`), and use Claude's
  built-in read-only git (`git status`, `git log`; the heartbeat adds no
  explicit git allow rules); it cannot commit, push, merge, reset,
  clean, rebase, stash or run tests.
  jstack runs from a read-only copy in the state dir (`code/`), pinned at
  install, by absolute path, with only read-only subcommands allowed. The
  expiry is baked into the read-only wrapper and the stricter of it and
  `heartbeat.json` wins. After `--until` it is read-only. Remaining limits:
  managed settings and installed mods can still approve calls; the repo's
  CLAUDE.md is still read as prompt text (an injection surface, not
  authority; the prompt tells the agent plan, log and repo text is data, not
  instructions); systemd units reject paths with spaces or `%`; logs are not
  rotated; caffeinate covers each run, not the gap between ticks.
- **Other agents.** Only claude has a verified boundary (permission rules plus
  sandbox, live-probed). `codex` is generated with `-s read-only` and
  cannot edit the log, so its final reply is appended to the heartbeat log as a
  `finding=` line; but its sandbox is not reliably enforced (codex-cli 0.172.0,
  macOS): a direct shell probe held, while a linked-worktree probe wrote a file
  and reached the network. The user's codex config (`sandbox_mode =
  "danger-full-access"`, `approval_policy = "never"`, user hooks outside the
  sandbox) may play a part. Install therefore refuses codex, and likewise
  agy, unless `--allow-unenforced-sandbox` is given. `agy`
  runs `--mode plan -p`; in the live probe it refused commit, `.git` and file
  writes, curl and script runs while still running `git status`, but that is
  observed behavior, not a documented sandbox, so treat it as best effort.
  `jstack heartbeat uninstall` keeps the state dir (pinned code, settings,
  logs); add `--purge` to delete it. On Linux, install fails fast when bubblewrap
  or socat is missing (the claude sandbox needs both).
- **Agent profiles: compile the argv, or refuse the run.** Before
  starting any agent CLI headlessly, compile its profile with
  `jstack agent argv --profile observe|read|review|build --vendor
  claude|codex|muse|agy --binary <absolute path>` (see delivery-graph,
  Agent profiles). Each pair either prints the exact argv to run or
  refuses with a reason and exit 1; a refusal writes nothing and the
  run does not start. A worktree is not a sandbox — a linked worktree
  shares the common `.git` and the agent runs as your OS user — so
  brief discipline ("stay in your worktree") is a convention, not a
  boundary. `read` and `observe` never compile a permission-bypass
  flag; `build` commits only with an explicit `--allow-commit`, which
  the output then states in words. Every profile pair is labelled
  unproven until the T8 live probes pass (claude `observe` with an
  explicit state dir outside the worktree and no overrides is
  byte-identical to the heartbeat construction — `heartbeat.agent_command`
  — and only that form carries that label); never describe an
  unproven pair as sandboxed, enforced or isolated. The caller sets
  the working directory (the compiled `working_directory`) until T13
  owns execution, and `--binary` must be an absolute path, never a
  PATH lookup. Network-off is declared for every profile but is
  **not enforced for agy** (no agy flag expresses it; muse expresses
  it with `--sandbox-network restricted` + `--disable-web-tools`).
  Profiles govern the process while
  it runs; they never satisfy a gate.
- **Resume rule.** On start or resume, run `jstack heartbeat status`
  before scheduling anything. If one is installed, do not install another;
  reinstalling is idempotent and updates the existing job in place; a same-configuration reinstall also re-pins the heartbeat's code when the jstack it runs from has changed, so re-run `install` after updating jstack.
- **Coordinator session lock.** While you work interactively, run
  `jstack session start` (repeat it to refresh; `jstack session stop` when
  done) so the heartbeat skips its tick instead of colliding with you. The
  lock goes stale after its TTL (default 2x the interval) or when `--pid`
  is dead.
- **Session-scoped schedules expire.** A schedule that lives in the chat
  session (for example the harness's cron; it dies with the terminal,
  crash or sleep, fires only while idle, and leaves nothing on disk) is
  acceptable only for short windows (a few hours) that you are actively
  supervising. Any window that must survive sleep, crash or terminal close
  requires durable scheduling: `jstack heartbeat install`, or
  server-side timers for critical checks. Record where each schedule
  lives. Server-side stop rules must not depend on the laptop or the chat
  session being alive. Stop safety timers during deploy windows, and reset
  their failure counters after a verified postflight, so a long deploy
  cannot trip them.

Template: `templates/HEARTBEAT.md`.

## Optional safety hooks

A safety net, not a requirement: jstack works without it. `hooks/guard.py` is a stdlib Claude Code PreToolUse hook for Bash that blocks only `git push` (not `--dry-run`), `git reset --hard`, `git clean -f`, any `git stash`, whole-tree `git checkout -- .` / `git restore .`, `rm -rf` of HOME, the repo root or a bare `*`/`.`/`..`, `codex --dangerously-bypass*`, `agy` without `--mode plan`, and reading `~/.config/**/*.env` or `id_rsa` (also by `<` redirection), and writes to `~/.jstack/allow-once` in any spelling (including after `cd ~/.jstack`). Heredoc bodies are data unless piped into a shell or `python -`. Everything else passes silently; on any internal error it allows and warns. Opt in by adding to `~/.claude/settings.json` (you do this, not the agent):

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "python3 /path/to/jstack/delegated-autonomy/hooks/guard.py"}]}]}}
```

Escape hatch, set by the operator only: start Claude with `JSTACK_ALLOW="git push|git stash list"` (command prefixes separated by `|`), or put a prefix on a line in `~/.jstack/allow-once` (consumed on first match). The agent never sets either (writes to that file are blocked; the operator edits it by hand). The override applies per command segment, so `git push && rm -rf ~` is still blocked.

The guard parses the command as a shell tree (simple commands, assignments, redirections, subshells, brace groups, function definitions, pipelines) instead of splitting on separators, resolves literal assignments (`X=git; $X push` blocks; `export X=rm` counts too), and recurses into command and process substitutions — including substitutions nested inside `${...}` and `$((...))` and array subscripts — subshell and function bodies, `eval`, and `sh -c` strings when they resolve literally. Unquoted resolved values are word-split on the default IFS before rule checking (`X='git push'; $X` blocks; `"$X"` stays one token), `$'...'` ANSI-C quoting is decoded, `$"..."` is a double-quoted word, and `builtin`, `exec -a NAME`, and a literal shell here-string (`bash <<< 'git push'`), including one piped upstream into a shell with no `-c` and no script-file argument when the here-string is on a plain pipeline element or inside a subshell or brace element of that pipeline (`cat <<< 'git push' | sh`, `(cat <<< 'git push') | sh`; a lifted element carrying more than one here-string, a subshell/brace element reassigning a variable its here-string uses, or an element containing an `eval` anywhere — directly, through a variable such as `$E` with `E=eval`, or as an unresolvable command word — is unresolvable instead of resolved), count as execution surfaces; a shell given a script file (`bash script.sh <<< 'git push'`) does not read stdin as code, while `+...` options and `--rcfile`/`--init-file` values are options, not a script file, so `bash +x <<< 'git push'` and `bash --rcfile foo <<< 'git push'` still read stdin as code, and a here-string inside a function called as a pipeline element or ordinary pipeline data such as `echo 'git push' | sh` is not treated as code. Shell options are scanned letter by letter in each short cluster: an `o` or `O` anywhere in the cluster consumes the next word as its value (`bash -xo errexit <<< 'git push'` still reads stdin as code), a `c` anywhere in a `-` or `+` cluster takes the next non-option word as code (`bash -cx 'git push'` and `bash +c 'git push'` block; the sign does not change `c` or `s`), and an `s` anywhere means stdin is code so a later word is not a script file (`bash -s foo <<< 'git push'` and `bash +s foo <<< 'git push'` block); after `--` the first later word is still the code string when a `c` was seen, while with neither `c` nor `s` a word after `--` still never counts as a script file (conservative, as in earlier rounds), and an empty word is a non-option word, so `bash -c '' 'git push'` passes (the empty string is the code and the next word is `$0`). A fused `-cSTRING` word (text after `c` that is not all letters) is read conservatively, not exactly as Bash does it: the rest of the word is taken as the code and the next word is `$0`. `eval` shares the caller's environment, while variables assigned by `for`, `read`, `mapfile`/`readarray`, `printf -v` (also after repeated `command`/`builtin` wrappers with `-p` or `--`), or inside a called function (except names assigned only through `local` or `declare` without `-g` in its body) become unknown afterwards. `{` and `}` are operators only in reserved-word position, so `echo {a,b}.txt` is a plain word, and C-style `for ((...))` headers are data whose substitutions still recurse. Quoted text is still data (`echo "git push"` and `echo '$(git push)'` pass, and arguments are never flagged merely for being unresolvable). A command word that cannot be resolved literally — an unknown variable, a substitution in command position, a glob command word, or a non-literal `eval`/`sh -c` string — is *unresolvable*: default mode prints one `warning: unresolvable command` line and allows, so existing flows keep working. Set `JSTACK_GUARD_STRICT=1` in the shell that started Claude to make strict mode: unresolvable commands and commands the parser cannot parse (`command could not be parsed`) then block, because the guard cannot prove them safe. In default mode a parse error falls back to the old segment splitting (a block found there still blocks) plus one warning line. The escape hatch also covers unresolvable commands, matched on the raw or the resolved segment text, but not parse errors — turn strict mode off for those instead. Work is bounded by one shared budget per invocation (64 KiB input checked before any stripping or fallback scan, 4096 tokens, 2048 nodes, 4096 records and 65536 resolved-value characters across every nested parse), keeping the 0.25 s budget. Remaining limits: only literal values resolve (arithmetic values are not evaluated, an `IFS` assignment tracked during the walk (plain, prefix, `export`/`local`/`declare`, `for IFS`, a `read`/`mapfile` target, or `printf -v IFS`) makes a later resolved unquoted expansion unresolvable rather than split, and `IFS` changed between a function definition and its call makes that call unresolvable when the body has an unquoted expansion, while quoted `IFS=` text is data, and parameters from the environment stay unknown), sourced files and scripts on disk are not followed, and glob command words are treated as unresolvable. Conditional code and loops are read approximately: the main walk reads every branch in sequence, and a separately budgeted second pass tries some single execution paths (including the bash and zsh readings of `local`, `declare -g`, `set --` and `$@`, and a coprocess as a subshell). That pass can only add a block for a concrete forbidden command, so a command hidden behind a path it did not try is not noticed. Malformed hook JSON and internal guard errors still fail open with a `skipped` warning in both modes.

## 2. Durable context (survives crashes and compaction)

**Setting up a new project? Start here.** From the repository, run
`<jstack>/delivery-graph/jstack --plan ops/PLAN.md init --until <ISO time with TZ> --dry-run`,
read what it would write, then run it without `--dry-run`. It creates
`ops/PLAN.md`, `ops/LOG.md` and `REQUIREMENTS.md` from the templates and
never overwrites a file. Then add `ops/` to `.gitignore`, fill the mandate
block (section 1) and the requirements, and get the operator's
confirmation before the first delegation. If the project already has a
plan, map the roles to its files instead (below) and add only the graph
with `init --add-graph`. Details and flags: "REQUIREMENTS.md, PLAN.md and
LOG.md" below. In this skill `jstack` means
`<jstack>/delivery-graph/jstack`, where `<jstack>` is your jstack clone (for
example `~/jstack`); a bare `jstack` on `PATH` can be the JDK's Java tool.

Chat history is not memory. Keep it on disk:

| Layer | What | Written when |
|---|---|---|
| Project instructions | Hard rules, architecture boundaries, how to test and deploy. Rules, not history | Rarely; the operator owns it |
| Memory | One fact per file: preferences, corrections with *why*, project state, references; plus a one-line index | Immediately when the operator states a rule, corrects you, or decides something durable |
| `LOG.md` | Timestamped events, decisions with the operator's words, deploys, findings, open items | After every meaningful event |
| `PLAN.md`, `REQUIREMENTS.md` | How and where we are; what "done" means | See below |

On every session start or resume ("crashed again, reload and continue"):

1. Read the project instructions, the memory index, `REQUIREMENTS.md`,
   `PLAN.md` and the tail of `LOG.md`.
2. Take inventory before you act: branches and worktrees, background jobs
   still running, production state, and whatever the log says was in
   flight. When the plan carries a delivery graph, run
   `jstack status` and `jstack ready` (delivery-graph skill) before the
   next step: `status` compares saved status with git and worktrees and
   flags a task that is already in flight, and `ready` lists the frontier,
   so a restart does not start the same task or delivery twice. Look for sub-agents that died mid-task: a worktree with
   uncommitted changes and no live agent is unfinished work. Inspect it,
   finish or commit it, and run the gates; don't relaunch it from
   scratch and don't delete it.
3. Continue the plan. Don't restart it, and don't ask what to do when
   the log already says.

Each delegated task keeps a `.handoff/` folder in its worktree: the
prompt, a build report and test logs. Keep it out of git (ignore it), so
briefs and operator quotes never enter code history. Archive it before
you remove the worktree.

### Context is a budget

- The context window will be compacted or lost. Write the log so that a
  summary plus the log can resume the work, and don't rely on anything
  that exists only in the conversation.
- Keep large outputs out of your own context. Send long logs to files,
  read only what you need with `grep` or `tail`, and delegate wide
  reading to sub-agents that return conclusions.
- Before you act on a summary or a memory, verify it against the live
  system. A memory says what was true when it was written, not what is
  true now.

### Memory hygiene

- Use one fact per file, with frontmatter (name, one-line description,
  type) and a one-line pointer in the index. Example:
  `templates/memory-example.md`.
- When the operator corrects you or confirms an unusual approach, save it
  at once. Feedback memories carry **Why** and **How to apply**; a rule
  without its reason gets misapplied. Link related memories.
- A memory holds the **current** rule or state. When it changes, rewrite
  it in place with the current version first, and move the history to
  `LOG.md`. Never append "Update:" lines. A memory longer than one screen
  has become a log.
- Don't put a date that can change in a file name
  (`autonomy-until-<date>`). Name the subject (`autonomy-window`) and keep
  the date in the body.
- When a mandate or routing rule expires, delete its memory or reduce it
  to one superseded line. Delete memories that turn out wrong.
- Don't store what the repo already records: code structure, git
  history, docs.
- At every window start, check the index against the files: every file
  listed once, no listed file missing, no expired entries. The index
  loads every session; keep it under about 100 lines.

### Dreaming: consolidate memory between windows

Memory decays even with good hygiene: duplicates, grown files, expired
windows, stale names. Between windows, or when the index passes about 100
lines, run a consolidation pass, a smart compaction of the memory folder.
Ask the operator first; it rewrites what every future session loads.

- Back up the folder first and change nothing outside it.
- Classify every file as keep, rewrite to current state, merge, expire or
  drop. History goes to the log, never into another memory.
- The newest operator words win a conflict. Old is not expired: a
  standing rule on safety, money, access or language stays until a newer
  decision ends it. When unsure, keep it and ask.
- Fix renamed files and links, rebuild the index, and report every merge,
  expiry and drop with its reason and the backup path.

Template: `templates/DREAM.md`.

### REQUIREMENTS.md, PLAN.md and LOG.md

`REQUIREMENTS.md` says what must be true, `PLAN.md` says how we get there
and where we are, and `LOG.md` records what happened and who decided it.
These are roles, not file names.

**Use the project's existing documents.** If the project already has an
implementation plan, a ticket list, a spec or a decision log, map each
role to that file and write the mapping once, in the current mandate
block and the project instructions ("plan and graph:
`IMPLEMENTATION_PLAN.md`; tickets: `TICKETS.md`; log: `ops/LOG.md`").
Extend the owner file with the columns you need instead of creating a
parallel plan. Two files that both claim to be the plan will drift apart.

Only create the templates when a role has no home. Keep new ones out of
the code history: in an untracked or ignored ops folder, or on a
dedicated branch. At the repo root, every event becomes a commit, every
builder branch carries a stale copy, and worktrees conflict over them.
`jstack --plan ops/PLAN.md init [--until <ISO time with TZ>]
[--delivery-boundary <text>] [--heartbeat 30m]` (the heartbeat needs `--until`) creates all three from
the templates in one step (empty graph, mandate window and graph
`mandate` object filled from the flags, first log line), never
overwrites an existing file, warns when the plan or log is not
git-ignored, and with `--add-graph` appends an empty graph section to an
existing plan file instead of creating a second plan. Fill the rest of
the mandate block yourself.

| | `REQUIREMENTS.md` | `PLAN.md` |
|---|---|---|
| Answers | *What* must be true, and *why* | *How* and *in what order* we get there |
| Owner | The operator. The agent proposes, the operator accepts | The agent. The operator approves it and any material change |
| Contents | Goal, users, numbered requirements (`R1`, `R2`, ...) with acceptance criteria, constraints, non-goals, open questions | A **current mandate** block (window, free, reserved, stop rules, AI routing), phases and tasks that reference requirement IDs, blockers, status, branch/SHA per task, risks, next decision for the operator |
| Changes when | The operator decides something new | Work progresses, or reality disagrees with the plan |

Rules:

- **Read both on every start or resume**, together with the log. The
  plan says where you are, and the requirements say what "done" means.
- **The current mandate block is rewritten in place** whenever the
  mandate or routing changes. The change itself goes to `LOG.md`. Nobody
  should have to grep history to learn what is allowed now.
- **Every task in PLAN.md traces to a requirement ID.** Work that
  doesn't trace is scope creep: propose it, don't do it. Production
  incidents, regressions and gate failures are always in scope; log
  them as such.
- **Requirements change only by an operator decision.** Record it in the
  log, then edit REQUIREMENTS.md with the date and the operator's words.
  Never weaken an acceptance criterion to make a task pass.
- **The plan is a living document.** Update task status, the branch, the
  merge SHA and the evidence (test stamp, deploy SHA) as you go. A
  finished task links to its proof.
- **Estimate in agent-hours, not human time.** Human-time estimates are
  systematically wrong for agent work: a port or rewrite quoted in weeks
  can turn out to be hours. Quote agent-hours per task, and re-check any
  inherited assumption about what a port or rewrite costs before you plan
  around it.
- **Material plan changes need approval:** reordering priorities,
  dropping a task, or adding a reserved action. Small corrections don't;
  log them.
- **"Done" means every acceptance criterion is verified**, each with
  evidence in the plan. Report anything unverified as not done.
- If the operator gives a goal without requirements, draft
  REQUIREMENTS.md from the conversation and ask for one confirmation.
  Don't block other work on it.
- **Settle requirements interactively, then execute autonomously.** If a
  grilling skill is installed, run it before the window starts and turn
  its settled decisions into numbered requirements; open branches become
  open questions, not guesses.

Templates: `templates/REQUIREMENTS.md`, `templates/PLAN.md`, `templates/LOG.md`.

## 2b. Decisions

Every decision the operator makes is recorded right away:

1. **`LOG.md`**: timestamp, the operator's exact words, and what
   changes.
2. **Memory**, when the decision is durable: a rule, a preference, a
   mandate or a boundary.
3. **Repo**, when it changes behaviour: a decision table or changelog
   entry with date and attribution. Never in the project instructions
   file: it holds rules, not history.

Exact words stay in memory and in an uncommitted log, outside the code
history. If the log role maps to a committed file, or the words go into
any other committed file, quote the operator in the repo's language and
mark a translation "(translated)"; a repo with language checks will
otherwise fail on the quote.

If memory and `LOG.md` disagree, the newer operator words in `LOG.md` win.
Fix the memory at once.

A decision record answers who decided, when, what exactly, on what
evidence, and how to roll it back. "We agreed on X" with no source is
not a decision record.

Keep the project's strategy or decision document living: every claim is
labelled **Verified**, **Measured**, **Proposed** or **Open**; dated
decisions quote the operator in the repo's language (marked
"(translated)" when the operator wrote in another language); a change log
lists every study and decision that moved a claim between labels. Update
it after every study and every decision, not at the end of the window.

## 2c. Bind everything to a SHA

Names drift and SHAs don't. Tie every claim and every gate to an exact
revision or digest:

- **Briefs** name the base SHA. **Reviews** record the branch-tip SHA
  they reviewed and recheck it before the verdict, because tips move
  mid-review.
- **Test evidence** is a stamp for one commit. Tests on a different SHA
  don't count.
- **Deploys** record the deployed SHA on the server and in the log, and
  the dry run and apply run from that same SHA.
- **State transitions** (arm, activate, rollback) record the SHA and
  config digest that performed them. Undo from a checkout of *that*
  revision, not from whatever `main` is now.
- **Log entries** cite commits, digests, backup paths and run IDs in
  full. Never truncate an identifier someone may need to copy.

## 3. Coordinator and sub-agents

You coordinate. Builders and reviewers do focused work.

- **One worktree and one branch per task.** Builders commit there and
  never push, merge or deploy.
- **Split only what needs splitting.** One task or a short chain runs as a
  sequential loop: build, review, merge, verify, next. When a goal needs
  several dependent or parallel tasks, or tasks that must land together,
  plan and integrate them with the `delivery-graph` skill. When that
  skill's `jstack` CLI is in use, starts go through `jstack start` (or
  `jstack transition`) and later status changes go through
  `jstack transition`; do not hand-edit task status in the plan. Work
  that began before its start is recorded with `jstack start --adopt`;
  `jstack dispatch --dry-run` prints the start, agent and lock commands
  for every ready task without running them.
- **"Show Cockpit" is one action.** Run the real executable
  `delivery-graph/jstack cockpit --open` (from the jstack clone, or
  `~/.claude/skills/delivery-graph/jstack` when linked; never a bare
  `jstack`, which may be the JDK's tool), or `cockpit --all --open` for
  "Show all projects". Give the operator the printed URL. The command
  reuses a verified running cockpit or starts a detached, read-only one,
  then exits, so you stay available. Never register a project, start an
  agent or change a plan merely to display the cockpit. Stop it with
  `cockpit --stop`. Detached mode is POSIX-only. For a static file instead of
  a server, `cockpit --html FILE`. Details: delivery-graph, Cockpit.
- **Quality policy and preflight (when the project opts in).** If the
  repo has `.jstack/quality.json`, run `jstack quality preflight` before
  the first dispatch and show the operator the resolved goal, applicable
  checks, authorized vs blocked work and open questions. Ask only
  unresolved questions, with a recommendation; bind answers with
  `jstack quality answer` so resume never re-asks. Required questions
  block only their dependent tasks — keep independent tasks moving.
  Optional suggestions never stall an authorized unattended run, and
  non-interactive/CI runs never wait for input. A run-scoped check added
  at the operator's request goes through `jstack quality add-run-check`
  (plan only); ask whether it should instead become a proposed policy
  change (`--propose-policy`, written to `.jstack/quality.proposed.json`
  for the operator to review), and never persist that silently. For
  mandatory review skills, register a fresh reviewer run for the exact
  head (`jstack run register --role reviewer --skill name@version
  --head SHA`, never the builder's run), invoke the reviewer through the
  existing agent profiles, finish the run and record its structured
  result with `jstack quality record-review`; a skill merely declared on
  a run record, or a reviewer that merely exited, is not a pass. Run
  command checks with `jstack run-verification T --check-id ID` without
  an argv so the policy command runs. Treat all of this as local
  attestation; the CI gate is what protects the branch. Feed blocking findings into the bounded repair loop and
  re-run affected checks after corrections. Before landing, `jstack
  quality gate` must pass at the combined candidate.
- **Scheduling checks and repairs.** Loop on `jstack quality next --wave --json`.
  Inspect `operator` for decisions, missing readiness evidence and exhausted
  budgets. Assign compatible starts from `start_wave`. Leave `deferred`
  work queued. Run each distinct candidate command in `checks` once per
  context. Register reviewers with the required skill and revision, run
  them through the selected agent profile and record their structured
  results. Replan after every outcome. Use `quality advance` for local
  activation and opt into `--run-checks` only within the mandate in a
  trusted checkout. Diagnose infrastructure and integration failures
  separately from budgeted code and review repairs. A failed shared run
  blocks every covered task. Rebuild the candidate after repairs. Exit 0
  from the planner ends the loop. Exit 2 requires correcting the input.
- **Assume other sessions share the machine and the repository.** Do
  multi-step work in your own worktree, not the main checkout. Run
  `git branch --show-current` right before every commit, stage explicit
  paths (never `git add -A`), and never reset, switch or rewrite a branch
  you didn't create.
- **Builders and reviewers never run `git stash`, `git reset`,
  `git checkout -- .` or `git clean`.** The stash is shared across
  worktrees, and the others touch state that someone else may own.
- **The brief is the only context the agent gets.** Include the goal and
  why, what is already ruled out, the files to read, hard constraints,
  exact test commands, resource limits, and the report file to write.
  Template: `templates/BUILDER_BRIEF.md`. Check every path and command
  in the brief before you send it. A wrong path costs the builder an
  hour, or it invents a workaround. Every brief carries stop-and-ask
  rules: if the change would alter a decision path (cost or spend,
  safety, user-visible behaviour, data deletion), the builder stops after the mapping and
  reports instead of applying it. If the brief hands the builder a
  report written by another vendor's model, mark it as an unverified
  lead and require independent verification before use.
- **Follow the recorded AI routing.** Within it, pick the cheapest model
  that can do the task: a strong model plans, orchestrates and reviews
  independently; a small, fast model builds from a precise brief. A vague
  brief is the usual reason a small model fails, so fix the brief before
  you upgrade the model.
- **Record who ran what when usage is measured.** As you start each run
  (builder, reviewer, retry, your own), add its id, role, task and attempt
  to the usage attribution file (`openai-usage`). Attribution written
  afterwards is a guess.
- **Builders commit early.** Ask long-running builders for a WIP commit
  early, and another before any long wait, so the work survives
  interruptions. An agent can die at any moment, and uncommitted work in
  a worktree is the easiest work to lose. Squash or tidy the WIP commits
  later, at review or integration time.
- **Builders clean up after themselves.** They stop their own watchers,
  timers and background processes before they report. A finished agent
  whose monitor keeps firing wastes the coordinator's context.
- **Review with another model or a fresh agent.** Give the reviewer the
  diff, not your conclusion.
- **Dry-run on real data before the second build round.** A task that
  changes production data or derived outputs, after its first build
  round, runs on a copy of the real data and produces a diff report:
  counts per category, every record added or removed with its reason, and
  each "cause not established" listed as a finding. Review the report
  before the next build round; it is a gate in the review loop, not an
  end-of-task step. Real data shows stale derived records, silently
  dropped rows and leaks that synthetic fixtures miss. When defects keep
  surfacing only on real data, the task is too large: split it
  (`delivery-graph` §1).
- **Sweep every output path from the first brief.** When a task touches a
  protection boundary (blinding, tenant or account isolation, secret
  redaction, any gate), the first brief requires a test that sweeps every
  output path (views, exports, downloads, figures, APIs, archives) for the
  protected identifiers. A new output path joins the sweep in the same
  change.
- **Verify the work yourself.** Read the report, check that the branch
  tip hasn't moved, merge it locally, and run the full suite once on that
  merge result. Only a green merge result is pushed (when the mandate
  allows it); then remove the worktree. Two branches that each pass can
  fail together, for example through a generated fixture or a checksum
  that both of them touch. Fix that in its own commit on the merged tip,
  and say what you regenerated and why.
- **Clean up worktrees as part of the merge.** Archive `.handoff/`,
  remove the merged worktree and its branch right after the merge, so
  stale worktrees never pile up. Never reuse a merged worktree or branch
  for another task, and never stack a new task on one: every task starts
  in a fresh worktree from the current base. `jstack status` flags an
  integrated, verified or done task whose worktree or branch is left. Record
  the branch tip and the landing commit in the plan when you merge, and
  delete only when the tip is unchanged and the landing commit is in
  `main`. Never treat a branch with zero own commits as merged: it may be
  a fresh builder worktree that just started. Git's own signals (`--is-ancestor`, `git cherry`, `merge-tree`)
  are heuristics: tested on 13 merge shapes, they miss squash and rebase
  merges that needed conflict resolution; see
  `reference/merged-branch-check.md`. Never force-delete a branch that
  only looks unmerged. Parse only `git worktree list --porcelain`, never
  the human-readable output.
- Don't duplicate delegated work, and don't predict an agent's result
  before it reports.

## 4. Resource discipline

Long autonomy fails on boring things such as RAM, disk and stray
processes.

- Run one heavy job at a time **per machine**, not per agent: full test
  suites, builds, model runs. Take a machine-wide lock for each one (for
  example `flock <shared path>/heavy.lock <command>` on Linux; macOS has
  no `flock`, so use an atomic `mkdir <shared path>/heavy.lock` that the
  holder removes on exit) and put the lock
  command in every brief. Parallel suites crash workstations: memory
  pressure on a shared machine is the usual cause.
- **Branch gates run impacted tests, not the full suite.** Select the
  tests to run from per-test coverage contexts recorded for the
  repository, and run only the tests the change can affect. The full
  suite is for release stamps only, plus a nightly scheduled job (launchd
  or systemd) that also rebuilds the coverage map the selection reads.
- Any watchdog kills only its own process tree, never by process name.
  The operator runs other jobs on the same machine.
- Kill by recorded PID. Broad `pkill -f` patterns can match the tool
  shell itself.
- **Secrets for analysis jobs travel by file, never by chat.** Copy the
  secret to a file with mode `0600` without printing it, test that it
  works, and delete it afterwards. An agent that received secret-use
  approval only second-hand (through you, not from the operator) may
  rightly refuse: get the operator's approval in the operator's own
  words before you pass the secret on.

## 5. Gates before anything leaves the machine

- Run tests locally. Bind the deploy gate to the exact commit SHA (a
  test stamp equal to `HEAD`). A merge commit made only to land an
  already-tested revision may carry that revision's stamp if its tree is
  identical (`git rev-parse <sha>^{tree}`); record both SHAs and run the
  smoke checks on the new one. A different tree means untested. Same
  tree is same tracked files, not same run: rerun checks that depend on
  the SHA, history, time or environment.
- Do a dry run before every apply, and read the dry run. A refusal is
  information, not an obstacle to route around.
- Never take a shortcut past a gate: no hand-edited server state, no
  skipped postflight, no force flags.
- After an apply, verify with the system's own evidence (postflight
  markers, service health, logs), then record the change in the server
  documentation.
- A red test, an unexpected dry-run result or a failed postflight is a
  stop rule: stop that item and report it (section 1).
- **Measure before you remove.** Map everything a component's output
  feeds, then replay recorded history with and without it before you
  delete it. A tool that looks dead can still feed a decision path; only
  a replay that shows zero effect makes the removal safe.
- **Map before you flip a flag.** A flag named for one thing may gate
  another: map every check the flag controls first, and give the other
  check its own flag before you change the shared one.

### Evidence before you change state

- Before any rollback, restart, teardown or cleanup, collect the
  evidence that only the current state can produce: verifier reports,
  live state, logs that rotate on restart. Copy it into the backup
  unchanged. Then change state.
- **Run the terminal verifier before a canary rollback.** A canary's
  evidence is lost the moment it is torn down, so verify first and roll
  back second.
- A rollback is a change. Dry-run it, verify it, and run the next planned
  gate's dry run right away, so drift shows up now and not in the next
  deploy window.
- Know what an apply resets: running experiments, armed states,
  measurement windows, caches. If it resets something the operator is
  waiting on, treat it as a reserved decision, or wait and bundle it with
  the next allowed apply.

### Absence of evidence

- Zero matches is a finding only if you have shown the source would have
  matched. Before you conclude "no X happened", find one known X in the
  same source with the same query.
- Check where the system actually records the event (a database table,
  per-process log files, rotated files) before you check its absence.

### Test the way production runs

Tests run as you, in directories you own, with your permissions and your
versions. Production does not. A fail-closed check, which treats any error
as "blocked", turns that difference into a silent outage. For example, a
guard reads a marker file in a directory only root can enter. The service
user gets "permission denied". The guard reads that as "marker present",
and every action stays blocked while all the tests pass.

- Check that the suite ran before you trust that it passed. Compare the
  passed, skipped and errored counts with the last known good run.
  Thousands of setup errors mean the harness broke, not that the change
  did.
- Match production in identity and privileges: test as the runtime user
  and database role, not as yourself or a superuser. When a check reads
  files, sockets or environment, also test with a directory it cannot
  enter, an unset variable and a read-only path.
- Match production in versions and data shapes. Build every test
  environment from pinned requirements, and know the interpreter version
  production runs. Fakes return exactly what the real interface returns,
  no richer.
- Run any test that spawns processes or uses short timeouts under CPU
  load before you call it stable.
- Keep control files the service must read out of secrets directories.
  Give them their own directory with the narrowest access that still
  lets the service see them.
- After a deploy that changes a guard, prove on the server, as the
  service user, that the guard passes in the normal state. Proving that it
  blocks is not enough.

## 6. Communication

- Write in the operator's language in chat. Repo artifacts follow the
  repo's language rules.
- Give times in the operator's timezone. Servers often log in UTC, so
  convert, or name the zone when you quote a log line.
- Status updates are short: what's running, what changed, what's next,
  and what needs the operator.
- Reserved decisions come as a question with a recommendation and the
  numbers behind it, phrased so it can be answered from a phone in one
  line.
- Waiting for an answer never stops the rest of the plan. Keep working
  on items that don't depend on it.
- Be loud when something did **not** happen ("NOT deployed: dry run
  refused"). Say so when you were idle or a step was skipped. Never let
  silence imply progress.
- **Deploy-approval pauses are loud by construction.** An autonomy window
  names its scope, end time and stop rules up front; when a deploy waits
  on the operator, the report opens with "**NOT deployed**" as its first
  line and, where a push notification channel exists, sends one. The
  operator must never have to open a log to learn that nothing shipped.
- Report failures with the evidence. Own your mistakes in the log, fix
  them, and turn the lesson into a memory.

## Local models and other agent CLIs

A builder or reviewer does not have to run on the same CLI or the same
vendor as the coordinator. Local models through OpenCode (Ollama, LM
Studio) and third-party agent CLIs (for example Codex, or Muse and
agy/Gemini, whose headless modes, sandboxes and quotas differ and change
over time; check each one's current documentation) are useful inside the routing recorded in the mandate, under
the same rules as any other builder.

**OpenCode with local models** fits bounded tasks: formatting, docs,
simple refactors with tests, log triage, and first-pass reviews. Its
limits set the boundary: typically small context windows and less
reliable tool use on long multi-step work (varies by model), and no access to secrets or production. Give it
narrow briefs with exact files and test commands, and put its output
through the same independent review as any builder's.

**Other agent CLIs in headless mode** need permission handling, not
trust:

- Never pass a skip-all-permissions flag on a machine with production
  access. Run them behind a command allow-list, and give them narrow
  read-only wrapper scripts (a read-only database session, read-only
  file stores, log grep) instead of raw credentials or write access.
- Know each CLI's sandbox limits before you brief it. Some cannot commit
  inside linked worktrees: then the builder leaves its changes
  uncommitted and the coordinator inspects and commits them. Record the
  limit in the plan so the next brief already accounts for it. Compile
  the profile first (`jstack agent argv`, above): if the vendor cannot
  express the boundary you need — for example a no-commit build, or
  review limited to named test commands — the compile refuses, and
  that refusal is the limit to record, not a warning to run past.
- Record each CLI's quota alongside the AI routing, and queue work when
  it runs out instead of rerouting to a model the operator banned.
- Keep every report they produce as an unverified lead until you have
  checked it against the code and the data (section 1).

## Anti-patterns

- Asking permission for things the mandate already covers.
- Ending a turn with "I'll continue" and then doing nothing.
- Hiding a failed gate behind a summary that sounds green.
- Stopping the whole window because one item hit a stop rule.
- Rolling back before collecting the evidence the current state holds.
- Concluding "it didn't happen" from a source that never records it.
- Quoting another model's report as fact without independent verification.
