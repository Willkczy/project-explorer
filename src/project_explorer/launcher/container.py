"""The command that starts one project's backend, in the hardened container or as a local process."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from ..checks import require
from ..core.policy import ProjectPolicy
from ..core.settings import WORKTREE_MOUNT_PREFIX
from .preflight import export_manifest, regular_bytes, safe_git_config, validate_root, write_file

DEFAULT_IMAGE = "project-explorer:dev"


def image() -> str:
    """The image the backends run in: $PROJECT_EXPLORER_IMAGE, else project-explorer:dev."""
    return os.environ.get("PROJECT_EXPLORER_IMAGE") or DEFAULT_IMAGE


def build_image() -> None:
    """Build the backend image from this source checkout."""
    source = Path(__file__).resolve().parents[3]
    require(
        (source / "Dockerfile").is_file() and (source / "uv.lock").is_file(),
        "build needs a source checkout of project-explorer, with its Dockerfile and uv.lock",
    )
    subprocess.run(["docker", "build", "-t", image(), str(source)], check=True)


def server_command(workspace: Path, docker: bool) -> tuple[list[str], dict[str, str]]:
    """(command, environment) for a backend that reads workspace."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    if docker:
        command = [
            "docker",
            "run",
            "--rm",
            "-i",
            "--init",
            "--network",
            "none",
            "--read-only",
            "--user",
            "65534:65534",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--memory",
            "256m",
            "--cpus",
            "1",
            "--pids-limit",
            "64",
            "--mount",
            f"type=bind,src={workspace},dst=/workspace,readonly",
            image(),
        ]
    else:
        env["PROJECT_ROOT"] = str(workspace)
        # -P keeps the directory the command runs in off the import path.
        command = [sys.executable, "-P", "-m", "project_explorer.core.server"]
    return command, env


def linked_worktrees(root):
    """(host directory, branch or None) for each linked worktree of root that still exists.

    Read from .git/worktrees/<id>/gitdir and HEAD; a detached HEAD gives None.
    """
    base = root / ".git" / "worktrees"
    if base.is_symlink() or not base.is_dir():
        return []
    found = {}
    for entry in sorted(base.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            gitdir = Path(regular_bytes(entry / "gitdir", 4096).decode("utf-8").strip())
            head = regular_bytes(entry / "HEAD", 4096).decode("utf-8").strip()
            directory = gitdir.parent
            if not gitdir.is_absolute() or gitdir.name != ".git" or directory.resolve(strict=True) != directory:
                continue
        except (OSError, RuntimeError, ValueError):
            continue  # a removed worktree, or one reached through a symlink
        if directory.is_dir():
            branch = head.removeprefix("ref: refs/heads/")
            found[directory] = None if branch == head else branch
    return sorted(found.items())


def worktree_mounts(root):
    """[host directory, path in the container] pairs that make root's linked worktrees readable.

    A directory holding nothing but these worktrees, as agent tools that keep one
    directory per repository create, is mounted whole, so a worktree added there later is readable without
    restarting serve. Any other worktree is mounted on its own.
    """
    worktrees = {directory for directory, _ in linked_worktrees(root)}
    sources = []
    for parent in sorted({directory.parent for directory in worktrees}):
        try:
            children = [child for child in parent.iterdir() if child.is_symlink() or child.is_dir()]
        except OSError:
            children = None
        if (
            children is not None
            and parent not in (Path(parent.anchor), Path.home())
            and all(child in worktrees for child in children)
        ):
            sources.append(parent)
        else:
            sources.extend(directory for directory in sorted(worktrees) if directory.parent == parent)
    for source in sources:
        require("," not in str(source), f"A worktree path contains a comma, which docker --mount cannot take: {source}")
    return [[str(source), f"{WORKTREE_MOUNT_PREFIX}/{index}"] for index, source in enumerate(sources)]


def load_backend(profile_path):
    profile_path = Path(profile_path).resolve(strict=True)
    config = json.loads(regular_bytes(profile_path, 64_000))
    require(type(config.get("version")) is int and config["version"] == 1, "Unsupported profile version")
    root = validate_root(config["root"])
    policy_path = Path(config["policy_file"]).resolve(strict=True)
    policy = ProjectPolicy.load(policy_path)
    require(policy.name == config["name"], "Policy/project identity mismatch")
    manifest = export_manifest(root, policy)
    require(bool(manifest["files"]), "Policy exposes no readable source files")
    require(not manifest["secret_indicators"], "Source contains secret-like values; review the preflight findings")
    git_config = profile_path.parent / "git-config"
    write_file(git_config, safe_git_config(root), 0o644)
    command, env = server_command(root, docker=True)
    image_name = command.pop()
    command.extend(
        [
            "--log-driver",
            "none",
            "--mount",
            f"type=bind,src={policy_path},dst=/policy/project.json,readonly",
            "--mount",
            f"type=bind,src={git_config},dst=/workspace/.git/config,readonly",
            "--env",
            "PROJECT_POLICY_FILE=/policy/project.json",
        ]
    )
    if policy.allow_worktrees:
        mounts = worktree_mounts(root)
        for source, target in mounts:
            command.extend(["--mount", f"type=bind,src={source},dst={target},readonly"])
        command.extend(["--env", "PROJECT_WORKTREE_MOUNTS=" + json.dumps(mounts)])
    command.append(image_name)
    return root, config, (command, env)
