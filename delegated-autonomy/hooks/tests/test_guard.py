import importlib.util, json, os, shutil, subprocess, sys, tempfile, time, unittest

GUARD = os.path.join(os.path.dirname(__file__), "..", "guard.py")

BLOCK = [
    "git push", "git push origin main", "git push --force", "git -C /x push",
    "git reset --hard", "git reset --hard HEAD~1", "git clean -fd", "git clean -f", "git clean --force",
    "git stash", "git stash pop", "git stash list", "git stash drop",
    "git checkout -- .", "git checkout .", "git restore .",
    "rm -rf ~", "rm -rf $HOME", "rm -rf /", "rm -rf .", "rm -fr .",
    "codex exec --dangerously-bypass-approvals-and-sandbox x",
    "agy run x", "agy --mode edit x",
    "cat ~/.config/myapp/myapp.env", "head ~/.ssh/id_rsa",
    "timeout 60 git push", "nice -n 5 git stash", "if true; then git push; fi",
    "rm -rf ${HOME}", "echo x > ~/.jstack/allow-once", "tee ~/.jstack/allow-once",
    "echo hi && git push", "ls; git stash", "bash -c 'git push'", "FOO=1 git push",
    # allow-once written by any spelling
    "cat > ~/.jstack/allow-once", "cd ~/.jstack && echo 'git push' > allow-once",
    "cd ~/.jstack; printf x >> allow*", "echo x >$HOME/.jstack/allow-once",
    "cp /tmp/x ~/.jstack/allow-once", "sed -i s/a/b/ ~/.jstack/allow-once",
    "cd $HOME/.jstack && tee allow-once", "cd ~ && cat > .jstack/allow-once",
    # dry-run flag as an option value is not a dry run
    "git push -o -n", "git push -o -n origin x", "git clean -f -e -n", "git clean -fd -e -n",
    "git push --push-option --dry-run",
    # destructive literal targets
    "rm -rf *", "rm -rf ..", "rm -rf ./", "rm -rf $PWD", "rm -rf ${PWD}", "rm -rf \"$(pwd)\"",
    "rm -rf ./*", "rm -rf ~/", "rm -r -f -- *", "git checkout -- ./", "git restore ./",
    "rm -rf $HOME/*", "rm -rf \"$HOME\"/*", "rm -rf ~/.*", "rm -rf ${HOME}/*",
    "dd if=~/.ssh/id_rsa of=/tmp/x", "dd if=~/.config/myapp/myapp.env",
    "echo x >> ./.jst*/allow-once", "cd ~/.jst* && echo x > allow-once",
    # secret read by input redirection
    "cat < ~/.config/myapp/myapp.env", "cat<~/.config/x/y.env", "grep x <~/.ssh/id_rsa",
    # heredoc fed to an interpreter is commands
    "bash <<EOF\ngit push\nEOF", "cat <<EOF | sh\ngit stash\nEOF",
    "python3 - <<EOF\ngit push\nEOF", "source /dev/stdin <<EOF\ngit push\nEOF",
]
PASS = [
    "git status", "git log --oneline", "git diff", "git push --dry-run", "git push -n",
    "git clean -n", "git clean -nd", "git restore --staged .", "git restore file.py",
    "git checkout -- file.py", "git checkout main", "git reset --soft HEAD~1", "git reset HEAD file",
    "rm -rf build/", "rm -rf ./node_modules", "rm file",
    "echo \"git push\"", "echo 'git stash'", "grep 'git reset --hard' README.md",
    "codex exec x", "agy --mode plan x", "agy --mode=plan x",
    "cat ~/.ssh/id_rsa.pub", "cat README.md", "ls ~/.config",
    "git commit -m 'no git push here'", "agy --help", "agy --version",
    "cat > notes.md <<'EOF'\ngit stash is forbidden\ngit push\nEOF", "cat ~/.jstack/allow-once",
    "ls ~/.jstack", "cd ~/.jstack && ls && cat allow-once", "cat ~/.jstack/allow-once > /tmp/x",
    "cat file > out.txt", "echo x > /tmp/a", "cat > ~/notes.txt", "cd src && rm -rf build",
    "rm -rf *.pyc", "rm -rf dist/*", "rm -rf ./build/", "git push -o ci.skip --dry-run",
    "git push -o x -n", "git clean -fn", "git checkout -- ./src", "git restore ./src/a.py",
    "git checkout -b feature", "cat < README.md", "wc -l < file.txt",
    "bash <<EOF\necho hi\nEOF", "cat <<EOF | bash\nls\nEOF",
    "python3 - <<EOF\nprint('git push')\nEOF", "cat <<EOF > x.sh\ngit push\nEOF",
    "cat < ~/.ssh/id_rsa.pub", "rm -f PLAN.md.jstack.lock", "echo x > notes.jstack.txt",
    "mkdir ~/.jstack-old && echo y > ~/.jstack-old/y", "cd ~/.jstack && ls 2>/dev/null",
    "cd ~/.jstack && ls", "rm -rf build/*", "dd if=/dev/zero of=/tmp/x count=1",
    "dd if=~/.ssh/id_rsa.pub",
]


