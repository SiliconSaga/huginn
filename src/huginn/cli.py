"""The `huginn` command: run the service, install it, and call it.

huginn install                      tokens, relay secret, relay registration
huginn serve                        run the service in the foreground
huginn health                       what is up
huginn call mail messages.search account=account1 subject=invoice
huginn call mail messages.get --json '{"account": "account1", "message_id": "<a@b>"}'
huginn audit                        the latest changes and refusals, as a table
huginn token read                   print a token, for a script to use
huginn uninstall
"""

import argparse
import json
import sys
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from huginn import __version__, audit_view, install, state
from huginn.adapters.mail import MailAdapter
from huginn.adapters.tasks import TasksAdapter
from huginn.core import Core
from huginn.errors import HuginnError
from huginn.google import CLIENT_FILE, GoogleAuth, parse_client
from huginn.journal import JsonLines
from huginn.link import MuninnLink
from huginn.server import HOST, make_server


def build_core(config: state.Config) -> tuple[Core, MuninnLink | None]:
    home = state.ensure_state_dir()
    core = Core(
        state.read_secret(state.READ_TOKEN),
        state.read_secret(state.WRITE_TOKEN),
        JsonLines(home / "audit.jsonl"),
        home / "idempotency.json",
    )
    link = None
    if config.adapter_enabled("mail"):
        secret = state.read_secret(state.RELAY_SECRET).encode("ascii")
        link = MuninnLink(state.relay_address(), state.relay_family(), secret)
        mail = MailAdapter(link, JsonLines(home / "mail-arrivals.jsonl"))
        link.on_connect = mail.on_connect
        link.on_disconnect = mail.on_disconnect
        link.on_event = mail.on_event
        core.add(mail)
    if config.adapter_enabled("tasks"):
        settings = config.adapters.get("tasks", {})
        core.add(
            TasksAdapter(
                GoogleAuth(home),
                [str(name) for name in settings.get("write_lists", [])],
            )
        )
    return core, link


def cmd_auth(args) -> int:
    home = state.ensure_state_dir()
    if args.client:
        try:
            text = Path(args.client).read_text(encoding="utf-8")
            # Checked before it is stored, so a wrong file leaves a working client alone.
            parse_client(text)
        except (OSError, ValueError) as error:
            print(f"huginn: cannot read the client file: {error}", file=sys.stderr)
            return 1
        state.write_private(CLIENT_FILE, text)
        print(f"stored    {home / CLIENT_FILE}")
    auth = GoogleAuth(home)
    try:
        auth.client()
        print("Opening your browser to sign in to Google with access to Tasks only...")
        auth.sign_in(open_browser=_open_browser)
    except HuginnError as error:
        print(f"huginn: {error.message}", file=sys.stderr)
        return 1
    print("Signed in.")
    return 0


def _open_browser(url: str) -> None:
    print(f"If no browser opens, visit:\n{url}\n")
    webbrowser.open(url)


