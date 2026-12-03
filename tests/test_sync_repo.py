#!/usr/bin/env python3
"""Exercise deployment against local Git repositories without network access."""

import os
import json
import errno
import pty
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / ".deploy/sync_repo_from_git.sh"
NEWER_VERSION = "99.0.0"


def script_version():
    """Return SCRIPT_VERSION from the tested script."""
    match = re.search(r'^SCRIPT_VERSION="([^"]+)"', SCRIPT.read_text(), re.MULTILINE)
    if not match:
        raise AssertionError("SCRIPT_VERSION not found in the script")
    return match.group(1)


def script_with_version(version):
    """Return the script text with SCRIPT_VERSION replaced by ``version``."""
    text, replaced = re.subn(r'SCRIPT_VERSION="[^"]+"',
                             f'SCRIPT_VERSION="{version}"',
                             SCRIPT.read_text(), count=1)
    if replaced != 1:
        raise AssertionError("SCRIPT_VERSION not found in the script")
    return text


class SyncRepoTest(unittest.TestCase):
    def run_cmd(self, *args, cwd=None, check=True, env=None, input=None):
        result = subprocess.run(args, cwd=cwd, env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=30, input=input)
        if check and result.returncode:
            self.fail(result.stdout + result.stderr)
        return result

    def git(self, path, *args):
        return self.run_cmd("git", *args, cwd=path).stdout.strip()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.remote = self.root / "remote.git"
        self.source = self.root / "source"
        self.run_cmd("git", "init", "--bare", str(self.remote))
        self.run_cmd("git", "init", "-b", "main", str(self.source))
        self.git(self.source, "config", "user.email", "test@example.invalid")
        self.git(self.source, "config", "user.name", "Sync Repo Test")
        (self.source / "public_html/include").mkdir(parents=True)
        (self.source / "public_html/include/app.php").write_text("old\n")
        (self.source / ".gitignore").write_text(
            "/public_html/upload/\n/public_html/bitrix/.settings.php\n")
        self.git(self.source, "add", ".")
        self.git(self.source, "commit", "-m", "Initial")
        self.git(self.source, "remote", "add", "origin", str(self.remote))
        self.git(self.source, "push", "-u", "origin", "main")
        self.git(self.remote, "symbolic-ref", "HEAD", "refs/heads/main")
        self.base = self.git(self.source, "rev-parse", "HEAD")
        (self.source / "public_html/include/app.php").write_text("new\n")
        self.git(self.source, "commit", "-am", "Update")
        self.git(self.source, "push")
        self.env = dict(os.environ)
        for key in list(self.env):
            if key.startswith(("GIT_", "SYNC_REPO_")):
                self.env.pop(key)
        lang_dir = str(Path(__file__).resolve().parents[1] / ".deploy/lang")
        self.env.update(SYNC_REPO_AUTO_UPDATE="0", GIT_CLEAN="1", SYNC_REPO_LANG="ru", SYNC_REPO_LANG_DIR=lang_dir)

    def fixture(self, name="project", fresh=False):
        project = self.root / name
        if fresh:
            project.mkdir()
        else:
            self.run_cmd("git", "clone", str(self.remote), str(project))
            self.git(project, "reset", "--hard", self.base)
        (project / ".deploy").mkdir()
        shutil.copy2(SCRIPT, project / ".deploy/sync_repo_from_git.sh")
        (project / ".deploy/sync_repo_from_git.conf").write_text(
            f"REPOSITORY_URL={self.remote}\nREMOTE=origin\nBRANCH=main\n"
            "AUTH_MODE=basic\nAUTH_USERNAME=test\nAUTH_SECRET=test\n")
        (project / "public_html/upload").mkdir(parents=True)
        (project / "public_html/upload/photo.jpg").write_bytes(b"photo")
        (project / "public_html/bitrix").mkdir()
        (project / "public_html/bitrix/.settings.php").write_text("local secret")
        (project / "public_html/.htaccess").write_text("local rules")
        return project

    def deploy(self, project, env=None):
        return self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", "--auto",
                            cwd=project, env=env or self.env, check=False)

    def assert_runtime(self, project):
        self.assertEqual((project / "public_html/upload/photo.jpg").read_bytes(), b"photo")
        self.assertEqual((project / "public_html/bitrix/.settings.php").read_text(), "local secret")
        self.assertEqual((project / "public_html/.htaccess").read_text(), "local rules")
        self.assertTrue((project / ".deploy/sync_repo_from_git.sh").is_file())
        self.assertTrue((project / ".deploy/sync_repo_from_git.conf").is_file())

    def interactive_deploy(self, project, answer, env=None):
        return self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", cwd=project,
                            env=env or self.env, check=False, input="1\n" + answer)

    def project_at_remote_head(self, name="save-project"):
        project = self.fixture(name=name)
        self.git(project, "reset", "--hard", "origin/main")
        self.git(project, "config", "user.email", "server@example.invalid")
        self.git(project, "config", "user.name", "Server")
        # The fixture keeps a server-only .htaccess as an untracked runtime file;
        # remove it so the save-flow tests exercise only their own untracked files.
        (project / "public_html/.htaccess").unlink(missing_ok=True)
        return project

    def save_menu(self, project, answers, env=None):
        return self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", cwd=project,
                            env=env or self.env, check=False, input=answers)

    def remote_file(self, path, branch="main"):
        return self.git(self.remote, "show", f"{branch}:{path}")

    def test_confirmation_restores_repo_and_backs_up_worktree_and_index(self):
        project = self.fixture()
        local_file = project / "public_html/include/app.php"
        local_file.write_text("staged logo\n")
        self.git(project, "add", "public_html/include/app.php")
        local_file.write_text("working logo\n")
        result = self.interactive_deploy(project, "1\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        worktree = result.stdout.index("Изменения в рабочих файлах")
        staged = result.stdout.index("Изменения, подготовленные через git add")
        prompt = result.stdout.index("Заменить эти правки версией origin/main?")
        self.assertIn("-staged logo\n+working logo", result.stdout[worktree:staged])
        self.assertIn("-old\n+staged logo", result.stdout[staged:prompt])
        self.assertEqual(local_file.read_text(), "new\n")
        refs = self.git(project, "for-each-ref", "--format=%(refname)", "refs/sync-repo/backups/").splitlines()
        self.assertEqual(len(refs), 1)
        self.assertEqual(self.git(project, "show", refs[0] + ":public_html/include/app.php"), "working logo")
        self.assertEqual(self.git(project, "show", refs[0] + "^2:public_html/include/app.php"), "staged logo")
        self.assert_runtime(project)

    def test_diff_shows_only_nonempty_sections_before_decline(self):
        for staged in (False, True):
            with self.subTest(staged=staged):
                project = self.fixture(name=f"diff-{staged}")
                local_file = project / "public_html/include/app.php"
                local_file.write_text("local logo\n")
                if staged:
                    self.git(project, "add", "public_html/include/app.php")
                result = self.interactive_deploy(project, "2\n")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                prompt = result.stdout.index("Заменить эти правки версией origin/main?")
                self.assertIn("-old\n+local logo", result.stdout[:prompt])
                self.assertEqual("Изменения в рабочих файлах" in result.stdout, not staged)
                self.assertEqual("Изменения, подготовленные через git add" in result.stdout, staged)
                self.assertEqual(local_file.read_text(), "local logo\n")
                self.assertEqual(self.git(project, "rev-parse", "HEAD"), self.base)

    def test_diff_does_not_run_external_diff_textconv_or_pager(self):
        project = self.fixture()
        helper = self.root / "diff-helper"
        marker = self.root / "diff-helper-called"
        helper.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
        helper.chmod(0o755)
        self.git(project, "config", "diff.external", str(helper))
        self.git(project, "config", "core.pager", str(helper))
        self.git(project, "config", "diff.custom.textconv", str(helper))
        (project / ".git/info/attributes").write_text("*.php diff=custom\n")
        (project / "public_html/include/app.php").write_text("local logo\n")
        result = self.interactive_deploy(project, "2\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("-old\n+local logo", result.stdout)
        self.assertFalse(marker.exists())

    def test_decline_empty_input_or_eof_preserves_local_edits(self):
        for answer in ("2\n", "\n", ""):
            with self.subTest(answer=answer):
                project = self.fixture(name="decline-" + str(len(list(self.root.glob('decline-*')))))
                local_file = project / "public_html/include/app.php"
                local_file.write_text("local logo\n")
                result = self.interactive_deploy(project, answer)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(local_file.read_text(), "local logo\n")
                self.assertEqual(self.git(project, "rev-parse", "HEAD"), self.base)
                self.assertEqual(self.git(project, "for-each-ref", "refs/sync-repo/backups/"), "")
                self.assert_runtime(project)

    def test_confirmed_staged_addition_is_preserved_in_backup(self):
        project = self.fixture()
        path = project / "public_html/local-only.php"
        path.write_text("local addition")
        self.git(project, "add", "public_html/local-only.php")
        result = self.interactive_deploy(project, "1\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(path.exists())
        ref = self.git(project, "for-each-ref", "--format=%(refname)", "refs/sync-repo/backups/")
        self.assertEqual(self.git(project, "show", ref + ":public_html/local-only.php"), "local addition")
        self.assert_runtime(project)

    def test_backup_failure_does_not_reset_edits(self):
        project = self.fixture()
        local_file = project / "public_html/include/app.php"
        local_file.write_text("local logo\n")
        directory = self.root / "mock-git"
        directory.mkdir()
        wrapper = directory / "git"
        real_git = shutil.which("git")
        wrapper.write_text('#!/usr/bin/env bash\n'
                           'if [[ ${1:-} == stash && ${2:-} == create ]]; then exit 1; fi\n'
                           'exec "$REAL_GIT" "$@"\n')
        wrapper.chmod(0o755)
        env = dict(self.env, REAL_GIT=real_git)
        env["PATH"] = str(directory) + os.pathsep + env["PATH"]
        result = self.interactive_deploy(project, "1\n", env)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(local_file.read_text(), "local logo\n")
        self.assertEqual(self.git(project, "rev-parse", "HEAD"), self.base)
        self.assert_runtime(project)

    def test_update_preserves_runtime_even_with_clean_requested(self):
        project = self.fixture()
        result = self.deploy(project)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((project / "public_html/include/app.php").read_text(), "new\n")
        self.assert_runtime(project)

    def test_terminal_sync_never_opens_git_pager(self):
        # A pipe hides this bug: Git starts its pager only with a terminal on stdout.
        for setting in ("core.pager", "pager.log", "GIT_PAGER"):
            with self.subTest(setting=setting):
                project = self.fixture(name="pager-" + setting)
                marker = self.root / (setting + "-called")
                pager = self.root / (setting + "-pager")
                pager.write_text(f'#!/bin/sh\ntouch "{marker}"\ncat\n')
                pager.chmod(0o755)
                env = dict(self.env, TERM="xterm")
                if setting == "GIT_PAGER":
                    env["GIT_PAGER"] = str(pager)
                else:
                    self.git(project, "config", setting, str(pager))
                master, slave = pty.openpty()
                chunks = []

                def read_terminal():
                    while True:
                        try:
                            chunk = os.read(master, 65536)
                        except OSError as error:
                            if error.errno == errno.EIO:
                                break
                            raise
                        if not chunk:
                            break
                        chunks.append(chunk)

                reader = threading.Thread(target=read_terminal, daemon=True)
                reader.start()
                try:
                    with subprocess.Popen(
                            ["bash", ".deploy/sync_repo_from_git.sh", "--auto"],
                            cwd=project, env=env, stdin=subprocess.DEVNULL,
                            stdout=slave, stderr=slave) as process:
                        os.close(slave)
                        slave = None
                        try:
                            returncode = process.wait(timeout=20)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                            self.fail("Synchronization waited for a terminal pager")
                    reader.join(timeout=5)
                    self.assertFalse(reader.is_alive(), "Terminal did not close")
                finally:
                    if slave is not None:
                        os.close(slave)
                    os.close(master)
                output = b"".join(chunks).decode(errors="replace")
                self.assertEqual(returncode, 0, output)
                self.assertFalse(marker.exists(), output)
                self.assertIn("Update", output)
                self.assertEqual((project / "public_html/include/app.php").read_text(), "new\n")
                self.assert_runtime(project)

    def test_first_install_preserves_existing_runtime(self):
        project = self.fixture(fresh=True)
        result = self.deploy(project)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((project / "public_html/include/app.php").read_text(), "new\n")
        self.assert_runtime(project)

    def legacy_git_env(self, passthrough=False):
        """Emulate unsupported Git options while using real local repositories."""
        directory = self.root / "legacy-bin"
        directory.mkdir(exist_ok=True)
        wrapper = directory / "git"
        wrapper.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ ${1:-} == rev-parse && ${2:-} == --git-path ]]; then\n'
            '  printf "%s\\n" --git-path\n'
            '  if [[ $LEGACY_PASSTHROUGH == 1 ]]; then printf "%s\\n" "$3"; exit 0; fi\n'
            '  echo "fatal: ambiguous argument info/exclude" >&2; exit 128\n'
            'fi\n'
            'if [[ ${1:-} == remote && ${2:-} == get-url ]]; then exit 129; fi\n'
            'if [[ ${1:-} == --list-cmds=* || ${1:-} == restore ]]; then exit 129; fi\n'
            '# Old Git ignores GIT_SSH_COMMAND; exercise its GIT_SSH replacement.\n'
            'if [[ " $* " == *" fetch "* && -n ${SYNC_SSH_PRIVATE_KEY:-} ]]; then\n'
            '  unset GIT_SSH_COMMAND\n'
            '  if [[ $GIT_SSH == "${NOEXEC_DIR:-/nonexistent}/"* ]]; then exit 126; fi\n'
            '  "$GIT_SSH" git@example.invalid git-upload-pack || exit $?\n'
            'fi\n'
            'exec "$REAL_GIT" "$@"\n')
        wrapper.chmod(0o755)
        env = dict(self.env, REAL_GIT=shutil.which("git"),
                   LEGACY_PASSTHROUGH=str(int(passthrough)))
        env["PATH"] = str(directory) + os.pathsep + env["PATH"]
        return env

    def test_legacy_git_first_install_and_repeat_preserve_runtime(self):
        for passthrough in (False, True):
            with self.subTest(passthrough=passthrough):
                project = self.fixture(name=f"legacy-{passthrough}", fresh=True)
                env = self.legacy_git_env(passthrough)
                for _ in range(2):
                    result = self.deploy(project, env)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual((project / "public_html/include/app.php").read_text(), "new\n")
                    self.assertIn("/.deploy/sync_repo_from_git.conf",
                                  (project / ".git/info/exclude").read_text())
                    self.assertFalse((project / "--git-path").exists())
                    self.assert_runtime(project)

    def test_legacy_git_keeps_edits_when_restore_is_unavailable(self):
        project = self.fixture()
        local_file = project / "public_html/include/app.php"
        local_file.write_text("local edit\n")
        result = self.interactive_deploy(project, "1\n", self.legacy_git_env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Git 2.23", result.stderr)
        self.assertEqual(local_file.read_text(), "local edit\n")
        self.assertEqual(self.git(project, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git(project, "for-each-ref", "refs/sync-repo/backups/"), "")
        self.assert_runtime(project)

    def test_legacy_git_ssh_uses_selected_key_and_removes_wrapper(self):
        project = self.fixture(fresh=True)
        key = project / ".deploy/key with spaces"
        key.write_text("test key")
        (project / ".deploy/sync_repo_from_git.conf").write_text(
            f"REPOSITORY_URL={self.remote}\nREMOTE=origin\nBRANCH=main\n"
            f"AUTH_MODE=ssh\nSSH_PRIVATE_KEY={key}\n")
        env = self.legacy_git_env()
        ssh = self.root / "legacy-bin/ssh"
        ssh.write_text('#!/usr/bin/env python3\nimport json, os, sys\n'
                       'open(os.environ["SSH_MARKER"], "w").write(json.dumps({"args":sys.argv[1:], "helper":os.environ["GIT_SSH"]}))\n'
                       'sys.exit(int(os.environ.get("SSH_EXIT_CODE", "0")))\n')
        ssh.chmod(0o755)
        marker = self.root / "ssh-args"
        noexec = self.root / "noexec-tmp"
        noexec.mkdir()
        env.update(SSH_MARKER=str(marker), TMPDIR=str(noexec), NOEXEC_DIR=str(noexec))
        result = self.deploy(project, env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record = json.loads(marker.read_text())
        args = record["args"]
        self.assertEqual(Path(record["helper"]).parent, project / ".deploy")
        self.assertFalse(Path(record["helper"]).exists())
        self.assertEqual(args[:2], ["-i", str(key)])
        self.assertIn("IdentitiesOnly=yes", args)
        self.assertIn("StrictHostKeyChecking=no", args)
        self.assertEqual(args[-2:], ["git@example.invalid", "git-upload-pack"])
        self.assertEqual(list(self.root.glob("sync-repo-ssh.*")), [])
        self.assertEqual(list(noexec.iterdir()), [])
        self.assertEqual(list((project / ".deploy").glob(".sync-repo-ssh.*")), [])
        # The EXIT trap must also remove the helper after a failed SSH fetch.
        result = self.deploy(project, dict(env, SSH_EXIT_CODE="1"))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list((project / ".deploy").glob(".sync-repo-ssh.*")), [])
        self.assertEqual((project / "public_html/include/app.php").read_text(), "new\n")
        self.assert_runtime(project)

    def ssh_version_env(self, version, home=None):
        """Fake ssh that reports a version and records the wrapper arguments."""
        directory = self.root / "ssh-bin"
        directory.mkdir(exist_ok=True)
        ssh = directory / "ssh"
        ssh.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, sys\n'
            'if sys.argv[1:2] == ["-V"]:\n'
            '    print(os.environ["FAKE_SSH_VERSION"], file=sys.stderr)\n'
            '    sys.exit(0)\n'
            'if sys.argv[1:2] == ["-G"]:\n'
            '    print("hostname example.invalid")\n'
            '    sys.exit(0)\n'
            'open(os.environ["SSH_MARKER"], "w").write(json.dumps({"args": sys.argv[1:]}))\n')
        ssh.chmod(0o755)
        env = self.legacy_git_env()
        env.update(PATH=f"{directory}:{env['PATH']}",
                   FAKE_SSH_VERSION=version,
                   SSH_MARKER=str(self.root / "ssh-args"))
        if home is not None:
            env["HOME"] = str(home)
        return env

    def ssh_project(self, name, url=None):
        project = self.fixture(name=name, fresh=True)
        key = project / ".deploy/key with spaces"
        key.write_text("test key")
        (project / ".deploy/sync_repo_from_git.conf").write_text(
            f"REPOSITORY_URL={url or self.remote}\nREMOTE=origin\nBRANCH=main\n"
            f"AUTH_MODE=ssh\nSSH_PRIVATE_KEY={key}\n")
        return project

    def test_modern_openssh_uses_accept_new(self):
        project = self.ssh_project("modern-ssh")
        env = self.ssh_version_env("OpenSSH_8.9p1, OpenSSL 3.0.2")
        result = self.deploy(project, env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        args = json.loads(Path(env["SSH_MARKER"]).read_text())["args"]
        self.assertIn("StrictHostKeyChecking=accept-new", args)

    def test_old_openssh_falls_back_to_strict_host_checking(self):
        project = self.ssh_project("old-ssh")
        env = self.ssh_version_env("OpenSSH_7.4p1, OpenSSL 1.0.2k")
        result = self.deploy(project, env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        args = json.loads(Path(env["SSH_MARKER"]).read_text())["args"]
        self.assertIn("StrictHostKeyChecking=no", args)
        self.assertIn("не поддерживается", result.stderr)

    def test_old_openssh_uses_yes_when_host_is_known(self):
        project = self.ssh_project("known-ssh", url="git@example.invalid:owner/repo.git")
        home = self.root / "known-home"
        (home / ".ssh").mkdir(parents=True)
        (home / ".ssh/known_hosts").write_text(
            "example.invalid ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestOnlyKeyMaterial\n")
        env = self.ssh_version_env("OpenSSH_7.4p1, OpenSSL 1.0.2k", home=home)
        result = self.deploy(project, env)
        self.assertNotEqual(result.returncode, 0)
        args = json.loads(Path(env["SSH_MARKER"]).read_text())["args"]
        self.assertIn("StrictHostKeyChecking=yes", args)

    def test_askpass_avoids_noexec_tmp_and_is_cleaned(self):
        project = self.fixture(fresh=True)
        config = project / ".deploy/sync_repo_from_git.conf"
        config.write_text(config.read_text().replace(str(self.remote), "https://example.invalid/repo.git"))
        directory = self.root / "askpass-bin"
        directory.mkdir()
        wrapper = directory / "git"
        wrapper.write_text(
            '#!/usr/bin/env bash\nset -euo pipefail\n'
            'if [[ " $* " == *" fetch "* ]]; then\n'
            '  [[ $GIT_ASKPASS != "$TMPDIR/"* ]] || exit 126\n'
            '  [[ $("$GIT_ASKPASS" Username) == test ]]\n'
            '  [[ $("$GIT_ASKPASS" Password) == test ]]\n'
            '  "$REAL_GIT" check-ignore -- "$GIT_ASKPASS" >/dev/null\n'
            '  printf "%s\\n" "$GIT_ASKPASS" > "$HELPER_MARKER"\n'
            '  [[ ${FAIL_FETCH:-0} == 0 ]] || exit 1\n'
            '  exec "$REAL_GIT" fetch --prune "$LOCAL_REMOTE" "+refs/heads/*:refs/remotes/origin/*"\n'
            'fi\nexec "$REAL_GIT" "$@"\n')
        wrapper.chmod(0o755)
        noexec = self.root / "noexec-tmp"
        noexec.mkdir()
        marker = self.root / "askpass-path"
        env = dict(self.env, REAL_GIT=shutil.which("git"), LOCAL_REMOTE=str(self.remote),
                   HELPER_MARKER=str(marker), TMPDIR=str(noexec))
        env["PATH"] = str(directory) + os.pathsep + env["PATH"]
        for fail_fetch in ("0", "1"):
            result = self.deploy(project, dict(env, FAIL_FETCH=fail_fetch))
            self.assertEqual(result.returncode == 0, fail_fetch == "0", result.stdout + result.stderr)
            helper = Path(marker.read_text().strip())
            self.assertEqual(helper.parent, project / ".deploy")
            self.assertFalse(helper.exists())
            self.assertEqual(list(noexec.iterdir()), [])
            self.assertEqual((project / "public_html/include/app.php").read_text(), "new\n")
            self.assert_runtime(project)

    def test_linked_worktree_uses_common_excludes(self):
        main_project = self.root / "main-project"
        self.run_cmd("git", "clone", str(self.remote), str(main_project))
        self.git(main_project, "checkout", "--detach")
        project = self.root / "linked-project"
        self.git(main_project, "worktree", "add", "-b", "deployment", str(project), self.base)
        (project / ".deploy").mkdir()
        shutil.copy2(SCRIPT, project / ".deploy/sync_repo_from_git.sh")
        (project / ".deploy/sync_repo_from_git.conf").write_text(
            f"REPOSITORY_URL={self.remote}\nREMOTE=origin\nBRANCH=main\n"
            "AUTH_MODE=basic\nAUTH_USERNAME=test\nAUTH_SECRET=test\n")
        result = self.deploy(project)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("/.deploy/sync_repo_from_git.conf",
                      (main_project / ".git/info/exclude").read_text())
        self.assertEqual((project / "public_html/include/app.php").read_text(), "new\n")

    def test_local_edits_are_not_lost(self):
        for staged in (False, True):
            with self.subTest(staged=staged):
                project = self.fixture(name=f"project-{staged}")
                local_file = project / "public_html/include/app.php"
                local_file.write_text("local logo\n")
                if staged:
                    self.git(project, "add", "public_html/include/app.php")
                self.assertNotEqual(self.deploy(project).returncode, 0)
                self.assertEqual(local_file.read_text(), "local logo\n")
                self.assertEqual(self.git(project, "rev-parse", "HEAD"), self.base)
                self.assert_runtime(project)

    def test_unpublished_commits_are_not_reset(self):
        project = self.fixture()
        self.git(project, "config", "user.email", "test@example.invalid")
        self.git(project, "config", "user.name", "Sync Repo Test")
        (project / "local.txt").write_text("local")
        self.git(project, "add", "local.txt")
        self.git(project, "commit", "-m", "Local commit")
        head = self.git(project, "rev-parse", "HEAD")
        self.assertNotEqual(self.deploy(project).returncode, 0)
        self.assertEqual(self.git(project, "rev-parse", "HEAD"), head)

    # ---- Сохранение серверных правок в GitHub (пункт 6) ----
    def test_save_local_commits_tracked_change_and_pushes(self):
        project = self.project_at_remote_head()
        local_file = project / "public_html/include/app.php"
        local_file.write_text("server fix\n")
        result = self.save_menu(project, "3\nmy server fix\n6\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.remote_file("public_html/include/app.php"), "server fix")
        self.assertEqual(self.git(self.remote, "log", "-1", "--format=%s"), "my server fix")
        self.assertEqual(local_file.read_text(), "server fix\n")

    def test_save_local_commits_staged_and_unstaged_changes_together(self):
        project = self.project_at_remote_head()
        local_file = project / "public_html/include/app.php"
        local_file.write_text("staged version\n")
        self.git(project, "add", "public_html/include/app.php")
        local_file.write_text("working version\n")
        result = self.save_menu(project, "3\n\n6\n")  # пустой комментарий = значение по умолчанию
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.remote_file("public_html/include/app.php"), "working version")
        self.assertIn("server: правки на сервере ", self.git(self.remote, "log", "-1", "--format=%s"))

    def test_save_local_does_not_add_untracked_file_without_confirmation(self):
        project = self.project_at_remote_head()
        (project / "public_html/include/app.php").write_text("tracked edit\n")
        new_file = project / "public_html/local-only.php"
        new_file.write_text("local addition\n")
        result = self.save_menu(project, "3\nn\nrefuse new file\n6\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.remote_file("public_html/include/app.php"), "tracked edit")
        self.assertEqual(self.save_remote_has(new_file), False)
        self.assertTrue(new_file.exists())

    def test_save_local_adds_confirmed_untracked_file(self):
        project = self.project_at_remote_head()
        new_file = project / "public_html/local-only.php"
        new_file.write_text("local addition\n")
        result = self.save_menu(project, "3\ny\nadd new file\n6\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.remote_file("public_html/local-only.php"), "local addition")

    def test_save_local_without_changes_reports_and_returns_to_menu(self):
        project = self.project_at_remote_head()
        before = self.git(project, "rev-parse", "HEAD")
        result = self.save_menu(project, "3\n6\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Нечего сохранять", result.stdout)
        self.assertEqual(self.git(project, "rev-parse", "HEAD"), before)
        self.assertEqual(self.remote_file("public_html/include/app.php"), "new")

    def test_save_local_rebase_conflict_keeps_server_edits(self):
        project = self.project_at_remote_head()
        local_file = project / "public_html/include/app.php"
        local_file.write_text("local server value\n")
        self.git(project, "add", "public_html/include/app.php")
        self.git(project, "commit", "-m", "Local server commit")
        local_sha = self.git(project, "rev-parse", "HEAD")
        # The remote moves on independently and changes the same line.
        (self.source / "public_html/include/app.php").write_text("remote conflict value\n")
        self.git(self.source, "add", "public_html/include/app.php")
        self.git(self.source, "commit", "-m", "Remote conflict")
        self.git(self.source, "push")
        result = self.save_menu(project, "3\n6\n")
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("Rebase остановлен из-за конфликта", out)
        self.assertIn("git status", out)
        self.assertIn("git rebase --continue", out)
        self.assertIn("git rebase --abort", out)
        self.assertIn("Автоматического отката не было", out)
        # The local commit is still present and the remote was not updated.
        self.assertEqual(self.git(project, "show", local_sha + ":public_html/include/app.php"),
                         "local server value")
        self.assertEqual(self.remote_file("public_html/include/app.php"), "remote conflict value")
        self.assertTrue((project / ".git/rebase-merge").exists()
                        or (project / ".git/rebase-apply").exists())
        self.assertNotEqual(self.git(project, "rev-parse", "HEAD"), local_sha)

    def test_save_local_push_failure_keeps_commits_and_does_not_force(self):
        project = self.project_at_remote_head()
        local_file = project / "public_html/include/app.php"
        local_file.write_text("server fix\n")
        hook = self.remote / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\necho 'push rejected by test' >&2\nexit 1\n")
        hook.chmod(0o755)
        result = self.save_menu(project, "3\nserver fix\n6\n")
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("push не удался", out)
        self.assertIn("Force-push не использовался", out)
        self.assertIn("git push", out)
        self.assertEqual(local_file.read_text(), "server fix\n")
        self.assertEqual(self.git(project, "log", "-1", "--format=%s"), "server fix")
        self.assertEqual(self.remote_file("public_html/include/app.php"), "new")

    def test_save_local_requires_separate_write_access(self):
        project = self.project_at_remote_head()
        (project / "public_html/include/app.php").write_text("server fix\n")
        self.git(project, "remote", "set-url", "origin", "git@github.com:acme/site.git")
        result = self.save_menu(project, "3\n3\n6\n")
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("Доступ на запись в GitHub не настроен", out)
        self.assertIn("read-only", out)
        self.assertIn("Ничего не закоммичено и не отправлено", out)
        self.assertEqual((project / "public_html/include/app.php").read_text(), "server fix\n")
        self.assertEqual(self.git(project, "status", "--porcelain", "--",
                                  "public_html/include/app.php"),
                         "M public_html/include/app.php")

    def test_save_local_command_returns_nonzero_on_push_failure(self):
        project = self.project_at_remote_head()
        local_file = project / "public_html/include/app.php"
        local_file.write_text("server fix\n")
        hook = self.remote / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        result = self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", "--save-local",
                              cwd=project, env=self.env, check=False, input="server fix\n")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("push не удался", result.stdout + result.stderr)
        self.assertEqual(local_file.read_text(), "server fix\n")
        self.assertEqual(self.remote_file("public_html/include/app.php"), "new")

    def test_save_local_and_auto_are_mutually_exclusive(self):
        project = self.project_at_remote_head()
        result = self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", "--auto", "--save-local",
                              cwd=project, env=self.env, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("cannot be combined", result.stderr)

    def test_save_local_command_requires_configured_repository(self):
        project = self.fixture(name="not-a-repo", fresh=True)
        result = self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", "--save-local",
                              cwd=project, env=self.env, check=False, input="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("нужен настроенный Git-репозиторий", result.stdout + result.stderr)

    def test_auto_mode_does_not_offer_or_run_save_operation(self):
        project = self.fixture()
        local_file = project / "public_html/include/app.php"
        local_file.write_text("local edit\n")
        head = self.git(project, "rev-parse", "HEAD")
        result = self.deploy(project)
        out = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Сохранить локальные изменения", out)
        self.assertNotIn("Saving local server changes", out)
        self.assertEqual(self.git(project, "rev-parse", "HEAD"), head)
        self.assertEqual(local_file.read_text(), "local edit\n")
        self.assertEqual(self.remote_file("public_html/include/app.php"), "new")

    def save_remote_has(self, path, branch="main"):
        result = self.run_cmd("git", "cat-file", "-e", f"{branch}:{path}",
                              cwd=self.remote, check=False)
        return result.returncode == 0

    def test_path_collisions_preserve_untracked_and_ignored_files(self):
        for ignored in (False, True):
            with self.subTest(ignored=ignored):
                self.git(self.source, "reset", "--hard", self.base)
                target = "public_html/bitrix/.settings.php" if ignored else "public_html/.htaccess"
                path = self.source / target
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("remote replacement")
                self.git(self.source, "add", "-f", target)
                self.git(self.source, "commit", "-m", "Colliding path")
                self.git(self.source, "push", "--force", "origin", "main")
                project = self.fixture(name=f"collision-{ignored}")
                self.assertNotEqual(self.deploy(project).returncode, 0)
                self.assertEqual(self.git(project, "rev-parse", "HEAD"), self.base)
                self.assert_runtime(project)

    def mock_curl(self, payload):
        directory = self.root / "bin"
        directory.mkdir()
        curl = directory / "curl"
        curl.write_text("#!/usr/bin/env bash\nset -euo pipefail\n"
                        "while (( $# )); do\n"
                        "  if [[ $1 == -o ]]; then cp -- \"$MOCK_UPDATE_CONTENT\" \"$2\"; exit 0; fi\n"
                        "  shift\ndone\nexit 1\n")
        curl.chmod(0o755)
        env = dict(self.env, SYNC_REPO_AUTO_UPDATE="1",
                   MOCK_UPDATE_CONTENT=str(payload))
        env["PATH"] = str(directory) + os.pathsep + env["PATH"]
        return env

    def test_confirmed_self_update_restarts_new_script(self):
        project = self.fixture()
        payload = self.root / "updated.sh"
        payload.write_text(script_with_version(NEWER_VERSION).replace(
            "set -Eeuo pipefail", 'set -Eeuo pipefail\nprintf \'%s\\n\' "$*" > "$UPDATE_MARKER"', 1))
        env = self.mock_curl(payload)
        marker = self.root / "update-marker"
        env["UPDATE_MARKER"] = str(marker)
        result = self.interactive_deploy(project, "1\n", env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(marker.read_text(), "\n")
        self.assertEqual((project / ".deploy/sync_repo_from_git.sh").read_text(), payload.read_text())
        self.assertEqual(list((project / ".deploy").glob(".sync-repo-update.*")), [])
        self.assert_runtime(project)

    def test_declined_self_update_continues_with_installed_script(self):
        for answer in ("2\n", "\n"):
            with self.subTest(answer=answer):
                project = self.fixture(name="skip-update-" + str(len(list(self.root.glob('skip-update-*')))))
                payload = self.root / "new-version.sh"
                payload.write_text(script_with_version(NEWER_VERSION))
                env = self.mock_curl(payload)
                result = self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", cwd=project,
                                      env=env, check=False, input=answer + "1\n")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual((project / ".deploy/sync_repo_from_git.sh").read_text(), SCRIPT.read_text())
                self.assertEqual((project / "public_html/include/app.php").read_text(), "new\n")
                self.assertEqual(list((project / ".deploy").glob(".sync-repo-update.*")), [])
                self.assert_runtime(project)
                shutil.rmtree(self.root / "bin")

    def test_auto_mode_reports_update_without_installing_or_waiting(self):
        project = self.fixture()
        payload = self.root / "new-version.sh"
        payload.write_text(script_with_version(NEWER_VERSION))
        result = self.deploy(project, self.mock_curl(payload))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(script_version(), result.stdout)
        self.assertEqual((project / ".deploy/sync_repo_from_git.sh").read_text(), SCRIPT.read_text())
        self.assertEqual((project / "public_html/include/app.php").read_text(), "new\n")
        self.assert_runtime(project)

    def test_same_or_older_version_is_not_installed(self):
        for version in (script_version(), "1.3.10"):
            with self.subTest(version=version):
                project = self.fixture(name="version-" + version)
                payload = self.root / "other-version.sh"
                payload.write_text(script_with_version(version) + "\n# changed payload\n")
                result = self.interactive_deploy(project, "", self.mock_curl(payload))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("Доступна новая версия", result.stdout)
                self.assertEqual((project / ".deploy/sync_repo_from_git.sh").read_text(), SCRIPT.read_text())
                self.assert_runtime(project)
                shutil.rmtree(self.root / "bin")

    def test_eof_at_update_prompt_does_not_install_download(self):
        project = self.fixture()
        payload = self.root / "new-version.sh"
        payload.write_text(script_with_version(NEWER_VERSION))
        result = self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", cwd=project,
                              env=self.mock_curl(payload), check=False, input="")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((project / ".deploy/sync_repo_from_git.sh").read_text(), SCRIPT.read_text())
        self.assertEqual(self.git(project, "rev-parse", "HEAD"), self.base)
        self.assert_runtime(project)

    def test_invalid_self_update_does_not_replace_script(self):
        project = self.fixture()
        payload = self.root / "invalid.sh"
        payload.write_text("#!/usr/bin/env bash\nif then\n")
        result = self.deploy(project, self.mock_curl(payload))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((project / ".deploy/sync_repo_from_git.sh").read_text(), SCRIPT.read_text())
        self.assertEqual(list((project / ".deploy").glob(".sync-repo-update.*")), [])
        self.assert_runtime(project)

    FAKE_GH = """#!/usr/bin/env bash
echo "gh $* [token=${GH_TOKEN:-}]" >> "$FAKE_GH_LOG"
case "$1" in
  --version) echo "gh version 0.0.0" ;;
  secret)
    state="$FAKE_GH_LOG.state"
    if [[ ! -d "$state" ]]; then
      mkdir -p "$state"; echo 0 > "$state/_counter"
      for n in ${FAKE_GH_EXISTING:-}; do echo T0 > "$state/$n"; done
    fi
    if [[ "$2" == list ]]; then
      for a in "$@"; do [[ "$prev" == --jq ]] && jq="$a"; prev="$a"; done
      name="$(printf '%s' "$jq" | sed -n 's/.*name=="\([A-Z_]*\)".*/\\1/p')"
      [[ -f "$state/$name" ]] && cat "$state/$name"
      exit 0
    fi
    if [[ "${FAKE_GH_FAIL_SECRET:-}" == "$3" ]]; then exit 1; fi
    echo "SECRET $3 <<$(cat)>>" >> "$FAKE_GH_LOG"
    if [[ -z "${FAKE_GH_NO_UPDATE:-}" ]]; then
      n=$(( $(cat "$state/_counter") + 1 )); echo $n > "$state/_counter"; echo "T$n" > "$state/$3"
    fi ;;
  api)
    if [[ -n "${FAKE_GH_API_ERROR:-}" ]]; then echo "$FAKE_GH_API_ERROR" >&2; exit 1; fi
    for a in "$@"; do
      if [[ "$a" == "PUT" ]]; then echo "PUT $*" >> "$FAKE_GH_LOG"; put=1; fi
    done
    case "$*" in
      *contents/.github/workflows/sync-repo-scan-host-key.yml*)
        if [[ "$*" == *DELETE* ]]; then echo "DELETE $*" >> "$FAKE_GH_LOG"; exit 0; fi
        if [[ "$*" == *PUT* ]]; then echo scansha1; fi
        exit 0 ;;
      *actions/workflows/sync-repo-scan-host-key.yml/dispatches*)
        echo "DISPATCH $*" >> "$FAKE_GH_LOG"; exit 0 ;;
      *actions/workflows/sync-repo-scan-host-key.yml/runs*)
        c="$FAKE_GH_LOG.runs"; n=$(cat "$c" 2>/dev/null || echo 0); echo $((n+1)) > "$c"
        if (( n == 0 )); then echo 0; else echo "101 completed"; fi; exit 0 ;;
      *actions/runs/101/jobs*) echo 555; exit 0 ;;
      *actions/runs/101*) echo completed; exit 0 ;;
      *actions/jobs/555/logs*)
        echo "2026-11-18T10:00:00.1234567Z KNOWN_HOSTS_BEGIN"
        [[ -n "${FAKE_RUNNER_EMPTY:-}" ]] || echo "2026-11-18T10:00:00.2234567Z srv.example ssh-ed25519 AAAARUNNER"
        echo "2026-11-18T10:00:00.3234567Z KNOWN_HOSTS_END"; exit 0 ;;
    esac
    if [[ "$*" == *"/keys"* ]]; then
      if [[ "$*" == *POST* ]]; then echo "POST $*" >> "$FAKE_GH_LOG"; else echo "${FAKE_GH_KEYS:-}"; fi
      exit 0
    fi
    if [[ -z "${put:-}" && -n "${FAKE_GH_EXISTING_WORKFLOW:-}" && "$*" == *contents/.github/workflows/deploy.yml* ]]; then echo abc123sha; fi ;;
esac
exit 0
"""

    def wizard(self, answers, extra_env=None, prepare=None):
        project = self.fixture()
        if prepare:
            prepare(project)
        self.git(project, "remote", "set-url", "origin", "git@github.com:acme/site.git")
        fake = self.root / "fake_gh"
        fake.write_text(self.FAKE_GH)
        fake.chmod(0o755)
        log = self.root / "gh.log"
        home = self.root / "home"
        home.mkdir()
        tools = self.root / "fake_tools"
        tools.mkdir()
        (tools / "ssh-keygen").write_text(
            "#!/usr/bin/env bash\n"
            "while [[ $# -gt 0 ]]; do [[ $1 == -f ]] && f=$2; shift; done\n"
            "printf -- '-----BEGIN OPENSSH PRIVATE KEY-----\\nFAKEKEY\\n-----END OPENSSH PRIVATE KEY-----\\n' > \"$f\"\n"
            "echo 'ssh-ed25519 AAAAFAKE test' > \"$f.pub\"\n")
        (tools / "ssh-keyscan").write_text(
            "#!/usr/bin/env bash\n[[ -n ${FAKE_KEYSCAN_EMPTY:-} ]] && exit 0\n"
            "[[ -n ${FAKE_KEYSCAN_LOCAL_ONLY:-} && \" $* \" != *' 127.0.0.1 '* ]] && exit 0\n"
            "echo '127.0.0.1 ssh-ed25519 AAAAHOST'\n")
        (tools / "ssh").write_text("#!/usr/bin/env bash\nexit 1\n")
        for tool in tools.iterdir():
            tool.chmod(0o755)
        env = dict(self.env, HOME=str(home), SYNC_REPO_GH_BIN=str(fake), FAKE_GH_LOG=str(log),
                   SYNC_REPO_POLL_INTERVAL="0",
                   PATH=str(tools) + os.pathsep + self.env["PATH"])
        env.pop("GH_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        env.update(extra_env or {})
        # меню: 4 → хост, порт, пользователь, путь, затем ответы мастера
        result = self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", cwd=project, env=env,
                              check=False, input="4\n127.0.0.1\n9\nsiteuser\n/srv/site\n" + answers + "\n6\n")
        self.last_home = home
        return project, result, (log.read_text() if log.exists() else "")

    def test_wizard_configures_github_automatically_without_manual_copy(self):
        project, result, log = self.wizard("y\nghp_secret_token\n\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name in ("DEPLOY_HOST", "DEPLOY_PORT", "DEPLOY_USER", "DEPLOY_PATH",
                     "DEPLOY_KNOWN_HOSTS", "DEPLOY_SSH_KEY"):
            self.assertIn("SECRET " + name, log)
        self.assertIn("SECRET DEPLOY_HOST <<127.0.0.1>>", log)
        self.assertIn("SECRET DEPLOY_USER <<siteuser>>", log)
        self.assertIn("-----BEGIN OPENSSH PRIVATE KEY-----", log)
        self.assertIn("repos/acme/site/contents/.github/workflows/deploy.yml", log)
        self.assertIn("branch=main", log)
        # ручной вывод секретов не показывается, токен не утёк в вывод и файлы
        self.assertNotIn("BEGIN DEPLOY_SSH_KEY", result.stdout)
        self.assertNotIn("ghp_secret_token", result.stdout + result.stderr)
        for path in project.rglob("*"):
            if path.is_file() and ".git/" not in str(path):
                self.assertNotIn("ghp_secret_token", path.read_text(errors="ignore"), str(path))
        # шаблон workflow не оставлен ни в .github/workflows, ни рядом с настройками
        self.assertFalse((project / ".github/workflows/deploy.yml").exists())
        self.assertFalse((project / ".deploy/github_actions_deploy.workflow.yml").exists())

    def test_wizard_keeps_existing_workflow_and_writes_only_secrets(self):
        def prepare(project):
            workflow = project / ".github/workflows/deploy.yml"
            workflow.parent.mkdir(parents=True)
            workflow.write_text("name: own\n")
            self.git(project, "config", "user.email", "test@example.invalid")
            self.git(project, "config", "user.name", "Sync Repo Test")
            self.git(project, "add", ".github/workflows/deploy.yml")
            self.git(project, "commit", "-m", "own workflow")
        project, result, log = self.wizard("y\nghp_secret_token\n\n",
                                          {"FAKE_GH_EXISTING_WORKFLOW": "1"}, prepare)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SECRET DEPLOY_HOST", log)
        self.assertNotIn("PUT", log)
        self.assertIn("deploy.yml уже есть в main: не изменён", result.stdout + result.stderr)
        # собственный deploy.yml проекта не изменён и не помечен как локальная правка
        self.assertEqual((project / ".github/workflows/deploy.yml").read_text(), "name: own\n")
        self.assertEqual(self.git(project, "status", "--porcelain", "--", ".github", ".deploy"), "")

    def test_wizard_overwrites_workflow_only_when_explicitly_requested(self):
        project, result, log = self.wizard("y\nghp_secret_token\n\n",
                                          {"FAKE_GH_EXISTING_WORKFLOW": "1",
                                           "SYNC_REPO_OVERWRITE_WORKFLOW": "1"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PUT", log)
        self.assertIn("sha=abc123sha", log)

    def test_wizard_falls_back_to_manual_instructions_on_failure(self):
        project, result, log = self.wizard("y\nghp_secret_token\n\n",
                                          {"FAKE_GH_FAIL_SECRET": "DEPLOY_USER"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Автонастройка не удалась", result.stdout + result.stderr)
        self.assertIn("▼▼▼ значение (несколько строк): копируйте от первой до последней строки ▼▼▼", result.stdout)
        self.assertTrue((project / ".deploy/github_actions_deploy.workflow.yml").exists())
        self.assertFalse((project / ".github/workflows/deploy.yml").exists())

    def test_wizard_shows_github_error_and_trims_token(self):
        project, result, log = self.wizard("y\n  ghp_bad_token \n\n",
                                          {"FAKE_GH_API_ERROR": "gh: Not Found (HTTP 404)"})
        out = result.stdout + result.stderr
        self.assertIn("Ответ GitHub: gh: Not Found (HTTP 404)", out)
        self.assertIn("[token=ghp_bad_token]", log)
        self.assertNotIn("ghp_bad_token", out)

    def test_wizard_manual_choice_skips_github_cli(self):
        project, result, log = self.wizard("n\n\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("SECRET", log)
        self.assertIn("▼▼▼ значение (несколько строк): копируйте от первой до последней строки ▼▼▼", result.stdout)

    def test_github_slug_parsing(self):
        script = (str(SCRIPT))
        cases = {
            "https://github.com/acme/site.git": "acme/site",
            "git@github.com:acme/site.git": "acme/site",
            "git@github-site:acme/site": "acme/site",
            "ssh://git@github.com/acme/site.git": "acme/site",
            "https://user:tok@github.com/acme/site": "acme/site",
        }
        func = subprocess.run(["bash", "-c", "sed -n '/^github_slug_from_url()/,/^}/p' " + script],
                              text=True, capture_output=True).stdout
        for url, slug in cases.items():
            out = self.run_cmd("bash", "-c", func + '\ngithub_slug_from_url "$1"', "x", url).stdout.strip()
            self.assertEqual(out, slug, url)


    def test_gh_install_falls_back_when_project_dir_is_noexec(self):
        # gh из .deploy/bin «не запускается» (имитация noexec) — берётся каталог в $HOME
        tools = self.root / "fake_tools"
        tools.mkdir()
        # на раннере GitHub системный gh уже есть: подменяем его неработающей заглушкой
        (tools / "gh").write_text("#!/usr/bin/env bash\nexit 127\n")
        (tools / "gh").chmod(0o755)
        pkg = self.root / "pkg/gh_2.89.0_linux_amd64/bin"
        pkg.mkdir(parents=True)
        (pkg / "gh").write_text(
            "#!/usr/bin/env bash\ncase \"$0\" in */cfg/bin/*) echo 'noexec' >&2; exit 126;; esac\n"
            "echo 'gh version 2.89.0'\n")
        (pkg / "gh").chmod(0o755)
        tarball = self.root / "gh.tar.gz"
        self.run_cmd("tar", "-czf", str(tarball), "-C", str(self.root / "pkg"), "gh_2.89.0_linux_amd64")
        (tools / "curl").write_text(
            "#!/usr/bin/env bash\nwhile [[ $# -gt 0 ]]; do [[ $1 == -o ]] && o=$2; shift; done\n"
            f"cp {tarball} \"$o\"\n")
        (tools / "curl").chmod(0o755)
        cfg = self.root / "cfg"
        cfg.mkdir()
        home = self.root / "home2"
        home.mkdir()
        func = subprocess.run(["bash", "-c", "sed -n '/^t()/,/^}/p;/^limit_go_threads()/,/^}/p;/^gh_runs()/,/^}/p;/^ensure_gh_cli()/,/^}/p' " + str(SCRIPT)],
                              text=True, capture_output=True).stdout
        env = dict(self.env, HOME=str(home), PATH=str(tools) + os.pathsep + "/usr/bin:/bin")
        env.pop("SYNC_REPO_GH_BIN", None)
        result = self.run_cmd("bash", "-c",
                              f"GH_BIN=''; GH_CLI_VERSION=2.89.0; PROJECT_CONFIG_DIR={cfg}\n{func}\n"
                              'ensure_gh_cli && echo "BIN=$GH_BIN"', env=env, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"BIN={home}/.local/bin/gh", result.stdout)
        self.assertIn("does not start: noexec", result.stderr)
        self.assertFalse((cfg / "bin/gh").exists())
        self.assertEqual(list(cfg.glob(".sync-repo-gh.*")), [])


    def test_gh_install_retries_with_single_thread_limit(self):
        # gh «падает» без GOMAXPROCS=1 (лимит потоков хостинга) — скрипт включает его сам
        tools = self.root / "fake_tools2"
        tools.mkdir()
        # на раннере GitHub системный gh уже есть: подменяем его неработающей заглушкой
        (tools / "gh").write_text("#!/usr/bin/env bash\nexit 127\n")
        (tools / "gh").chmod(0o755)
        pkg = self.root / "pkg2/gh_2.89.0_linux_amd64/bin"
        pkg.mkdir(parents=True)
        (pkg / "gh").write_text(
            "#!/usr/bin/env bash\n[[ ${GOMAXPROCS:-} == 1 ]] || { echo 'runtime: failed to create new OS thread' >&2; exit 2; }\n"
            "echo 'gh version 2.89.0'\n")
        (pkg / "gh").chmod(0o755)
        tarball = self.root / "gh2.tar.gz"
        self.run_cmd("tar", "-czf", str(tarball), "-C", str(self.root / "pkg2"), "gh_2.89.0_linux_amd64")
        (tools / "curl").write_text(
            "#!/usr/bin/env bash\nwhile [[ $# -gt 0 ]]; do [[ $1 == -o ]] && o=$2; shift; done\n"
            f"cp {tarball} \"$o\"\n")
        (tools / "curl").chmod(0o755)
        cfg = self.root / "cfg2"
        cfg.mkdir()
        home = self.root / "home3"
        home.mkdir()
        func = subprocess.run(["bash", "-c", "sed -n '/^t()/,/^}/p;/^limit_go_threads()/,/^}/p;/^gh_runs()/,/^}/p;/^ensure_gh_cli()/,/^}/p' " + str(SCRIPT)],
                              text=True, capture_output=True).stdout
        env = dict(self.env, HOME=str(home), PATH=str(tools) + os.pathsep + "/usr/bin:/bin")
        env.pop("SYNC_REPO_GH_BIN", None)
        env.pop("GOMAXPROCS", None)
        result = self.run_cmd("bash", "-c",
                              f"GH_BIN=''; GH_CLI_VERSION=2.89.0; PROJECT_CONFIG_DIR={cfg}\n{func}\n"
                              'ensure_gh_cli && echo "BIN=$GH_BIN GOMAXPROCS=$GOMAXPROCS"', env=env, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"BIN={cfg}/bin/gh GOMAXPROCS=1", result.stdout)

    # ---- Языки интерфейса ----
    def lang_env(self, **extra):
        env = dict(self.env)
        for key in ("SYNC_REPO_LANG", "SYNC_REPO_LANG_DIR"):
            env.pop(key, None)
        env.update(extra)
        return env

    def test_default_language_is_english(self):
        project = self.fixture()
        result = self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", cwd=project,
                              env=self.lang_env(), check=False, input="6\n")
        self.assertIn("5) Change language", result.stdout)
        self.assertIn("Choose an option [6]:", result.stdout)
        self.assertNotIn("Выберите", result.stdout)

    def test_russian_pack_is_used_when_selected(self):
        project = self.fixture()
        (project / ".deploy/sync_repo_from_git.conf").write_text(
            (project / ".deploy/sync_repo_from_git.conf").read_text() + "SYNC_REPO_LANG=ru\n")
        lang_dir = Path(self.env["SYNC_REPO_LANG_DIR"])
        result = self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", cwd=project,
                              env=self.lang_env(SYNC_REPO_LANG_DIR=str(lang_dir)), check=False, input="6\n")
        self.assertIn("5) Сменить язык", result.stdout)

    def test_change_language_menu_persists_and_restarts(self):
        project = self.fixture()
        lang_dir = Path(self.env["SYNC_REPO_LANG_DIR"])
        result = self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", cwd=project,
                              env=self.lang_env(SYNC_REPO_LANG_DIR=str(lang_dir)), check=False,
                              input="5\n2\n6\n")
        self.assertIn("Interface language", result.stdout)
        self.assertIn("5) Сменить язык", result.stdout)  # меню перезапущено на русском
        self.assertIn("SYNC_REPO_LANG=ru", (project / ".deploy/sync_repo_from_git.conf").read_text())

    def test_unknown_or_unsafe_language_pack_falls_back_to_english(self):
        project = self.fixture()
        bad = self.root / "badlang"
        bad.mkdir()
        (bad / "ru.sh").write_text("L_m171='$(touch /tmp/pwned_by_pack)'\n")
        result = self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", cwd=project,
                              env=self.lang_env(SYNC_REPO_LANG="ru", SYNC_REPO_LANG_DIR=str(bad)),
                              check=False, input="6\n")
        self.assertIn("Using English", result.stderr)
        self.assertIn("1) Yes, update", result.stdout)
        self.assertFalse(Path("/tmp/pwned_by_pack").exists())
        result = self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", cwd=project,
                              env=self.lang_env(SYNC_REPO_LANG="xx"), check=False, input="6\n")
        self.assertIn("1) Yes, update", result.stdout)

    def test_only_selected_language_pack_is_downloaded(self):
        project = self.fixture()
        tools = self.root / "curl_tools"
        tools.mkdir()
        log = self.root / "curl.log"
        lang_dir = Path(self.env["SYNC_REPO_LANG_DIR"])
        (tools / "curl").write_text(
            "#!/usr/bin/env bash\nurl=''\nwhile [[ $# -gt 0 ]]; do case $1 in -o) o=$2; shift;; http*) url=$1;; esac; shift; done\n"
            f"echo \"$url\" >> {log}\n"
            f"cp {lang_dir}/ru.sh \"$o\"\n")
        (tools / "curl").chmod(0o755)
        env = self.lang_env(SYNC_REPO_LANG="ru", SYNC_REPO_AUTO_UPDATE="1",
                            PATH=str(tools) + os.pathsep + os.environ["PATH"])
        self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", cwd=project, env=env, check=False, input="6\n")
        urls = log.read_text().split()
        self.assertTrue(any(u.endswith("/.deploy/lang/ru.sh") for u in urls), urls)
        self.assertFalse(any("/lang/en.sh" in u for u in urls), urls)
        self.assertTrue((project / ".deploy/lang/ru.sh").is_file())

    def test_secret_blocks_separate_name_from_value(self):
        project, result, log = self.wizard("n\n", {})
        out = result.stdout
        self.assertIn("DEPLOY_HOST  ← type into the Name field".replace("type into the Name field", "впишите в поле Name"), out)
        self.assertIn("▼▼▼ значение: копируйте только строку ниже, вставьте в поле Secret ▼▼▼", out)
        self.assertIn("▲▲▲ конец значения ▲▲▲", out)

    # ---- Запись секретов: всегда перезапись + проверка ----
    ALL_SECRETS = "DEPLOY_HOST DEPLOY_PORT DEPLOY_USER DEPLOY_PATH DEPLOY_KNOWN_HOSTS DEPLOY_SSH_KEY"

    def test_secrets_are_created_and_reported_with_summary(self):
        project, result, log = self.wizard("y\nghp_secret_token\n\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name in self.ALL_SECRETS.split():
            self.assertIn(f"✓ {name} — создан", result.stdout)
        self.assertIn("--app actions", log)
        self.assertNotIn("--env", log)
        self.assertNotIn("--org", log)

    def test_existing_secrets_are_overwritten(self):
        project, result, log = self.wizard("y\nghp_secret_token\n\n",
                                          {"FAKE_GH_EXISTING": self.ALL_SECRETS})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name in self.ALL_SECRETS.split():
            self.assertIn(f"✓ {name} — перезаписан", result.stdout)
            self.assertIn("SECRET " + name, log)

    def prepare_existing_key(self, project):
        (project / ".deploy/github_actions_deploy_key.pub").write_text("ssh-ed25519 AAAAOLD old\n")

    def test_existing_key_without_github_secret_creates_new_key_and_writes_it(self):
        # Раньше здесь печаталось «ключ уже есть», а DEPLOY_SSH_KEY не записывался.
        project, result, log = self.wizard("\ny\nghp_secret_token\n\n", prepare=self.prepare_existing_key)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("✓ DEPLOY_SSH_KEY — создан", result.stdout)
        self.assertIn("SECRET DEPLOY_SSH_KEY <<-----BEGIN OPENSSH PRIVATE KEY-----", log)
        authorized = (self.last_home / ".ssh/authorized_keys").read_text()
        self.assertIn("AAAAFAKE", authorized)

    def test_existing_key_with_github_secret_keeps_it(self):
        project, result, log = self.wizard("\ny\nghp_secret_token\n\n", prepare=self.prepare_existing_key,
                                          extra_env={"FAKE_GH_EXISTING": "DEPLOY_SSH_KEY"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("SECRET DEPLOY_SSH_KEY", log)
        self.assertIn("DEPLOY_SSH_KEY уже есть", result.stdout)
        self.assertIn("✓ DEPLOY_HOST — создан", result.stdout)

    def test_new_key_replaces_old_authorized_keys_entry(self):
        def prepare(project):
            self.prepare_existing_key(project)
        project, result, log = self.wizard("2\ny\nghp_secret_token\n\n", prepare=prepare)
        authorized = (self.last_home / ".ssh/authorized_keys").read_text()
        self.assertIn("AAAAFAKE", authorized)
        self.assertNotIn("AAAAOLD", authorized)

    def test_setup_fails_when_host_keys_cannot_be_obtained(self):
        # ни сервер, ни GitHub-раннер не вернули ключи, ручной ввод пропущен:
        # режима «без закрепления» нет, автонастройка честно не считается готовой
        project, result, log = self.wizard("y\nghp_secret_token\n\n",
                                          {"FAKE_KEYSCAN_EMPTY": "1", "FAKE_RUNNER_EMPTY": "1"})
        out = result.stdout + result.stderr
        self.assertNotIn("SECRET DEPLOY_KNOWN_HOSTS", log)
        self.assertIn("ключи SSH-хоста не получены", out)
        self.assertIn("Автонастройка не удалась", out)
        self.assertNotIn("Автодеплой настроен", out)

    def test_pasted_keys_inside_automatic_setup_are_pinned_without_second_prompt(self):
        project, result, log = self.wizard(
            "y\nghp_secret_token\nsrv.example ssh-ed25519 AAAAPASTED\n\n\n",
            {"FAKE_KEYSCAN_EMPTY": "1", "FAKE_RUNNER_EMPTY": "1"})
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("SECRET DEPLOY_KNOWN_HOSTS <<srv.example ssh-ed25519 AAAAPASTED>>", log)
        self.assertEqual(out.count("Вставьте сюда весь вывод"), 1)
        self.assertIn("Автодеплой настроен", out)

    def test_workflow_template_requires_pinned_host_keys(self):
        text = SCRIPT.read_text()
        self.assertIn("DEPLOY_SSH_KEY DEPLOY_KNOWN_HOSTS; do", text)
        self.assertNotIn("not pinned", text)
        self.assertNotIn("ALLOW_UNPINNED", text)

    def test_known_hosts_are_received_from_github_runner_and_pinned(self):
        project, result, log = self.wizard("y\nghp_secret_token\n\n", {"FAKE_KEYSCAN_EMPTY": "1"})
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("DISPATCH", log)
        self.assertIn("inputs[host]=127.0.0.1", log)
        self.assertIn("SECRET DEPLOY_KNOWN_HOSTS <<srv.example ssh-ed25519 AAAARUNNER>>", log)
        self.assertIn("закреплены в DEPLOY_KNOWN_HOSTS", out)
        # временный workflow создан и удалён
        self.assertIn("PUT api -X PUT repos/acme/site/contents/.github/workflows/sync-repo-scan-host-key.yml", log)
        self.assertIn("DELETE", log)
        cache = project / ".deploy/sync_repo_known_hosts"
        self.assertIn("AAAARUNNER", cache.read_text())
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)

    def test_wizard_adds_server_deploy_key_to_github(self):
        def prepare(project):
            key = project / ".deploy" / "sync_repo_deploy_key"
            key.write_text("PRIVATE")
            Path(str(key) + ".pub").write_text("ssh-ed25519 AAAADEPLOYKEY server\n")
            conf = project / ".deploy" / "sync_repo_from_git.conf"
            text = conf.read_text() if conf.exists() else ""
            conf.write_text(text + "AUTH_MODE=ssh\nSSH_PRIVATE_KEY=sync_repo_deploy_key\n")
        project, result, log = self.wizard("y\nghp_secret_token\n\n", prepare=prepare)
        out = result.stdout + result.stderr
        self.assertIn("POST", log)
        self.assertIn("repos/acme/site/keys", log)
        self.assertIn("read_only=true", log)
        self.assertIn("Deploy Key", out)

    def test_known_hosts_can_be_pasted_and_is_remembered(self):
        # сервер не видит собственные ключи: вставляем вывод ssh-keyscan с компьютера
        project, result, log = self.wizard(
            "n\nsrv.example ssh-ed25519 AAAAPASTED\n# комментарий\n\n",
            {"FAKE_KEYSCAN_EMPTY": "1"})
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("srv.example ssh-ed25519 AAAAPASTED", out)
        self.assertNotIn("комментарий", out)
        cache = project / ".deploy/sync_repo_known_hosts"
        self.assertIn("AAAAPASTED", cache.read_text())
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
        # кэш не попадает в Git проекта
        self.assertNotIn("sync_repo_known_hosts", self.git(project, "status", "--porcelain"))

    def test_saved_known_hosts_are_used_without_asking(self):
        def prepare(project):
            (project / ".deploy/sync_repo_known_hosts").write_text("srv.example ssh-ed25519 AAAASAVED\n")
        project, result, log = self.wizard("y\nghp_secret_token\n\n", {"FAKE_KEYSCAN_EMPTY": "1"}, prepare)
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("AAAASAVED", log)
        self.assertNotIn("ssh-keyscan -p", out)

    def test_existing_known_hosts_secret_is_kept_when_nothing_found(self):
        project, result, log = self.wizard("y\nghp_secret_token\n\n",
                                          {"FAKE_KEYSCAN_EMPTY": "1", "FAKE_RUNNER_EMPTY": "1",
                                           "FAKE_GH_EXISTING": "DEPLOY_KNOWN_HOSTS"})
        out = result.stdout + result.stderr
        self.assertIn("существующий секрет", out)
        self.assertNotIn("SECRET DEPLOY_KNOWN_HOSTS", log)
        self.assertNotIn("пустое значение не записывается", out)

    def test_fingerprint_falls_back_to_local_scan(self):
        project, result, log = self.wizard("y\nghp_secret_token\n\n", {"FAKE_KEYSCAN_LOCAL_ONLY": "1"})
        out = result.stdout + result.stderr
        self.assertNotIn("не удалось получить SSH fingerprint", out)
        self.assertIn("SECRET DEPLOY_KNOWN_HOSTS", log)

    def test_unchanged_update_time_is_reported_as_failure(self):
        project, result, log = self.wizard("y\nghp_secret_token\n\n",
                                          {"FAKE_GH_EXISTING": "DEPLOY_HOST", "FAKE_GH_NO_UPDATE": "1"})
        out = result.stdout + result.stderr
        self.assertIn("не обновил секрет", out)
        self.assertNotIn("Автодеплой настроен", out)

    # ---- Хук после деплоя ----
    def test_post_deploy_hook_runs_and_failure_fails_the_deploy(self):
        project = self.fixture()
        (project / ".deploy/post_deploy.sh").write_text("echo HOOK_RAN_IN=$(basename \"$PWD\")\n")
        result = self.deploy(project)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("HOOK_RAN_IN=project", result.stdout)
        (project / ".deploy/post_deploy.sh").write_text("echo before; exit 7\n")
        result = self.deploy(project)
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertIn("хук после деплоя", result.stderr)

    def test_hook_gets_variables_from_server_env_file(self):
        project = self.fixture()
        (project / ".deploy/post_deploy.sh").write_text('echo "PHP=${PHP_BIN:-none} Q=${QUOTED:-none} X=${BASH_ENV:-none}"\n')
        (project / ".deploy/post_deploy.env").write_text(
            "# комментарий\n\nPHP_BIN=php8.4  \nexport QUOTED=\"a b\"\nBASH_ENV=/tmp/evil\nbad line\n")
        result = self.deploy(project)
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("PHP=php8.4 Q=a b X=none", result.stdout)
        self.assertIn("PHP_BIN, QUOTED", out)
        self.assertNotIn("php8.4  ", result.stdout)
        self.assertIn("BASH_ENV", result.stderr)
        self.assertIn("Строка 6", result.stderr)
        # файл остаётся локальным: в Git не попадает
        self.assertNotIn("post_deploy.env", self.git(project, "status", "--porcelain"))

    def test_prompts_end_with_space_in_english(self):
        project = self.fixture()
        env = dict(self.env)
        for key in ("SYNC_REPO_LANG", "SYNC_REPO_LANG_DIR"):
            env.pop(key, None)
        result = self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", cwd=project, env=env,
                              check=False, input="6\n")
        self.assertIn("Choose an option [6]: ", result.stdout)

    def test_sensitive_directories_are_blocked_from_web_and_stay_out_of_git(self):
        project = self.fixture()
        result = self.deploy(project)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for directory in (".deploy", ".git"):
            htaccess = (project / directory / ".htaccess").read_text()
            self.assertIn("Require all denied", htaccess)
            self.assertIn("Deny from all", htaccess)
        self.assertFalse((project / ".htaccess").exists())  # корень проекта не трогаем
        self.assertEqual(self.git(project, "status", "--porcelain", "--", ".deploy"), "")
        # повторный запуск идемпотентен и не шумит
        again = self.deploy(project)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertNotIn(".htaccess", again.stdout)

    # ---- Установка одной командой: --install ----
    def install(self, project, *args, env=None):
        env = dict(env or self.env)
        for key in ("SYNC_REPO_LANG", "SYNC_REPO_LANG_DIR"):
            env.pop(key, None)  # проверяем английский интерфейс по умолчанию
        return self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", "--install", *args,
                            cwd=project, env=env, check=False, input="")

    def empty_site(self, name="site"):
        project = self.root / name
        (project / ".deploy").mkdir(parents=True)
        shutil.copy2(SCRIPT, project / ".deploy/sync_repo_from_git.sh")
        return project

    def test_install_public_repository_without_any_prompt(self):
        project = self.empty_site()
        result = self.install(project, "--repo", str(self.remote), "--branch", "main")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((project / "public_html/include/app.php").read_text(), "new\n")
        config = (project / ".deploy/sync_repo_from_git.conf").read_text()
        self.assertIn("AUTH_MODE=none", config)
        self.assertIn("Installed. To update later", result.stdout)
        # дальше обычное обновление по сохранённым настройкам
        again = self.deploy(project)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)

    def test_install_uses_default_branch_when_branch_not_given(self):
        bare = self.root / "master_only.git"
        self.run_cmd("git", "init", "--bare", str(bare))
        self.git(self.source, "push", str(bare), "main:master")
        project = self.empty_site("site2")
        result = self.install(project, "--repo", str(bare))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("BRANCH=master", (project / ".deploy/sync_repo_from_git.conf").read_text())
        self.assertIn("installing the default branch master", result.stdout)

    def test_install_explicit_missing_branch_fails(self):
        project = self.empty_site("site3")
        result = self.install(project, "--repo", str(self.remote), "--branch", "nope")
        self.assertNotEqual(result.returncode, 0)

    def test_install_refuses_to_overwrite_hosting_default_files(self):
        project = self.empty_site("site4")
        target = project / "public_html/include/app.php"
        target.parent.mkdir(parents=True)
        target.write_text("hosting default\n")
        result = self.install(project, "--repo", str(self.remote), "--branch", "main")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("public_html/include/app.php", result.stderr)
        self.assertEqual(target.read_text(), "hosting default\n")

    def test_install_replace_existing_moves_files_to_backup(self):
        project = self.empty_site("site5")
        target = project / "public_html/include/app.php"
        target.parent.mkdir(parents=True)
        target.write_text("hosting default\n")
        result = self.install(project, "--repo", str(self.remote), "--branch", "main", "--replace-existing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(target.read_text(), "new\n")
        backups = list((project / ".deploy").glob("backup-*/public_html/include/app.php"))
        self.assertEqual([b.read_text() for b in backups], ["hosting default\n"])
        self.assertEqual(self.git(project, "status", "--porcelain", "--", ".deploy"), "")

    def test_install_requires_repo_and_rejects_unknown_options(self):
        project = self.empty_site("site6")
        result = self.install(project)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--install needs --repo", result.stderr)
        result = self.run_cmd("bash", ".deploy/sync_repo_from_git.sh", "--bogus", cwd=project,
                              env=self.env, check=False)
        self.assertEqual(result.returncode, 2)

    def test_install_over_ssh_creates_key_and_asks_to_add_it_then_rerun(self):
        project = self.empty_site("site7")
        tools = self.root / "ssh_tools"
        tools.mkdir()
        (tools / "ssh").write_text("#!/usr/bin/env bash\nexit 255\n")
        (tools / "ssh-keygen").write_text(
            "#!/usr/bin/env bash\n"
            "while [[ $# -gt 0 ]]; do [[ $1 == -f ]] && f=$2; shift; done\n"
            "printf -- '-----BEGIN OPENSSH PRIVATE KEY-----\\nFAKEKEY\\n-----END OPENSSH PRIVATE KEY-----\\n' > \"$f\"\n"
            "echo 'ssh-ed25519 AAAAFAKE deploy' > \"$f.pub\"\n")
        for tool in tools.iterdir():
            tool.chmod(0o755)
        env = dict(self.env, PATH=str(tools) + os.pathsep + self.env["PATH"])
        result = self.install(project, "--repo", "git@github.com:acme/site.git", "--branch", "main", env=env)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertTrue((project / ".deploy/sync_repo_deploy_key.pub").is_file())
        self.assertIn("ssh-ed25519", result.stdout)
        self.assertIn("run the same command again", result.stdout)
        self.assertNotIn("PRIVATE KEY", result.stdout + result.stderr)

    def test_install_token_is_saved_but_never_printed(self):
        project = self.empty_site("site8")
        env = dict(self.env, SYNC_REPO_TOKEN="tok_secret_value")
        result = self.install(project, "--repo", "https://127.0.0.1:1/acme/site.git", env=env)
        self.assertNotEqual(result.returncode, 0)  # сети нет: fetch падает, но настройки уже сохранены
        self.assertIn("AUTH_MODE=token", (project / ".deploy/sync_repo_from_git.conf").read_text())
        self.assertNotIn("tok_secret_value", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()

