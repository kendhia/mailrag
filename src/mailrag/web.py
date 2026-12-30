"""Search and Gmail controls. The second port is only for Tailscale Serve."""

import json
import secrets
import sqlite3
from pathlib import Path
from urllib.parse import unquote

from flask import Flask, Response, abort, render_template, request

from mailrag import jobs
from mailrag.clients import integrations, interface
from mailrag.documents import document_web
from mailrag.documents.document_store import catalog_path
from mailrag.insights import analytics
from mailrag.mail import reader
from mailrag.mail.gmail import Gmail
from mailrag.mail.gmail_web import routes
from mailrag.search import explore, library
from mailrag.search.core import Search, encoder_for
from mailrag.search.filters import Query
from mailrag.search.index_profile import model_label
from mailrag.search.retrieval import Retrieval


def create_app(path, owner="", hostname="", *, password=None, gateway=None):
    app = Flask(__name__, static_folder="static")
    app.config["MAX_CONTENT_LENGTH"] = 32768
    app.add_template_filter(explore.emphasize, "emphasize")
    gmail = gateway or Gmail(path)
    app.extensions["gmail"] = gmail
    if gateway is None:
        routes(app, gmail, hostname)
    else:
        if not password:
            raise RuntimeError("Missing web credential")
        gateway.register(app)
        reader.register(app, path)
        analytics.register(app, path, gateway)
        document_web.register(app, path)
        library.register(app, path)
    engine = Retrieval(path, lambda db: encoder_for(db), Search)
    if gateway is not None:
        app.config["INTEGRATIONS"] = True
        credentials = integrations.Credentials(path)
        credentials.register(app)
        interface.register(app, engine)

    @app.before_request
    def authorize():
        local = request.environ["SERVER_PORT"] == "8791"
        if local:
            hosts = {"127.0.0.1:8791", "localhost:8791"}
            if request.host not in hosts:
                abort(403)
        else:
            login = unquote(request.headers.get("Tailscale-User-Login", ""))
            if not owner or login != owner or request.host != f"{hostname}:8446":
                abort(403)
        if gateway is not None and request.blueprint == "machine":
            if (
                "Origin" in request.headers
                or request.query_string
                or "Sec-Fetch-Site" in request.headers
            ):
                abort(403)
            return credentials.authenticate(local)
        if password is not None:
            auth = request.authorization
            if not (
                auth
                and auth.type == "basic"
                and auth.username == "mailrag"
                and secrets.compare_digest((auth.password or "").encode(), password)
            ):
                return Response(
                    "Authentication required",
                    401,
                    {"WWW-Authenticate": 'Basic realm="Mailrag"'},
                )
        if request.method == "POST":
            origin = request.headers.get("Origin")
            expected = ("http://" if local else "https://") + request.host
            if (origin or password is not None) and origin != expected:
                abort(403)

    @app.after_request
    def privacy(response):
        if gateway is not None and request.blueprint == "machine":
            response = credentials.finish(response)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self' https://accounts.google.com;  object-src 'none'"
        )
        if request.path.startswith(("/library", "/integrations")) or request.path in (
            "/explore",
            "/read",
            "/browse",
            "/attachment",
            "/analytics",
            "/analytics/messages",
            "/documents",
            "/document",
        ):
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'self'; img-src data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
            )
        return response

    @app.get("/dashboard")
    def dashboard():
        stats = jobs.dashboard(gmail) if gateway is None else gateway.dashboard()
        return render_template(
            "dashboard.html", stats=stats, search_mib=jobs.memory_mib()
        )

    @app.get("/roadmap")
    def roadmap():
        return render_template("roadmap.html")

    @app.get("/licenses")
    def licenses():
        root = Path(app.root_path)
        if not (root / "LICENSE").is_file():
            root = root.parents[1]  # Source checkout, before installation.
        return render_template(
            "licenses.html",
            license_text=(root / "LICENSE").read_text(encoding="utf-8"),
            credits=(root / "THIRD_PARTY.md").read_text(encoding="utf-8"),
        )

    @app.get("/architecture")
    def architecture():
        return render_template("architecture.html")

    @app.get("/benchmarks/indexing")
    def indexing_benchmarks():
        data = json.loads((Path(app.root_path) / "static/indexing.json").read_text())
        return render_template("indexing.html", data=data)

    @app.get("/benchmarks")
    def benchmarks():
        # Serve only the checked-in aggregate report, never benchmark a live mailbox.
        report = json.loads((Path(app.root_path) / "static/benchmark.json").read_text())
        documents = json.loads(
            (Path(app.root_path) / "static/documents.json").read_text()
        )
        ocr = json.loads((Path(app.root_path) / "static/ocr.json").read_text())
        layout = json.loads((Path(app.root_path) / "static/layouts.json").read_text())
        backends = json.loads(
            (Path(app.root_path) / "static/backends.json").read_text()
        )
        return render_template(
            "benchmarks.html",
            report=report,
            documents=documents,
            retrieval=json.loads(
                (Path(app.root_path) / "static/retrieval.json").read_text()
            ),
            ocr=ocr,
            layout=layout,
            backends=backends,
            precision=json.loads(
                (Path(app.root_path) / "static/precision.json").read_text()
            ),
            contention=json.loads(
                (Path(app.root_path) / "static/contention.json").read_text()
            ),
        )

    @app.get("/docs")
    def docs():
        return render_template("docs.html")

    @app.post("/explore")
    @app.route("/", methods=["GET", "POST"])
    def home():
        navigating = request.path == "/explore"
        if navigating and gateway is None:
            abort(404)
        query = request.form.get("q", "").strip()
        parsed = None
        if request.method == "POST" and not navigating:
            try:
                if len(query) <= 2000:
                    parsed = Query(query)
            except ValueError:
                pass
        scope = parsed.filters.get("in", "all") if parsed else "all"
        count = passages = 0
        model = None
        results = error = question = None
        files, file_error = [], None
        include_files = (
            gateway is not None
            and request.method == "POST"
            and not navigating
            and scope != "emails"
            and parsed is not None
            and catalog_path(path).is_file()
        )
        if path.is_file():
            try:
                with engine.snapshot() as view:
                    count, passages = view.count, view.passages
                    model = model_label(view.profile)
                    if count and request.method == "POST":
                        if navigating:
                            return explore.explore(view.search(), path)
                        if include_files and (
                            scope != "documents" or not parsed.strict
                        ):
                            question = view.question(parsed)
                        results = (
                            []
                            if scope == "documents"
                            else view.search().query(
                                query,
                                10,
                                reader_links=gateway is not None,
                                question=question,
                            )
                        )
            except ValueError as exc:
                error = str(exc)
            except RuntimeError:
                error = "Local embedding worker unavailable. Please retry shortly."
            except sqlite3.Error:
                error = "Index unavailable. If an import is running, retry shortly."
        if navigating:
            return render_template(
                "explore.html",
                error=error or "No indexed messages.",
                files=[],
                results=None,
            ), 400
        if include_files and count:
            files, file_error = document_web.unified(path, query, question)
        elif scope == "documents":
            file_error = "Document catalog unavailable. Run the attachment scan first."
        display = {
            "terms": parsed.text if parsed else "",
            "notices": parsed.notices if parsed else [],
            "scope": scope,
        }
        if (
            request.method == "POST"
            and request.headers.get("X-Mailrag-View") == "results"
        ):
            # Searching must not wait for the separate Gmail status socket.
            return render_template(
                "results.html",
                query=query,
                **display,
                files=files,
                file_error=file_error,
                results=results,
                error=error
                or ("No indexed mail available yet." if not count else None),
                reader_enabled=gateway is not None,
            )
        return render_template(
            "home.html",
            **display,
            files=files,
            file_error=file_error,
            count=count,
            passages=passages,
            model=model,
            query=query,
            results=results,
            error=error,
            sync=gmail.snapshot(),
            reader_enabled=gateway is not None,
        )

    return app