def cmd_serve(args) -> int:
    config = state.load_config()
    port = args.port or config.port
    try:
        core, link = build_core(config)
    except FileNotFoundError:
        print("huginn is not installed for this user; run `huginn install` first", file=sys.stderr)
        return 1
    server = make_server(core, port)
    if link is not None:
        link.start()
    print(f"huginn {__version__} listening on http://{HOST}:{port}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if link is not None:
            link.stop()
        server.server_close()
    return 0


def cmd_install(args) -> int:
    for line in install.install():
        print(line)
    print("\nNext: run `huginn serve`, then start Thunderbird with Muninn loaded.")
    return 0


def cmd_uninstall(args) -> int:
    for line in install.uninstall():
        print(line)
    return 0


def cmd_token(args) -> int:
    name = state.READ_TOKEN if args.role == "read" else state.WRITE_TOKEN
    print(state.read_secret(name))
    return 0


def request(method: str, path: str, body: dict | None, *, write: bool, port: int | None):
    """Call the running service. Returns (http status, parsed JSON)."""
    port = port or state.load_config().port
    token = state.read_secret(state.WRITE_TOKEN if write else state.READ_TOKEN)
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 - the address is fixed to 127.0.0.1
        f"http://{HOST}:{port}{path}",
        data=data,
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        # No proxy, whatever the environment says: the token must not leave this machine.
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with direct.open(req, timeout=60) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def _print_result(status: int, payload) -> int:
    json.dump(payload, sys.stdout, indent=2, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0 if status == 200 else 1


def _unreachable() -> int:
    print("huginn is not running; start it with `huginn serve`", file=sys.stderr)
    return 2


def cmd_health(args) -> int:
    try:
        return _print_result(*request("GET", "/v1/health", None, write=False, port=args.port))
    except urllib.error.URLError:
        return _unreachable()


def parse_params(args) -> dict:
    params = json.loads(args.json) if args.json else {}
    if not isinstance(params, dict):
        raise ValueError("--json must be a JSON object")
    for pair in args.params:
        key, sep, value = pair.partition("=")
        if not sep:
            raise ValueError(f"expected key=value, got '{pair}'")
        try:
            params[key] = json.loads(value)
        except ValueError:
            params[key] = value
    return params


def cmd_call(args) -> int:
    try:
        params = parse_params(args)
    except ValueError as error:
        print(f"huginn: {error}", file=sys.stderr)
        return 1
    path = f"/v1/{args.adapter}/{args.op.replace('.', '/')}"
    try:
        status, payload = request("POST", path, params, write=args.write, port=args.port)
    except urllib.error.URLError:
        return _unreachable()
    code = _print_result(status, payload)
    error = payload.get("error") if isinstance(payload, dict) else None
    if not args.write and isinstance(error, dict) and error.get("code") == "denied":
        print("huginn: add --write to send the write token", file=sys.stderr)
    return code


def _count(text: str) -> int:
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def cmd_audit(args) -> int:
    log = JsonLines(state.state_dir() / "audit.jsonl")
    entries = log.after(max(0, log.last_number - args.last), args.last)
    list_titles: dict | None = None
    task_titles: dict = {}

    def ask(op: str, params: dict) -> dict:
        """A read through the running service, or nothing if it cannot answer."""
        try:
            path = f"/v1/tasks/{op.replace('.', '/')}"
            status, payload = request("POST", path, params, write=False, port=args.port)
        except (OSError, ValueError):
            return {}
        return payload if status == 200 and isinstance(payload, dict) else {}

    def list_title(list_id):
        nonlocal list_titles
        if args.ids or not list_id:
            return None
        if list_titles is None:
            found = ask("lists.list", {}).get("lists", [])
            list_titles = {item.get("id"): item.get("title") for item in found}
        return list_titles.get(list_id)

    def task_title(list_id, task_id):
        if args.ids or not list_id:
            return None
        key = (list_id, task_id)
        if key not in task_titles:
            task = ask("tasks.get", {"list": list_id, "task": task_id}).get("task", {})
            task_titles[key] = task.get("title")
        return task_titles[key]

    print(audit_view.table(audit_view.rows(entries, list_title, task_title)))
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="huginn", description=__doc__.splitlines()[0])
    parser.add_argument("--version", action="version", version=f"huginn {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the service in the foreground")
    serve.add_argument("--port", type=int)
    serve.set_defaults(run=cmd_serve)

    sub.add_parser("install", help="generate tokens and register the relay").set_defaults(
        run=cmd_install
    )
    sub.add_parser("uninstall", help="remove the registration and the secrets").set_defaults(
        run=cmd_uninstall
    )

    token = sub.add_parser("token", help="print a token")
    token.add_argument("role", choices=["read", "write"])
    token.set_defaults(run=cmd_token)

    auth = sub.add_parser("auth", help="sign in to an outside service")
    auth.add_argument("service", choices=["google"])
    auth.add_argument("--client", help="the client JSON file downloaded from Google, first time")
    auth.set_defaults(run=cmd_auth)

    health = sub.add_parser("health", help="ask the running service what is up")
    health.add_argument("--port", type=int)
    health.set_defaults(run=cmd_health)

    audit = sub.add_parser("audit", help="show the latest changes and refusals as a table")
    audit.add_argument(
        "--last", type=_count, default=20, help="how many lines to show (default 20)"
    )
    audit.add_argument("--ids", action="store_true", help="show ids, without looking up names")
    audit.add_argument("--port", type=int)
    audit.set_defaults(run=cmd_audit)

    call = sub.add_parser("call", help="run one adapter operation")
    call.add_argument("adapter")
    call.add_argument("op", help="for example messages.search")
    call.add_argument("params", nargs="*", help="key=value pairs; values are read as JSON if valid")
    call.add_argument("--json", help="the parameters as one JSON object")
    call.add_argument("--write", action="store_true", help="use the write token")
    call.add_argument("--port", type=int)
    call.set_defaults(run=cmd_call)

    # argparse stops collecting key=value pairs at the first option, so pairs
    # written after `--write` or `--port` come back as leftovers.
    args, leftover = parser.parse_known_args(argv)
    if leftover:
        if args.command != "call" or any(item.startswith("-") for item in leftover):
            parser.error(f"unrecognized arguments: {' '.join(leftover)}")
        args.params = [*args.params, *leftover]
    return args.run(args)
