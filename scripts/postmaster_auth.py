"""One-off: sign in to Google Postmaster Tools and save the refresh token into .env.

  python scripts/postmaster_auth.py

Needs POSTMASTER_CLIENT_ID and POSTMASTER_CLIENT_SECRET in .env (an OAuth client of type
"Desktop app"). A browser opens; sign in with the Google account that verified the sending
domains in postmaster.google.com. The token is written to .env and never printed.
Then copy the three POSTMASTER_* values to Railway (or ask Claude to).
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from dotenv import dotenv_values                                      # noqa: E402
from google_auth_oauthlib.flow import InstalledAppFlow                # noqa: E402

from integrations.postmaster import SCOPES                            # noqa: E402

ENV = os.path.join(ROOT, ".env")


def main():
    env = dotenv_values(ENV)
    cid, secret = env.get("POSTMASTER_CLIENT_ID"), env.get("POSTMASTER_CLIENT_SECRET")
    if not cid or not secret:
        sys.exit("Add POSTMASTER_CLIENT_ID and POSTMASTER_CLIENT_SECRET to .env first.")
    flow = InstalledAppFlow.from_client_config(
        {"installed": {"client_id": cid, "client_secret": secret,
                       "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                       "token_uri": "https://oauth2.googleapis.com/token",
                       "redirect_uris": ["http://localhost"]}}, SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    if not creds.refresh_token:
        sys.exit("Google returned no refresh token. Remove the app at myaccount.google.com/permissions and retry.")
    text = open(ENV, encoding="utf-8").read()
    line = f"POSTMASTER_REFRESH_TOKEN={creds.refresh_token}"
    if re.search(r"^POSTMASTER_REFRESH_TOKEN=.*$", text, re.M):
        text = re.sub(r"^POSTMASTER_REFRESH_TOKEN=.*$", lambda _: line, text, flags=re.M)
    else:
        text = text.rstrip("\n") + "\n" + line + "\n"
    open(ENV, "w", encoding="utf-8").write(text)
    print(f"Saved POSTMASTER_REFRESH_TOKEN to .env ({len(creds.refresh_token)} chars).")

    os.environ.update({"POSTMASTER_CLIENT_ID": cid, "POSTMASTER_CLIENT_SECRET": secret,
                       "POSTMASTER_REFRESH_TOKEN": creds.refresh_token})
    from integrations import postmaster
    for d in postmaster.list_domains():
        print(f"  {d['domain']}: {'verified' if d['verified'] else 'NOT verified'} ({d['permission']})")


if __name__ == "__main__":
    main()
