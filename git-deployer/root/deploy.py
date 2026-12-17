#!/usr/bin/env python3
"""Home Assistant Git Deployer.

Pulls one branch of a git repository into the add-on's OWN data folder and copies a fixed allow-list
of files into /config:

    automations.yaml, scripts.yaml, scenes.yaml, dashboards/*.yaml
    themes/*.yaml        (Home Assistant themes; reloaded without a restart)
    configuration.yaml   (only when deploy_configuration is switched on; never restarts Home Assistant)
    custom_components/<name>/   (only the folder names listed in the custom_components option; never restarts Home Assistant)

Nothing else in /config is ever read, written or deleted. Every overwritten file is backed up first,
Home Assistant's configuration check runs afterwards, and a failed check restores the old files.

Settings come from environment variables (set by run.sh from the add-on options):
    DEPLOY_REPO_URL, DEPLOY_USERNAME, DEPLOY_PASSWORD, DEPLOY_BRANCH
    DEPLOY_DRY_RUN (true/false), DEPLOY_POLL_INTERVAL (seconds, 0 = run once)
    DEPLOY_RELOAD (true/false), DEPLOY_KEEP_BACKUPS, DEPLOY_CONFIGURATION (true/false)
    DEPLOY_CUSTOM_COMPONENTS (space or comma separated integration folder names, empty = none)
    CONFIG_DIR (default /config), DATA_DIR (default /data)
    SUPERVISOR_URL (default http://supervisor/core/api), SUPERVISOR_TOKEN
"""
import datetime
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import yaml

FIXED_FILES = ("automations.yaml", "scripts.yaml", "scenes.yaml")
CONFIG_FILE = "configuration.yaml"
DASHBOARD_DIR = "dashboards"
DASHBOARD_NAME = re.compile(r"^[A-Za-z0-9_.-]+\.ya?ml$")
THEME_DIR = "themes"
COMPONENT_DIR = "custom_components"
COMPONENT_NAME = re.compile(r"^[a-z0-9_]+$")
COMPONENT_EXTENSIONS = (".py", ".json", ".yaml", ".yml", ".png", ".md", ".txt")
RELOAD_SERVICES = ("automation/reload", "script/reload", "scene/reload")


def env_bool(name, default=False):
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


class Settings:
    def __init__(self):
        e = os.environ
        self.repo_url = e.get("DEPLOY_REPO_URL", "")
        self.username = e.get("DEPLOY_USERNAME", "")
        self.password = e.get("DEPLOY_PASSWORD", "")
        self.branch = e.get("DEPLOY_BRANCH", "deploy") or "deploy"
        self.dry_run = env_bool("DEPLOY_DRY_RUN", True)
        self.poll = int(e.get("DEPLOY_POLL_INTERVAL", "0") or 0)
        self.reload = env_bool("DEPLOY_RELOAD", True)
        self.keep = int(e.get("DEPLOY_KEEP_BACKUPS", "20") or 20)
        self.deploy_configuration = env_bool("DEPLOY_CONFIGURATION", False)
        self.components = [c for c in re.split(r"[,\s]+", e.get("DEPLOY_CUSTOM_COMPONENTS", "")) if c]
        self.config_dir = e.get("CONFIG_DIR", "/config")
        self.data_dir = e.get("DATA_DIR", "/data")
        self.api = e.get("SUPERVISOR_URL", "http://supervisor/core/api").rstrip("/")
        self.token = e.get("SUPERVISOR_TOKEN", "")


def log(level, message):
    stamp = datetime.datetime.now().strftime("%H:%M:%S")
    print(f"[{stamp}] {level}: {message}", flush=True)


# ---------------------------------------------------------------------------------------- git

