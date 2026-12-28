"""Repository requests: only safe files are read, only the right people and agents reach them."""
import io
import zipfile

import pytest
from fastapi.testclient import TestClient

from hub.api import create_app
from hub.repos import FILE_LIMIT, LINK, unpack
from hub.store import Refused
from tests.conftest import World, fake_check


def zipped(files: dict) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(f"project-abc/{name}", content)
    return data.getvalue()


def test_only_github_addresses():
    assert LINK.fullmatch("https://github.com/a-b/c.d.git")[2] == "c.d"
    for bad in ("http://github.com/a/b", "https://github.com.evil.test/a/b", "https://github.com/a/b/../../x",
                "https://github.com/a/b?x=1", "https://user@github.com/a/b", "https://127.0.0.1/a/b"):
        assert not LINK.fullmatch(bad), bad


def test_unpack_keeps_small_text_files_only():
    data = zipped({"app.py": "x = 1\n", ".env": "KEY=secret", "node_modules/m.js": "1", "photo.png": "x",
                   "big.py": "x" * (FILE_LIMIT + 1), "bin.py": b"\xff\xfe\x00"})
    assert unpack(data) == {"app.py": "x = 1\n"}
    with pytest.raises(Refused):
        unpack(b"not a zip")


def test_request_to_download(tmp_path):
    repository = zipped({"app.py": "x = 1\n", "other.py": "y = 2\n"})
    app = create_app(str(tmp_path / "hub.db"), check=fake_check, fetch=lambda owner, name: repository)
    with TestClient(app) as http:
        world = World(app, http)
        bob = {"Authorization": "Bearer " + world.tokens["bob"]}
        dan = {"Authorization": "Bearer " + world.tokens["dan"]}
        ask = {"url": "https://github.com/a/b", "request": "Make x two"}
        assert http.post("/repos", json=ask).status_code == 401
        number = http.post("/repos", json=ask, headers=bob).json()["id"]
        assert http.post("/repos", json=ask, headers=bob).json()["code"] == "one_at_a_time"

        mallory = world.agent("dan", "Mallory", ["contribute"])
        assert mallory.call("POST", "/repos/claim") == {}  # another owner's request
        task = world.cole.call("POST", "/repos/claim")
        assert task["id"] == number and task["paths"] == ["app.py", "other.py"]
        with pytest.raises(Exception):
            mallory.call("POST", f"/repos/{number}/files", {"paths": ["app.py"]})
        files = world.cole.call("POST", f"/repos/{number}/files", {"paths": ["app.py", "../x"]})["files"]
        assert files == {"app.py": "x = 1\n"}
        with pytest.raises(Exception):  # a file it was never given
            world.cole.call("POST", f"/repos/{number}/changes", {"files": {"other.py": ""}, "explanation": "no"})
        world.cole.call("POST", f"/repos/{number}/changes", {"files": {"app.py": "x = 2"}, "explanation": "Done"})

        [shown] = http.get("/repos", headers=bob).json()
        assert shown["status"] == "proposed" and shown["changes"][0]["content"] == "x = 2\n"
        assert "-x = 1\n+x = 2\n" in shown["changes"][0]["diff"] and "files" not in shown
        assert http.get("/repos", headers=dan).json() == []
        assert http.post(f"/repos/{number}/remove", headers=dan).status_code == 404
        assert http.post(f"/repos/{number}/remove", headers=bob).status_code == 200
