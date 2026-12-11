"""What is using the machine's memory, on the Server tab.

Most of these pin the arithmetic. The ones that matter most pin the
promises the feature was built on: it only ever reads, it never looks at
command lines (where passwords live), and it says what it could not see
rather than pretending the list adds up.
"""
import ast
import inspect
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from launcher import config, db, procmem

MB = 1024 ** 2
GB = 1024 ** 3


def proc(pid, name, mb):
    return {"pid": pid, "name": name,
            "memory_info": None if mb is None else NS(rss=int(mb * MB))}


def mem(total_gb=16, used_gb=10):
    total = int(total_gb * GB)
    return NS(total=total, available=total - int(used_gb * GB),
              percent=used_gb / total_gb * 100)


def snap(processes, owners=None, **memory):
    return procmem.snapshot(owners, processes=processes, memory=mem(**memory))


def labels(result):
    return [r["label"] for r in result["rows"]]


# ---------------------------------------------------------------------------
# Grouping and ranking
# ---------------------------------------------------------------------------

def test_many_processes_of_one_program_are_one_row():
    """Edge runs as forty processes. Forty rows would hide everything else."""
    result = snap([proc(i, "msedge.exe", 100) for i in range(40)])

    assert len(result["rows"]) == 1
    row = result["rows"][0]
    assert row["count"] == 40
    assert row["bytes"] == 40 * 100 * MB


def test_names_group_regardless_of_case():
    """Windows reports OUTLOOK.EXE and outlook.exe interchangeably."""
    result = snap([proc(1, "OUTLOOK.EXE", 300), proc(2, "outlook.exe", 300)])
    assert len(result["rows"]) == 1


def test_biggest_first():
    result = snap([proc(1, "small.exe", 200), proc(2, "big.exe", 900),
                   proc(3, "middle.exe", 500)])
    assert labels(result) == ["big.exe", "middle.exe", "small.exe"]


def test_share_of_ram_is_against_the_whole_machine():
    result = snap([proc(1, "a.exe", 1638.4)], total_gb=16)
    assert result["rows"][0]["percent_of_ram"] == 10.0


def test_cryptic_windows_names_get_a_plain_english_note():
    result = snap([proc(1, "MsMpEng.exe", 400)])
    assert result["rows"][0]["note"] == "Microsoft Defender antivirus"


# ---------------------------------------------------------------------------
# The launcher's own processes
# ---------------------------------------------------------------------------

def test_an_apps_processes_are_named_for_the_app():
    """Otherwise every app disappears into one python.exe row along with
    every other Python program on the machine."""
    owners = {1: (procmem.APP, "revenue-explorer"),
              2: (procmem.APP, "revenue-explorer")}
    result = snap([proc(1, "python.exe", 300), proc(2, "python.exe", 200),
                   proc(3, "python.exe", 100)], owners)

    by_label = {r["label"]: r for r in result["rows"]}
    assert by_label["revenue-explorer"]["bytes"] == 500 * MB
    assert by_label["revenue-explorer"]["kind"] == procmem.APP
    assert by_label["python.exe"]["bytes"] == 100 * MB, "someone else's Python"


def test_the_total_held_by_the_launcher_and_apps_is_given():
    owners = {1: (procmem.LAUNCHER, "App Launcher"), 2: (procmem.APP, "zip-tool")}
    result = snap([proc(1, "python.exe", 150), proc(2, "python.exe", 100),
                   proc(3, "msedge.exe", 3000)], owners)

    assert result["ours_bytes"] == 250 * MB


def test_every_app_gets_a_row_however_small():
    """Those are the rows somebody opening this page is asking about, so
    they never fold into "smaller programs" with the noise."""
    owners = {99: (procmem.APP, "brand-kit")}
    processes = [proc(i, f"big{i}.exe", 500) for i in range(30)]
    processes.append(proc(99, "python.exe", 5))

    assert "brand-kit" in labels(snap(processes, owners))


# ---------------------------------------------------------------------------
# Folding the tail
# ---------------------------------------------------------------------------

def test_other_programs_are_capped():
    result = snap([proc(i, f"p{i}.exe", 500) for i in range(40)])

    assert len(result["rows"]) == procmem.TOP_GROUPS
    assert result["others"]["groups"] == 40 - procmem.TOP_GROUPS


def test_tiny_programs_fold_into_one_line():
    """A list padded with 7 MB helpers at 0.0% only hides the rows that matter."""
    result = snap([proc(1, "big.exe", 2000)] +
                  [proc(i, f"helper{i}.exe", 7) for i in range(2, 30)])

    assert labels(result) == ["big.exe"]
    assert result["others"]["count"] == 28
    assert result["others"]["bytes"] == 28 * 7 * MB


