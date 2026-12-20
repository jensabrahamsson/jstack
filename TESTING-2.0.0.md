# Testing jstack 2.0.0 (final release)

Run the full regression suite from the repository root:

```sh
./run_tests.sh
```

Then repeat the earlier plans for history, in order: the
[rc1](TESTING-2.0.0-rc1.md), [rc2](TESTING-2.0.0-rc2.md) and
[rc3](TESTING-2.0.0-rc3.md) test plans, including the rc2 three-branch
proof. Use disposable Git repositories and fictional records. Also run
`python3 site/scripts/test_site_release_content.py` for the site and
documentation checks below.

## 2.0.0-specific checks

### Version surfaces agree

Run `python3 delivery-graph/jstack version` and `version --json`.
Expect one core version everywhere it is surfaced: `CORE_VERSION` in
`delivery-graph/jstack_cli.py`, the `cli`, `cockpit` and `mcp server`
rows of the version output and of the README surface table, the README
version statement, and the site's `VERSION` (read from `CORE_VERSION`
at build time, with `FALLBACK_VERSION` in `site/src/config/site.ts`
matching when the site builds without the repository). No surface may
still name a release candidate.

### Cockpit carries no v1/v2 promise text

Generate the offline example with
`python3 delivery-graph/examples/cockpit_demo.py > cockpit-demo.html`
and open it. Inspect every view's visible text: nothing in Cockpit may
promise v1 or v2 compatibility, support or migration behaviour. If a
check needs the wording, search the generated page for `v1` and `v2`
and treat any user-visible promise as a finding; internal identifiers
do not count.

### Site launch state

At launch, `PREVIEW` in `site/src/config/site.ts` must be `false`
(`PREVIEW=false`). Build the site (`npm run build` in `site/`) and
confirm the output carries no `<meta name="robots" content="noindex">`.
Confirm the header version badge, the hero badge and the Limitations
section no longer call 2.0.0 a release candidate: the label is derived
from the version's prerelease suffix, so a final version reads as a
release.

## Report

Report the exact commit, OS, Python, Git and browser versions, the
fixture and command for each check, the expected and observed states
and exit codes, and any skipped checks. Redact sensitive outputs.
