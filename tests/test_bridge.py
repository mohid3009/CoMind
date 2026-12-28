"""The Electron shell's line to the app: only the listed functions, and no error text."""
import io
import json
import time

from app.bridge import serve


class Fake:
    def status(self):
        return {"ok": True}

    def pause(self):
        raise RuntimeError("sk-secret")

    def _busy(self):
        return False

    def _close(self):
        return "private"


def test_only_listed_functions_and_no_error_text():
    asked = ["status", "busy", "pause", "_close"]
    requests = [json.dumps({"id": n, "method": name, "args": []}) for n, name in enumerate(asked)]
    replies = io.StringIO()
    serve(Fake(), requests, replies)
    end = time.monotonic() + 5
    while replies.getvalue().count("\n") < len(asked):
        assert time.monotonic() < end
        time.sleep(0.01)
    got = {reply["id"]: reply for reply in map(json.loads, replies.getvalue().splitlines())}
    assert got[0]["result"] == {"ok": True} and got[1]["result"] is False
    assert got[2] == {"id": 2, "error": "RuntimeError"} and got[3] == {"id": 3, "error": "ValueError"}
