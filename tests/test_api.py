import os
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from sizeseekerweb.app import CSP, create_app
from sizeseekerweb.scanner import BIG_FILE_THRESHOLD

from .conftest import PORT, WRITE_HEADERS, scan_and_wait

MB = BIG_FILE_THRESHOLD


# ---------------------------------------------------------------- security
def test_foreign_host_header_is_rejected(manager, index, settings, scan_roots):
    # DNS rebinding: evil.example resolves to 127.0.0.1, but the Host header gives it away.
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots), base_url=f"http://evil.example:{PORT}")
    assert client.get("/api/drives").status_code == 403
    assert client.get("/api/search", params={"q": "x"}).status_code == 403
    assert client.get("/").status_code == 403


def test_wrong_port_in_host_is_rejected(manager, index, settings, scan_roots):
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots), base_url="http://127.0.0.1:9999")
    assert client.get("/api/version").status_code == 403


def test_localhost_name_is_allowed(manager, index, settings, scan_roots):
    client = TestClient(create_app(PORT, manager, index, settings, scan_roots), base_url=f"http://localhost:{PORT}")
    assert client.get("/api/version").json()["app"] == "SizeSeekerWeb"


def test_write_requests_need_the_custom_header(client, tree):
    r = client.post("/api/scans", json={"path": str(tree)})
    assert r.status_code == 403
    assert client.app.state.manager.current is None


def test_write_requests_from_a_foreign_origin_are_rejected(client, tree):
    headers = {**WRITE_HEADERS, "Origin": "https://evil.example"}
    assert client.post("/api/scans", json={"path": str(tree)}, headers=headers).status_code == 403
    assert client.delete("/api/scans/current", headers=headers).status_code == 403
    assert client.post("/api/index", headers=headers).status_code == 403


def test_indexing_needs_the_custom_header(client, tree):
    assert client.post("/api/index").status_code == 403
    assert client.app.state.index.build is None


def test_nan_and_infinity_in_a_body_are_refused_like_other_wrong_values(client):
    # Python reads them from JSON, but the answer naming the wrong value could not be written: a 500 with a traceback.
    headers = {**WRITE_HEADERS, "Content-Type": "application/json"}
    for method, url, field in (("PUT", "/api/settings", "scan_on_start"), ("POST", "/api/scans", "path"),
                               ("POST", "/api/scans", "other"), ("POST", "/api/media/sources", "path")):
        for number in ("1e999", "-1e999", "NaN", "Infinity", "-Infinity"):
            r = client.request(method, url, content=f'{{"{field}": {number}}}', headers=headers)
            assert r.status_code == 422, (method, url, field, number, r.text)
            [error] = r.json()["detail"]
            assert error["loc"][0] == "body"
            wrong = error["input"][field] if field == "other" else error["input"]
            assert wrong in ("inf", "-inf", "nan"), error
    assert client.get("/api/settings").json()["scan_on_start"] is False
    assert client.app.state.manager.current is None
    assert client.get("/api/media/sources").json() == []


def test_a_wrong_value_nested_too_deep_is_refused_without_naming_it(client):
    # Between ~1000 and ~3000 levels the JSON reader still worked, but naming the value again ran out of stack: a 500.
    headers = {**WRITE_HEADERS, "Content-Type": "application/json"}
    for depth in (1000, 2900):
        for method, url, field in (("PUT", "/api/settings", "scan_on_start"), ("POST", "/api/scans", "path")):
            r = client.request(method, url, content=f'{{"{field}": {"[" * depth}1{"]" * depth}}}', headers=headers)
            assert r.status_code == 422, (method, url, depth, r.text[:200])
            [error] = r.json()["detail"]
            assert error["loc"] == ["body", field] and error["msg"] and "input" not in error
    assert client.get("/api/settings").json()["scan_on_start"] is False
    assert client.app.state.manager.current is None


def test_other_wrong_bodies_keep_the_answer_of_fastapi(client):
    r = client.put("/api/settings", json={"scan_on_start": "yes"}, headers=WRITE_HEADERS)
    assert r.status_code == 422
    assert r.json() == {"detail": [{"type": "bool_type", "loc": ["body", "scan_on_start"],
                                    "msg": "Input should be a valid boolean", "input": "yes"}]}
    r = client.post("/api/scans", json={}, headers=WRITE_HEADERS)
    assert r.json() == {"detail": [{"type": "missing", "loc": ["body", "path"], "msg": "Field required", "input": {}}]}