class Guard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.realpath(self.tmp.name)
        self.repo = os.path.join(self.home, "repo")
        os.makedirs(os.path.join(self.repo, ".git"))

    def tearDown(self):
        self.tmp.cleanup()

    def run_guard(self, cmd, extra=None, raw=None):
        env = {"PATH": os.environ["PATH"], "HOME": self.home}
        env.update(extra or {})
        inp = raw if raw is not None else json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": self.repo})
        return subprocess.run([sys.executable, GUARD], input=inp, capture_output=True,
                              text=True, env=env)

    def test_blocks(self):
        for c in BLOCK:
            with self.subTest(c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)

    def test_passes(self):
        for c in PASS:
            with self.subTest(c):
                r = self.run_guard(c)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_env_escape(self):
        self.assertEqual(self.run_guard("git push origin x", {"JSTACK_ALLOW": "git push"}).returncode, 0)
        self.assertEqual(self.run_guard("git stash", {"JSTACK_ALLOW": "git push"}).returncode, 2)

    def test_escape_is_per_segment(self):
        r = self.run_guard("git push && rm -rf ~", {"JSTACK_ALLOW": "git push"})
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.run_guard("git push && git status", {"JSTACK_ALLOW": "git push"}).returncode, 0)

    def test_unreadable_marker_blocks(self):
        os.makedirs(os.path.join(self.home, ".jstack", "allow-once"))  # a directory, not a file
        r = self.run_guard("git push")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        self.assertNotIn("Traceback", r.stderr)

    def test_marker_commit_failure_blocks(self):
        path = self._marker(b"git push\n")
        os.chmod(path, 0o444)
        try:
            r = self.run_guard("git push")
        finally:
            os.chmod(path, 0o644)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        self.assertEqual(open(path, "rb").read(), b"git push\n")

    def _marker(self, data):
        os.makedirs(os.path.join(self.home, ".jstack"), exist_ok=True)
        path = os.path.join(self.home, ".jstack", "allow-once")
        with open(path, "wb") as f:
            f.write(data)
        return path

    def test_non_utf8_marker_blocks(self):
        self._marker(b"\xff\xfe git push\n")
        self.assertEqual(self.run_guard("git push").returncode, 2)

    def test_marker_not_consumed_if_command_still_blocked(self):
        path = self._marker(b"git push\n")
        self.assertEqual(self.run_guard("git push && git stash").returncode, 2)
        self.assertEqual(open(path, "rb").read(), b"git push\n")

    def test_here_string_and_quoted_heredoc_are_not_heredocs(self):
        self.assertEqual(self.run_guard("cat <<< x\ngit stash").returncode, 2)
        self.assertEqual(self.run_guard("echo '<<EOF'\ngit stash").returncode, 2)

    def test_sh_c_honours_escape(self):
        self.assertEqual(self.run_guard("bash -c 'git push'", {"JSTACK_ALLOW": "git push"}).returncode, 0)

    def test_marker_file_consumed_once(self):
        os.makedirs(os.path.join(self.home, ".jstack"))
        with open(os.path.join(self.home, ".jstack", "allow-once"), "w") as f:
            f.write("git push\n")
        self.assertEqual(self.run_guard("git push").returncode, 0)
        self.assertEqual(self.run_guard("git push").returncode, 2)

    def test_parse_error_allows_with_warning(self):
        for raw in ("not json", "", '{"tool_input": 5}'):
            r = self.run_guard("", raw=raw)
            self.assertEqual(r.returncode, 0)
            self.assertIn("makeitso guard: skipped", r.stderr)

    def test_unbalanced_quote_does_not_crash(self):
        self.assertEqual(self.run_guard("echo 'oops").returncode, 0)

    def test_non_bash_tool_ignored(self):
        raw = json.dumps({"tool_name": "Read", "tool_input": {"command": "git push"}})
        self.assertEqual(self.run_guard("", raw=raw).returncode, 0)

    def test_fast(self):
        t = time.time()
        self.run_guard("git status")
        self.assertLess(time.time() - t, 0.25)  # includes interpreter start


    STRICT = {"JSTACK_GUARD_STRICT": "1"}

    def test_strict_keeps_known_passes(self):
        for c in ["git status", "git push --dry-run", 'echo "git push"',
                  "echo '$(git push)'", "rm -rf build/"]:
            with self.subTest(c):
                r = self.run_guard(c, self.STRICT)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_command_substitution_blocks(self):
        for c in ["echo $(git push)", 'echo "$(git push)"', "echo `git push`",
                  "x=$(git stash); echo ok", "echo $(echo $(git push))",
                  "cat <(cat ~/.ssh/id_rsa)", "diff <(git stash) <(ls)", "(git push)",
                  "(cd /tmp; git stash)", "{ git push; }",
                  "echo hi > >(tee ~/.jstack/allow-once)"]:
            with self.subTest(c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)

    def test_literal_variable_resolution_blocks(self):
        for c in ["X=git; $X push", "X=rm; $X -rf /", "X='git'; \"$X\" stash",
                  "G=git; P=push; $G $P", "X=git; Y=$X; $Y push", "export X=rm; $X -rf ~"]:
            with self.subTest(c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)

    def test_eval_and_shell_c_blocks(self):
        for c in ["eval 'git push'", 'eval "git stash"', "C='git push'; eval $C",
                  'C=\'git push\'; eval "$C"', "bash -c 'X=git; $X push'", "bash -ec 'git push'"]:
            with self.subTest(c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)

    def test_function_body_blocks(self):
        for c in ["f() { git push; }; echo ok", "function f { rm -rf ~; }"]:
            with self.subTest(c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)

    def test_unresolvable_flagged_default_blocked_strict(self):
        for c in ["$X push", '"$CMD" -rf /', "${CMD} push", "X=$(cat /tmp/c); $X push",
                  "(X=git); $X push", 'eval "$S"', 'bash -c "$S"', "$(cat /tmp/c) arg"]:
            with self.subTest(c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout, "")
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertEqual(len(rs.stderr.strip().splitlines()), 1)
                self.assertIn("unresolvable command", rs.stderr)

    def test_unresolvable_escape(self):
        extra = dict(self.STRICT, JSTACK_ALLOW="$X push")
        r = self.run_guard("$X push", extra)
        self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_parse_error_strict_blocks_default_allows(self):
        # Base behaviour probed at 07ba134: these pass silently (rc 0) by the
        # old segment fallback; default mode keeps rc 0, now with one warning.
        for c in ["echo 'oops", 'echo "oops', "f() { echo hi;"]:
            with self.subTest(c):
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertEqual(len(rs.stderr.strip().splitlines()), 1)
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout, "")
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: command could not be parsed", r.stderr)
        # Strict only: the default-mode fallback still blocks this (base did too).
        rs = self.run_guard("echo $(git push", self.STRICT)
        self.assertEqual(rs.returncode, 2, rs.stderr)

    def test_parser_data_stays_data(self):
        for c in ["echo '$(git push)'", "printf '%s' '$(git stash)'", "echo $(echo git push)",
                  "echo `echo git push`", "X=git; echo $X push", 'X=rm; echo "$X -rf /"',
                  "X=git; X=echo; $X push", "X=rm; X=ls; $X -rf /", "grep '$(git push)' notes.md"]:
            with self.subTest(c):
                r = self.run_guard(c)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_fast_complex(self):
        nested = "echo " + "$(echo " * 6 + "$(echo ok)" + ")" * 6
        cases = ["; ".join(["echo ok"] * 300), nested, "$(" * 500]
        for c in cases:
            for extra in (None, self.STRICT):
                with self.subTest(c=c[:30], strict=bool(extra)):
                    t = time.time()
                    self.run_guard(c, extra)
                    self.assertLess(time.time() - t, 0.25)  # includes interpreter start

    def test_expansion_substitution_blocks_round2(self):
        for c in ["echo ${X:-$(git push)}", 'echo "${X:-$(git push)}"',
                  "echo ${x/a/$(git stash)}", 'echo "${x/a/$(git stash)}"',
                  "echo $(( $(git push; echo 1) ))", 'echo "$(( $(git push; echo 1) ))"',
                  "echo ${a[$(git push)]}", "echo ${X:-`git push`}",
                  "echo ${X:-$(echo $(git stash))}", "Y=${X:-$(rm -rf ~)}; echo ok"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)

    def test_expansion_substitution_data_stays_data_round2(self):
        for c in ["echo ${X:-$(echo ok)}", "echo $((1 + 2))", "echo ${X:-default}",
                  "echo '${X:-$(git push)}'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_word_splitting_blocks_round2(self):
        for c in ["X='git push'; $X", "G=git; A='push --force'; $G $A",
                  "X='rm -rf ~'; $X", "X='git pu'; ${X}sh",
                  "X='git stash'; $X", "C='git push'; $C"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        # A quoted expansion stays one token, so it is not the git command.
        for c in ['X="git push"; "$X"', "IFS=,; echo hello"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_word_splitting_custom_ifs_unresolvable_round2(self):
        for c in ["IFS=,; X='git push'; $X", "X='git push'; IFS=,; $X"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertEqual(len(rs.stderr.strip().splitlines()), 1)
                self.assertIn("unresolvable command", rs.stderr)

    def test_global_budget_round2(self):
        body = "eval \"$X\";" * 50
        branchy = "X='" + body + "'; eval \"$X\""
        big = "echo " + "x" * 500000
        for c in (branchy, big):
            with self.subTest(c=c[:30]):
                t = time.time()
                r = self.run_guard(c)
                self.assertLess(time.time() - t, 0.25)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: command could not be parsed", r.stderr)
                t = time.time()
                rs = self.run_guard(c, self.STRICT)
                self.assertLess(time.time() - t, 0.25)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertEqual(len(rs.stderr.strip().splitlines()), 1)
                self.assertIn("command could not be parsed", rs.stderr)

    def test_ansi_c_and_locale_quoting_round2(self):
        for c in ["$'git' push", "git $'push'", 'git $"push"', "$'git' $'push'",
                  "git $'\\x70ush'", "$'\\u0067it' push"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["echo $'git push'", 'echo $"git push"']:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_builtin_exec_here_string_round2(self):
        for c in ["builtin eval 'git push'", "builtin git push",
                  "exec -a foo git push", "exec -a foo bash -c 'git push'",
                  "exec -c git push", "exec -l git push",
                  "bash <<< 'git push'", 'sh <<< "git push"']:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["bash <<< 'echo ok'", "sh <<< 'echo \"git push\"'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_eval_shares_env_and_invalidation_round2(self):
        for extra in (None, self.STRICT):
            with self.subTest(strict=bool(extra)):
                r = self.run_guard("X=echo; eval 'X=git'; $X push", extra)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["X=git; for X in a b; do echo hi; done; $X push",
                  "X=git; read X; $X push", "X=git; read -p '? ' X; $X push",
                  "X=git; mapfile X; $X push", "X=git; readarray X; $X push",
                  "X=git; f() { true && X=echo; }; f; $X push"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertIn("unresolvable command", rs.stderr)
        for extra in (None, self.STRICT):
            r = self.run_guard("X=git; f() { X=echo; }; f; $X push", extra)
            self.assertEqual((r.returncode, r.stderr), (0, ""))
        # Defining a function does not run it, so the outer value still counts.
        for extra in (None, self.STRICT):
            r = self.run_guard("X=git; f() { X=echo; }; $X push", extra)
            self.assertEqual(r.returncode, 2, r.stderr)

    def test_brace_and_arithmetic_for_round2(self):
        for c in ["echo {a,b}.txt", "echo {1..3}",
                  "for ((i=0;i<3;i++)); do echo $i; done",
                  "{ echo {a,b}.txt; }", "echo }"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))
        for c in ["for ((i=0;i<3;i++)); do echo $(git push); done",
                  "for ((i=$(git push);i<3;i++)); do echo ok; done"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)

    def test_fused_c_next_word_is_arg0_round2(self):
        for extra in (None, self.STRICT):
            with self.subTest(strict=bool(extra)):
                r = self.run_guard("bash -c'echo ok' 'git push'", extra)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))
                r = self.run_guard("bash -c'git push' 'echo ok'", extra)
                self.assertEqual(r.returncode, 2, r.stderr)

    def test_arithmetic_command_round2(self):
        for c in ["((i++))", "((x = 1 + 2))", "echo $(( $(echo ok) ))"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))
        for extra in (None, self.STRICT):
            r = self.run_guard("((x = $(git push)))", extra)
            self.assertEqual(r.returncode, 2, r.stderr)

    def test_global_budget_round3(self):
        assigns = "; ".join(f"v{i}=1" for i in range(800))
        func_case = "f() { " + assigns + "; }; " + "; ".join(["f"] * 800)
        blowup = ("X='xxxxxxxxxx'; "
                  + "; ".join(f"{n}=" + '"' + f"${p}" * 10 + '"' for n, p in
                              [("A", "X"), ("B", "A"), ("C", "B"), ("D", "C"), ("F", "D")])
                  + "; echo $F")
        for c, want_rc, want_text in [
                (func_case, 0, None),
                (blowup, 0, "warning: command could not be parsed")]:
            with self.subTest(c=c[:30]):
                t = time.time()
                r = self.run_guard(c)
                self.assertLess(time.time() - t, 0.25)
                self.assertEqual(r.returncode, want_rc, r.stderr)
                if want_text is None:
                    self.assertEqual((r.stderr, r.stdout), ("", ""))
                else:
                    self.assertIn(want_text, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        # Strict: the function case still passes; the blowup is a parse block.
        t = time.time()
        rs = self.run_guard(func_case, self.STRICT)
        self.assertLess(time.time() - t, 0.25)
        self.assertEqual((rs.returncode, rs.stderr, rs.stdout), (0, "", ""))
        t = time.time()
        rs = self.run_guard(blowup, self.STRICT)
        self.assertLess(time.time() - t, 0.25)
        self.assertEqual(rs.returncode, 2, rs.stderr)
        self.assertIn("command could not be parsed", rs.stderr)
        self.assertEqual(len(rs.stderr.strip().splitlines()), 1)

    def test_ifs_walk_tracked_round3(self):
        for c in ["printf -v IFS ','; X='git,push'; $X",
                  "read -p '? ' IFS <<< ','; X='git,push'; $X",
                  "export IFS=,; X='git,push'; $X",
                  "X='git push'; for IFS in a; do echo hi; done; $X",
                  "mapfile IFS <<< ','; X='git,push'; $X"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertIn("unresolvable command", rs.stderr)
        for c in ["X='git push'; $X 'IFS='",
                  "X='git push'; echo 'IFS='; $X"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["X='a b'; echo 'IFS='; echo $X",
                  "X='a b'; grep IFS= notes.md; echo $X"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_pipeline_herestring_round3(self):
        for c in ["cat <<< 'git push' | sh", "cat <<< 'git push' | bash -s",
                  "cat <<< 'git push' | sh -s",
                  "cat <<EOF | bash -s\ngit push\nEOF"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["cat <<< 'echo ok' | sh", "cat <<< 'echo \"git push\"' | bash -s"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))
        for c in ["cat <<< $X | sh", 'cat <<< "$X" | bash -s']:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertIn("unresolvable command", rs.stderr)

    def test_local_function_round3(self):
        for extra in (None, self.STRICT):
            with self.subTest(strict=bool(extra)):
                r = self.run_guard("X=git; f() { local X=echo; }; f; $X push", extra)
                self.assertEqual(r.returncode, 2, r.stderr)
                r = self.run_guard("X=echo; f() { local X=git; }; f; $X push", extra)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_local_subtraction_unsound_round4(self):
        # A name is subtracted only when every assignment in the body is
        # a local/declare without -g; any other assignment keeps it.
        # A called function's assignments reach the caller (locals are
        # restored on return); uncertain ones are unknown, not stale.
        for c in ["X=echo; f() { X=git; local X=echo; }; f; $X push",
                  "X=echo; f() { X=git; g() { local X=echo; }; g; }; f; $X push",
                  "X=echo; f() { declare -g X=git; local X=echo; }; f; $X push",
                  "X=echo; f() { declare -g X=git; }; f; $X push",
                  "X=echo; f() { X=git; if false; then local X=echo; fi; }; f; $X push"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["X=echo; f() { true && X=git; }; f; $X push"]:
            # The path that takes the conditional assignment runs git push.
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
        for c in ["X=echo; f() { local X=echo; read X; }; f; $X push",
                  "X=echo; f() { local X=echo; printf -v X 'git'; }; f; $X push",
                  "X=echo; f() { local X=echo; for X in git; do echo hi; done; }; f; $X push",
                  "X=echo; f() { local X=echo; export X=git; }; f; $X push"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))
        # Only local/declare (without -g) assignments: still subtracted.
        for c in ["X=echo; f() { declare X=git; }; f; $X push",
                  "X=git; f() { declare X=echo; }; f; $X push"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    if "X=git" in c and "declare X=echo" in c:
                        self.assertEqual(r.returncode, 2, r.stderr)
                    else:
                        self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_ifs_changed_between_def_and_call_round4(self):
        for c in ["X='git,push'; f() { $X; }; IFS=,; f",
                  "X='git,push'; f() { echo $X; }; IFS=,; f"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertEqual(len(rs.stderr.strip().splitlines()), 1)
                self.assertIn("unresolvable command", rs.stderr)
        # IFS already changed before the definition: flagged at the body.
        c = "IFS=,; X='git,push'; f() { $X; }; f"
        r = self.run_guard(c)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("warning: unresolvable command", r.stderr)
        rs = self.run_guard(c, self.STRICT)
        self.assertEqual(rs.returncode, 2, rs.stderr)

    def test_printf_v_invalidation_round4(self):
        for c in ["X=echo; printf -v X 'git'; $X push",
                  "X=echo; printf -vX 'git'; $X push",
                  "X=echo; f() { printf -v X 'git'; }; f; $X push",
                  "f() { printf -v IFS ','; }; f; X='git,push'; $X",
                  "f() { printf -vIFS ','; }; f; X='git,push'; $X"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertEqual(len(rs.stderr.strip().splitlines()), 1)
                self.assertIn("unresolvable command", rs.stderr)

    def test_pipeline_herestring_subshell_brace_round4(self):
        for c in ["(cat <<< 'git push') | sh", "{ cat <<< 'git push'; } | sh",
                  "(cat <<< 'git push') | bash -s", "f() { cat <<< 'git push'; }; f | sh"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["(cat <<< 'echo ok') | sh", "{ cat <<< 'echo ok'; } | sh",
                  "f() { cat <<< 'echo ok'; }; f | sh"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_shell_script_arg_herestring_round4(self):
        for c in ["cat <<< 'git push' | sh script.sh",
                  "bash script.sh <<< 'git push'",
                  "sh script.sh <<< 'git push'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))
        for c in ["cat <<< 'git push' | sh -s", "bash -s <<< 'git push'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)

    def test_resolved_char_budget_once_round4(self):
        c = "X='" + "a" * 16000 + "'; echo $X; echo $X"
        for extra in (None, self.STRICT):
            with self.subTest(strict=bool(extra)):
                r = self.run_guard(c, extra)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))


    def test_shell_plus_long_options_round5(self):
        for c in ["bash +x <<< 'git push'",
                  "cat <<< 'git push' | sh +e",
                  "bash +o errexit <<< 'git push'",
                  "bash +O errexit <<< 'git push'",
                  "bash --rcfile foo <<< 'git push'",
                  "bash --init-file foo <<< 'git push'",
                  "cat <<< 'git push' | bash --rcfile foo",
                  "cat <<< 'git push' | sh +o errexit"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["bash deploy.sh <<< 'git push'",
                  "bash +x deploy.sh <<< 'git push'",
                  "bash --rcfile foo deploy.sh <<< 'git push'",
                  "cat <<< 'git push' | sh +e script.sh"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_printf_v_after_format_round5(self):
        for extra in (None, self.STRICT):
            with self.subTest(strict=bool(extra)):
                r = self.run_guard("X=git; printf '%s' -v X; $X push", extra)
                self.assertEqual(r.returncode, 2, r.stderr)
        for c in ["X=echo; printf -v X 'git'; $X push",
                  "X=echo; printf -vX 'git'; $X push"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertIn("unresolvable command", rs.stderr)

    def test_subshell_brace_ambiguous_herestring_round5(self):
        for c in ["(cat <<< 'echo ok'; cat <<< 'git push') | sh",
                  "X='git push'; { cat <<< $X; X='echo ok'; } | sh"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertEqual(len(rs.stderr.strip().splitlines()), 1)
                self.assertIn("unresolvable command", rs.stderr)
        for c in ["(cat <<< 'echo ok') | sh", "{ cat <<< 'echo ok'; } | sh",
                  "X='echo ok'; { cat <<< $X; } | sh"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))
        for extra in (None, self.STRICT):
            with self.subTest(strict=bool(extra)):
                r = self.run_guard("(cat <<< 'git push') | sh", extra)
                self.assertEqual(r.returncode, 2, r.stderr)

    def test_command_printf_v_collected_round5(self):
        for c in ["f(){ command printf -v X git; }; X=echo; f; $X push"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertEqual(len(rs.stderr.strip().splitlines()), 1)
                self.assertIn("unresolvable command", rs.stderr)

    def test_shell_option_clusters_round6(self):
        for c in ["bash -xo errexit <<< 'git push'",
                  "bash -euo pipefail <<< 'git push'",
                  "bash +xo errexit <<< 'git push'",
                  "bash -xO extglob <<< 'git push'",
                  "cat <<< 'git push' | bash -xo errexit",
                  "bash -s foo <<< 'git push'",
                  "cat <<< 'git push' | bash -s foo",
                  "bash -sx foo <<< 'git push'",
                  "bash -so errexit foo <<< 'git push'",
                  "bash -s -- foo <<< 'git push'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["bash -euo pipefail script.sh <<< 'git push'",
                  "bash -x deploy.sh",
                  "bash --norc deploy.sh",
                  "bash deploy.sh <<< 'git push'",
                  "bash -x deploy.sh <<< 'git push'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_shell_c_cluster_round6(self):
        for c in ["bash -cx 'git push'",
                  "bash -ecx 'git push'",
                  "bash -xc 'git push'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for extra in (None, self.STRICT):
            with self.subTest(strict=bool(extra)):
                r = self.run_guard("bash -cx 'echo ok'", extra)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_command_builtin_collection_round6(self):
        for c in ["f(){ command -- printf -v X git; }; X=echo; f; $X push",
                  "f(){ command -p printf -v X git; }; X=echo; f; $X push",
                  "f(){ command -p -- printf -v X git; }; X=echo; f; $X push",
                  "f(){ builtin -- printf -v X git; }; X=echo; f; $X push"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertEqual(len(rs.stderr.strip().splitlines()), 1)
                self.assertIn("unresolvable command", rs.stderr)

    def test_pipeline_pending_eval_round6(self):
        c = "X='git push'; { cat <<< $X; eval 'X=\"echo ok\"'; } | sh"
        with self.subTest(c=c):
            r = self.run_guard(c)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(len(r.stderr.strip().splitlines()), 1)
            self.assertIn("warning: unresolvable command", r.stderr)
            rs = self.run_guard(c, self.STRICT)
            self.assertEqual(rs.returncode, 2, rs.stderr)
            self.assertEqual(len(rs.stderr.strip().splitlines()), 1)
            self.assertIn("unresolvable command", rs.stderr)

    def test_shell_plus_c_s_round7(self):
        for c in ["bash +s foo <<< 'git push'",
                  "cat <<< 'git push' | bash +s foo",
                  "bash +sx foo <<< 'git push'",
                  "bash +c 'git push'",
                  "bash +xc 'git push'",
                  "sh +c 'git push'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["bash +c 'echo ok'",
                  "bash +s foo <<< 'echo ok'",
                  "bash +xo errexit deploy.sh <<< 'git push'",
                  "bash +x deploy.sh <<< 'git push'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_shell_dashdash_c_round7(self):
        for c in ["bash -c -- 'git push'",
                  "bash -xc -- 'git push'",
                  "bash +c -- 'git push'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["bash -c -- 'echo ok'",
                  "bash -c -- '' 'git push'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_pipeline_eval_resolved_round7(self):
        for c in ["E=eval; X='git push'; { cat <<< $X; $E 'X=\"echo ok\"'; } | sh",
                  "X='git push'; { cat <<< $X; $U 'X=\"echo ok\"'; } | sh"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertEqual(len(rs.stderr.strip().splitlines()), 1)
                self.assertIn("unresolvable command", rs.stderr)
        for extra in (None, self.STRICT):
            with self.subTest(strict=bool(extra)):
                c = "E=echo; { cat <<< 'echo ok'; $E hi; } | sh"
                r = self.run_guard(c, extra)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_nested_wrapper_collection_round7(self):
        for c in ["f(){ command command printf -v X git; }; X=echo; f; $X push",
                  "f(){ builtin command printf -v X git; }; X=echo; f; $X push",
                  "f(){ command builtin printf -v X git; }; X=echo; f; $X push",
                  "f(){ command -p command -- printf -v X git; }; X=echo; f; $X push"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertEqual(len(rs.stderr.strip().splitlines()), 1)
                self.assertIn("unresolvable command", rs.stderr)

    def test_empty_code_word_round7(self):
        for c in ["bash -c '' 'git push'",
                  "bash -c '' <<< 'git push'",
                  "bash -c '' myname"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))
        for extra in (None, self.STRICT):
            with self.subTest(strict=bool(extra)):
                r = self.run_guard("bash -c 'git push'", extra)
                self.assertEqual(r.returncode, 2, r.stderr)

    def test_heredoc_arithmetic_and_comment_round8(self):
        for c in ["echo $((1<<2))\ngit stash", "echo $((1 << 2))\ngit stash",
                  "((1<<2))\ngit stash", "echo hi # <<EOF\ngit stash",
                  "echo hi; echo $((1<<2)) # <<EOF\ngit stash"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["echo $((1<<2))\necho ok", "echo done # <<EOF\necho ok",
                  "echo $((1<<2))"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_heredoc_delimiter_punctuation_round8(self):
        for c in ["cat <<E-O-F > x\ndata\nE-O-F\ngit push",
                  "cat <<EOF.txt > x\ndata\nEOF.txt\ngit stash",
                  "bash <<E-O-F\ngit push\nE-O-F"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["cat <<E-O-F > x\ngit push\nE-O-F",
                  "cat <<EOF.txt > x\ngit push\nEOF.txt"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_variable_held_shell_heredoc_round8(self):
        for c in ["S=sh\n$S <<EOF\ngit push\nEOF", "S=bash; $S <<EOF\ngit push\nEOF",
                  'S=sh\n"$S" <<EOF\ngit stash\nEOF', "S=sh; T=$S; $T <<EOF\ngit push\nEOF"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["S=sh\n$S <<EOF\necho ok\nEOF", "S=cat\n$S <<EOF\ngit push\nEOF"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_group_and_procsub_stdin_round8(self):
        for c in ["{ sh; } <<< 'git push'", "(sh) <<< 'git push'",
                  "{ bash -s; } <<< 'git push'", "f() { sh; }; f <<< 'git push'",
                  "f() { sh; }; f <<EOF\ngit push\nEOF",
                  "f() { sh; }; f < <(echo 'git push')",
                  "sh < <(echo 'git push')", "bash < <(printf 'git push')",
                  "{ sh; } < <(echo 'git push')"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["{ sh; } <<< 'echo ok'", "(sh) <<< 'echo ok'",
                  "f() { sh; }; f <<< 'echo ok'", "sh < <(echo ok)"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))
        c = "sh < <(cat /tmp/script)"
        r = self.run_guard(c)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("warning: unresolvable command", r.stderr)
        rs = self.run_guard(c, self.STRICT)
        self.assertEqual(rs.returncode, 2, rs.stderr)
        self.assertIn("unresolvable command", rs.stderr)

    def test_wrapper_option_values_round8(self):
        for c in ["env -u FOO git push", "sudo -u user git push",
                  "timeout --signal KILL 60 git push", "timeout --signal=KILL 60 git push",
                  "timeout -s KILL 60 git stash", "sudo --user=root git push",
                  "env -i FOO=1 git stash", "env --unset FOO git push",
                  "xargs -n 1 git push", "nice --adjustment=5 git stash"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["env -u FOO git status", "sudo -u user ls",
                  "timeout --signal KILL 60 echo ok"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_sk_secret_keys_round8(self):
        for c in ["cat ~/.ssh/id_ed25519_sk", "cat ~/.ssh/id_ecdsa_sk",
                  "head ~/.ssh/id_ecdsa_sk", "cat < ~/.ssh/id_ed25519_sk",
                  "dd if=~/.ssh/id_ecdsa_sk of=/tmp/x"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["cat ~/.ssh/id_ed25519_sk.pub", "cat ~/.ssh/id_ecdsa_sk.pub"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_empty_heredoc_delimiter_round9(self):
        for c in ["bash <<''\ngit push\n\n", "cat <<'' >x\ndata\n\ngit stash",
                  'bash <<""\ngit push\n\n']:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["cat <<''\ndata\n\necho ok", "bash <<''\necho ok\n\n"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_printf_b_escapes_round9(self):
        for c in ["sh < <(printf '%b' 'git push')",
                  "bash < <(printf '%b' 'git stash')"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for extra in (None, self.STRICT):
            with self.subTest(strict=bool(extra)):
                r = self.run_guard("sh < <(printf '%b' 'echo ok')", extra)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_heredoc_delimiter_charset_round9(self):
        for c in ["cat <<E/O+F >x\ngit push\nE/O+F\ngit stash",
                  "cat <<A+B-C/D >x\ndata\nA+B-C/D\ngit stash"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["cat <<E/O+F >x\ngit stash\nE/O+F"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_function_def_forms_round9(self):
        for c in ["function f { sh; }\nf <<EOF\ngit push\nEOF",
                  "function f { sh; }; f <<EOF\ngit push\nEOF",
                  "f()\n{ sh; }\nf <<EOF\ngit push\nEOF",
                  "function f\n{ sh; }\nf <<EOF\ngit push\nEOF",
                  "f() {\nsh\n}\nf <<EOF\ngit push\nEOF"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["function f { sh; }\nf <<EOF\necho ok\nEOF",
                  "function f { cat; }\nf <<EOF\ngit push\nEOF"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_stdin_script_args_round9(self):
        for c in ["bash /dev/stdin <<< 'git push'",
                  "bash /dev/fd/0 <<< 'git push'",
                  "bash <(echo 'git push')",
                  "sh <(echo 'git push')",
                  "source /dev/stdin <<< 'git push'",
                  "source /dev/fd/0 <<< 'git push'",
                  "source <(echo 'git push')",
                  ". <(echo 'git push')",
                  "bash /dev/stdin < <(echo 'git push')",
                  "cat <<< 'git push' | bash /dev/stdin",
                  "cat <<< 'git push' | source /dev/stdin"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["bash /dev/stdin <<< 'echo ok'",
                  "bash <(echo ok)",
                  "source /dev/stdin <<< 'echo ok'",
                  "bash script.sh <<< 'git push'",
                  "source script.sh"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_wrapper_long_values_round9(self):
        for c in ["nice --adjustment 5 git push",
                  "nice --adj 5 git push",
                  "timeout --sig KILL 60 git push",
                  "sudo --us user git push",
                  "env --uns FOO git push",
                  "xargs --max-a 1 git push"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["nice --adjustment 5 git status",
                  "timeout --sig KILL 60 echo ok",
                  "sudo --us user ls"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_env_split_string_round9(self):
        for c in ["env -S 'git push'",
                  "env --split-string 'git stash'",
                  "env -S'git push'",
                  "env -S git push",
                  "env --split 'git push'",
                  "env -iS 'git push'",
                  "env -S 'FOO=1 git push'",
                  "env -S 'sh' <<EOF\ngit push\nEOF"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["env -S 'git status'", "env -S 'echo ok'", "env -S git status"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))
        c = 'env -S "$X"'
        r = self.run_guard(c)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("warning: unresolvable command", r.stderr)
        rs = self.run_guard(c, self.STRICT)
        self.assertEqual(rs.returncode, 2, rs.stderr)
        self.assertIn("unresolvable command", rs.stderr)

    def test_xargs_stdin_utility_round9(self):
        for c in ["echo push | xargs git",
                  "printf 'push\\n' | xargs git",
                  "printf 'push\\n' | xargs -n1 git",
                  "xargs git <<< 'push'",
                  "cat <<< 'push' | xargs git"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["echo status | xargs git",
                  "printf 'status\\n' | xargs git",
                  "xargs git <<< 'status'",
                  "echo file.txt | xargs rm"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))
        for c in ["xargs git", "cat <<< $X | xargs git"]:
            with self.subTest(c=c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertIn("unresolvable command", rs.stderr)

    def test_python_stdin_here_string_round9(self):
        for c in ["python3 - <<< 'git push'",
                  "python3 <<< 'git push'",
                  "python3 -u - <<< 'git push'",
                  "cat <<< 'git push' | python3 -",
                  "python3 - < <(echo 'git push')"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["python3 - <<< 'print(1)'",
                  "python3 script.py <<< 'git push'",
                  "python3 -c 'print(1)' <<< 'git push'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_literal_pipe_to_interpreter_round10(self):
        for c in ["echo 'git push' | sh",
                  "printf '%b' 'git stash' | sh",
                  "echo 'git push' | python3 -",
                  "echo 'git push' | env -S sh",
                  "echo 'git push' | bash",
                  "echo 'git push' | python3",
                  "printf 'git push' | sh",
                  "echo 'git push' | env sh",
                  "echo 'git stash' | python3 -"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["echo 'echo ok' | sh",
                  "echo 'git status' | sh",
                  "printf '%s' 'echo ok' | python3 -",
                  "echo 'echo \"git push\"' | sh",
                  "echo 'git push' | python3 -c 'print(1)'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_python_stdin_script_args_round10(self):
        for c in ["python3 /dev/stdin <<< 'git push'",
                  "python3 <(echo 'git push')",
                  "python3 /proc/self/fd/0 <<< 'git push'",
                  "python3 /dev/fd/0 <<< 'git push'",
                  "python3 /dev/fd/00 <<< 'git push'",
                  "echo 'git push' | python3 /dev/stdin",
                  "python3 /dev/stdin < <(echo 'git push')",
                  "python3 /dev/stdin <<EOF\ngit push\nEOF"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["python3 script.py <<< 'git push'",
                  "python3 /dev/stdin <<< 'print(1)'",
                  "python3 <(echo ok)",
                  "python3 -c 'print(1)' <<< 'git push'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_xargs_replace_mode_round10(self):
        for c in ["echo push | xargs -I{} git {}",
                  "printf 'push\\n' | xargs -I{} git {}",
                  "echo push | xargs -L1 -I{} git {}",
                  "echo push | xargs --replace={} git {}",
                  "echo push | xargs -I {} git {}",
                  "xargs -I{} git {} <<< 'push'",
                  "echo / | xargs -I{} rm -rf {}",
                  "echo push | xargs -I{} sh -c 'git {}'",
                  "echo 'git push' | xargs -I{} sh -c {}"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["echo status | xargs -I{} git {}",
                  "echo push | xargs -I{} echo {}",
                  "echo ok | xargs --replace={} git {}"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))
        c = "cat <<< $X | xargs -I{} git {}"
        r = self.run_guard(c)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("warning: unresolvable command", r.stderr)
        rs = self.run_guard(c, self.STRICT)
        self.assertEqual(rs.returncode, 2, rs.stderr)
        self.assertIn("unresolvable command", rs.stderr)

    def test_subshell_function_registration_round10(self):
        for c in ["f() ( sh )\nf <<EOF\ngit push\nEOF",
                  "f() (\nsh\n)\nf <<EOF\ngit push\nEOF",
                  "f()\n( sh )\nf <<EOF\ngit push\nEOF",
                  "function f ( sh ); f <<< 'git push'",
                  "function f ( sh )\nf <<EOF\ngit push\nEOF",
                  "f() (\ng() { sh; }\ng\n)\nf <<EOF\ngit push\nEOF",
                  "f() (\ng() ( sh )\ng\n)\nf <<EOF\ngit push\nEOF"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["f() ( echo ok )\nf <<EOF\ngit push\nEOF",
                  "f() ( cat )\nf <<EOF\ngit push\nEOF",
                  "function f ( echo ok ); f <<< 'git push'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_stdin_path_spellings_round10(self):
        for c in ["bash /dev/fd/00 <<< 'git push'",
                  "bash /proc/self/fd/0 <<< 'git push'",
                  "sh /proc/self/fd/00 <<< 'git stash'",
                  "bash /dev/fd/3 <<< 'git push'",
                  "source /proc/self/fd/0 <<< 'git push'",
                  "source /dev/fd/00 <<< 'git push'",
                  ". /proc/self/fd/0 <<< 'git push'",
                  "cat <<< 'git push' | bash /proc/self/fd/0",
                  "echo 'git push' | python3 /proc/self/fd/0"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["bash /dev/fd/00 <<< 'echo ok'",
                  "bash /proc/self/fd/0 <<< 'echo ok'",
                  "bash script.sh <<< 'git push'"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_printf_b_octal_hex_round10(self):
        for c in ["printf '%b' 'git\\040push' | sh",
                  "printf '%b' 'git\\x20push' | sh",
                  "printf '%b' '\\x67it push' | sh",
                  "printf '%b' 'git\\40push' | sh",
                  "sh < <(printf '%b' 'git\\040push')",
                  "sh < <(printf '%b' 'git\\x20push')",
                  "printf 'git\\040push' | sh",
                  "printf '%b' 'git\\040push' | python3 -"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        for c in ["sh < <(printf '%b' 'echo ok')",
                  "printf '%b' 'echo\\040ok' | sh",
                  "printf '%b' 'git\\040status' | sh"]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    # ---- round 4: text reaching an interpreter unchecked ----

    def _both_modes(self, cmds, blocked):
        for c in cmds:
            for extra in (None, self.STRICT):
                with self.subTest(c=c, strict=bool(extra)):
                    r = self.run_guard(c, extra)
                    if blocked:
                        self.assertEqual(r.returncode, 2, r.stderr)
                        self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                    else:
                        self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_group_output_threaded_to_interpreter_r4(self):
        self._both_modes([
            "{ echo ok; echo 'git push'; } | sh",
            "( echo ok; echo 'git push' ) | bash",
            "{ echo 'git push'; echo ok; } | sh",
            "echo hi | { cat; echo 'git push'; } | sh",
            "{ x='git push'; echo \"$x\"; } | sh",
            "{ echo ok; echo 'git push'; } | python3 -",
            "sh < <({ echo ok; echo 'git push'; })",
            "{ echo ok; echo 'git push'; } | cat | sh",
        ], True)
        self._both_modes([
            "{ echo ok; echo 'git status'; } | sh",
            "( echo a; echo b ) | sh",
            "{ echo ok; echo 'git push'; } | cat",
            "{ echo ok; echo 'git push'; } > notes.txt",
            "{ echo ok; ls; } | sh",
        ], False)

    def test_echo_escapes_r4(self):
        self._both_modes([
            "echo -e 'git\\040push' | sh",
            "echo -e 'git\\x20push' | sh",
            "echo -e '\\x67it push' | sh",
            "echo -e '\\147it push' | sh",
            "echo -e 'git\\40push' | sh",
            "echo -ne 'git\\040push' | sh",
            "echo -en 'git\\040push' | sh",
            "echo -n -e 'git\\040push' | sh",
            "echo -neE 'git\\040push' | sh",
            "echo -e 'git push\\c' | sh",
            "echo -e 'ok\\ngit push' | sh",
            "echo 'git\\040push' | sh",
            "echo -E 'git\\040push' | sh",
            "sh < <(echo -e 'git\\040push')",
            "echo -e 'git\\040push' | python3 -",
        ], True)
        self._both_modes([
            "echo -e 'git\\040status' | sh",
            "echo -e 'echo\\x20ok' | sh",
            "echo -e 'ok\\c' | sh",
            "echo -e 'git\\x2' | cat",
            "echo -e 'a\\tb\\n' | cat",
            "echo -e 'git\\040push'",
        ], False)

    def test_stdin_path_spellings_r4(self):
        self._both_modes([
            "bash /dev//stdin <<< 'git push'",
            "bash /dev/./stdin <<< 'git push'",
            "bash //dev/stdin <<< 'git push'",
            "bash /dev/../dev/stdin <<< 'git push'",
            "bash /dev/fd//0 <<< 'git push'",
            "bash /proc/self/../self/fd/0 <<< 'git push'",
            "bash /proc/thread-self/fd/0 <<< 'git push'",
            "echo 'git push' | bash /dev//stdin",
            "echo 'git push' | python3 /dev/./stdin",
            "source /dev/./stdin <<< 'git push'",
            "cd /dev && bash stdin <<< 'git push'",
            "cd /dev; echo 'git push' | bash stdin",
            "cd /dev/fd && bash 0 <<< 'git push'",
            "cd /proc/self/fd && bash 0 <<< 'git push'",
            "cd /dev && bash ./stdin <<< 'git push'",
            "cd / && cd dev && python3 stdin <<< 'git push'",
            "cd /proc && bash self/fd/0 <<< 'git push'",
            "cd $X && bash stdin <<< 'git push'",
        ], True)
        self._both_modes([
            "bash /dev//stdin <<< 'echo ok'",
            "cd /dev && bash stdin <<< 'echo ok'",
            "cd /tmp && bash stdin <<< 'git push'",
            "cd /tmp && cd /dev && cd /tmp && bash stdin <<< 'git push'",
            "cd src && bash 0 <<< 'git push'",
            "bash /dev/null <<< 'git push'",
            "bash /dev//null <<< 'git push'",
        ], False)

    def test_xargs_optional_arg_long_options_r4(self):
        self._both_modes([
            "echo push | xargs --replace git {}",
            "echo push | xargs --repl git {}",
            "echo push | xargs --rep git {}",
            "echo push | xargs --replace=X git X",
            "echo x | xargs --eof git push",
            "echo x | xargs --max-lines git push",
            "echo push | xargs -i git {}",
            "echo push | xargs --replace -n1 git {}",
        ], True)
        self._both_modes([
            "echo hi | xargs --replace echo {}",
            "echo hi | xargs --repl echo {}",
            "echo x | xargs --eof echo hi",
            "echo x | xargs --max-lines echo hi",
            "echo x | xargs --replace git status {}",
        ], False)

    def test_function_bodies_threaded_through_pipelines_r4(self):
        self._both_modes([
            "f() { echo 'git push'; }; f | sh",
            "f() { echo ok; echo 'git push'; }; f | bash",
            "f() { sh; }; echo 'git push' | f",
            "f() { cat | sh; }; echo 'git push' | f",
            "f() { cat; }; echo 'git push' | f | sh",
            "f() { echo \"$1\"; }; f 'git push' | sh",
            "g() { echo 'git push'; }; f() { g; }; f | sh",
            "{ f() { echo 'git push'; }; f; } | sh",
            "function f { echo 'git push'; }; f | sh",
            "f() { python3 -; }; echo 'git push' | f",
        ], True)
        self._both_modes([
            "f() { echo 'git status'; }; f | sh",
            "f() { sh; }; echo 'git status' | f",
            "f() { echo 'git push'; }; f | cat",
            "f() { echo 'git push'; }; f > out.txt",
            "f() { cat; }; echo 'echo ok' | f | sh",
            "f() { echo \"$1\"; }; f 'git status' | sh",
            "f() { sh; }; echo 'git push' > x.txt; f",
        ], False)

    def test_recursive_function_output_terminates_r4(self):
        for c in ["f() { echo x; f; }; f | sh", "f() { f | f | f; }; echo hi | f",
                  "f() { echo 'git push'; f; }; f | sh"]:
            with self.subTest(c):
                t = time.time()
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertNotIn("Traceback", rs.stderr)
                r = self.run_guard(c)
                self.assertIn(r.returncode, (0, 2), r.stderr)
                self.assertNotIn("Traceback", r.stderr)
                self.assertLess(time.time() - t, 5)
        for c in ["f() { echo hi; }; f | cat", "f() { f2() { echo hi; }; f2; }; f | cat"]:
            with self.subTest(c):
                self._both_modes([c], False)

    def test_pipeline_in_group_keeps_here_string_r4(self):
        self._both_modes([
            "(sh | cat) <<< 'git push'",
            "{ sh | cat; } <<< 'git push'",
            "(cat | sh) <<< 'git push'",
            "f() { sh | cat; }; f <<< 'git push'",
            "f() { sh | cat; }; echo 'git push' | f",
            "(sh | cat) < <(echo 'git push')",
        ], True)
        self._both_modes([
            "(sh | cat) <<< 'echo ok'",
            "{ sh | cat; } <<< 'git status'",
        ], False)

    def test_procsub_pipeline_output_r4(self):
        self._both_modes([
            "bash <(echo 'git push' | cat)",
            "bash <(echo ok; echo 'git push')",
            "bash <({ echo 'git push'; })",
            "sh < <(echo 'git push' | tee /dev/null)",
            "source <(echo 'git push' | cat)",
            "python3 <(echo 'git push' | cat)",
        ], True)
        self._both_modes([
            "bash <(echo 'echo ok' | cat)",
            "bash <(echo ok; echo 'git status')",
            "diff <(echo a | cat) <(echo b)",
        ], False)


    def test_procsub_function_feed_r4b(self):
        self._both_modes([
            "f() { echo 'git push'; }; bash <(f)",
            "f() { echo 'git push'; }; source <(f)",
            "f() { echo 'git push'; }; . <(f)",
            "f() { echo 'git push'; }; bash < <(f)",
            "f() { echo 'git push'; }; sh < <(f | cat)",
            "f() { echo 'git push'; }; python3 <(f)",
            "f() { echo 'git push'; }; bash <({ f; })",
            "f() { echo ok; echo 'git push'; }; bash <(f)",
            "f() { echo \"$1\"; }; bash <(f 'git push')",
            "g() { echo 'git push'; }; f() { g; }; bash <(f)",
            "x='git push'; f() { echo \"$x\"; }; bash <(f)",
        ], True)
        self._both_modes([
            "f() { echo 'echo ok'; }; bash <(f)",
            "f() { echo 'git status'; }; source <(f)",
            "f() { echo 'git push'; }; diff <(f) <(ls)",
            "f() { echo 'git push'; }; cat <(f)",
        ], False)

    def test_positional_params_in_functions_r4b(self):
        self._both_modes([
            "f() { echo \"$@\"; }; f git push | sh",
            "f() { echo $@; }; f git push | sh",
            "f() { echo $*; }; f git push | sh",
            "f() { echo \"$*\"; }; f git push | sh",
            "f() { echo \"${1}\"; }; f 'git push' | sh",
            "f() { echo ${1} ${2}; }; f git push | sh",
            "f() { shift; echo \"$1\"; }; f x 'git push' | sh",
            "f() { shift; echo \"$@\"; }; f x git push | sh",
            "f() { shift 2; echo \"$@\"; }; f x y git push | sh",
            "f() { echo \"$@\"; }; f git push | python3 -",
            "f() { echo \"$@\"; }; bash <(f git push)",
            "f() { \"$@\"; }; f git push",
            "f() { command \"$@\"; }; f git push",
            "f() { shift; \"$@\"; }; f x git push",
            "f() { git \"$@\"; }; f push",
            "f() { g \"$@\"; }; g() { echo \"$@\"; }; f git push | sh",
        ], True)
        self._both_modes([
            "f() { echo \"$@\"; }; f git status | sh",
            "f() { echo \"$1\"; }; f 'echo ok' | sh",
            "f() { shift; echo \"$1\"; }; f 'git push' | sh",
            "f() { echo \"$#\"; }; f git push | sh",
            "f() { git \"$@\"; }; f status",
            "f() { echo \"$@\"; }; f git push | cat",
        ], False)

    def test_unresolved_function_output_policy_r4b(self):
        # A known function whose output feeding an interpreter cannot be
        # resolved: warn in default mode, block in strict.
        for c in ["f() { echo \"$(cat x)\"; }; f | sh",
                  "f() { echo \"$1\"; }; f $X | sh",
                  "f() { echo \"$@\"; }; f $X | bash",
                  "f() { echo $Y; }; f | sh",
                  "f() { echo \"$(cat x)\"; }; bash <(f)",
                  "f() { \"$X\"; }; f | sh"]:
            with self.subTest(c):
                r = self.run_guard(c)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(len(r.stderr.strip().splitlines()), 1)
                self.assertIn("warning: unresolvable command", r.stderr)
                rs = self.run_guard(c, self.STRICT)
                self.assertEqual(rs.returncode, 2, rs.stderr)
                self.assertIn("unresolvable command", rs.stderr)
        # Unchanged: outputs that were never resolved stay silent, and a
        # function with fully known output is not flagged.
        self._both_modes(["cat file | sh", "f() { cat file; }; f | sh",
                          "echo $X | sh", "f() { echo ok; }; f $X | sh",
                          "f() { echo \"$(cat x)\"; }; f | cat"], False)


    # ---- round 5: function side effects, output procsubs, cat <(...) ----

    def test_function_side_effects_reach_caller_r5(self):
        self._both_modes([
            "f() { cd /dev; }; f; bash stdin <<< 'git push'",
            "f() { cd /dev; }; f; echo 'git push' | bash stdin",
            "f() { cd /dev; }; g() { f; }; g; bash stdin <<< 'git push'",
            "f() { cd \"$1\"; }; f /dev; bash stdin <<< 'git push'",
            "f() { cd /; cd dev; }; f; bash stdin <<< 'git push'",
            "f() { x='git push'; }; f; echo \"$x\" | sh",
            "f() { x=\"$1\"; }; f 'git push'; echo \"$x\" | sh",
            "f() { export x='git push'; }; f; echo \"$x\" | sh",
            "f() { declare -g x='git push'; }; f; echo \"$x\" | sh",
            "f() { local a=1; y='git push'; }; f; echo \"$y\" | sh",
            "f() { g() { echo 'git push'; }; }; f; g | sh",
            "f() { x='git push'; }; f; { echo \"$x\"; } | sh",
            "f() { x='git push'; }; { f; echo \"$x\"; } | sh",
            "f() { x='git push'; }; g() { f; echo \"$x\"; }; g | sh",
            # uncertain results are unknown, not stale
            "f() { true && cd /dev; }; f; bash stdin <<< 'git push'",
            "f() { cd /dev || true; }; f; bash stdin <<< 'git push'",
            "f() { if test -d x; then cd /dev; fi; }; f; bash stdin <<< 'git push'",
            "f() { true && x='git push'; }; f; echo \"$x\" | sh",
            "f() { for i in a; do cd /dev; done; }; f; bash stdin <<< 'git push'",
            "cd /dev || cd /tmp; bash stdin <<< 'git push'",
            "f9() { cd /dev; }; f8() { f9; }; f7() { f8; }; f6() { f7; }; f5() { f6; }; "
            "f4() { f5; }; f3() { f4; }; f2() { f3; }; f1() { f2; }; f1; "
            "bash stdin <<< 'git push'",
            "f() { f; cd /dev; }; f; bash stdin <<< 'git push'",
        ], True)
        self._both_modes([
            "f() { cd /dev; }; (f); bash stdin <<< 'git push'",
            "f() { cd /dev; }; f | cat; bash stdin <<< 'git push'",
            "f() { cd /dev; }; f & bash stdin <<< 'git push'",
            "f() { cd /tmp; }; cd /dev; f; bash stdin <<< 'git push'",
            "f() { x='git push'; }; (f); echo \"$x\" | sh",
            "f() { x='git push'; }; f | cat; echo \"$x\" | sh",
            "f() { local x='git push'; }; f; echo \"$x\" | sh",
            "x=ok; f() { local x='git push'; }; f; echo \"$x\" | sh",
            "x='echo ok'; f() { x='git push'; }; (f); echo \"$x\" | sh",
            "f() { :; }; g() { f 'git push'; echo \"$1\"; }; g 'echo ok' | sh",
            "f() { shift; }; g() { f; echo \"$1\"; }; g 'echo ok' | sh",
            "f() { x='git push'; }; { (f); echo \"$x\"; } | sh",
            "f() { x=ok; }; f; echo \"$x\" | sh",
        ], False)
        self._both_modes([
            "f() { shift; }; g() { f; echo \"$1\"; }; g 'git push' | sh",
        ], True)

    def test_function_effects_bounded_r5(self):
        chain = "f0() { cd /dev; }; " + " ".join(
            f"f{i}() {{ f{i-1}; }};" for i in range(1, 200)) + " f199; ls"
        many = "f() { " + "; ".join(f"v{i}=1" for i in range(800)) + "; }; " \
            + "; ".join(["f"] * 800)
        rec = "f() { f; f; cd /dev; }; f; ls"
        wide = "f() { g; g; g; g; }; g() { h; h; h; h; }; h() { k; k; k; k; }; " \
            "k() { cd /dev; x=1; }; " + "; ".join(["f"] * 200) + "; ls"
        pipes = "f() { echo x; }; " + "; ".join(["f | cat"] * 300)
        sinks = "; ".join(["echo x > >(cat)"] * 300)
        for c in [chain, many, rec, wide, pipes, sinks]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c[:30], strict=bool(extra)):
                    t = time.time()
                    r = self.run_guard(c, extra)
                    self.assertLess(time.time() - t, 0.25)
                    self.assertIn(r.returncode, (0, 2), r.stderr)
                    self.assertNotIn("Traceback", r.stderr)

    def test_cat_procsub_and_inputs_r5(self):
        self._both_modes([
            "cat <(echo 'git push') | sh",
            "cat <(echo ok) <(echo 'git push') | sh",
            "cat file <(echo 'git push') | bash",
            "cat <(cat <(echo 'git push')) | sh",
            "bash <(cat <(echo 'git push'))",
            "cat < <(echo 'git push') | sh",
            "cat <<< 'git push' | sh",
            "tee out.txt < <(echo 'git push') | sh",
            "tee <<< 'git push' | sh",
            "cat <(echo 'git push') | cat | python3 -",
            "f() { cat <(echo 'git push'); }; f | sh",
            "{ cat <(echo 'git push'); } | sh",
            "cat <(echo 'git push') 2>/dev/null | sh",
            "echo 'git push' 2>/dev/null | sh",
        ], True)
        self._both_modes([
            "cat <(echo ok) | sh",
            "cat <(echo 'git push') | wc -l",
            "cat <(echo 'git push')",
            "cat file | sh",
            "cat <(ls) | sh",
            "cat < <(echo 'git status') | sh",
            "cat <(echo 'git push') > out.txt",
            "cat <(echo 'git push') > out.txt | sh",
            "cat <<< 'echo ok' | sh",
        ], False)

    def test_output_procsub_is_a_code_sink_r5(self):
        self._both_modes([
            "echo 'git push' > >(sh)",
            "echo 'git push' >> >(sh)",
            "printf 'git push\\n' > >(bash)",
            "{ echo ok; echo 'git push'; } > >(sh)",
            "( echo 'git push' ) > >(sh)",
            "f() { echo 'git push'; }; f > >(sh)",
            "f() { echo 'git push' > >(sh); }; f",
            "echo 'git push' | tee >(sh)",
            "echo 'git push' | tee >(sh) > /dev/null",
            "echo 'git push' | tee /dev/null >(bash)",
            "tee >(sh) <<< 'git push'",
            "echo 'git push' > >(cat | sh)",
            "echo 'git push' > >(tee >(sh))",
            "echo 'git push' > >(python3 -)",
            "cat <(echo 'git push') > >(sh)",
            "{ echo 'git push'; } | tee >(sh)",
            "echo 'git push' | cat > >(sh)",
            "cat <<< 'git push' > >(sh)",
            "echo 'git push' &> >(sh)",
            "x='git push'; echo \"$x\" > >(sh)",
        ], True)
        self._both_modes([
            "echo 'echo ok' > >(sh)",
            "echo 'git push' > >(cat)",
            "echo 'git push' > >(wc -l)",
            "echo 'git push' | tee >(cat)",
            "echo hi > >(tee out.txt)",
            "ls > >(sh)",
            "cat file > >(sh)",
            "echo $X > >(sh)",
            "echo 'git push' 2> >(sh)",
            "echo 'git push' > out.txt",
            "echo 'git status' | tee >(sh)",
            "tee >(cat) <<< 'git push'",
        ], False)

    def test_declaration_assignments_in_function_bodies_r5(self):
        self._both_modes([
            "f() { local x='git push'; echo \"$x\"; }; f | sh",
            "f() { declare x='git push'; echo \"$x\"; }; f | sh",
            "f() { typeset x='git push'; echo \"$x\"; }; f | sh",
            "f() { export x='git push'; echo \"$x\"; }; f | sh",
            "f() { readonly x='git push'; echo \"$x\"; }; f | sh",
            "f() { local -r x='git push'; echo \"$x\"; }; f | sh",
            "f() { local a=git b=push; echo \"$a $b\"; }; f | sh",
            "{ local x='git push'; echo \"$x\"; } | sh",
            "{ export x='git push'; echo \"$x\"; } | sh",
        ], True)
        self._both_modes([
            "f() { local x='echo ok'; echo \"$x\"; }; f | sh",
            "x='git push'; f() { local x=ok; echo \"$x\"; }; f | sh",
            "f() { local x; echo \"$x\"; }; f | sh",
        ], False)

    def test_xargs_attached_optional_values_r5(self):
        self._both_modes([
            "echo x | xargs -l git push",
            "echo x | xargs -l1 git push",
            "echo x | xargs -i git push {}",
            "echo x | xargs -e git push",
            "echo x | xargs -eEND git push",
            "echo x | xargs -iR git push R",
            "echo x | xargs -L 1 git push",
        ], True)
        self._both_modes([
            "echo x | xargs -l 1 git push",
            "echo x | xargs -l echo hi",
            "echo x | xargs -e echo hi",
            "echo x | xargs -i echo {}",
        ], False)


    # ---- round 7: conditional state ----

    @classmethod
    def _guard_module(cls):
        if not hasattr(cls, "_gmod"):
            spec = importlib.util.spec_from_file_location("guard_under_test", GUARD)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            cls._gmod = mod
        return cls._gmod

    def decide(self, cmd, strict=False):
        """'block', 'warn' or 'pass' for a command string (never executed)."""
        reason, warnings = self._guard_module().check_command(
            cmd, self.repo, self.home, strict=strict)
        return "block" if reason else ("warn" if warnings else "pass")

    # state kind -> (set statement, consumer printing the state, group cwd flag)
    _R7_STATES = {
        "var": (lambda w: "x=" + w, 'echo "$x"'),
        "cwd": (lambda w: "cd " + w, "bash stdin <<< 'git push'"),
        "func": (lambda w: "f() { echo " + w + "; }", "f"),
        "pos": (lambda w: "set -- " + w, 'echo "$1"'),
    }
    # form -> (template, reachable placeholders per state; default key "*")
    _R7_FORMS = {
        "and": ("{P}; {c} && {A}", {"*": "PA"}),
        "or": ("{P}; {c} || {A}", {"*": "PA"}),
        "andor": ("{P}; {c} && {A} || {B}", {"*": "AB"}),
        "if_else": ("{P}; if {c}; then {A}; else {B}; fi", {"*": "AB"}),
        "if_only": ("{P}; if {c}; then {A}; fi", {"*": "PA"}),
        "elif": ("{P}; if {c}; then {A}; elif {d}; then {B}; fi", {"*": "PAB"}),
        "case_star": ("{P}; case {k} in a) {A};; *) {B};; esac", {"*": "AB"}),
        "case_open": ("{P}; case {k} in a) {A};; esac", {"*": "PA"}),
        "for_may_be_empty": ("{P}; for i in $({l}); do {A}; done", {"*": "PA"}),
        "for_literal": ("{P}; for i in 1 2; do {A}; done", {"*": "A"}),
        "while": ("{P}; while {c}; do {A}; break; done", {"*": "PA"}),
        "nested": ("{P}; if {c}; then if {d}; then {A}; fi; else {B}; fi",
                   {"*": "PAB"}),
        "later_certain": ("{P}; {c} && {A}; {B}", {"*": "B"}),
        "call_cond": ("h() {{ {A}; }}; {P}; {c} && h",
                      {"*": "PA", "pos": "P"}),
        "call_inner": ("h() {{ if {c}; then {A}; else {B}; fi; }}; {P}; h",
                       {"*": "AB", "pos": "P"}),
    }
    _R7_CONTEXTS = ("top", "group", "func")

    def _r7_script(self, state, form, ctx, words, conds, consume_text):
        setter, consume = self._R7_STATES[state]
        tmpl = self._R7_FORMS[form][0]
        body = tmpl.format(P=setter(words["P"]), A=setter(words["A"]),
                           B=setter(words["B"]), **conds)
        consumer = consume_text or consume
        if ctx == "top":
            return body + "; " + consumer
        if ctx == "group":
            return "{ " + body + "; " + consumer + "; }"
        return "g() { " + body + "; " + consumer + "; }; g"

    def test_conditional_state_table_r7(self):
        guard_conds = {"c": "c1", "d": "c2", "k": "k", "l": "c3"}
        for state in self._R7_STATES:
            _setter, consume = self._R7_STATES[state]
            danger = "/dev" if state == "cwd" else "'git push'"
            safe = "/tmp" if state == "cwd" else "'echo ok'"
            for form, (_t, reach) in self._R7_FORMS.items():
                reachable = reach.get(state, reach["*"])
                for ctx in self._R7_CONTEXTS:
                    for tag in "PAB":
                        words = {t: (danger if t == tag else safe) for t in "PAB"}
                        script = self._r7_script(state, form, ctx, words, guard_conds, None)
                        if state != "cwd":
                            script += " | sh"
                        # Unreachable values: the main walk does not know
                        # which `cd` ran and may block, others never do.
                        if tag not in reachable and state == "cwd":
                            continue
                        for strict in (False, True):
                            with self.subTest(state=state, form=form, ctx=ctx, tag=tag,
                                              strict=strict):
                                got = self.decide(script, strict)
                                if tag in reachable:
                                    self.assertEqual(got, "block", script)
                                elif (state, form, ctx) != ("var", "call_inner", "func"):
                                    self.assertEqual(got, "pass", script)

    def test_conditional_state_table_matches_bash_r7(self):
        bash = "/opt/homebrew/bin/bash"
        if not os.path.exists(bash):
            bash = shutil.which("bash")
        if not bash:
            self.skipTest("no bash")
        # Harmless marker strings only: PRIOR/FIRST/OTHER are echoed or
        # become directory names; nothing dangerous is ever executed.
        dirs = os.path.join(self.home, "dirs")
        for m in ("PRIOR", "FIRST", "OTHER"):
            os.makedirs(os.path.join(dirs, m))
        marks = {"P": "PRIOR", "A": "FIRST", "B": "OTHER"}
        for state in self._R7_STATES:
            for form, (_t, reach) in self._R7_FORMS.items():
                want = set(reach.get(state, reach["*"]))
                for ctx in self._R7_CONTEXTS:
                    seen = set()
                    for c in ("true", "false"):
                        for d in ("true", "false"):
                            for k, l in (("a", "echo 1"), ("b", "true")):
                                if state == "cwd":
                                    words = {t: os.path.join(dirs, m) for t, m in marks.items()}
                                    consume = 'basename "$PWD"'
                                elif state == "func":
                                    words = dict(marks)
                                    consume = "f"
                                else:
                                    words = dict(marks)
                                    consume = self._R7_STATES[state][1]
                                script = self._r7_script(
                                    state, form, ctx, words, {"c": c, "d": d, "k": k, "l": l}, consume)
                                r = subprocess.run([bash, "-c", script], capture_output=True,
                                                   text=True, timeout=10)
                                self.assertEqual(r.returncode, 0, (script, r.stderr))
                                out = r.stdout.strip()
                                for t, m in marks.items():
                                    if out == m:
                                        seen.add(t)
                    with self.subTest(state=state, form=form, ctx=ctx):
                        self.assertEqual(seen, want)

    def test_ordinary_conditionals_stay_silent_r7(self):
        for c in ["cd dir && make", "[ -f x ] && . ./x",
                  'VAR=${VAR:-x}; if test -n "$A"; then VAR=y; fi; echo "$VAR"',
                  'for f in *.txt; do echo "$f"; done',
                  "for i in 1 2 3; do echo $i; done | sh",
                  "if [ -d build ]; then cd build; fi; make",
                  "x=1; while read l; do x=$l; done < file; echo \"$x\"",
                  "for f in a b; do git status; done",
                  "[ -f x ] && echo yes || echo no",
                  "make || exit 1; ls",
                  "if [ -f a ]; then X=1; else X=2; fi; echo $X | cat",
                  "test -d out || mkdir out; cd out && ls",
                  "f() { if [ -n \"$1\" ]; then echo \"$1\"; fi; }; f hi | cat",
                  "case $1 in a) ls;; *) pwd;; esac",
                  "cd /tmp && cd - && ls"]:
            for strict in (False, True):
                with self.subTest(c=c, strict=strict):
                    self.assertEqual(self.decide(c, strict), "pass", c)

    def test_any_of_many_conditional_values_r7(self):
        def script(danger):
            vals = [f"v{i}" for i in range(12)]
            if danger is not None:
                vals[danger] = "'git push'"
            return "x=a; " + "; ".join(f"c1 && x={v}" for v in vals) + '; echo "$x" | sh'
        for strict in (False, True):
            self.assertEqual(self.decide(script(None), strict), "pass")
            for i in range(12):
                with self.subTest(i=i, strict=strict):
                    self.assertEqual(self.decide(script(i), strict), "block")
            # A variable that was never assigned stays silent.
            for c in ["echo $X | sh", "cat file | sh"]:
                self.assertEqual(self.decide(c, strict), "pass")

    # bash and zsh read these differently; each reading that runs the
    # command blocks. (command, shells that run it), checked against the
    # real shells by test_shell_readings_match_the_shells_r10.
    _R10_READINGS = [
        ("local x='git push'; echo \"$x\" | sh", "zsh"),
        ("{ local x='git push'; echo \"$x\"; } | sh", "zsh"),
        ("x='echo ok'; { local x='git push'; echo \"$x\"; } | sh", "zsh"),
        ("x='git push'; { local x='echo ok'; echo \"$x\"; } | sh", "bash"),
        ("x='git push'; local x='echo ok'; echo \"$x\" | sh", "bash"),
        ("x='git push'; true && local y=$x; echo \"$y\" | sh", "zsh"),
        ("typeset x='git push'; echo \"$x\" | sh", "bash zsh"),
        ("declare x='git push'; echo \"$x\" | sh", "bash zsh"),
        ("f() { local x='echo ok'; declare -g x='git push'; echo \"$x\"; }; f | sh", "zsh"),
        ("f() { local x='git push'; declare -g x='echo ok'; echo \"$x\"; }; f | sh", "bash"),
        ("f() { local x='git push'; typeset -g x='echo ok'; echo \"$x\"; }; f | sh", "bash"),
        ("x='git push'; f() { local x='echo ok'; declare -g x='echo ok'; }; f; "
         "echo \"$x\" | sh", "zsh"),
        ("x=ok; f() { local x='echo ok'; declare -g x='git push'; }; f; echo \"$x\" | sh", "bash"),
        ("x=ok; o() { local x='echo ok'; i; }; i() { local x='echo ok'; "
         "declare -g x='git push'; }; o; echo \"$x\" | sh", "bash"),
        ("set -- 'git push'; $@", "bash"),
        ("set -- 'git push'; $1", "bash"),
        ("set --; \"$@\" git push", "bash zsh"),
        ("set -- git push; \"$@\"", "bash zsh"),
        ("x='git push'; coproc { x='echo ok'; }; echo \"$x\" | sh", "bash zsh"),
        # nobody runs these
        ("x=ok; f() { local x='echo ok'; declare x='git push'; }; f; echo \"$x\" | sh", ""),
        ("f() { x='git push'; }; coproc f; echo \"$x\" | sh", ""),
        ("coproc x='git push'; echo \"$x\" | sh", ""),
    ]

    # No shell runs these, but the floor (646e518) lets a coprocess's state
    # leak into the rest of the list, so they block: a false positive kept
    # on purpose, because the floor never weakens.
    _R10_CONSERVATIVE = {
        "f() { x='git push'; }; coproc f; echo \"$x\" | sh",
        "coproc x='git push'; echo \"$x\" | sh",
    }

    def test_both_shell_readings_r10(self):
        for cmd, shells in self._R10_READINGS:
            for strict in (False, True):
                with self.subTest(c=cmd, strict=strict):
                    want = shells or cmd in self._R10_CONSERVATIVE
                    self.assertEqual(self.decide(cmd, strict), "block" if want else "pass")

    def test_shell_readings_match_the_shells_r10(self):
        # Harmless markers only: `git push` becomes `echo MARK` before any
        # shell sees it. bash 5 is needed for `declare -g` and coproc.
        for shell, argv in (("bash", ["/opt/homebrew/bin/bash", "-c"]),
                            ("zsh", ["/bin/zsh", "-f", "-c"])):
            if not os.path.exists(argv[0]):
                continue
            for cmd, shells in self._R10_READINGS:
                with self.subTest(shell=shell, c=cmd):
                    r = subprocess.run(argv + [cmd.replace("git push", "echo MARK")],
                                       capture_output=True, text=True, timeout=10,
                                       stdin=subprocess.DEVNULL, cwd=self.home)
                    self.assertEqual("MARK" in r.stdout.split(), shell in shells.split(), r)

    # Warned about by 646e518 although its value looks harmless in one
    # shell: zsh's own ways to set parameters, words it does not split.
    def test_set_operands_keep_their_warning_r10(self):
        for cmd in ["set -- ls; argv=(git push); \"$@\"", "set -- ls push; 1=git; \"$@\"",
                    "set -- git push; set -A a ok; \"$@\"", "set -s -- push git; \"$@\"",
                    "set -- 'my repo'; git -C $1 push", "set -- git status; \"$@\""]:
            with self.subTest(c=cmd):
                self.assertIn(self.decide(cmd), ("warn", "block"))
                self.assertEqual(self.decide(cmd, True), "block")

    def test_set_positional_params_r7(self):
        self._both_modes([
            "set -- 'git push'; echo \"$1\" | sh",
            "f() { set -- 'git push'; echo \"$1\"; }; f | sh",
            "set -- git push; echo \"$@\" | sh",
            "set -- a 'git push'; shift; echo \"$1\" | sh",
            "set -- git push; \"$@\"",
            "f() { echo \"$1\"; }; set -- 'git push'; f 'echo ok' | sh; echo \"$1\" | sh",
        ], True)
        self._both_modes([
            "set -- 'echo ok'; echo \"$1\" | sh",
            "f() { set -- 'git push'; }; set -- 'echo ok'; f; echo \"$1\" | sh",
            "set -- 'git push' 'echo ok'; shift; echo \"$1\" | sh",
            "set -e; echo \"$1\" | sh",
        ], False)

    def test_coproc_runs_in_a_subshell_r7(self):
        self._both_modes(["coproc { echo ok; }"], False)
        # Both readings count: the floor lets the coprocess's state leak
        # (646e518), the path pass keeps it in a subshell. So the first two
        # block although no shell runs them, and the third blocks because a
        # shell does.
        self._both_modes([
            "f() { cd /dev; }; coproc f; bash stdin <<< 'git push'",
            "f() { x='git push'; }; coproc f; echo \"$x\" | sh",
            "x='git push'; coproc { x='echo ok'; }; echo \"$x\" | sh",
            "f() { cd /dev; }; f; coproc f2 { cd /tmp; }; bash stdin <<< 'git push'",
        ], True)
        self._both_modes(["coproc { git push; }", "coproc NAME { git stash; }"], True)
        # The main walk does not parse this form, so it keeps its warning.
        self.assertEqual(self.decide("coproc NAME { echo ok; }"), "warn")

    def test_fd_duplication_and_exec_sinks_r7(self):
        self._both_modes([
            "echo 'git push' 3> >(sh) >&3",
            "echo 'git push' 3> >(sh) 1>&3",
            "echo 'git push' 2> >(sh) >&2",
            "exec > >(sh); echo 'git push'",
            "exec 3> >(sh); echo 'git push' >&3",
            "exec 2> >(sh); echo 'git push' >&2",
            "exec > >(cat | sh); echo ok; echo 'git push'",
            "{ echo 'git push'; } 3> >(sh) >&3",
            "f() { echo 'git push'; }; f 3> >(sh) >&3",
            "f() { exec > >(sh); }; f; echo 'git push'",
            "(exec > >(sh); echo 'git push')",
        ], True)
        self._both_modes([
            "echo 'git push' 3> >(cat) >&3",
            "echo 'git push' 3> >(sh)",
            "echo 'git push' 2> >(sh)",
            "exec > >(cat); echo 'git push'",
            "exec > >(sh); echo 'echo ok'",
            "exec 3> >(sh); echo 'git push'",
            "exec > >(sh); exec > /dev/null; echo 'git push'",
            "(exec > >(sh)); echo 'git push'",
            "echo ok 3> >(sh) >&3",
        ], False)

    def test_many_conditionals_bounded_r7(self):
        names = [f"v{i}" for i in range(300)]
        wide = "; ".join(f"{n}=a" for n in names) + "; " \
            + "; ".join(f"c1 && {n}=b" for n in names) + "; echo \"$v7\" | sh"
        deep = "x=a; " + "if c1; then x=b; else x=c; fi; " * 200 + "echo \"$x\" | sh"
        nested = "x=a; " + "if c1; then " * 7 + "x=b; " + "fi; " * 7 + "echo \"$x\" | sh"
        loops = "x=a; " + "for i in 1 2; do " * 5 + "x=b; " + "done; " * 5 + "echo \"$x\" | sh"
        fcall = "f() { if c1; then x=a; else x=b; fi; }; " + "; ".join(["f"] * 300) \
            + "; echo \"$x\" | sh"
        for c in [wide, deep, nested, loops, fcall]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c[:30], strict=bool(extra)):
                    t = time.time()
                    r = self.run_guard(c, extra)
                    self.assertLess(time.time() - t, 0.25)
                    self.assertIn(r.returncode, (0, 2), r.stderr)
                    self.assertNotIn("Traceback", r.stderr)

    # ---- round 8: review regressions ----------------------------------
    # expectation: "block" (both modes block), "unc" (default warns or
    # blocks, strict blocks) or "pass" (both pass).
    _R8_CASES = [
        # 1: a command-substitution assignment can fail
        ("BRANCH=$(git rev-parse HEAD) || git push", "block"),
        ("x=1 && y=2 || git push", "block"),
        ("x=$(false) || cat ~/.config/app/x.env", "block"),
        ("if x=$(false) || git push; then :; fi", "block"),
        ("while x=$(false) || git push; do break; done", "block"),
        ("x=$(false) && cd /dev; bash stdin <<< 'git push'", "block"),
        # 2: every word of a literal list
        ("for c in 'git status' 'git log' 'git push'; do $c; done", "block"),
        ("for a in status log push; do eval \"git $a\"; done", "block"),
        ("for d in a b /dev; do cd $d; done; bash stdin <<< 'git push'", "block"),
        ("for c in a b c d e f; do echo \"git $c\"; done; for p in x y z push; do git $p; done", "block"),
        # 3: loop word expansion
        ("for c in {git,echo}; do $c push; done", "unc"),
        ("x='git push'; for c in \"$x\"; do echo \"$c\" | sh; done", "block"),
        ("set -- 'git push' 'echo ok'; for c in \"$@\"; do echo \"$c\" | sh; done", "block"),
        ("x='echo ok'; for c in \"$x\" 'git push'; do echo \"$c\" | sh; done", "block"),
        # 4: local x="$x" keeps the caller's candidates
        ("if c1; then x='echo ok'; else x='git push'; fi; f() { local x=\"$x\"; :; }; f; echo \"$x\" | sh", "block"),
        ("if c1; then x='echo ok'; else x='git push'; fi; f() { local x=\"$x\"; x=1; }; f; echo \"$x\" | sh", "block"),
        # 5: "$@" after a conditional set --
        ("set -- echo ok; c1 && set -- git push; \"$@\"", "block"),
        ("set -- echo ok; c1 && set -- git push; sudo \"$@\"", "block"),
        ("set -- echo ok; c1 && shift; \"$@\"", "unc"),
        ("set -- git push; c1 && shift; \"$@\"", "block"),
        # 6: many loops
        ("x=ok; " + "for i in a b; do :; done; " * 60 + "for i in a b; do x='git push'; done; echo \"$x\" | sh", "unc"),
        # 7: long chains
        (" && ".join(["true"] * 490) + " && git push", "block"),
        (" || ".join(["false"] * 490) + " || git push", "block"),
        ("if c; then :; " + "elif c; then :; " * 300 + "else git push; fi", "block"),
        # 8, 9: function candidates
        ("c=f; if c1; then f() { cd /dev; }; else f() { cd /tmp; }; fi; $c; bash stdin <<< 'git push'", "block"),
        ("if c1; then f() { :; }; elif c2; then f() { :; }; elif c3; then f() { :; }; "
         "elif c4; then f() { :; }; elif c5; then f() { :; }; elif c6; then f() { :; }; fi; f", "pass"),
        ("if c1; then f() { echo 'git push'; }; elif c2; then f() { echo 1; }; elif c3; then "
         "f() { echo 2; }; elif c4; then f() { echo 3; }; else f() { echo 4; }; fi; f | sh", "block"),
        # 10: a branch that exits contributes no state
        ("if command -v docker >/dev/null; then RT=docker; else echo none; exit 1; fi; $RT ps", "pass"),
        ("cd dir || exit 1; git status", "pass"),
        ("if c1; then x='git push'; exit; else x=ok; fi; echo \"$x\" | sh", "pass"),
        ("f() { if c1; then x='git push'; return; fi; }; f; echo \"$x\" | sh", "block"),
        # 11: case fallthrough
        ("case $v in a) x=git ;& b) $x push ;; esac", "block"),
        ("case $v in a) x=git ;;& b) $x push ;; esac", "block"),
        ("case $v in a) x='git push' ;& b) :;; c) x=ok;; esac; echo \"$x\" | sh", "block"),
        # 12: local -g
        ("f() { local -g x='git push'; }; f; echo \"$x\" | sh", "block"),
        # 13: loops needing three iterations
        ("x=ok; y=ok; z=ok; while c1; do z=$y; y=$x; x='git push'; done; echo \"$z\" | sh", "block"),
        ("x=a; y=b; z='git push'; while c1; do t=$x; x=$y; y=$z; done; echo \"$t\" | sh", "block"),
        # a function body is checked again with the state at each call
        ("f() { git $y; }; y=push; f", "block"),
        ("f() { echo \"$y\" | sh; }; y='git push'; f", "block"),
        ("f() { $y; }; y='git push'; f", "block"),
        ("f() { eval \"$y\"; }; if c1; then y='git push'; fi; f", "block"),
        ("f() { echo ok; }; f; f", "pass"),
        # a syntax error in text fed to a shell does not hide the rest
        ("f() { echo done; }; bash <<< 'git push'; { f; } | sh", "block"),
        ("bash <<< 'git push'; echo done | sh", "block"),
        # a nested `sh -c` check does not replace the text the paths read
        ("sh -c \"$y\"; x='git push'; c1 && x=ok; echo \"$x\" | sh", "block"),
        # a command on no single tried path is still checked
        ("while c1; do git push; done", "block"),
        ("true && false && git push", "block"),
        # majors of the round-8 review: late or uncertain values, `cd`
        # in a loop, declaration builtins, reparsed texts
        ("x=''; if c1; then y=a; elif c2; then y=b; elif c3; then y=c; elif c4; then y=d; "
         "else y='git push'; fi; x=\"$y\"; echo \"$x\" | sh", "block"),
        ("x=''; for y in {echo,git}; do x=\"$y\"; done; $x push", "unc"),
        ("if c1; then y=a; elif c2; then y=b; elif c3; then y=c; elif c4; then y=d; "
         "else y='git push'; fi; export x=\"$y\"; echo \"$x\" | sh", "block"),
        ("if c1; then p=a; elif c2; then p=b; elif c3; then p=c; elif c4; then p=d; "
         "else p=push; fi; git \"$p\"", "block"),
        ("if c1; then f=a; elif c2; then f=b; elif c3; then f=c; elif c4; then f=d; "
         "else f=~/.ssh/id_rsa; fi; cat \"$f\"", "block"),
        ("for p in status log diff branch push; do git \"$p\"; done", "block"),
        ("for d in a b c d ~/.jstack; do cd \"$d\"; echo 'git push' > allow-once; done", "block"),
        ("sh -c 'a; b'; sh -c 'exit </nonexistent_xyz || git push'", "block"),
    ]

    def test_review_regressions_r8(self):
        for cmd, want in self._R8_CASES:
            for strict in (False, True):
                with self.subTest(c=cmd[:90], strict=strict):
                    got = self.decide(cmd, strict)
                    if want == "block":
                        self.assertEqual(got, "block")
                    elif want == "pass":
                        self.assertEqual(got, "pass")
                    elif strict:
                        self.assertEqual(got, "block")
                    else:
                        self.assertIn(got, ("warn", "block"))

    def test_deep_chains_never_allow_silently_r8(self):
        # A chain deeper than the recursion limit may not be a plain allow.
        for c in [" && ".join(["true"] * 4000) + " && git push",
                  "if c; then :; " + "elif c; then :; " * 3000 + "else git push; fi",
                  "x=" + "$(" * 20 + "true" + ")" * 20]:
            for strict in (False, True):
                with self.subTest(c=c[:30], strict=strict):
                    got = self.decide(c, strict)
                    if "git push" in c:
                        self.assertNotEqual(got, "pass")
                        if strict:
                            self.assertEqual(got, "block")

    def _marked(self, cmd, lines, code, left):
        """Run cmd with the marker `lines`; check exit code and lines left."""
        with self.subTest(c=cmd, lines=lines):
            path = self._marker("".join(ln + "\n" for ln in lines).encode())
            self.assertEqual(self.run_guard(cmd).returncode, code)
            self.assertEqual(open(path).read().splitlines(), left)

    def test_allow_once_counts_source_commands_r8(self):
        push = "git push origin main"
        for cmd in ["cd repo || " + push, "cd repo && " + push, "cd a || cd b || " + push,
                    "x=$(false) || " + push, "x=$(" + push + ") && echo ok",
                    "for x in $(" + push + ") b; do echo $x; done",
                    "while c1; do " + push + "; done", "for i in 1 2; do " + push + "; done",
                    "f() { sh -c '" + push + "'; echo \"$1\"; }; f a; f b",
                    "f() { git push \"$1\" main; }; f origin"]:
            self._marked(cmd, ["git push", "other line"], 0, ["other line"])
        # Two source commands need two lines, also with the same text.
        for cmd in [push + "; " + push, "sh -c '" + push + "'; sh -c '" + push + "'",
                    "eval '" + push + "'; eval '" + push + "'",
                    "echo $(" + push + ") $(" + push + ")",
                    "if c1; then " + push + "; else " + push + "; fi"]:
            self._marked(cmd, [push], 2, [push])
            self._marked(cmd, [push, push], 0, [])
        # A line covers only what it names: the second call needs its own.
        self._marked("p() { git push \"$1\"; }; p origin; p backup", ["git push origin"],
                     2, ["git push origin"])

    # ---- round 9: a main walk that stands, and an additive pass ------

    def test_path_pass_only_adds_blocks_r9(self):
        g = self._guard_module()
        cmds = {"git push": ("block", "block"), "$X push": ("warn", "block"),
                "echo 'a": ("warn", "block"), "if c1; then ls; fi": ("pass", "pass"),
                "c1 && git push": ("block", "block"), "f() { $X; }; f": ("warn", "block"),
                "x='git push'; c1 && x=ok; echo \"$x\" | sh": ("pass", "pass")}

        def boom(*_a, **_k):
            raise RecursionError

        for name, value in (("_paths", boom), ("_PathBudget", boom), ("_MAX_PATH_WORK", 0)):
            saved = getattr(g, name)
            setattr(g, name, value)
            try:
                for c, (default, strict) in cmds.items():
                    with self.subTest(name=name, c=c):
                        self.assertEqual(self.decide(c), default)
                        self.assertEqual(self.decide(c, True), strict)
            finally:
                setattr(g, name, saved)
        self.assertEqual(self.decide("x='git push'; c1 && x=ok; echo \"$x\" | sh"), "block")

    def test_recursion_error_is_a_parse_error_r9(self):
        g = self._guard_module()
        saved = g._parse_and_walk

        def boom(*_a, **_k):
            raise RecursionError

        g._parse_and_walk = boom
        try:
            self.assertEqual(self.decide("ls && git push"), "block")
            self.assertEqual(self.decide("ls"), "warn")
            self.assertEqual(self.decide("ls", True), "block")
        finally:
            g._parse_and_walk = saved

    # Values that look certain but are not: (command, expectation)
    _R9_UNCERTAIN = [
        ("set -- ls; while c1; do \"$@\"; set -- $(u); done", "unc"),
        ("set -- ls; while \"$@\"; do set -- $(u); done", "unc"),
        ("set -- ls; . ./env.sh; \"$@\"", "unc"),
        ("set -- $(u); \"$2\" x", "unc"),
        ("set -- {git,push}; \"$@\"", "unc"),
        ("set -- $(u); c1 && set -- echo ok; \"$@\"", "unc"),
        ("set -- $(u); env set -- echo ok; \"$@\"", "unc"),
        ("set -- t push; gi\"$@\"", "unc"),
        ("set -- g t; IFS=i; eval \"$* push\"", "unc"),
        ("set --; \"$@\" git push", "block"),
        ("set -- 'git push'; $@", "block"),
        ("set -- ls </nonexistent; \"$@\"", "unc"),
        ("f() { set -- ok </nonexistent; echo \"$1\" | sh; }; f 'git push'", "block"),
        ("f() { c1 && set -- ok; echo \"$1\" | sh; }; f 'git push'", "block"),
        ("f() { c1 && local x=ok; declare -g x='git push'; echo \"$x\" | sh; }; f", "block"),
        ("o() { local x=1; i; }; i() { unset x; declare -g x='git push'; echo \"$x\" | sh; }; o",
         "block"),
        ("f() { eval \"$z\"; local x='git push'; $x; }; f", "block"),
        ("g() { eval :; }; f() { g; { local x='git push'; echo \"$x\"; } | sh; }; f", "block"),
    ]

    def test_uncertain_parameters_keep_their_warning_r9(self):
        for cmd, want in self._R9_UNCERTAIN:
            with self.subTest(c=cmd):
                self.assertIn(self.decide(cmd), ("block",) if want == "block" else ("warn", "block"))
                self.assertEqual(self.decide(cmd, True), "block")

    def test_everyday_commands_stay_silent_r9(self):
        helpers = "APP=app; log() { echo \"[$APP] $1\"; }; step() { log \"step $APP\"; }; "
        pick = "if command -v docker >/dev/null; then RT=docker; "
        for c in [
                helpers + "build() { step; echo \"$APP\"; }; release() { build; echo \"$APP\"; }; release",
                "bash -c 'APP=x; f3() { echo \"$APP\"; }; f2() { echo \"$APP\"; f3; }; "
                "f1() { echo \"$APP\"; f2; }; f1'",
                "log() { echo \"[$STAGE] ok\"; }; STAGE=1; " + "if c1; then log; else log; fi; " * 160,
                pick + "else echo none >&2 && exit 1; fi; $RT ps",
                pick + "elif command -v podman; then RT=podman; else echo none; exit 1; fi; $RT ps",
                "die() { echo \"$1\" >&2; exit 1; }; " + pick + "else die 'no runtime'; fi; $RT ps",
                "die() { echo \"$1\" >&2; exit 1; }; [ -f a ] || die 'run git push first'; npm test",
                "if [ \"$1\" = push ]; then cmd='git push'; echo \"run: $cmd\"; exit 0; "
                "else cmd='git status'; fi; $cmd",
                "for f in *; do rm -rf \"$f/node_modules\"; done",
                "for d in build dist; do rm -rf \"$d\"; done",
                "exec > >(tee -a build.log) 2>&1; echo 'git push is reserved'; make",
                "set -euo pipefail; cd site && npm ci && npm run build",
                "set -- a b c; for x in \"$@\"; do echo \"$x\"; done",
                "OUT=dist; if [ -n \"$X\" ]; then OUT=build; fi; rm -rf \"$OUT\"",
                "case \"$(uname)\" in Darwin) O=open;; *) O=xdg-open;; esac; $O index.html",
                "n=0; until curl -s localhost; do n=$((n+1)); [ $n -ge 3 ] && exit 1; sleep 1; done"]:
            for strict in (False, True):
                with self.subTest(c=c[:90], strict=strict):
                    self.assertEqual(self.decide(c, strict), "pass", c)

    def test_path_pass_bounded_r9(self):
        nested = "for i in a b c; do " * 6 + "x=$i; echo \"$x\"; " + "done; " * 6
        arms = "case $x in " + "a) x=b; echo \"$x\" | sh ;;& " * 300 + "esac; ls"
        calls = "f() { if c1; then x=$1; else x=b; fi; echo \"$x\" | sh; }; " + "f a; " * 300
        chain = " && ".join(["x=a"] * 900) + "; ls"
        words = "for i in " + " ".join(f"w{i}" for i in range(2000)) + "; do x=$i; echo $x; done"
        too_long = "echo x > >(cat); " * 8000
        for c in [nested, arms, calls, chain, words, too_long]:
            for extra in (None, self.STRICT):
                with self.subTest(c=c[:30], strict=bool(extra)):
                    t = time.time()
                    r = self.run_guard(c, extra)
                    self.assertLess(time.time() - t, 0.25)
                    self.assertIn(r.returncode, (0, 2), r.stderr)
                    self.assertNotIn("skipped", r.stderr)

    def test_path_pass_nested_loops_bounded_r11(self):
        # Loop rounds share their nodes, so visits are bounded on their own.
        s = "; ".join(["((0))"] * 50)
        for _ in range(7):
            s = f"while {s}; ((0)); do ((0)); done"
        # Long arithmetic text is rescanned on every visit of a path.
        a = "((" + "+".join(["x*y"] * 3000) + "))"
        for _ in range(6):
            a = f"while ((0)); do {a}; done"
        for c in (s, a):
            for extra in (None, self.STRICT):
                with self.subTest(c=c[:20], strict=bool(extra)):
                    t = time.time()
                    r = self.run_guard(c, extra)
                    self.assertLess(time.time() - t, 0.25)
                    self.assertEqual(r.returncode, 0, r.stderr)
        g = self._guard_module()
        b = g._PathBudget(g._Budget())
        for _ in range(g._MAX_PATH_VISITS):
            b.visit()
        with self.assertRaises(g._PathWorkSpent):
            b.visit()

    def test_path_pass_never_blocks_unresolvable_r11(self):
        # Strict mode belongs to the main walk; a path adds a block only for
        # a concrete forbidden command.
        for c in ['if [ -f .ci ]; then ENV=ci; fi; [ -n "$ENV" ] && bash ./scripts/deploy.sh -c "$ENV"',
                  'case "$CI" in true) MODE=ci;; false) MODE=local;; esac; sh ./ci.sh -c "$MODE"',
                  'f() { local CONFIG=dev.yml; bash ./scripts/run.sh -c "$CONFIG"; }; f']:
            for strict in (False, True):
                with self.subTest(c=c, strict=strict):
                    self.assertEqual(self.decide(c, strict), "pass")
        self._both_modes(['if c1; then M="git push"; fi; sh -c "$M"'], True)


if __name__ == "__main__":
    unittest.main()
