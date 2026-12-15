"""CLI for running InsightBot Control Tower and managing local chmod-600 users."""

from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import secrets

from .auth import VALID_ROLES, UserStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="InsightBot Control Tower CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Run the FastAPI Control Tower server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8501)
    p_serve.add_argument("--base-path", default="/insightbot")
    p_serve.add_argument("--bot-dir", default=None)

    p_add = sub.add_parser("useradd", help="Create or update a Control Tower user")
    p_add.add_argument("--username", required=True)
    p_add.add_argument("--role", choices=sorted(VALID_ROLES), default="viewer")
    p_add.add_argument("--display-name", default=None)
    p_add.add_argument("--projects", default="", help="Comma-separated allowed projects (e.g. sunlife,Daily_brief or *)")
    p_add.add_argument("--password", default=None, help="Explicit password (or omit to prompt / --generate)")
    p_add.add_argument("--generate-password", action="store_true", help="Generate a strong random password and print once")
    p_add.add_argument("--users-file", default=None)

    p_list = sub.add_parser("userlist", help="List configured Control Tower users")
    p_list.add_argument("--users-file", default=None)

    p_dis = sub.add_parser("userdisable", help="Disable a Control Tower user")
    p_dis.add_argument("--username", required=True)
    p_dis.add_argument("--users-file", default=None)

    args = parser.parse_args(argv)

    if args.cmd == "serve":
        import uvicorn

        os.environ["CONTROL_TOWER_BASE_PATH"] = args.base_path
        if args.bot_dir:
            os.environ["CONTROL_TOWER_BOT_DIR"] = args.bot_dir
        from .app import create_app

        application = create_app(base_path=args.base_path)
        uvicorn.run(application, host=args.host, port=args.port, log_level="info")
        return 0

    store = UserStore(Path(args.users_file).expanduser() if getattr(args, "users_file", None) else None)

    if args.cmd == "useradd":
        pw = args.password
        generated = False
        if args.generate_password:
            pw = secrets.token_urlsafe(12)
            generated = True
        elif pw is None:
            pw = getpass.getpass(f"Password for {args.username}: ")
        projects = [p.strip() for p in args.projects.split(",") if p.strip()] if args.projects else None
        user = store.upsert_user(
            args.username,
            password=pw,
            role=args.role,
            display_name=args.display_name,
            allowed_projects=projects,
            enabled=True,
        )
        out = {"ok": True, "user": user.to_public_dict(), "users_file": str(store.path)}
        if generated:
            out["generated_password"] = pw
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "userlist":
        print(json.dumps({"users": [u.to_public_dict() for u in store.list_users()]}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "userdisable":
        ok = store.set_enabled(args.username, False)
        print(json.dumps({"ok": ok, "username": args.username, "enabled": False}, ensure_ascii=False))
        return 0 if ok else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
