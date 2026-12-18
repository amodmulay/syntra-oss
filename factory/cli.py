"""One-command start: `uv run factory` launches the API on http://127.0.0.1:8000.

Admin commands (phase U1), run on the machine that holds the data folder:
  factory admin create                  make a new global admin (asks for the username and password)
  factory admin reset-password <name>   set a temporary password; the user must change it at the next sign-in
                                        (this also clears that user's sign-in lockout)
  factory admin unlock <name> [--ip A]  clear a username's sign-in lockout; --ip also clears one address's budget

With FACTORY_AUTH=off the API starts without proxy headers, and refuses any request that carries forwarding headers.
"""

from __future__ import annotations

import getpass
import ipaddress
import sys

import uvicorn

from factory import accounts, auth

PASSWORD_PROMPT = "Password (12 to 256 characters): "


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["admin"]:
        _admin(args[1:])
        return
    if auth.auth_mode() == "off":  # never trust X-Forwarded-* from anywhere: auth-off is loopback only
        uvicorn.run("factory.api:app", host="127.0.0.1", port=8000, reload=False,
                    proxy_headers=False, forwarded_allow_ips="")
        return
    uvicorn.run("factory.api:app", host="127.0.0.1", port=8000, reload=False)


def _fail(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(1)


def _ask_password() -> str:
    """Typed twice, never echoed. The password is not printed anywhere."""
    first = getpass.getpass(PASSWORD_PROMPT)
    second = getpass.getpass("Repeat password: ")
    if first != second:
        _fail("the two passwords do not match")
    return first


def _admin(args: list[str]) -> None:
    if args == ["create"]:
        username = input("Admin username: ").strip()
        password = _ask_password()
        try:
            user = accounts.create_user(username, password, global_role="admin")
        except accounts.AccountError as exc:
            _fail(exc.message)
        print(f"created admin '{user['username']}'")
        return
    if len(args) == 2 and args[0] == "reset-password":
        user = accounts.get_user(username=args[1])
        if user is None:
            _fail(f"no user named '{args[1].lower()}'")
        password = _ask_password()
        try:
            accounts.reset_password(user["id"], password)
        except accounts.AccountError as exc:
            _fail(exc.message)
        print(f"password reset for '{user['username']}'; they must change it at the next sign-in")
        return
    if args[:1] == ["unlock"] and (len(args) == 2 or (len(args) == 4 and args[2] == "--ip")):
        address = args[3] if len(args) == 4 else None
        if address is not None:
            try:
                ipaddress.ip_address(address)
            except ValueError:
                _fail("--ip needs an IP address")
        name = args[1].lower()
        accounts.clear_failures(accounts.user_limit_key(name))  # no account check: a lock can name no account
        print(f"unlocked sign-in for '{name}'")
        if address is not None:
            accounts.clear_failures(accounts.ip_limit_key(address))
            print(f"cleared the sign-in budget for address {address}")
        return
    _fail("usage: factory admin create | factory admin reset-password <username> | "
          "factory admin unlock <username> [--ip <address>]")


if __name__ == "__main__":
    main()
