"""The web application: upload page, dashboard and per-app detail view.

Deliberately server-rendered with a little polling JavaScript. There is no
build step for this UI, which means the launcher can never be broken by the
same npm problems it exists to absorb.
"""
from __future__ import annotations

import os
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable

from contextlib import asynccontextmanager
from urllib.parse import quote

import psutil
from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               PlainTextResponse, RedirectResponse)
from fastapi.templating import Jinja2Templates

from . import __version__
from . import appdata, auth, config, db, deployer, errors, files, hostinfo, metrics, naming, native
from . import procmem, selfupdate, settings as app_settings, thumbs
from . import charts, ports
from . import runtime
from . import supervisor

BASE_DIR = Path(__file__).parent
_started_at = time.time()
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

@asynccontextmanager
async def lifespan(_: FastAPI):
    config.ensure_dirs()
    db.init()
    # Remember how we were started, so an update can start us the same way.
    selfupdate.record_launch_command()
    if config.RUNTIME == "native":
        # Apps do not survive a machine restart on their own, so bring back
        # whatever was running before, then keep watching them.
        supervisor.restore_on_startup()
        supervisor.start_background()
    yield
    supervisor.stop_background()


app = FastAPI(
    title="App Launcher", docs_url=None, redoc_url=None, lifespan=lifespan
)

# The Server tab, and nothing else. This is where the launcher updates and
# restarts itself, which is the mistake worth a deliberate step; deploying,
# stopping and starting an app are everyday work for the whole team and stay
# open. Written as a closed list rather than a list of exceptions, so a route
# added later is open unless somebody decides otherwise.
_GUARDED_PREFIX = "/admin"


def _is_guarded(path: str) -> bool:
    return path == _GUARDED_PREFIX or path.startswith(_GUARDED_PREFIX + "/")


@app.middleware("http")
async def require_password(request: Request, call_next):
    """Put the Server tab behind the password, and nothing else behind it.

    The deployed apps run in their own processes on their own ports and never
    reach this middleware, so every link already shared with colleagues keeps
    working whether or not a password is set.
    """
    if not auth.required() or not _is_guarded(request.url.path):
        return await call_next(request)

    if auth.valid(request.cookies.get(auth.COOKIE)):
        return await call_next(request)

    # A script gets an answer it can act on; a browser gets the form, with
    # where it was headed so it lands there after signing in. (/api/ is not
    # checked here any more: nothing under /api/ is guarded, so a test for it
    # would only suggest otherwise.)
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"detail": "Password required"}, status_code=401)

    destination = request.url.path
    if request.url.query:
        destination += f"?{request.url.query}"
    return RedirectResponse(f"/login?next={quote(destination)}", status_code=303)


def _fmt_time(value: float | None) -> str:
    if not value:
        return "-"
    return datetime.fromtimestamp(value).strftime("%d %b %Y, %H:%M")


templates.env.filters["datetime"] = _fmt_time
templates.env.filters["bytes"] = metrics.human_bytes


def runtime_state(row) -> str:
    """A one-word description of what this app's processes are doing."""
    if config.RUNTIME == "native":
        if not row["front_pid"]:
            return "stopped"
        alive = native.is_running(row["front_pid"], f"--port {row['host_port']}")
        return "running" if alive else "missing"
    return runtime.container_state(row["container_id"] or "")


def runtime_ready() -> tuple[bool, str]:
    """Whether this server can currently build and run apps at all."""
    blocking = [p for p in config.environment_problems() if "every deploy fails" in p]
    if blocking:
        return False, blocking[0]
    if config.RUNTIME == "native":
        tools = native.toolchain_report()
        if not tools["npm"]:
            return False, (
                "Node.js was not found, so apps with a frontend cannot be built. "
                "Backend-only apps still work."
            )
        return True, ""
    if not runtime.docker_available():
        return False, "Docker is not running on this server."
    return True, ""


def _app_url(row, request: Request | None = None) -> str | None:
    """A link to an app, built from the address this page was reached on.

    Anyone reading the dashboard has just proved they can reach this machine
    at whatever host is in their address bar, so that is the host their app
    links should use. Building them from a name typed once into settings.cmd
    is how every link on the dashboard came to point at an address the server
    no longer had after a reboot.
    """
    if not row["host_port"]:
        return None
    host = None
    if request is not None:
        host = request.url.hostname
    if not host:
        host = config.PUBLIC_HOST
    # An IPv6 literal needs its brackets back before it goes in a URL.
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{row['host_port']}"


def _require_app(name: str):
    row = db.get_app_by_name(name)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No app named {name}")
    return row


# Order the dashboard puts apps in: what is running first, what needs
# attention last, so the useful links are always at the top of the page.
# Bulk setting fields are named after the setting, so the form can carry any
# set of them. Prefixed to keep them apart from the form's own fields.
SETTING_FIELD_PREFIX = "setting__"

_STATUS_ORDER = {
    "live": 0, "building": 1, "needs_setup": 2, "stopped": 3, "new": 4, "failed": 5,
}


def _clean_groups(names: Iterable[str]) -> list[str]:
    """Only groups this server offers, in the order it offers them.

    A form can send anything, and the configured list can change under a page
    somebody left open. Filtering against config.GROUPS means neither can put
    a group on the dashboard that has no tab to reach it by.
    """
    chosen = {name.strip() for name in names if name and name.strip()}
    return [group for group in config.GROUPS if group in chosen]


