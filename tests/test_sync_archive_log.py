"""tracker/sync_archive_log.sh against real git repositories in a temp directory.

Each test builds a small "origin" holding a copy of tracker/ and an archive log, a "runner"
checkout of it as an archive run would have, and a log directory as the run would have written.
Nothing here touches the network or this repository's own git state.
"""
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tracker import archive, common

ROOT = Path(__file__).resolve().parent.parent
DAY = "2026-11-22"
LOG = f"data/archive/{DAY}.csv"


def row(url, at):
    return {"date": DAY, "store": "fox", "product_id": "1", "url": url, "sale_since": "2026-10-27",
            "result": "submitted", "job_id": "spn2-x", "submitted_at": at}


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "needs git and bash")
class SyncArchiveLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # the script calls "python" and sleeps 15 seconds between tries: give it this interpreter and no wait
        bindir = self.tmp / "bin"
        bindir.mkdir()
        for name, body in (("python", f'exec "{sys.executable}" "$@"'), ("sleep", "exit 0")):
            f = bindir / name
            f.write_text(f"#!/bin/sh\n{body}\n")
            f.chmod(f.stat().st_mode | stat.S_IEXEC)
        self.env = dict(os.environ, PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                        PYTHONDONTWRITEBYTECODE="1")   # the fixture repo has no .gitignore
        self.env.pop("ARCHIVE_LOG_DIR", None)

        self.origin = self.tmp / "origin.git"
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        seed = self.clone("seed")
        shutil.copytree(ROOT / "tracker", seed / "tracker", ignore=shutil.ignore_patterns("__pycache__"))
        common.append_csv(seed / LOG, [row("u/a", "t1")], archive.LOG_FIELDS)
        self.push(seed, "seed")
        self.runner = self.clone("runner")        # the checkout an archive run works in
        self.run_log = self.tmp / "archive-log"   # what the run wrote: the log as checked out, plus its own rows
        common.append_csv(self.run_log / f"{DAY}.csv", [row("u/a", "t1")], archive.LOG_FIELDS)

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def clone(self, name):
        self.git(self.tmp, "clone", "-q", str(self.origin), name)
        return self.tmp / name

    def push(self, repo, message):
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", message)
        self.git(repo, "push", "-q", "origin", "HEAD:main")

    def run_log_add(self, *rows):
        common.append_csv(self.run_log / f"{DAY}.csv", list(rows), archive.LOG_FIELDS)

    def other_run_pushes(self, *rows):
        """Another archive run adds rows to main after this run's checkout."""
        other = self.clone(f"other{len(list(self.tmp.iterdir()))}")
        common.append_csv(other / LOG, list(rows), archive.LOG_FIELDS)
        self.push(other, "data: archive log (other run)")

    def sync(self, log_dir="default"):
        env = dict(self.env)
        if log_dir is not None:
            env["ARCHIVE_LOG_DIR"] = str(self.run_log if log_dir == "default" else log_dir)
        return subprocess.run(["bash", "tracker/sync_archive_log.sh"], cwd=self.runner, env=env,
                              capture_output=True, text=True, timeout=120)

    def on_main(self):
        return self.git(self.origin, "show", f"main:{LOG}")

    def urls_on_main(self):
        return [line.split(",")[3] for line in self.on_main().splitlines()[1:]]

    def commits_on_main(self):
        return int(self.git(self.origin, "rev-list", "--count", "main"))

    def test_new_rows_are_committed_and_pushed(self):
        self.run_log_add(row("u/b", "t2"))
        self.assertEqual(self.sync().returncode, 0)
        self.assertEqual(self.urls_on_main(), ["u/a", "u/b"])
        self.assertEqual(self.git(self.origin, "log", "-1", "--format=%s", "main")[:18], "data: archive log ")
        self.assertEqual(self.commits_on_main(), 2)

    def test_nothing_to_do_without_a_log(self):
        self.assertEqual(self.sync(log_dir=None).returncode, 0)                  # variable not set
        self.assertEqual(self.sync(log_dir=self.tmp / "missing").returncode, 0)  # run never started
        empty = self.tmp / "empty"
        empty.mkdir()
        self.assertEqual(self.sync(log_dir=empty).returncode, 0)                 # run wrote nothing yet
        self.assertEqual(self.commits_on_main(), 1)

    def test_repeating_the_sync_adds_no_commit(self):
        self.run_log_add(row("u/b", "t2"))
        self.assertEqual(self.sync().returncode, 0)
        self.assertEqual(self.sync().returncode, 0)
        self.assertEqual(self.commits_on_main(), 2)
        self.assertEqual(self.urls_on_main(), ["u/a", "u/b"])

    def test_checkout_older_than_main_keeps_the_other_runs_rows(self):
        # the failure of 22 Nov: a queued run started from an old commit and overwrote or conflicted
        self.other_run_pushes(row("u/x", "t2"), row("u/y", "t3"))
        before = self.on_main()
        self.run_log_add(row("u/b", "t4"))
        self.assertEqual(self.sync().returncode, 0)
        self.assertTrue(self.on_main().startswith(before))   # rows already on main are untouched
        self.assertEqual(self.urls_on_main(), ["u/a", "u/x", "u/y", "u/b"])
        self.assertEqual(self.git(self.runner, "status", "--porcelain"), "")

    def test_recovers_from_a_rebase_left_half_finished(self):
        # what the old script left behind: a local commit conflicting with main, stuck mid-rebase
        self.other_run_pushes(row("u/x", "t2"))
        common.append_csv(self.runner / LOG, [row("u/b", "t3")], archive.LOG_FIELDS)
        self.git(self.runner, "commit", "-q", "-am", "local")
        self.git(self.runner, "fetch", "-q", "origin", "main")
        stuck = subprocess.run(["git", "rebase", "FETCH_HEAD"], cwd=self.runner, env=self.env, capture_output=True)
        self.assertNotEqual(stuck.returncode, 0)
        (self.runner / ".git" / "index.lock").write_text("")   # and a lock from a killed git
        self.run_log_add(row("u/b", "t3"))
        self.assertEqual(self.sync().returncode, 0)
        self.assertEqual(self.urls_on_main(), ["u/a", "u/x", "u/b"])
        self.assertFalse((self.runner / ".git" / "rebase-merge").exists())
        self.assertEqual(self.git(self.runner, "status", "--porcelain"), "")

    def test_refused_push_fails_and_the_next_sync_delivers_the_rows(self):
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
        self.run_log_add(row("u/b", "t2"))
        self.assertEqual(self.sync().returncode, 1)
        self.assertEqual(self.urls_on_main(), ["u/a"])
        hook.unlink()
        self.run_log_add(row("u/c", "t3"))
        self.assertEqual(self.sync().returncode, 0)
        self.assertEqual(self.urls_on_main(), ["u/a", "u/b", "u/c"])
        self.assertEqual(self.commits_on_main(), 2)   # the refused tries left no stray commits behind


if __name__ == "__main__":
    unittest.main()