# ---------------------------------------------------------------- search
def index_and_wait(client) -> None:
    r = client.post("/api/index", headers=WRITE_HEADERS)
    assert r.status_code == 202, r.text
    client.app.state.index.wait()
    status = client.get("/api/index").json()
    assert status["build"]["state"] == "done", status


def test_search_before_indexing(client, tree):
    r = client.get("/api/search", params={"q": "huge"})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "not_indexed"
    assert client.get("/api/index").json()["index"] is None


def test_index_and_search(client, tree):
    index_and_wait(client)
    status = client.get("/api/index").json()
    assert status["index"]["entries"] == 10
    assert status["roots"] == [str(tree)]

    data = client.get("/api/search", params={"q": "*.iso"}).json()
    assert data["results"] == [
        {"path": str(tree / "docs" / "deep" / "huge.iso"), "name": "huge.iso", "size": 3 * MB, "kind": "file"}
    ]
    assert data["more"] is False
    assert data["index"]["entries"] == 10

    pic = client.get("/api/search", params={"q": "pic"}).json()["results"][0]
    assert pic["kind"] == "image"
    dirs = client.get("/api/search", params={"q": "e", "kind": "dir"}).json()["results"]
    assert sorted(d["name"] for d in dirs) == ["deep", "empty"]
    assert all(d["kind"] == "dir" for d in dirs)


def test_duplicates_api(client, tree):
    assert client.get("/api/duplicates").json()["state"] == "none"  # nothing indexed yet
    (tree / "copy").mkdir()
    (tree / "copy" / "big.bin").write_bytes((tree / "docs" / "big.bin").read_bytes())
    index_and_wait(client)
    client.app.state.index.duplicates.wait()

    data = client.get("/api/duplicates").json()
    assert data["state"] == "ready" and data["total_groups"] == 1
    [group] = data["groups"]
    assert group["kind"] == "file" and group["name"] == "big.bin"
    assert group["members"] == [str(tree / "copy" / "big.bin"), str(tree / "docs" / "big.bin")]
    assert group["verified"] is None
    assert client.get("/api/duplicates", params={"kind": "dir"}).json()["groups"] == []

    assert client.post(f"/api/duplicates/{group['id']}/verify").status_code == 403  # needs the header
    assert client.post("/api/duplicates/99/verify", headers=WRITE_HEADERS).status_code == 404
    r = client.post(f"/api/duplicates/{group['id']}/verify", headers=WRITE_HEADERS)
    assert r.status_code == 202
    client.app.state.index.duplicates.wait_verification()
    assert client.get("/api/duplicates/verify").json()["state"] == "done"
    assert client.get("/api/duplicates").json()["groups"][0]["verified"]["state"] == "identical"


def test_duplicates_parameters_are_validated(client):
    assert client.get("/api/duplicates", params={"kind": "evil"}).status_code == 422
    assert client.get("/api/duplicates", params={"limit": 9999}).status_code == 422
    assert client.delete("/api/duplicates/verify", headers=WRITE_HEADERS).json() == {"cancelled": False}


def test_search_validates_parameters(client, tree):
    index_and_wait(client)
    assert client.get("/api/search", params={"q": ""}).status_code == 422
    assert client.get("/api/search", params={"q": "x", "kind": "evil"}).status_code == 422
    assert client.get("/api/search", params={"q": "x", "limit": 5000}).status_code == 422


def test_second_index_run_while_running_is_rejected(client, tree, monkeypatch):
    from sizeseekerweb.indexer import IndexBuild

    monkeypatch.setattr(IndexBuild, "run", lambda self: None)  # stays "pending"
    assert client.post("/api/index", headers=WRITE_HEADERS).status_code == 202
    r = client.post("/api/index", headers=WRITE_HEADERS)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "index_running"
    assert client.delete("/api/index/build", headers=WRITE_HEADERS).json() == {"cancelled": True}


