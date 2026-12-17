"""CLI for Content Studio: user management, server launch, and local compliance linting."""

from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import secrets

from .auth import StudioUserStore, VALID_ROLES
from .linters import get_linter


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="InsightBot Content Studio CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Run the multi-tenant Content Studio FastAPI server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8503)
    p_serve.add_argument("--tenants-dir", default=None)
    p_serve.add_argument("--users-file", default=None)

    p_add = sub.add_parser("create-user", help="Create or update a Content Studio user")
    p_add.add_argument("--username", required=True)
    p_add.add_argument("--role", choices=sorted(VALID_ROLES), default="editor")
    p_add.add_argument("--display-name", default=None)
    p_add.add_argument("--tenants", default="", help="Comma-separated allowed tenants (e.g. sunlife or *)")
    p_add.add_argument("--password", default=None, help="Explicit password (or omit to prompt / --generate-password)")
    p_add.add_argument("--generate-password", action="store_true", help="Generate a random password and print once")
    p_add.add_argument("--users-file", default=None)

    p_list = sub.add_parser("list-users", help="List configured Content Studio users")
    p_list.add_argument("--users-file", default=None)

    p_dis = sub.add_parser("disable-user", help="Disable a Content Studio user")
    p_dis.add_argument("--username", required=True)
    p_dis.add_argument("--users-file", default=None)

    p_lint = sub.add_parser("lint", help="Run deterministic tenant linter on a local file or text")
    p_lint.add_argument("--linter", default="sunlife")
    p_lint.add_argument("--file", default=None)
    p_lint.add_argument("--text", default=None)

    args = parser.parse_args(argv)

    if args.cmd == "serve":
        import uvicorn

        if args.tenants_dir:
            os.environ["CONTENT_STUDIO_TENANTS_DIR"] = str(Path(args.tenants_dir).expanduser())
        if args.users_file:
            os.environ["CONTENT_STUDIO_USERS_FILE"] = str(Path(args.users_file).expanduser())
        from .app import create_app

        application = create_app()
        uvicorn.run(application, host=args.host, port=args.port, log_level="info")
        return 0

    if args.cmd == "lint":
        if args.file:
            content = Path(args.file).expanduser().read_text(encoding="utf-8")
        elif args.text is not None:
            content = args.text
        else:
            parser.error("lint requires --file or --text")
            return 2
        report = get_linter(args.linter)(content)
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 1 if report.verdict == "RED" else 0

    store = StudioUserStore(Path(args.users_file).expanduser() if getattr(args, "users_file", None) else None)

    if args.cmd == "create-user":
        pw = args.password
        generated = False
        if args.generate_password:
            pw = secrets.token_urlsafe(12)
            generated = True
        elif pw is None:
            pw = getpass.getpass(f"Password for {args.username}: ")
        allowed = [t.strip().lower() for t in args.tenants.split(",") if t.strip()] if args.tenants else None
        user = store.upsert_user(
            args.username,
            password=pw,
            role=args.role,
            display_name=args.display_name,
            allowed_tenants=allowed,
            enabled=True,
        )
        out = {"ok": True, "user": user.to_public_dict(), "users_file": str(store.path)}
        if generated:
            out["generated_password"] = pw
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "list-users":
        print(json.dumps({"users": [u.to_public_dict() for u in store.list_users()]}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "disable-user":
        ok = store.set_enabled(args.username, False)
        print(json.dumps({"ok": ok, "username": args.username, "enabled": False}, ensure_ascii=False))
        return 0 if ok else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
