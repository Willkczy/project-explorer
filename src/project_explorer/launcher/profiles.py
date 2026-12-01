"""Prepared projects: where their state lives, and preview and prepare for a policy."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from ..bridge.auth import OAuthConfig
from ..checks import require
from ..core.policy import ProjectPolicy
from .container import linked_worktrees, worktree_mounts
from .preflight import export_manifest, regular_bytes, safe_git_config, validate_root, write_file

PROJECT_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
LISTED_CHANGES = 20
SHOW_ALL_NAMES_ON = (
    "on: other files Git tracks, and new files .gitignore does not ignore, are listed by name "
    "as unreadable; excluded_directories, dot-directories and sensitive names stay hidden"
)


def home() -> Path:
    """Where prepared projects and demo traces are kept: $PROJECT_EXPLORER_HOME, else ~/.project-explorer."""
    configured = os.environ.get("PROJECT_EXPLORER_HOME")
    return Path(configured).expanduser().absolute() if configured else Path.home() / ".project-explorer"


def ensure_home() -> Path:
    """Create the state directory, private to the user, unless it exists; refuse a symlink."""
    directory = home()
    require(not directory.is_symlink(), "Project state must not be a symlink")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def projects_dir():
    return home() / "projects"


def named_profile(name):
    """The profile prepare wrote for a project name."""
    require(isinstance(name, str) and PROJECT_NAME.fullmatch(name) is not None, "Invalid project name")
    profile = projects_dir() / name / "config.json"
    require(profile.is_file(), f"No prepared project named {name}; run prepare first")
    return profile


def connection_key(oauth):
    """What must match for projects to share one URL, OAuth audience and login."""
    return oauth.public_url, oauth.issuer, oauth.jwks_url, tuple(sorted(oauth.allowed_subjects))


def shared_connections(exclude):
    """Group the other configured projects by public URL and OAuth settings."""
    found = {}
    for profile in sorted(projects_dir().glob("*/config.json")):
        if profile.parent.name == exclude or profile.parent.is_symlink():
            continue
        try:
            oauth = OAuthConfig.from_profile(json.loads(regular_bytes(profile, 64_000)))
        except (OSError, RuntimeError, ValueError):
            continue  # Not configured yet.
        found.setdefault(connection_key(oauth), []).append(profile.parent.name)
    return found


def load_policy(policy_path):
    """Read a policy once, so the copy prepare writes is exactly the text it checked."""
    data = regular_bytes(Path(policy_path).resolve(strict=True), 64_000)
    return data.decode("utf-8"), ProjectPolicy.from_dict(json.loads(data))


def describe_worktrees(root, policy):
    if not policy.allow_worktrees:
        print("allow_worktrees: off")
        return
    worktrees = linked_worktrees(root)
    readable = [branch for _, branch in worktrees if branch is not None and policy.allows_ref(branch)]
    print(
        f"allow_worktrees: on: {len(readable)} of {len(worktrees)} linked worktrees are on an allowed branch"
        + (f" ({', '.join(readable)})" if readable else "")
        + "; their uncommitted files are scanned for secret-like values on every read"
    )
    for source, _ in worktree_mounts(root):
        print(f"  mounted read-only: {source}")


def describe_manifest(root, policy, manifest):
    """Summarize what a policy exposes so it can be reviewed and adjusted quickly."""
    files = manifest["files"]
    exposed = set(files)
    listed = set(policy.files)
    print(f"{len(files)} files exposed")
    for directory in policy.directories:
        count = sum(1 for path in files if path not in listed and path.startswith(directory + "/"))
        print(f"  {directory}/: {count} files" + ("" if count else " (nothing readable)"))
    if policy.files:
        print(f"  listed files: {len(listed & exposed)} of {len(listed)}")
    missing = [path for path in policy.files if path not in exposed]
    if missing:
        print("  listed but not readable: " + ", ".join(missing))
    tops = {path.split("/", 1)[0] for path in files}
    with os.scandir(root) as entries:
        hidden = sorted(
            entry.name + ("/" if entry.is_dir(follow_symlinks=False) else "")
            for entry in entries
            if entry.name != ".git" and entry.name not in tops
        )
    if hidden:
        print("Top-level entries with nothing exposed: " + ", ".join(hidden))
    print("allowed_refs: " + (", ".join(policy.refs) if policy.refs else "none (branch tools are disabled)"))
    print("show_all_names: " + (SHOW_ALL_NAMES_ON if policy.show_all_names else "off"))
    describe_worktrees(root, policy)
    for finding in manifest["secret_indicators"]:
        print(f"Secret-like value: {finding['path']}:{finding['line']} ({finding['kind']})")
    if manifest["secret_indicators"]:
        print("prepare and serve refuse this project until these are removed or excluded.")


def preview(root_path, policy_path):
    """List the files a policy would expose without writing any project state."""
    root = validate_root(root_path)
    _, policy = load_policy(policy_path)
    manifest = export_manifest(root, policy)
    for path in manifest["files"]:
        print(path)
    print()
    describe_manifest(root, policy, manifest)


def report_policy_change(
    before,
    after,
    refs_before,
    refs_after,
    names_before=False,
    names_after=False,
    worktrees_before=False,
    worktrees_after=False,
):
    print(f"Updated policy: {len(before)} -> {len(after)} files exposed")
    if names_before != names_after:
        print(f"show_all_names: {'on' if names_before else 'off'} -> {'on' if names_after else 'off'}")
    if worktrees_before != worktrees_after:
        print(f"allow_worktrees: {'on' if worktrees_before else 'off'} -> {'on' if worktrees_after else 'off'}")
    for sign, paths in (("+", sorted(after - before)), ("-", sorted(before - after))):
        for path in paths[:LISTED_CHANGES]:
            print(f"  {sign} {path}")
        if len(paths) > LISTED_CHANGES:
            print(f"  {sign} ... and {len(paths) - LISTED_CHANGES} more")
    if refs_before != refs_after:
        print(f"allowed_refs: {', '.join(refs_before) or 'none'} -> {', '.join(refs_after) or 'none'}")


def update_policy(root, state, profile, policy_text, policy, manifest):
    """Re-apply an edited policy to an existing profile; keep its URL and OAuth settings."""
    current = json.loads(regular_bytes(profile, 64_000))
    require(current["root"] == str(root), "Existing profile points to another repository")
    copied_policy = state / "policy.json"
    require(
        current.get("policy_file") == str(copied_policy),
        "Profile uses a policy outside its project state; update it by hand",
    )
    previous_text = regular_bytes(copied_policy, 64_000).decode("utf-8")
    if previous_text == policy_text:
        print(f"Using existing profile: {profile} (policy unchanged)")
        return profile
    try:
        previous = ProjectPolicy.from_dict(json.loads(previous_text))
        before, refs_before = set(export_manifest(root, previous)["files"]), previous.refs
        names_before, worktrees_before = previous.show_all_names, previous.allow_worktrees
    except (OSError, RuntimeError, ValueError):
        before, refs_before, names_before, worktrees_before = set(), (), False, False
    write_file(copied_policy, policy_text, 0o644)
    write_file(state / "manifest.json", json.dumps(manifest, indent=2) + "\n", 0o600)
    report_policy_change(
        before,
        set(manifest["files"]),
        refs_before,
        policy.refs,
        names_before,
        policy.show_all_names,
        worktrees_before,
        policy.allow_worktrees,
    )
    if policy.allow_worktrees:
        describe_worktrees(root, policy)
    print(f"Profile: {profile}")
    print("Restart serve to apply the new policy.")
    return profile


def prepare(root_path, policy_path):
    root = validate_root(root_path)
    policy_text, policy = load_policy(policy_path)
    manifest = export_manifest(root, policy)
    require(bool(manifest["files"]), "Policy exposes no readable source files")
    require(
        not manifest["secret_indicators"],
        "Review secret-like values before export: " + json.dumps(manifest["secret_indicators"]),
    )
    ensure_home()
    projects = projects_dir()
    require(not projects.is_symlink(), "Project state must not be a symlink")
    projects.mkdir(exist_ok=True)
    state = projects / policy.name
    require(not state.is_symlink(), "Project profile must not be a symlink")
    state.mkdir(mode=0o700, exist_ok=True)
    state.chmod(0o700)
    profile = state / "config.json"
    if profile.exists():
        return update_policy(root, state, profile, policy_text, policy, manifest)
    copied_policy = state / "policy.json"
    write_file(copied_policy, policy_text, 0o644)
    write_file(state / "git-config", safe_git_config(root), 0o644)
    write_file(state / "manifest.json", json.dumps(manifest, indent=2) + "\n", 0o600)
    config = {
        "version": 1,
        "name": policy.name,
        "root": str(root),
        "policy_file": str(copied_policy),
        "public_url": None,
        "oauth": {"issuer": None, "jwks_url": None, "allowed_subjects": []},
    }
    # Projects behind one fixed URL share its OAuth audience and login, so copy them.
    connections = shared_connections(policy.name)
    if len(connections) == 1:
        (public_url, issuer, jwks_url, subjects), sources = next(iter(connections.items()))
        config["public_url"] = public_url
        config["oauth"] = {"issuer": issuer, "jwks_url": jwks_url, "allowed_subjects": list(subjects)}
    write_file(profile, json.dumps(config, indent=2) + "\n", 0o600)
    print(f"Prepared {len(manifest['files'])} authorized source/documentation files")
    describe_manifest(root, policy, manifest)
    print(f"Profile: {profile}")
    if len(connections) == 1:
        print(f"Copied public_url and OAuth settings from {', '.join(sources)}; no network service was started.")
    elif connections:
        print(
            "Configured projects use different public_url or OAuth settings, so none were copied; "
            "fill them in the profile. No network service was started."
        )
    else:
        print("OAuth/public URL are unset; no network service was started.")
    return profile