def test_cors_preflight_is_not_granted(client):
    r = client.options(
        "/api/scans",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in r.headers


SECURITY_HEADERS = {"content-security-policy": CSP, "x-content-type-options": "nosniff", "x-frame-options": "DENY",
                    "referrer-policy": "no-referrer", "cross-origin-resource-policy": "same-origin"}


def test_other_sites_cannot_embed_answers_of_the_app(client, manager, index, settings, scan_roots):
    # <img>, <video>, <script> and fonts of a foreign page are loaded without an Origin: the browser refuses them.
    answers = [client.get("/"), client.get("/static/app.js"), client.get("/static/style.css"),
               client.get("/static/icon.png"), client.get("/api/version"), client.get("/api/nowhere"),
               client.get("/api/search", params={"q": ""})]
    etag = answers[1].headers["etag"]
    answers.append(client.get("/static/app.js", headers={"If-None-Match": etag}))
    # The refusals of the middleware get the same headers as every other answer.
    answers.append(client.post("/api/scans", json={"path": "C:\\"}))
    answers.append(client.post("/api/index", headers={**WRITE_HEADERS, "Origin": "https://evil.example"}))
    foreign = TestClient(create_app(PORT, manager, index, settings, scan_roots), base_url=f"http://evil.example:{PORT}")
    answers.append(foreign.get("/api/version"))
    assert [r.status_code for r in answers] == [200, 200, 200, 200, 200, 404, 422, 304, 403, 403, 403]
    for r in answers:
        assert {key: r.headers.get(key) for key in SECURITY_HEADERS} == SECURITY_HEADERS, (r.request.method, r.url)
    assert client.app.state.manager.current is None and client.app.state.index.build is None


# ---------------------------------------------------------------- API
def test_index_and_static_are_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "SizeSeekerWeb" in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "script-src 'self'" in r.headers["content-security-policy"]
    js = client.get("/static/app.js")
    assert js.status_code == 200
    # After an update the browser must fetch the new JavaScript, not keep the old one.
    assert js.headers["cache-control"] == "no-cache"
    assert client.get("/static/style.css").headers["cache-control"] == "no-cache"
    assert client.get("/", headers={"If-None-Match": "x"}).headers["cache-control"] == "no-cache"


def test_hidden_elements_stay_hidden():
    # Status lines use display:flex, which beats the hidden attribute without this rule
    # (an empty box showed up on the start page).
    from sizeseekerweb.app import STATIC_DIR

    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    assert "[hidden] { display: none !important; }" in css


def test_drives(client):
    drives = client.get("/api/drives").json()
    assert drives, "at least one drive expected"
    d = drives[0]
    assert d["total"] >= d["used"] >= 0 and d["free"] >= 0
    assert os.path.isabs(d["path"])


def test_relative_and_missing_paths_are_rejected(client, tree):
    assert client.get("/api/folder", params={"path": "relative/dir"}).status_code == 400
    assert client.get("/api/folder", params={"path": str(tree / "missing")}).status_code == 404
    r = client.post("/api/scans", json={"path": str(tree / "a.txt")}, headers=WRITE_HEADERS)
    assert r.status_code == 404


def test_folder_before_scan_lists_entries_without_dir_sizes(client, tree):
    data = client.get("/api/folder", params={"path": str(tree)}).json()
    assert data["scanned"] is False
    by_name = {e["name"]: e for e in data["entries"]}
    assert by_name["docs"]["kind"] == "dir" and by_name["docs"]["size"] is None
    assert by_name["a.txt"]["size"] == 100


def test_folder_after_scan(client, tree):
    scan_and_wait(client, tree)
    data = client.get("/api/folder", params={"path": str(tree)}).json()
    assert data["scanned"] is True
    assert data["size"] == 100 + 50 + 5 * MB + 15
    assert data["parent"] == str(tree.parent)
    by_name = {e["name"]: e for e in data["entries"]}
    assert set(by_name) == {"a.txt", "pic.PNG", "docs", "empty"}
    assert by_name["docs"]["size"] == 5 * MB + 15
    assert by_name["docs"]["files"] == 4
    assert by_name["pic.PNG"]["kind"] == "image"
    assert by_name["a.txt"]["kind"] == "file"
    assert by_name["empty"]["size"] == 0
    assert abs(sum(e["percent"] for e in data["entries"]) - 100) < 0.05
    assert by_name["docs"]["percent"] > 99


SHARE = (4_196_750_613, 79_947_182_005)  # a video in DCIM/Camera of a real phone: 5.2494 % of the folder


def folder_with_share(client, tmp_path) -> dict:
    """/api/folder of a scanned folder with two folders of the sizes of SHARE, without writing 80 GB."""
    part, whole = SHARE
    root = tmp_path / "camera"
    for name in ("video", "rest"):
        (root / name).mkdir(parents=True)
    scan_and_wait(client, root)
    scan = client.app.state.manager.scan_for(str(root))
    scan.find(str(root / "video")).size = part
    scan.find(str(root / "rest")).size = whole - part
    return client.get("/api/folder", params={"path": str(root)}).json()


def test_shares_are_not_rounded_by_the_server(client, tmp_path):
    """Rounded here to 5.25 and on the page once more, 5.2494 % was "5,3 %" in the list and "5,2 %" in the treemap."""
    part, whole = SHARE
    shares = {e["name"]: e["percent"] for e in folder_with_share(client, tmp_path)["entries"]}
    assert shares == pytest.approx({"video": part * 100 / whole, "rest": (whole - part) * 100 / whole}, abs=1e-12)


def test_drive_root_has_no_parent(client):
    root = os.path.abspath(os.sep)
    assert client.get("/api/folder", params={"path": root}).json()["parent"] is None


def test_largest(client, tree):
    r = client.get("/api/largest", params={"path": str(tree)})
    assert r.status_code == 409  # not scanned yet
    scan_and_wait(client, tree)
    files = client.get("/api/largest", params={"path": str(tree), "limit": 5}).json()
    assert [f["name"] for f in files] == ["huge.iso", "big.bin"]
    assert files[0]["size"] == 3 * MB


def test_second_scan_while_running_is_rejected(client, tree, monkeypatch):
    from sizeseekerweb.scanner import Scan

    monkeypatch.setattr(Scan, "start", lambda self: None)  # stays "pending"
    assert client.post("/api/scans", json={"path": str(tree)}, headers=WRITE_HEADERS).status_code == 202
    r = client.post("/api/scans", json={"path": str(tree)}, headers=WRITE_HEADERS)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "scan_running"


def test_cancel_without_scan(client):
    assert client.delete("/api/scans/current", headers=WRITE_HEADERS).json() == {"cancelled": False}
    assert client.get("/api/scans/current").json() is None


def test_reveal_selects_files_and_opens_folders(client, tree):
    with mock.patch("sizeseekerweb.system.sys.platform", "win32"), \
         mock.patch("sizeseekerweb.system.subprocess.Popen") as popen, \
         mock.patch("sizeseekerweb.foreground.explorer_windows", return_value={1: "x"}), \
         mock.patch("sizeseekerweb.foreground.focus_explorer_async") as focus:
        r = client.post("/api/reveal", json={"path": str(tree / "a.txt")}, headers=WRITE_HEADERS)
        assert r.status_code == 200
        popen.assert_called_once_with(f'explorer /select,"{tree / "a.txt"}"')
        # the window to bring to front is the file's folder, compared to the windows before
        focus.assert_called_once_with({1: "x"}, str(tree))
        popen.reset_mock()
        focus.reset_mock()
        client.post("/api/reveal", json={"path": str(tree / "docs")}, headers=WRITE_HEADERS)
        popen.assert_called_once_with(f'explorer "{tree / "docs"}"')
        focus.assert_called_once_with({1: "x"}, str(tree / "docs"))


def test_reveal_rejects_missing_and_relative_paths(client, tree):
    with mock.patch("sizeseekerweb.system.subprocess.Popen") as popen:
        for path, status in [("a.txt", 400), ("", 400), (str(tree / "missing.txt"), 404)]:
            r = client.post("/api/reveal", json={"path": path}, headers=WRITE_HEADERS)
            assert r.status_code == status, path
        if os.name == "nt":
            r = client.post("/api/reveal", json={"path": "/select,C:\\Windows"}, headers=WRITE_HEADERS)
            assert r.status_code == 400
        popen.assert_not_called()