def _app_summary(row, request: Request | None = None,
                 groups: list[str] | None = None) -> dict:
    """Everything the dashboard shows about one app."""
    latest = db.list_deploys(int(row["id"]), limit=1)
    deploy = latest[0] if latest else None
    usage = metrics.for_app(row) if config.RUNTIME == "native" else None

    summary = {
        "name": row["name"],
        "status": row["status"],
        "kind": row["kind"],
        "owner": row["owner"] or "",
        "url": _app_url(row, request),
        "port": row["host_port"],
        "thumb": thumbs.has_thumb(row["name"]),
        "tile": thumbs.tile(row["name"]),
        "data_size": appdata.human_size(appdata.size_bytes(row["name"])),
        "deployed_at": deploy["created_at"] if deploy else None,
        "deploy_status": deploy["status"] if deploy else None,
        "error": deploy["error_summary"] if deploy else None,
        "usage": None,
        "memory_mb": None,
        "missing_settings": [d["name"] for d in db.missing_settings(int(row["id"]))],
        # Passed in by the caller when it has already fetched every app's
        # groups in one query; looked up here for a lone card.
        "groups": _clean_groups(
            db.app_groups(int(row["id"])) if groups is None else groups
        ),
    }
    if usage is not None:
        # Memory is shown against the per-app limit, since that is the number
        # the supervisor acts on - not against the whole machine.
        memory_percent = min(
            100.0, usage.memory_mb / max(config.APP_MEMORY_LIMIT_MB, 1) * 100
        )
        summary["usage"] = {
            "cpu_percent": round(usage.cpu_percent, 1),
            "cpu_state": metrics.state_for(usage.cpu_percent),
            "memory_mb": round(usage.memory_mb),
            "memory_percent": round(memory_percent),
            "memory_state": metrics.state_for(memory_percent),
            "memory_limit_mb": config.APP_MEMORY_LIMIT_MB,
            "disk": metrics.human_bytes(usage.disk_bytes),
            "uptime": metrics.human_duration(metrics.uptime_seconds(row["front_pid"])),
        }
        summary["memory_mb"] = summary["usage"]["memory_mb"] or None
    return summary


def _all_summaries(request: Request | None = None) -> list[dict]:
    by_app = db.groups_by_app()
    summaries = [
        _app_summary(row, request, by_app.get(int(row["id"]), []))
        for row in db.list_apps()
    ]
    summaries.sort(key=lambda a: (_STATUS_ORDER.get(a["status"], 9), a["name"]))
    return summaries


def _grid_context(request: Request | None = None, group: str = "") -> dict:
    """Context for the app grid, including whether anything is still working.

    `group` filters the cards and nothing else. The tabs and their counts are
    built from every app, so a tab never disappears while you are standing on
    it, and the machine's own numbers stay the machine's own numbers rather
    than becoming "memory used by the Tools tab", which would mean nothing.
    """
    everything = _all_summaries(request)
    active = group if group in config.GROUPS else ""
    apps = [a for a in everything if not active or active in a["groups"]]
    host = metrics.host()
    return {
        "apps": apps,
        "all_apps": everything,
        "group": active,
        "group_tabs": [
            {"name": name,
             "count": sum(1 for a in everything if name in a["groups"])}
            for name in config.GROUPS
        ],
        "live_count": sum(1 for a in apps if a["status"] == "live"),
        # Busy is asked of every app, not the filtered ones: a build on another
        # tab still has to keep the poll fast, or it would finish unnoticed.
        "busy": any(
            a["status"] in ("building", "new") or a["deploy_status"] in ("queued", "building")
            for a in everything
        ),
        "host": host,
        "host_states": {
            "cpu": metrics.state_for(host["cpu_percent"]),
            "memory": metrics.state_for(host["memory_percent"]),
            "disk": metrics.state_for(host["disk_percent"]),
        },
    }


def _nav(active: str, request: Request | None = None) -> dict:
    """Shared chrome: which tab is current, and the count beside Dashboard.

    `signed_in` decides whether Sign out is offered. It is not the same as
    "a password is set": most people never sign in at all, because only the
    Server tab asks, and a Sign out button for a session they do not have
    would be a control that does nothing.
    """
    token = request.cookies.get(auth.COOKIE) if request is not None else None
    return {
        "active_tab": active,
        "nav_app_count": len(db.list_apps()),
        "password_set": auth.required(),
        "signed_in": auth.required() and auth.valid(token),
    }


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/", bad: str = ""):
    if not auth.required() or auth.valid(request.cookies.get(auth.COOKIE)):
        return RedirectResponse(next or "/", status_code=303)
    return templates.TemplateResponse(
        request, "login.html", {"next": next or "/", "bad": bool(bad)}
    )


@app.post("/login")
async def do_login(request: Request, password: str = Form(""), next: str = Form("/")):
    # Somewhere else on this server, or nowhere. An attacker-supplied `next`
    # must not be able to bounce somebody off to another site.
    destination = next if next.startswith("/") and not next.startswith("//") else "/"
    if not auth.check(password):
        return RedirectResponse(
            f"/login?bad=1&next={quote(destination)}", status_code=303
        )

    response = RedirectResponse(destination, status_code=303)
    response.set_cookie(
        auth.COOKIE, auth.issue(),
        max_age=auth.SESSION_DAYS * 86400,
        httponly=True,        # not readable by an app's JavaScript
        samesite="lax",
        # Not `secure`: this server speaks plain HTTP, and a secure cookie
        # would simply never be sent back.
    )
    return response


@app.post("/logout")
def do_logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.COOKIE)
    return response


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, group: str = ""):
    ready, problem = runtime_ready()
    return templates.TemplateResponse(
        request, "index.html",
        {
            **_grid_context(request, group), **_nav("dashboard", request),
            "runtime_ready": ready, "runtime_problem": problem,
        },
    )


