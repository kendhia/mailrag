"""Owner-only Gmail OAuth and background worker controls."""

import json
import secrets
import time
from threading import Lock

from flask import abort, redirect, render_template, request
from google.auth.transport.requests import AuthorizedSession
from google_auth_oauthlib.flow import Flow

from mailrag import jobs
from mailrag.mail.gmail import CLIENT, SCOPE, get


def routes(app, gmail, hostname, *, internal=False):
    pending = {}
    lock = Lock()
    local = "http://127.0.0.1:8791"
    remote = f"https://{hostname}:8446"
    callback = "/gmail/callback"

    def origin():
        port = (
            request.headers.get("X-Mailrag-Port")
            if internal
            else request.environ["SERVER_PORT"]
        )
        return local if port == "8791" else remote

    def setup(error=None):
        return render_template(
            "gmail.html",
            local=local + callback,
            remote=remote + callback,
            error=error,
            configured=CLIENT.exists(),
        )

    @app.get("/gmail")
    def gmail_setup():
        return setup()

    @app.get("/gmail/status")
    def status():
        return gmail.snapshot()

    if internal:

        @app.get("/gmail/dashboard")
        def metrics():
            return jobs.dashboard(gmail)

    @app.post("/gmail/<action>")
    def control(action):
        if request.headers.get("Origin") != origin():
            abort(403)
        if action in ("job-pause", "job-resume", "job-cancel"):
            jobs.control(gmail.path.parent, action[4:])
            return redirect("/dashboard", 303)
        if action == "sync":
            gmail.sync_now()
        elif action == "pause":
            gmail.pause()
        elif action == "resume":
            gmail.resume()
        elif action == "disconnect":
            with lock:
                pending.clear()
                gmail.disconnect()
        elif action == "connect":
            if not CLIENT.exists():
                return redirect("/gmail", 303)
            try:
                config = json.loads(CLIENT.read_text())["web"]
                if config.get(
                    "token_uri"
                ) != "https://oauth2.googleapis.com/token" or config.get(
                    "auth_uri"
                ) not in (
                    "https://accounts.google.com/o/oauth2/auth",
                    "https://accounts.google.com/o/oauth2/v2/auth",
                ):
                    return setup("Use the original Google Cloud OAuth client settings.")
                uri = origin() + callback
                if uri not in config.get("redirect_uris", []):
                    return setup(
                        "Add this origin’s callback URL to the Web client and download the updated JSON."
                    )
                flow = Flow.from_client_config(
                    {"web": config},
                    scopes=[SCOPE],
                    redirect_uri=uri,
                    autogenerate_code_verifier=True,
                )
                url, state = flow.authorization_url(
                    access_type="offline", prompt="consent"
                )
            except (ValueError, KeyError, OSError, TypeError):
                return setup("Check the downloaded Web application client JSON.")
            nonce = secrets.token_urlsafe(32)
            with lock:
                pending.clear()
                pending[state] = (nonce, flow, time.monotonic() + 600)
            response = redirect(url, 303)
            response.set_cookie(
                "mailrag_oauth",
                nonce,
                max_age=600,
                httponly=True,
                secure=origin() == remote,
                samesite="Lax",
                path=callback,
            )
            return response
        else:
            abort(404)
        return redirect("/", 303)

    @app.get(callback)
    def complete():
        state = request.args.get("state", "")
        with lock:
            attempt = pending.get(state)
            if not attempt:
                abort(400)
            nonce, flow, expiry = attempt
            if (
                request.cookies.get("mailrag_oauth") != nonce
                or time.monotonic() > expiry
                or flow.redirect_uri != origin() + callback
            ):
                abort(400)
            pending[state] = (
                None  # Consume once; disconnect can still cancel the exchange.
            )
        if not request.args.get("code"):
            return setup(
                "Google authorization was cancelled. No new connection was saved."
            )
        try:
            flow.fetch_token(code=request.args["code"], timeout=30)
            creds = flow.credentials
            if not creds.refresh_token:
                return setup("Google did not grant offline access. Please reconnect.")
            with AuthorizedSession(creds) as session:
                session.trust_env = False
                account = get(session, "profile")["emailAddress"]
        except Exception:
            # OAuth exceptions may contain the authorization code or response body.
            return setup(
                "Google authorization failed. Check the Gmail API, test user and client settings, then retry."
            )
        try:
            with lock:
                if state not in pending:
                    abort(400)
                pending.clear()
                gmail.connect(creds, account)
        except ValueError as exc:
            return setup(str(exc))
        response = redirect("/", 303)
        response.delete_cookie("mailrag_oauth", path=callback)
        return response