def git(settings, args, cwd=None):
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    askpass = os.path.join(settings.data_dir, "askpass.sh")
    with open(askpass, "w", encoding="utf-8") as handle:
        handle.write('#!/bin/sh\ncase "$1" in\n  Username*) printf "%s\\n" "$GIT_DEPLOY_USERNAME" ;;\n  *) printf "%s\\n" "$GIT_DEPLOY_PASSWORD" ;;\nesac\n')
    os.chmod(askpass, stat.S_IRWXU)
    env["GIT_ASKPASS"] = askpass
    env["GIT_DEPLOY_USERNAME"] = settings.username
    env["GIT_DEPLOY_PASSWORD"] = settings.password
    # Housekeeping must finish in the foreground: a detached `git gc --auto` leaves an orphan that this
    # container (nothing reaps stray children) never cleans up, and over days they use up the
    # process limit ("cannot fork()"). `-c` keeps the repo tidy without that.
    result = subprocess.run(["git", "-c", "gc.autoDetach=false", "-c", "maintenance.autoDetach=false", *args],
                            cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        # never echo the password
        message = (result.stderr or result.stdout).replace(settings.password, "***") if settings.password else (result.stderr or result.stdout)
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {message.strip()}")
    return result.stdout.strip()


def sync_repo(settings):
    """Clone or update the working copy under DATA_DIR and return (directory, commit sha)."""
    repo = os.path.join(settings.data_dir, "repo")
    if not os.path.isdir(os.path.join(repo, ".git")):
        if os.path.isdir(repo):
            shutil.rmtree(repo)
        git(settings, ["clone", "--quiet", "--depth", "1", "--branch", settings.branch, "--single-branch", settings.repo_url, repo])
    else:
        git(settings, ["remote", "set-url", "origin", settings.repo_url], cwd=repo)
        git(settings, ["fetch", "--quiet", "--depth", "1", "origin", settings.branch], cwd=repo)
        git(settings, ["reset", "--quiet", "--hard", "FETCH_HEAD"], cwd=repo)
    return repo, git(settings, ["rev-parse", "HEAD"], cwd=repo)


# ---------------------------------------------------------------------------------- validation

class Loader(yaml.SafeLoader):
    pass


Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


def component_files(base, name):
    """Regular files of one custom component folder under `base`, as relative POSIX paths.

    Only allow-listed extensions are returned. Symlinks, hidden files and __pycache__ are ignored.
    """
    root = os.path.join(base, COMPONENT_DIR, name)
    found = []
    if not os.path.isdir(root) or os.path.islink(root):
        return found
    for folder, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.startswith(".")
                         and not os.path.islink(os.path.join(folder, d)))
        for file_name in sorted(names):
            path = os.path.join(folder, file_name)
            if (file_name.startswith(".") or os.path.islink(path) or not os.path.isfile(path)
                    or not file_name.lower().endswith(COMPONENT_EXTENSIONS)):
                continue
            found.append(os.path.relpath(path, base).replace(os.sep, "/"))
    return found


def candidates(repo, include_configuration=False, components=()):
    """The allow-listed files that exist in the repo, as relative POSIX paths."""
    found = []
    names = FIXED_FILES + ((CONFIG_FILE,) if include_configuration else ())
    for name in names:
        path = os.path.join(repo, name)
        if os.path.isfile(path) and not os.path.islink(path):
            found.append(name)
    for folder in (DASHBOARD_DIR, THEME_DIR):
        d = os.path.join(repo, folder)
        if os.path.isdir(d) and not os.path.islink(d):
            for name in sorted(os.listdir(d)):
                path = os.path.join(d, name)
                if DASHBOARD_NAME.match(name) and os.path.isfile(path) and not os.path.islink(path):
                    found.append(f"{folder}/{name}")
    for name in components:
        if COMPONENT_NAME.match(name):
            found.extend(component_files(repo, name))
    return found


def validate_components(repo, components):
    """Blocking problems for the custom components that would be deployed."""
    problems = []
    for name in components:
        if not COMPONENT_NAME.match(name):
            problems.append(f"custom component name '{name}' is not allowed (lowercase letters, digits and _ only)")
            continue
        files = component_files(repo, name)
        if not files:
            continue  # not on the branch: nothing is deployed and nothing is removed
        manifest = f"{COMPONENT_DIR}/{name}/manifest.json"
        try:
            with open(os.path.join(repo, manifest), encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict) or data.get("domain") != name:
                problems.append(f"{manifest} must have \"domain\": \"{name}\"")
        except (OSError, ValueError) as exc:
            problems.append(f"{manifest} is missing or not valid JSON: {exc}")
        if f"{COMPONENT_DIR}/{name}/__init__.py" not in files:
            problems.append(f"{COMPONENT_DIR}/{name}/__init__.py is missing")
        for rel in files:
            if rel.endswith(".py"):
                try:
                    with open(os.path.join(repo, rel), encoding="utf-8") as handle:
                        compile(handle.read(), rel, "exec")
                except (SyntaxError, ValueError, UnicodeDecodeError) as exc:
                    problems.append(f"{rel} does not compile: {exc}")
    return problems