def _stats_context(request: Request) -> dict:
    """What the Stats tab shows: which apps people actually open.

    Everything here is a count. Nothing identifies a visitor, because nothing
    that identifies one is recorded - see launcher/visits.py.
    """
    from datetime import date, timedelta

    window = config.USAGE_DAYS
    today = date.today()
    days = charts.day_range(window, today)
    recent_days = charts.day_range(30, today)

    totals = db.opens_by_app(days[0])
    last_30 = db.opens_by_app(recent_days[0])
    last_7 = db.opens_by_app(charts.day_range(7, today)[0])

    rows: list[dict] = []
    for app_row in db.list_apps():
        app_id = int(app_row["id"])
        month = last_30.get(app_id, {})
        rows.append({
            "name": app_row["name"],
            "status": app_row["status"],
            "opens_30": month.get("opens", 0),
            "opens_7": last_7.get(app_id, {}).get("opens", 0),
            "opens_window": totals.get(app_id, {}).get("opens", 0),
            "from_launcher": month.get("from_launcher", 0),
            "last_open_at": app_row["last_open_at"],
            "spark": charts.area_path(
                charts.series_for(recent_days,
                                  db.daily_opens(recent_days[0], app_id)),
                width=120, height=26, pad=2,
            ),
        })

    rows.sort(key=lambda r: (-r["opens_30"], r["name"]))
    quiet = [r for r in rows if r["opens_30"] == 0]

    everything = db.daily_opens(days[0])
    weeks = charts.bucket_by_week(days, everything)
    # The newest week is still running, so it is always short. Plotting it
    # beside full weeks invents a decline that has not happened.
    complete = weeks[:-1] if len(weeks) > 1 else weeks

    month_total = sum(r["opens_30"] for r in rows)
    return {
        "window_days": window,
        "rows": rows,
        "ranked": charts.bar_rows(
            [(r["name"], r["opens_30"]) for r in rows if r["opens_30"]][:10]
        ),
        "quiet": quiet,
        "opens_7": sum(r["opens_7"] for r in rows),
        "opens_30": month_total,
        "from_launcher_30": sum(r["from_launcher"] for r in rows),
        "active_apps": sum(1 for r in rows if r["opens_30"]),
        "app_total": len(rows),
        "weeks": complete,
        "week_series": charts.area_path(
            [w["total"] for w in complete], width=640, height=120
        ),
        "has_data": month_total > 0 or any(r["opens_window"] for r in rows),
        "counting_since": _counting_since(),
    }


