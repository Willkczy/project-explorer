"""Share chosen files of local Git repositories with an MCP client, read-only."""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys

from .checks import require
from .demo import http as demo_http
from .demo import stdio as demo_stdio
from .launcher.container import build_image
from .launcher.profiles import named_profile, prepare, preview
from .launcher.serve import DEFAULT_PORT, LOCAL_WITH_NGROK, check, serve


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="project-explorer", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name, summary):
        return commands.add_parser(name, help=summary, description=summary, allow_abbrev=False)

    for name, summary in (
        ("preview", "List the files a policy would share, without writing anything"),
        ("prepare", "Check a policy and write or update the project's profile"),
    ):
        command = add(name, summary)
        command.add_argument("--root", required=True, help="The repository to share")
        command.add_argument("--policy", required=True, help="The policy file that says what to share")

    checking = add("check", "Call every working-tree tool on a prepared project; starts no network service")
    serving = add("serve", "Serve prepared projects over HTTP, behind OAuth unless --local")
    for command in (checking, serving):
        command.add_argument(
            "--project", action="append", default=[], metavar="NAME", help="A prepared project; repeat for several"
        )
        command.add_argument(
            "--profile",
            action="append",
            default=[],
            metavar="PATH",
            help="A profile path instead of a project name; repeatable",
        )
    serving.add_argument("--port", type=int, help=f"Loopback port; {DEFAULT_PORT} unless --local, which requires it")
    serving.add_argument(
        "--ngrok", action="store_true", help="Also run ngrok for public_url and stop it with the server"
    )
    serving.add_argument(
        "--local",
        action="store_true",
        help="Serve without OAuth to a client on this machine only; requires --port and cannot run with --ngrok",
    )

    add("build", "Build the container image the backends run in")

    demo = add("demo", "Try the tools on a synthetic repository")
    demos = demo.add_subparsers(dest="demo", required=True, metavar="demo")
    stdio = demos.add_parser("check", help="Check every tool over stdio", allow_abbrev=False)
    stdio.add_argument("--docker", action="store_true", help="Run the server in the container image")
    http = demos.add_parser("http", help="Check the tools through the HTTP bridge", allow_abbrev=False)
    http.add_argument("--url", help="Check an MCP URL that is already running instead")
    share = demos.add_parser(
        "share", help="Share the synthetic repository over a Cloudflare Quick Tunnel", allow_abbrev=False
    )
    share.add_argument("--port", type=int, default=0, help="Loopback port; 0 picks a free one")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.command == "preview":
        preview(args.root, args.policy)
    elif args.command == "prepare":
        prepare(args.root, args.policy)
    elif args.command == "build":
        build_image()
    elif args.command == "demo":
        if args.demo == "check":
            demo_stdio.run(args.docker)
        elif args.demo == "http":
            demo_http.check(args.url)
        else:
            demo_http.share(args.port)
    else:
        if args.command == "serve":
            require(not (args.local and args.ngrok), LOCAL_WITH_NGROK)
            require(
                not args.local or args.port is not None,
                "--local requires --port, other than 8787 and 8788, which the OAuth serve and its tunnels use",
            )
        profiles = [*args.profile, *(named_profile(name) for name in args.project)]
        require(bool(profiles), "Provide --project or --profile")
        if args.command == "check":
            for profile in profiles:
                asyncio.run(asyncio.wait_for(check(profile), timeout=45))
        else:
            serve(profiles, DEFAULT_PORT if args.port is None else args.port, ngrok=args.ngrok, local=args.local)


def run() -> None:
    """Entry point: print an expected failure as one line instead of a traceback."""
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (RuntimeError, ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"project-explorer: {error}", file=sys.stderr)
        raise SystemExit(1) from None