def validate(repo, files, config_dir=None):
    """Return a list of blocking problems for the files that would be deployed."""
    problems = []
    for rel in files:
        if rel.startswith(COMPONENT_DIR + "/"):
            continue  # checked by validate_components
        try:
            with open(os.path.join(repo, rel), encoding="utf-8") as handle:
                data = yaml.load(handle, Loader=Loader)  # noqa: S506 - SafeLoader subclass
        except (yaml.YAMLError, UnicodeDecodeError) as exc:
            problems.append(f"{rel} is not valid YAML: {exc}")
            continue
        if rel == "automations.yaml":
            if not isinstance(data, list) or not data:
                problems.append("automations.yaml must be a non-empty list")
            else:
                ids = [a.get("id") for a in data if isinstance(a, dict)]
                if any(not isinstance(a, dict) or not a.get("id") or not a.get("alias") for a in data):
                    problems.append("every automation needs an id and an alias")
                if len(set(ids)) != len(ids):
                    problems.append("automation ids are not unique")
        elif rel == CONFIG_FILE:
            if not isinstance(data, dict) or "default_config" not in data:
                problems.append("configuration.yaml must be a mapping that still contains 'default_config'")
            elif config_dir:
                current = os.path.join(config_dir, CONFIG_FILE)
                if os.path.isfile(current):
                    old, new = os.path.getsize(current), os.path.getsize(os.path.join(repo, rel))
                    if old > 0 and new < old * 0.5:
                        problems.append(f"configuration.yaml would shrink from {old} to {new} bytes (more than half); "
                                        "refusing in case it was truncated")
        elif rel == "scripts.yaml":
            if not isinstance(data, dict):
                problems.append("scripts.yaml must be a mapping")
        elif rel == "scenes.yaml":
            if not isinstance(data, list):
                problems.append("scenes.yaml must be a list")
        elif rel.startswith(DASHBOARD_DIR + "/"):
            if not isinstance(data, dict) or not data.get("views"):
                problems.append(f"{rel} needs a top-level 'views' list")
        elif rel.startswith(THEME_DIR + "/"):
            if not isinstance(data, dict) or not data or not all(isinstance(v, dict) for v in data.values()):
                problems.append(f"{rel} must map theme names to their settings")
    return problems


def plan(repo, files, config_dir, components=()):
    changes = []
    for rel in files:
        with open(os.path.join(repo, rel), "rb") as handle:
            new = handle.read()
        target = os.path.join(config_dir, rel)
        if not os.path.isfile(target):
            changes.append((rel, "new"))
        else:
            with open(target, "rb") as handle:
                if handle.read() != new:
                    changes.append((rel, "changed"))
    # Files of a listed component that are no longer on the branch are removed from /config.
    # Only inside that one component's folder, and only files with an allow-listed extension.
    wanted = set(files)
    for name in components:
        if COMPONENT_NAME.match(name) and component_files(repo, name):
            for rel in component_files(config_dir, name):
                if rel not in wanted:
                    changes.append((rel, "removed"))
    return changes


# ---------------------------------------------------------------------------------------- apply

