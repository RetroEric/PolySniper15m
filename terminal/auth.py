import hashlib
import html
import json
import os
import secrets
import tempfile
from getpass import getpass
from pathlib import Path

from .venue import protect_private_content, read_private_file


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=64 * 1024 * 1024)


def is_pin(password):
    return len(password) == 4 and password.isascii() and password.isdigit()


def load_login(path: Path):
    try:
        record = json.loads(read_private_file(path))
        username = record.get("username")
        kind = record.get("kind", "password")
        if (
            ("username" in record and (not isinstance(username, str) or not 1 <= len(username) <= 64))
            or kind not in {"pin", "password"} or (kind == "pin" and username is not None)
            or len(bytes.fromhex(record["salt"])) != 16 or len(bytes.fromhex(record["hash"])) != 64
        ):
            raise ValueError
        return record
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("Invalid PolySniper15m login configuration. Check login.json and its permissions.") from None


def save_login(path: Path, password, *, username=None, replace=False):
    salt = secrets.token_bytes(16)
    record = {"kind": "pin" if is_pin(password) else "password", "salt": salt.hex(),
              "hash": password_hash(password, salt).hex()}
    if username is not None:
        record["username"] = username
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(protect_private_content(json.dumps(record)))
            file.flush()
            os.fsync(file.fileno())
            file.close()
            if replace:
                os.replace(temporary, path)
            else:
                os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return record


def configure(path: Path):
    username = input("PolySniper15m username: ").strip()
    password = getpass("PolySniper15m password: ")
    confirmation = getpass("Repeat password: ")
    if not username or len(username) > 64 or not 12 <= len(password) <= 256 or password != confirmation:
        raise SystemExit("Choose a username and matching passwords of 12–256 characters.")
    save_login(path, password, username=username, replace=True)


def page(title, content, message=""):
    notice = f'<p class="notice" role="alert">{html.escape(message)}</p>' if message else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>
<style>
:root {{ color-scheme: dark; background: #000000; color: #f7f5ff; font: 16px/1.5 system-ui, sans-serif; }}
* {{ box-sizing: border-box; }}
main {{ width: min(36rem, calc(100% - 2rem)); margin: clamp(1rem, 9vh, 6rem) auto;
  padding: clamp(1.25rem, 5vw, 2.25rem); border: 1px solid #322a46; border-radius: 1rem; background: #09080f; }}
h1 {{ font-size: clamp(1.45rem, 5vw, 2rem); line-height: 1.15; margin: 0 0 1rem; }}
p, ol {{ color: #c7bfda; }} ol {{ padding-left: 1.4rem; }} li + li {{ margin-top: .35rem; }}
label, input {{ display: block; }} label {{ font-weight: 600; }}
input:not([type=hidden]) {{ width: 100%; margin: .35rem 0 1rem; padding: .65rem .8rem; font: inherit;
  border: 1px solid #574b71; border-radius: .45rem; background: #000000; color: inherit; }}
button {{ padding: .65rem 1rem; border: 0; border-radius: .45rem; background: #69eaff; color: #050711;
  font: inherit; font-weight: 700; cursor: pointer; }}
button.secondary {{ background: #30214d; color: inherit; }}
a {{ color: #69eaff; }} :focus-visible {{ outline: 2px solid #69eaff; outline-offset: 3px; }}
.notice {{ padding: .75rem; border-radius: .45rem; background: #46282c; color: #ffdddf; }}
</style></head><body><main><h1>{title}</h1>{notice}{content}</main></body></html>"""


def login_page(message="", *, username_required=False, pin=False, setup=False):
    username = (
        '<label>Username<input name="username" autocomplete="username" maxlength="64" required></label>'
        if username_required else ""
    )
    action = "/login?setup=1" if setup else "/login"
    secret_label = "PIN" if pin else "Password"
    secret_attributes = 'inputmode="numeric" pattern="[0-9]{4}" maxlength="4"' if pin else 'maxlength="256"'
    return page("Sign in to PolySniper15m", f"""<form action="{action}" method="post">
{username}
<label>{secret_label}<input name="password" type="password" autocomplete="current-password"
  {secret_attributes} required></label>
<button type="submit">Sign in</button></form>""", message)


def setup_login_page(token, message=""):
    return page("Set up PolySniper15m", f"""
<p>Choose a 4-digit PIN for this computer or a password of 12 to 256 characters.
Choose a password if you plan to access PolySniper15m from another device.</p>
<form action="/setup" method="post">
<input type="hidden" name="token" value="{token}">
<label>PIN or password<input name="password" type="password" autocomplete="new-password" maxlength="256"
  pattern="([0-9]{{4}}|.{{12,256}})" required></label>
<label>Confirm PIN or password<input name="confirmation" type="password" autocomplete="new-password" maxlength="256" required></label>
<button type="submit">Save and continue</button></form>""", message)


def setup_account_page(token, message="", *, saved_key_id=None):
    instructions = """
<ol>
<li>Complete identity verification in the Polymarket US app.</li>
<li>Open the <a href="https://polymarket.us/developer" target="_blank" rel="noopener noreferrer">Polymarket US developer portal</a>
and sign in the same way you did in the app.</li>
<li>Create an API key and paste the matching Key ID and Secret Key below. The portal shows the secret only once.</li>
</ol>"""
    key_id = html.escape(saved_key_id or "", quote=True)
    required = "" if saved_key_id else "required"
    return page("Connect Polymarket US", f"""{instructions}
<p>PolySniper15m checks your balance before saving the key. On restart, it reconnects to monitor positions
and configured exits. Funded automation starts off.</p>
<form action="/setup/account" method="post" autocomplete="off">
<input type="hidden" name="token" value="{token}">
<label>Key ID<input name="key_id" value="{key_id}" maxlength="150" spellcheck="false" required></label>
<label>Secret Key<input name="secret_key" type="password" maxlength="256" spellcheck="false" {required}></label>
<button type="submit">Verify and save key</button></form>
<form action="/setup/account/skip" method="post">
<input type="hidden" name="token" value="{token}">
<p>You can connect a key later in Settings.</p>
<button type="submit" class="secondary">Skip for now</button></form>""", message)
