# Start a single local experiment from a trusted packet

Use the optional [lab coordinator](../lab_build.py) when the starting point is a small, reviewed requirements packet without its own Git history. It creates a new local repository, asks Makeitso to start one build task and runs one Codex worker. It leaves downstream work blocked for review. The existing `dispatch --dry-run` command still only previews work.

## Before running

- Use a trusted operator environment with Python 3, Git, an authenticated Codex CLI supporting the requested model and a reviewed, self-contained brief. The coordinator uses the existing Codex login. A live run consumes model capacity. Run one job at a time.
- Use only trusted, non-sensitive synthetic inputs. Review the four files and the selected binary first. They must be canonical absolute paths. The executable path must be resolved through any installation symlink.
- Supply exactly `REQUIREMENTS.md`, `Interface.md`, `Engineering.md` and `Brief.md`. Each must be a regular, nonlinked UTF-8 file of at most 64 KiB. Use identifiers like `R1` and `AC1` in the requirements. The small graph links every detected identifier to both tasks without interpreting their meaning.
- The brief must constrain all worker outputs to `candidate/`. It should name the desired evidence, ask for local tests and forbid Git changes, remote calls and production operations. The wrapper does not inspect the semantics of the brief.
- Choose a fresh output directory under an existing trusted parent. Keep it outside existing checkouts and away from any shared Git directory. Never pass a live application repository or the source requirements repository as an output.

## Start

From the Makeitso repository, after setting `PACKET` and `FRESH_OUTPUT` to the reviewed absolute paths, run

```sh
python3 delivery-graph/lab_build.py \
  --packet "$PACKET" --out "$FRESH_OUTPUT" \
  --binary "$(realpath "$(command -v codex)")" \
  --allow-isolated-git
```

The explicit opt-in permits one local seed commit containing only the reviewed packet and a scratch Git worktree. The Codex build profile requires Git write capability. The worker shares Git metadata only with this new scratch repository. The wrapper requests workspace-write, ignores local user configuration for the worker and instructs the worker to leave changes uncommitted. The CLI flags request Terra High. They do not independently attest which model served the request.

## Inspect the outcome

1. The coordinator validates the plan and verifies the ready set. It checks both the start decision and the agent decision in the dispatch response. A zero exit from the preview alone is insufficient.
2. It passes both the repository and the plan explicitly to Makeitso. The start must produce the expected branch and worktree at the local seed. The coordinator runs the checked argument list directly without a shell.
3. Inspect `dispatch.json`, `launch.json` and `evidence.json`. A successful coordinator exit reports `generated_unverified`. An early refusal can occur before any output directory exists. A later refusal records a stage in `failure.json`. Leave the failed run intact and use a new directory for the next trial.
4. Review the candidate independently, verify source hashes, compile from source and run externally controlled checks. A successful turn or files in the right place do not establish correctness. The wrapper never promotes the task, approves a pull request, integrates, pushes or deploys.

This is a convenience for trusted experiments. Snapshot checks cannot prevent or establish the absence of all writes outside the worktree or all network access. The wrapper does not claim machine-wide scheduling, production isolation, automatic retries or approval. Keep the existing review and verification flow for real implementation work.

Run the local synthetic tests without invoking a live model

```sh
python3 -m unittest discover -s delivery-graph/tests -p test_lab_build.py -v
```