def read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def write_atomic(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".deploy-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def apply_changes(settings, repo, changes):
    """Back up and replace the changed files. Returns (backup_dir, [(rel, previous_bytes_or_None)])."""
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = os.path.join(settings.data_dir, "backups", stamp)
    previous = []
    for rel, _kind in changes:
        target = os.path.join(settings.config_dir, rel)
        old = read_bytes(target) if os.path.isfile(target) else None
        if old is not None:
            write_atomic(os.path.join(backup_dir, rel), old)
        previous.append((rel, old))
    done = []
    try:
        for (rel, kind), (_rel, old) in zip(changes, previous):
            if kind == "removed":
                target = os.path.join(settings.config_dir, rel)
                if os.path.isfile(target):
                    os.unlink(target)
            else:
                write_atomic(os.path.join(settings.config_dir, rel), read_bytes(os.path.join(repo, rel)))
            done.append((rel, old))
    except BaseException:
        rollback(settings, done)
        raise
    return backup_dir, previous


def rollback(settings, previous):
    for rel, old in previous:
        target = os.path.join(settings.config_dir, rel)
        if old is None:
            if os.path.isfile(target):
                os.unlink(target)
        else:
            write_atomic(target, old)


def prune_backups(settings):
    root = os.path.join(settings.data_dir, "backups")
    if not os.path.isdir(root):
        return
    for name in sorted(os.listdir(root))[: -max(settings.keep, 1)]:
        shutil.rmtree(os.path.join(root, name), ignore_errors=True)


# ------------------------------------------------------------------------------------------ API

def api(settings, method, path, body=None):
    request = urllib.request.Request(
        f"{settings.api}{path}",
        data=json.dumps(body if body is not None else {}).encode() if method == "POST" else None,
        method=method,
        headers={"Authorization": f"Bearer {settings.token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - fixed supervisor URL
        raw = response.read().decode() or "null"
    return json.loads(raw)


def check_config(settings):
    """Ask Home Assistant to validate /config. Returns (ok, message)."""
    try:
        result = api(settings, "POST", "/config/core/check_config")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, f"could not reach the Home Assistant API: {exc}"
    if isinstance(result, dict) and result.get("result") == "valid":
        return True, "valid"
    return False, str((result or {}).get("errors") if isinstance(result, dict) else result)


def reload_all(settings, themes_changed=False):
    for service in RELOAD_SERVICES + (("frontend/reload_themes",) if themes_changed else ()):
        try:
            api(settings, "POST", f"/services/{service}")
            log("INFO", f"reloaded {service.split('/')[0]}")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log("WARNING", f"could not reload {service.split('/')[0]}: {exc}")


def notify(settings, title, message, notification_id="git_deployer"):
    try:
        api(settings, "POST", "/services/persistent_notification/create",
            {"title": title, "message": message, "notification_id": notification_id})
    except (urllib.error.URLError, OSError, ValueError):
        pass


# ------------------------------------------------------------------------------------------ main

def state_path(settings):
    return os.path.join(settings.data_dir, "state.json")


def load_state(settings):
    try:
        with open(state_path(settings), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def save_state(settings, state):
    with open(state_path(settings), "w", encoding="utf-8") as handle:
        json.dump(state, handle)


def run_once(settings):
    """One deploy attempt. Returns a short status string (used by tests)."""
    os.makedirs(settings.data_dir, exist_ok=True)
    repo, sha = sync_repo(settings)
    state = load_state(settings)
    files = candidates(repo, settings.deploy_configuration, settings.components)
    if not files:
        log("WARNING", f"branch '{settings.branch}' has none of the deployable files; nothing to do")
        return "empty"

    problems = validate(repo, files, settings.config_dir) + validate_components(repo, settings.components)
    if problems:
        for problem in problems:
            log("ERROR", problem)
        log("ERROR", f"commit {sha[:7]} is NOT deployed: it failed validation. Home Assistant is unchanged.")
        notify(settings, "Git Deployer: not deployed", f"Commit {sha[:7]} failed validation:\n- " + "\n- ".join(problems))
        return "invalid"

    changes = plan(repo, files, settings.config_dir, settings.components)
    if not changes:
        log("INFO", f"commit {sha[:7]}: /config already matches, nothing to copy")
        if not settings.dry_run:
            state["deployed_sha"] = sha
            save_state(settings, state)
        return "unchanged"

    summary = ", ".join(f"{rel} ({kind})" for rel, kind in changes)
    if settings.dry_run:
        log("INFO", f"DRY RUN: commit {sha[:7]} would copy {len(changes)} file(s): {summary}")
        log("INFO", "Nothing was changed. Set dry_run to false to deploy.")
        return "dry-run"

    log("INFO", f"commit {sha[:7]}: copying {len(changes)} file(s): {summary}")
    backup_dir, previous = apply_changes(settings, repo, changes)
    ok, message = check_config(settings)
    if not ok:
        rollback(settings, previous)
        log("ERROR", f"Home Assistant rejected the new files ({message}). The previous files were restored.")
        notify(settings, "Git Deployer: rolled back", f"Commit {sha[:7]} failed the configuration check and was rolled back.\n{message}")
        return "rolled-back"

    if settings.reload:
        reload_all(settings, any(rel.startswith(THEME_DIR + "/") for rel, _kind in changes))
    state["deployed_sha"] = sha
    save_state(settings, state)
    prune_backups(settings)
    log("INFO", f"deployed commit {sha[:7]}. Previous versions are in {backup_dir}")
    notify(settings, "Git Deployer", f"Deployed commit {sha[:7]}: {summary}")
    if any(rel == CONFIG_FILE for rel, _kind in changes):
        # Most changes to configuration.yaml only take effect after a restart. Never restart automatically.
        log("WARNING", "configuration.yaml changed and passed the configuration check. "
                       "Restart Home Assistant when you are ready to apply it.")
        notify(settings, "Git Deployer: restart needed",
               f"configuration.yaml was updated from commit {sha[:7]} and passed the configuration check. "
               "Restart Home Assistant to apply it. The previous file is in the add-on's backups.",
               notification_id="git_deployer_restart")
    if any(rel.startswith(COMPONENT_DIR + "/") for rel, _kind in changes):
        # Home Assistant only loads custom component code at start-up, and the configuration check cannot run it.
        log("WARNING", "custom component files changed. Restart Home Assistant when you are ready to load them.")
        notify(settings, "Git Deployer: restart needed",
               f"Custom component files were updated from commit {sha[:7]}. Restart Home Assistant to load them. "
               "The previous files are in the add-on's backups.",
               notification_id="git_deployer_restart")
    return "deployed"


STUCK_AFTER = 5  # consecutive failed checks before a notification is posted
STUCK_ID = "git_deployer_stuck"


class FailureTracker:
    """Counts consecutive failed cycles; says when to post the 'stuck' notification and when to clear it."""

    def __init__(self, limit=STUCK_AFTER):
        self.limit = limit
        self.count = 0
        self.notified = False

    def failed(self):
        """Record a failure. True exactly once per run of failures, when the limit is reached."""
        self.count += 1
        if self.count >= self.limit and not self.notified:
            self.notified = True
            return True
        return False

    def succeeded(self):
        """Record a good cycle. True if a 'stuck' notification is showing and should be dismissed."""
        was = self.notified
        self.count = 0
        self.notified = False
        return was


def dismiss(settings, notification_id):
    try:
        api(settings, "POST", "/services/persistent_notification/dismiss", {"notification_id": notification_id})
    except (urllib.error.URLError, OSError, ValueError):
        pass


def main():
    settings = Settings()
    if not settings.repo_url:
        log("ERROR", "repository.url is not set")
        return 1
    log("INFO", f"watching branch '{settings.branch}' ({'dry run' if settings.dry_run else 'live'})")
    tracker = FailureTracker()
    while True:
        try:
            run_once(settings)
            if tracker.succeeded():
                log("INFO", "checks are working again")
                dismiss(settings, STUCK_ID)
        except Exception as exc:  # noqa: BLE001 - one bad cycle must not stop the loop
            log("ERROR", str(exc))
            if settings.poll <= 0:
                return 1
            if tracker.failed():
                log("ERROR", f"{tracker.count} checks in a row failed; nothing is being deployed until this clears")
                notify(settings, "Git Deployer: not deploying",
                       f"The last {tracker.count} checks of the deploy branch failed, so new commits are NOT being deployed. "
                       f"Last error: {exc}\nRestarting the add-on usually clears it.", notification_id=STUCK_ID)
        if settings.poll <= 0:
            return 0
        time.sleep(settings.poll)


if __name__ == "__main__":
    sys.exit(main())