def _counting_since() -> float | None:
    """When this server started counting, so an empty page can say so.

    Without it, a dashboard that has been live for months but only counting
    since yesterday reads as "nobody uses any of this".
    """
    marker = config.DATA_DIR / "usage-since"
    try:
        return float(marker.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pass
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        marker.write_text(str(now), encoding="utf-8")
        return now
    except OSError:
        return None


@app.get("/stats", response_class=HTMLResponse)
def stats_page(request: Request):
    return templates.TemplateResponse(
        request, "stats.html",
        {**_nav("stats", request), **_stats_context(request)},
    )


@app.get("/deploy", response_class=HTMLResponse)
def deploy_page(request: Request):
    ready, problem = runtime_ready()
    return templates.TemplateResponse(
        request, "deploy.html",
        {
            **_nav("deploy", request), "app_count": len(db.list_apps()),
            "runtime_ready": ready, "runtime_problem": problem,
            "all_groups": config.GROUPS, "chosen_groups": [],
        },
    )


@app.get("/partials/apps", response_class=HTMLResponse)
def partial_apps(request: Request, group: str = ""):
    """The app grid on its own, for the dashboard's live refresh.

    It takes the group so a refresh lands on the tab the person is looking at
    rather than silently resetting them to All every few seconds.
    """
    return templates.TemplateResponse(
        request, "_apps.html", _grid_context(request, group)
    )


@app.get("/api/apps")
def api_apps(request: Request):
    """Backs the dashboard's live refresh, so a building app updates in place."""
    apps = _all_summaries(request)
    return {
        "apps": apps,
        "live_count": sum(1 for a in apps if a["status"] == "live"),
    }


class UploadTooLarge(Exception):
    """The uploaded file exceeded the configured cap mid-stream."""


async def _store_upload(app_name: str, file: UploadFile, stamp: str) -> Path:
    """Stream an upload to disk under a hard size cap.

    Written incrementally rather than read into memory, so a 2GB upload from
    someone who zipped their node_modules cannot exhaust RAM or fill the disk
    before we get a chance to reject it.
    """
    dest_dir = config.UPLOAD_DIR / app_name
    dest_dir.mkdir(parents=True, exist_ok=True)
    zip_path = dest_dir / f"{stamp}.zip"

    written = 0
    try:
        with open(zip_path, "wb") as out:
            while chunk := await file.read(1024 * 1024):
                written += len(chunk)
                if written > config.MAX_UPLOAD_BYTES:
                    raise UploadTooLarge
                out.write(chunk)
    except UploadTooLarge:
        zip_path.unlink(missing_ok=True)
        raise
    return zip_path


def _queue_deploy(app_id: int, app_name: str, zip_path: Path, uploaded_by: str,
                  stamp: str) -> int:
    log_path = config.LOG_DIR / app_name / f"{stamp}.log"
    deploy_id = db.create_deploy(
        app_id, str(zip_path), uploaded_by=uploaded_by, log_path=str(log_path)
    )
    deployer.enqueue(deploy_id)
    return deploy_id


def _too_large_message() -> str:
    limit_mb = config.MAX_UPLOAD_BYTES // (1024 * 1024)
    return (
        f"That ZIP is larger than {limit_mb} MB. This almost always means it "
        "contains a node_modules folder \u2014 please zip only your source code."
    )


@app.post("/upload")
async def upload(
    request: Request,
    name: str = Form(...),
    uploaded_by: str = Form(""),
    groups: list[str] = Form(default=[]),
    file: UploadFile = None,  # type: ignore[assignment]
):
    if file is None or not file.filename:
        return _error_page(request, "Please choose a ZIP file to upload.")

    try:
        app_name = naming.normalise(name)
    except naming.InvalidName as exc:
        return _error_page(request, str(exc))

    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    try:
        zip_path = await _store_upload(app_name, file, stamp)
    except UploadTooLarge:
        return _error_page(request, _too_large_message())

    row = db.get_app_by_name(app_name)
    app_id = int(row["id"]) if row else db.create_app(app_name, owner=uploaded_by.strip())

    # Uploading the same name again updates an existing app, and the form on
    # that path is the one on the Deploy page with nothing ticked. Only write
    # groups when some were chosen, so re-deploying an app does not quietly
    # empty the groups somebody set for it on its own page.
    chosen = _clean_groups(groups)
    if chosen or row is None:
        db.set_app_groups(app_id, chosen)

    deploy_id = _queue_deploy(app_id, app_name, zip_path, uploaded_by.strip(), stamp)
    return RedirectResponse(f"/app/{app_name}?deploy={deploy_id}", status_code=303)


@app.post("/app/{name}/replace")
async def replace_app(
    request: Request,
    name: str,
    uploaded_by: str = Form(""),
    stop_current: str = Form(""),
    file: UploadFile = None,  # type: ignore[assignment]
):
    """Replace a running app with a newer ZIP, keeping its name and link.

    By default the current version keeps serving while the new one builds and
    is only swapped out once the new one is proven to answer HTTP, so a broken
    upload cannot take a working dashboard offline. Ticking "stop_current"
    takes it down first, which is what you want when the old and new versions
    cannot both hold the same resource - a file, a database, a device.
    """
    row = _require_app(name)
    if file is None or not file.filename:
        return _error_page(request, "Please choose a ZIP file to upload.")

    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    try:
        zip_path = await _store_upload(name, file, stamp)
    except UploadTooLarge:
        return _error_page(request, _too_large_message())

    if stop_current:
        runtime.stop_container(row["container_id"] or "", remove=False)
        db.update_app(int(row["id"]), status="stopped")

    uploader = uploaded_by.strip() or (row["owner"] or "")
    deploy_id = _queue_deploy(int(row["id"]), name, zip_path, uploader, stamp)
    return RedirectResponse(f"/app/{name}?deploy={deploy_id}", status_code=303)


def _setting_rows(app_id: int) -> list[dict]:
    """What the Settings table shows: one row per value the app will run with.

    Two kinds sit side by side. A setting the app declared a default for came
    out of the ZIP, so it is no secret and its value is shown - hiding it would
    only stop someone checking what the app is configured with. Anything else
    was typed in by a person and stays masked.

    A default that has been overridden is still shown, with the value it fell
    back from, so it is obvious what changed and what "Reset" would restore.
    """
    defaults = db.declared_defaults(app_id)
    stored = {r["key"]: r for r in db.list_setting_keys(app_id)}
    values = db.settings_env(app_id)

    rows: list[dict] = []
    for key in sorted(set(defaults) | set(stored)):
        row = stored.get(key)
        default = defaults.get(key)
        secret = default is None
        rows.append({
            "key": key,
            "secret": secret,
            "value": app_settings.MASK if secret else values.get(key, default),
            "default": default,
            "overridden": bool(row and default is not None),
            "stored": bool(row),
            "updated_at": row["updated_at"] if row else None,
            "updated_by": row["updated_by"] if row else "",
        })
    return rows


@app.get("/app/{name}", response_class=HTMLResponse)
def app_detail(request: Request, name: str, deploy: int | None = None,
               setting_saved: str = "", setting_removed: str = "",
               setting_error: str = "", started: str = "", message: str = "",
               groups_saved: str = ""):
    row = _require_app(name)
    deploys = db.list_deploys(int(row["id"]), limit=10)
    current = db.get_deploy(deploy) if deploy else (deploys[0] if deploys else None)
    state = runtime_state(row)
    return templates.TemplateResponse(
        request, "detail.html",
        {
            **_nav("dashboard", request),
            "app": row,
            "url": _app_url(row, request),
            "deploys": deploys,
            "current": current,
            "container_state": state,
            "data_size": appdata.human_size(appdata.size_bytes(name)),
            "data_dir": appdata.dir_for(name),
            "usage": _app_summary(row, request)["usage"],
            "settings": _setting_rows(int(row["id"])),
            "declared_names": [
                d.get("name") for d in db.get_declared_settings(int(row["id"]))
                if d.get("name")
            ],
            "missing_settings": db.missing_settings(int(row["id"])),
            "outstanding_settings": db.unset_settings(int(row["id"])),
            "setting_field_prefix": SETTING_FIELD_PREFIX,
            "mask": app_settings.MASK,
            "memory_strikes": config.MEMORY_STRIKES_BEFORE_RESTART,
            "all_groups": config.GROUPS,
            "chosen_groups": _clean_groups(db.app_groups(int(row["id"]))),
            "groups_saved": bool(groups_saved),
            "setting_saved": setting_saved,
            "setting_removed": setting_removed,
            "setting_error": setting_error,
            "setting_started": bool(started),
            "message": message,
        },
    )


@app.get("/app/{name}/partial-status", response_class=HTMLResponse)
def partial_status(request: Request, name: str, deploy: int | None = None):
    """Just the part of an app's page that changes while a deploy runs."""
    row = _require_app(name)
    current = db.get_deploy(deploy) if deploy else None
    if current is None:
        recent = db.list_deploys(int(row["id"]), limit=1)
        current = recent[0] if recent else None
    return templates.TemplateResponse(
        request, "_appstatus.html",
        {"app": row, "url": _app_url(row, request), "current": current},
    )


@app.get("/app/{name}/log", response_class=PlainTextResponse)
def app_log(name: str, deploy: int | None = None):
    row = _require_app(name)
    target = db.get_deploy(deploy) if deploy else None
    if target is None:
        recent = db.list_deploys(int(row["id"]), limit=1)
        target = recent[0] if recent else None
    if target is None or not target["log_path"]:
        return PlainTextResponse("No log yet.")
    try:
        return PlainTextResponse(
            Path(target["log_path"]).read_text(encoding="utf-8", errors="replace")
        )
    except FileNotFoundError:
        return PlainTextResponse("No log yet.")


@app.get("/app/{name}/runtime-log", response_class=PlainTextResponse)
def app_runtime_log(name: str, lines: int = 400):
    """What the app itself printed, as opposed to what building it printed.

    Until this existed the only way to see why a backend had died was to open
    a file on the server's disk, which is exactly the thing nobody on the team
    can be asked to do. A build log that ends in SUCCESS and a backend that is
    not responding are not a contradiction: the app is started, and then it is
    on its own.
    """
    _require_app(name)
    path = config.LOG_DIR / name / "runtime.log"
    wanted = min(max(lines, 1), 5000)
    try:
        # Only the tail is read off disk. An app that has been up for weeks has
        # a log far larger than anything worth rendering, and reading all of it
        # to keep the last few hundred lines is how a log viewer takes a server
        # down rather than helping debug one.
        text = files.tail_text(path, wanted)
    except FileNotFoundError:
        return PlainTextResponse(
            "Nothing yet. This fills up once the app has been started."
        )
    if not text.strip():
        return PlainTextResponse("The app has not printed anything yet.")
    return PlainTextResponse(text)


@app.get("/app/{name}/thumb")
def app_thumb(name: str):
    """The captured picture of an app's home page, if there is one."""
    _require_app(name)
    path = thumbs.thumb_path(name)
    if not thumbs.has_thumb(name):
        raise HTTPException(status_code=404, detail="No picture yet")
    # Named by the file's own timestamp on the card, so a retake is picked up
    # without the browser holding on to the previous one.
    return FileResponse(path, media_type="image/png")


@app.post("/app/{name}/thumb/refresh")
def refresh_thumb(name: str, request: Request):
    """Retake the picture, for an app that has changed since it deployed."""
    row = _require_app(name)
    url = f"http://127.0.0.1:{row['host_port']}/" if row["host_port"] else ""
    taken = config.SCREENSHOTS_ENABLED and url and thumbs.capture(name, url)
    note = "Picture updated." if taken else (
        "Could not take a picture - the app must be running, and this server "
        "needs Microsoft Edge or Chrome installed."
    )
    return RedirectResponse(
        f"/app/{name}?message={quote(note)}", status_code=303
    )


@app.get("/app/{name}/status")
def app_status(request: Request, name: str, deploy: int | None = None):
    row = _require_app(name)
    target = db.get_deploy(deploy) if deploy else None
    if target is None:
        recent = db.list_deploys(int(row["id"]), limit=1)
        target = recent[0] if recent else None
    return {
        "app_status": row["status"],
        "deploy_status": target["status"] if target else "unknown",
        "url": _app_url(row, request),
        "error": target["error_summary"] if target else None,
    }


@app.get("/app/{name}/repair-prompt", response_class=PlainTextResponse)
def repair_prompt(name: str, deploy: int | None = None):
    """The paste-into-Claude text behind the 'Copy error for AI' button."""
    row = _require_app(name)
    target = db.get_deploy(deploy) if deploy else None
    if target is None:
        recent = db.list_deploys(int(row["id"]), limit=1)
        target = recent[0] if recent else None
    if target is None:
        return PlainTextResponse("Nothing to report yet.")

    log_text = ""
    if target["log_path"]:
        try:
            log_text = Path(target["log_path"]).read_text(
                encoding="utf-8", errors="replace"
            )
        except FileNotFoundError:
            pass
    diagnosis = errors.diagnose(log_text)
    if target["error_summary"]:
        diagnosis.summary = target["error_summary"]
    return PlainTextResponse(errors.repair_prompt(name, diagnosis, log_text))


@app.post("/app/{name}/groups")
def save_groups(name: str, groups: list[str] = Form(default=[])):
    """Set which groups this app is filed under.

    An empty list is a real answer, not a missing one - it means "no group",
    and the app then shows only under All. That is why the form always posts,
    even with nothing ticked.
    """
    row = _require_app(name)
    db.set_app_groups(int(row["id"]), _clean_groups(groups))
    return RedirectResponse(f"/app/{name}?groups_saved=1", status_code=303)


@app.post("/app/{name}/settings")
def save_setting(name: str, key: str = Form(...), value: str = Form(...),
                 updated_by: str = Form("")):
    """Store or replace one setting, then restart the app so it takes effect.

    Without the restart someone would set a key, see it listed, and watch the
    app carry on with the old value - which looks like the setting was ignored.
    """
    row = _require_app(name)
    try:
        clean_key = app_settings.clean_key(key)
        clean_value = app_settings.clean_value(value)
    except app_settings.InvalidSetting as exc:
        return RedirectResponse(
            f"/app/{name}?setting_error={quote(str(exc))}", status_code=303
        )

    db.set_setting(int(row["id"]), clean_key, clean_value, updated_by.strip())
    started = _apply_settings_change(db.get_app_by_name(name), updated_by.strip())
    return RedirectResponse(
        f"/app/{name}?setting_saved={quote(clean_key)}"
        + ("&started=1" if started else ""),
        status_code=303,
    )


@app.post("/app/{name}/settings/fill")
async def fill_settings(request: Request, name: str):
    """Take every outstanding setting at once.

    An app can declare several, and entering them one at a time means a page
    reload between each. The fields are named after the settings themselves,
    so this reads them off the form rather than from fixed parameters.
    """
    row = _require_app(name)
    form = await request.form()
    updated_by = str(form.get("updated_by", "")).strip()

    saved: list[str] = []
    for field, raw in form.multi_items():
        if not field.startswith(SETTING_FIELD_PREFIX):
            continue
        value = str(raw).strip()
        if not value:
            continue  # left blank: still outstanding, not an error
        try:
            key = app_settings.clean_key(field[len(SETTING_FIELD_PREFIX):])
            db.set_setting(int(row["id"]), key, app_settings.clean_value(value),
                           updated_by)
        except app_settings.InvalidSetting as exc:
            return RedirectResponse(
                f"/app/{name}?setting_error={quote(str(exc))}", status_code=303
            )
        saved.append(key)

    if not saved:
        return RedirectResponse(
            f"/app/{name}?setting_error={quote('Enter at least one value.')}",
            status_code=303,
        )

    started = _apply_settings_change(db.get_app_by_name(name), updated_by)
    return RedirectResponse(
        f"/app/{name}?setting_saved={quote(', '.join(saved))}"
        + ("&started=1" if started else ""),
        status_code=303,
    )


@app.post("/app/{name}/settings/{key}/delete")
def remove_setting(name: str, key: str):
    row = _require_app(name)
    db.delete_setting(int(row["id"]), key)
    _apply_settings_change(db.get_app_by_name(name))
    return RedirectResponse(
        f"/app/{name}?setting_removed={quote(key)}", status_code=303
    )


def _settle_held_deploy(app_id: int, by: str = "") -> None:
    """Close off the deploy that was waiting, now that the app has started.

    Left alone it stays "needs_setup" with its old message, and the page keeps
    saying the app is waiting for something it already has.

    The log is closed off too. It is written once, while the deploy runs, so a
    held one ended on "Waiting for settings" and stayed that way for good -
    the app could be started and serving while the last thing written about it
    still said it was waiting. Anyone who opened the log to check on it read a
    stale sentence and reasonably concluded the app had never come up.
    """
    recent = db.list_deploys(app_id, limit=1)
    if not recent or recent[0]["status"] != "needs_setup":
        return
    db.finish_deploy(int(recent[0]["id"]), "live", None)

    row = db.get_app(app_id)
    path = recent[0]["log_path"]
    if row is None or not path:
        return
    who = f" by {by}" if by else ""
    url = _app_url(row)
    try:
        with open(path, "a", encoding="utf-8", errors="replace") as log:
            log.write(f"\n[launcher] Settings supplied{who}. Starting the app...\n")
            if url:
                log.write(f"[launcher] SUCCESS. Your app is live at {url}\n")
            else:
                log.write("[launcher] The app was started.\n")
    except OSError:
        # The log is a convenience; losing it must not undo a good start.
        pass


def _apply_settings_change(row, by: str = "") -> bool:
    """Bring the app into line with its settings. True if it started.

    Three cases: it was waiting to be configured and now can run; it is
    running and needs the new value; or it is running but a setting it
    declared has just been removed, in which case it stops rather than
    carrying on in a state it said it could not work in.
    """
    if row is None:
        return False
    app_id = int(row["id"])
    missing = db.missing_settings(app_id)

    if row["status"] == "needs_setup":
        if missing:
            return False
        if config.RUNTIME == "native":
            # Whether it really started decides what the page says next, so
            # the answer is not thrown away.
            if not supervisor.launch(row, reason="Starting now that its settings are set."):
                return False
            _settle_held_deploy(app_id, by)
            # It was held at deploy time, so this is its first chance to be
            # photographed.
            fresh = db.get_app(app_id)
            if config.SCREENSHOTS_ENABLED and fresh and fresh["host_port"]:
                thumbs.capture(fresh["name"], f"http://127.0.0.1:{fresh['host_port']}/")
            return True
        return False

    if row["status"] != "live":
        return False

    if missing:
        # It declared this setting; running without it is the state we avoid.
        if config.RUNTIME == "native":
            supervisor.stop(row)
        else:
            runtime.stop_container(row["container_id"] or "", remove=False)
        db.update_app(app_id, status="needs_setup")
        return False

    # A held deploy means the version on disk is newer than the one running,
    # so this starts the new version rather than merely restarting the old.
    held = db.list_deploys(app_id, limit=1)
    taking_over = bool(held and held[0]["status"] == "needs_setup")
    reason = (
        "Starting the new version now that its settings are set."
        if taking_over
        else "Restarted to pick up a changed setting."
    )

    if config.RUNTIME == "native":
        supervisor.launch(row, reason=reason)
    else:
        try:
            runtime._run(["docker", "restart", row["container_id"] or ""])
        except runtime.DockerError:
            pass
    _settle_held_deploy(app_id)
    return taking_over


@app.post("/app/{name}/stop")
def stop_app(name: str):
    row = _require_app(name)
    # Set the status first: the supervisor only tends apps marked live, so
    # this stops it deciding the app has crashed and starting it again.
    db.update_app(int(row["id"]), status="stopped")
    if config.RUNTIME == "native":
        supervisor.stop(row)
    else:
        runtime.stop_container(row["container_id"] or "", remove=False)
    return RedirectResponse(f"/app/{name}", status_code=303)


@app.post("/app/{name}/start")
def start_app(name: str):
    row = _require_app(name)
    if config.RUNTIME == "native":
        supervisor.launch(row, reason="Started from the dashboard.")
    elif row["container_id"]:
        try:
            runtime._run(["docker", "start", row["container_id"]])
            db.update_app(int(row["id"]), status="live")
        except runtime.DockerError:
            db.update_app(int(row["id"]), status="failed")
    return RedirectResponse(f"/app/{name}", status_code=303)


@app.post("/app/{name}/redeploy/{deploy_id}")
def rollback(name: str, deploy_id: int):
    """Re-run a previous upload. This is the team's undo button."""
    row = _require_app(name)
    old = db.get_deploy(deploy_id)
    if old is None or int(old["app_id"]) != int(row["id"]):
        raise HTTPException(status_code=404, detail="Unknown version")
    if not Path(old["zip_path"]).is_file():
        raise HTTPException(status_code=410, detail="That version has been cleaned up")

    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    log_path = config.LOG_DIR / name / f"{stamp}.log"
    new_id = db.create_deploy(
        int(row["id"]), old["zip_path"],
        uploaded_by=old["uploaded_by"], log_path=str(log_path),
    )
    deployer.enqueue(new_id)
    return RedirectResponse(f"/app/{name}?deploy={new_id}", status_code=303)


@app.post("/app/{name}/delete")
def delete_app(name: str):
    row = _require_app(name)

    # Status first: the supervisor only tends apps marked live, so this stops
    # it restarting the app between here and the processes actually dying.
    db.update_app(int(row["id"]), status="stopped")
    if config.RUNTIME == "native":
        supervisor.stop(row)
    else:
        runtime.stop_container(row["container_id"] or "")
        if row["image_tag"]:
            runtime.remove_image(row["image_tag"])

    ports.release(int(row["id"]))
    db.delete_app(int(row["id"]))
    thumbs.forget(name)

    # Unhook the data link before removing the source tree: on Windows,
    # deleting a tree containing a junction can delete what it points at.
    appdata.detach(config.SRC_DIR / name)

    leftovers = [
        directory / name
        for directory in (config.SRC_DIR, config.UPLOAD_DIR, config.LOG_DIR)
        if not files.remove_tree(directory / name)
    ]
    appdata.remove(name)
    metrics.forget(name)

    if leftovers:
        # The app is gone from the dashboard either way; say what is still on
        # disk rather than leaving it to be discovered later.
        return _notice_page(
            f"\"{name}\" was deleted, but some of its files are still on the "
            "server because something was holding them open: "
            + ", ".join(str(p) for p in leftovers)
            + ". They can be removed by hand, and will not affect anything."
        )
    return RedirectResponse("/", status_code=303)


def _update_log() -> str:
    try:
        text = (config.DATA_DIR / "updates" / "update.log").read_text(
            encoding="utf-8", errors="replace"
        )
    except FileNotFoundError:
        return ""
    return "\n".join(text.splitlines()[-40:])


def _process_tree(pid: int) -> list[int]:
    try:
        root = psutil.Process(pid)
        return [pid, *(child.pid for child in root.children(recursive=True))]
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return []


def _process_owners() -> dict[int, tuple[str, str]]:
    """Which running processes belong to the launcher, and which to each app.

    Apps first: they are started by the launcher, so on Windows they are its
    children too, and would otherwise all be filed under the launcher. Each
    recorded pid is checked against the same marker the health check uses
    before it is believed, so a number Windows has since handed to some other
    program is not labelled as one of our apps. That check reads the command
    line internally; nothing from it is shown.
    """
    owners: dict[int, tuple[str, str]] = {}
    for row in db.list_apps():
        for pid, marker in ((row["front_pid"], supervisor._front_marker(row)),
                            (row["pid"], supervisor._backend_marker(row))):
            if pid and native.is_running(pid, marker):
                for member in _process_tree(int(pid)):
                    owners.setdefault(member, (procmem.APP, row["name"]))

    # The dashboard itself, plus whatever it has started that is not an app:
    # a build in progress, a screenshot being taken.
    for member in _process_tree(os.getpid()):
        owners.setdefault(member, (procmem.LAUNCHER, "App Launcher"))
    return owners


def _admin_context(request: Request, **extra) -> dict:
    """Everything admin.html needs, in one place.

    The update error page used to build this dict itself. When the Server tab
    gained the network card, the error page kept its own older copy, and a
    rejected ZIP raised on the missing value rather than saying what was wrong
    with it.
    """
    context = {
        **_nav("server", request),
        "version": __version__,
        "started_at": _started_at,
        "installed_at": selfupdate.installed_at(),
        "install_dir": selfupdate.INSTALL_DIR,
        "app_count": len(db.list_apps()),
        # The port this page was reached on is the port to share, and it is
        # the only place that number is known - the launcher's own port comes
        # from the command line, not from config.
        "network": hostinfo.summary(request.url.port or 80),
        "reached_on": request.url.hostname or "",
        "update_log": _update_log(),
        "memory": procmem.snapshot(_process_owners()),
    }
    context.update(extra)
    return context


@app.get("/admin/update", response_class=HTMLResponse)
def admin_update(request: Request, message: str = "", kind: str = "ok"):
    return templates.TemplateResponse(
        request, "admin.html",
        _admin_context(request, message=message, message_kind=kind),
    )


@app.post("/admin/update")
async def apply_update(request: Request, file: UploadFile = None):  # type: ignore[assignment]
    """Replace the launcher with an uploaded copy of itself, then restart.

    Everything that can be checked is checked before a single file is
    replaced, because this is the one upload that can make the server
    unreachable from here.
    """
    if file is None or not file.filename:
        return RedirectResponse(
            "/admin/update?message=Please+choose+a+ZIP+file.&kind=bad", status_code=303
        )

    config.ensure_dirs()
    incoming = config.DATA_DIR / "updates" / "upload.zip"
    incoming.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with open(incoming, "wb") as out:
        while chunk := await file.read(1024 * 1024):
            written += len(chunk)
            if written > config.MAX_UPLOAD_BYTES:
                out.close()
                incoming.unlink(missing_ok=True)
                return RedirectResponse(
                    "/admin/update?message=That+ZIP+is+too+large.&kind=bad",
                    status_code=303,
                )
            out.write(chunk)

    try:
        staged = selfupdate.stage(incoming)
    except selfupdate.UpdateError as exc:
        return templates.TemplateResponse(
            request, "admin.html",
            _admin_context(request, message=str(exc), message_kind="bad"),
            status_code=400,
        )

    selfupdate.back_up()
    selfupdate.apply(staged)

    notes: list[str] = []
    if staged.requirements_changed:
        selfupdate.install_requirements(notes.append)

    port = request.url.port or 8080
    selfupdate.restart(port)
    selfupdate.stop_self()

    return HTMLResponse(_restarting_page(port))


def _restarting_page(port: int) -> str:
    """Shown while the launcher is being replaced, and reloads when it returns."""
    return f"""<!doctype html><meta charset="utf-8">
<title>Updating the launcher</title>
<style>
  /* The one page that cannot extend the template, because the launcher it
     belongs to is in the middle of being replaced. color-scheme is enough to
     keep it from flashing white at somebody working in the dark. */
  :root {{ color-scheme: light dark; }}
  body {{ font: 15px/1.6 system-ui; margin: 0;
         background: light-dark(#f9f9f7, #0d0d0d);
         color: light-dark(#0b0b0b, #ffffff); }}
  .box {{ max-width: 560px; margin: 80px auto; padding: 28px;
         background: light-dark(#fcfcfb, #1a1a19);
         border: 1px solid light-dark(rgba(11,11,11,.1), rgba(255,255,255,.12));
         border-radius: 12px; }}
  .quiet {{ color: light-dark(#52514e, #c3c2b7); font-size: 13.5px; }}
</style>
<body>
<div class="box">
  <h1 style="font-size:20px;margin:0 0 10px">Updating the launcher</h1>
  <p id="status">The new version has been installed and the launcher is
     restarting. This page will come back on its own in about 20 seconds.</p>
  <p class="quiet">Your applications are still running -
     they are not affected by this.</p>
</div>
<script>
// Poll until the new launcher answers, then go back to the update page. If it
// never answers the helper restores the previous version, which answers here
// just the same.
let tries = 0;
async function check() {{
  tries += 1;
  try {{
    const r = await fetch("/healthz", {{ cache: "no-store" }});
    if (r.ok) {{ location.href = "/admin/update?message=Update+complete."; return; }}
  }} catch (err) {{ /* still down, expected */ }}
  if (tries > 60) {{
    document.getElementById("status").textContent =
      "The launcher has not come back after two minutes. Check the server's "
      + "console window, or the update log at the machine.";
    return;
  }}
  setTimeout(check, 2000);
}}
setTimeout(check, 4000);
</script>
</body>"""


@app.post("/admin/restart-all")
def restart_all_apps(request: Request):
    """Restart every running app, from the Server tab.

    Needed after an update that changes how apps are started - they keep
    running their old processes until something restarts them, and doing
    fourteen by hand is the sort of chore people skip.
    """
    result = supervisor.restart_all()
    if not result["total"]:
        message = "There was nothing running to restart."
    elif result["failed"]:
        message = (
            f"Restarted {len(result['restarted'])} of {result['total']} apps. "
            f"These did not come back: {', '.join(result['failed'])} - "
            "open each one to see why."
        )
    else:
        message = f"Restarted all {result['total']} apps."
    kind = "bad" if result["failed"] else "ok"
    return RedirectResponse(
        f"/admin/update?message={quote(message)}&kind={kind}", status_code=303
    )


@app.get("/healthz")
def healthz():
    ready, problem = runtime_ready()
    payload = {
        "ok": ready,
        "runtime": config.RUNTIME,
        "apps": len(db.list_apps()),
    }
    if config.RUNTIME == "native":
        payload["toolchain"] = native.toolchain_report()
    else:
        payload["docker"] = runtime.docker_available()
    if problem:
        payload["problem"] = problem
    return payload


def _notice_page(message: str) -> HTMLResponse:
    """A completed action that has something worth saying about it."""
    return HTMLResponse(
        "<!doctype html><meta charset='utf-8'>"
        "<title>App Launcher</title>"
        "<body style=\"font:15px/1.6 system-ui;margin:40px;max-width:720px\">"
        f"<p>{message}</p><p><a href='/'>Back to the dashboard</a></p>"
    )


def _error_page(request: Request, message: str) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "error.html", {**_nav("deploy", request), "message": message},
        status_code=400,
    )