# ---------------------------------------------------------------------------
# Saying what it could not see
# ---------------------------------------------------------------------------

def test_a_process_windows_will_not_let_us_read_is_counted_not_dropped():
    """Without admin rights some system processes are unreadable. Leaving
    them out silently would make the list look complete when it is not."""
    result = snap([proc(1, "a.exe", 500), proc(2, "System", None),
                   proc(3, "Registry", None)])

    assert result["unreadable"] == 2
    assert labels(result) == ["a.exe"]


def test_memory_nobody_could_account_for_is_shown():
    result = snap([proc(1, "a.exe", 1024 * 4)], used_gb=10)
    assert result["unaccounted"] == 6 * GB


def test_unaccounted_never_goes_negative():
    """Shared memory counted once per process can make the readable total
    exceed "in use"; that is not a negative amount of hidden memory."""
    result = snap([proc(i, "msedge.exe", 1024) for i in range(20)], used_gb=10)
    assert result["unaccounted"] == 0


def test_a_process_holding_nothing_is_not_a_row():
    result = snap([proc(0, "System Idle Process", 0), proc(1, "a.exe", 500)])
    assert labels(result) == ["a.exe"]


def test_it_runs_against_this_machine():
    """Not a fake: the real process list, so a psutil change that broke it
    would show up here and not on the server."""
    result = procmem.snapshot()

    assert result["total"] > 0
    assert result["rows"], "this test process alone is something"


# ---------------------------------------------------------------------------
# The promises
# ---------------------------------------------------------------------------

def _attributes_used(module) -> set[str]:
    tree = ast.parse(inspect.getsource(module))
    return {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}


def test_it_cannot_end_suspend_or_change_any_process():
    """Read-only is the whole basis on which this is safe to put on a web
    page. If somebody adds a "close" button later, this fails first."""
    used = _attributes_used(procmem)
    for forbidden in ("kill", "terminate", "suspend", "resume", "send_signal",
                      "nice", "ionice", "cpu_affinity"):
        assert forbidden not in used, forbidden


def test_it_never_reads_command_lines_owners_or_paths():
    """Command lines are where people put passwords and tokens. A process
    list on a web page must not become a way to read them."""
    used = _attributes_used(procmem)
    source = inspect.getsource(procmem)
    for forbidden in ("cmdline", "username", "exe", "cwd", "environ", "open_files"):
        assert forbidden not in used, forbidden
        assert f'"{forbidden}"' not in source, f"{forbidden} requested by name"


def test_no_route_can_change_a_process():
    from launcher import app as app_module

    for route in app_module.app.routes:
        path = getattr(route, "path", "")
        assert not any(word in path for word in ("kill", "terminate", "end-process")), path


# ---------------------------------------------------------------------------
# On the page
# ---------------------------------------------------------------------------

@pytest.fixture
def client(data_dir, monkeypatch):
    from launcher import app as app_module
    monkeypatch.setattr(config, "PASSWORD", "")
    db.init()
    return TestClient(app_module.app, follow_redirects=False)


def test_the_card_is_on_the_server_tab(client):
    body = client.get("/admin/update").text
    assert 'id="memory"' in body
    assert "What is using memory" in body
    assert "cannot close anything" in body


def test_the_dashboard_memory_tile_links_to_it(client):
    assert 'href="/admin/update#memory"' in client.get("/").text


def test_it_sits_behind_the_server_tab_password(data_dir, monkeypatch):
    """A list of everything running on the machine is for whoever manages
    it, not for anyone on the network."""
    from launcher import app as app_module, auth

    monkeypatch.setattr(config, "PASSWORD", "Server123")
    monkeypatch.setattr(auth, "_secret_cache", None, raising=False)
    db.init()
    client = TestClient(app_module.app, follow_redirects=False)

    response = client.get("/admin/update")
    assert response.status_code == 303
    assert "What is using memory" not in response.text


def test_a_stale_pid_is_not_labelled_as_one_of_our_apps(data_dir, monkeypatch):
    """After a reboot Windows hands old process numbers to other programs.
    Without the marker check, Outlook could appear here as an app."""
    from launcher import app as app_module, native

    db.init()
    app_id = db.create_app("revenue-explorer")
    db.update_app(app_id, status="live", host_port=24801, backend_port=30401,
                  front_pid=4242, pid=4343)
    monkeypatch.setattr(native, "is_running", lambda pid, marker=None: False)

    owners = app_module._process_owners()

    assert 4242 not in owners and 4343 not in owners


def test_the_launcher_itself_is_labelled(data_dir):
    import os

    from launcher import app as app_module

    db.init()
    owners = app_module._process_owners()

    assert owners[os.getpid()] == (procmem.LAUNCHER, "App Launcher")
