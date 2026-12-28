"""The desktop app's logic for the Electron shell (desktop/main.js).

Reads one JSON request per line on standard input, {"id", "method", "args"}, and writes one reply per line,
{"id", "result"} or {"id", "error"}. Only the functions the page may call, and "busy", can be asked for.
"""
import json
import sys
import threading

from app.main import PAGE_MAY_CALL, AppApi


def serve(app, requests, replies) -> None:
    lock = threading.Lock()

    def answer(line: str) -> None:
        number = None
        try:
            request = json.loads(line)
            number, method = request["id"], request["method"]
            if method == "busy":
                result = app._busy()
            elif method in PAGE_MAY_CALL:
                result = getattr(app, method)(*request.get("args", []))
            else:
                raise ValueError("no such function")
            reply = {"id": number, "result": result}
        except Exception as error:  # its text could hold a key, so only its kind is sent
            reply = {"id": number, "error": type(error).__name__}
        with lock:
            replies.write(json.dumps(reply) + "\n")
            replies.flush()

    for line in requests:  # ends when the shell closes, even if it was killed
        threading.Thread(target=answer, args=(line,), daemon=True).start()


def main() -> None:
    replies, sys.stdout = sys.stdout, sys.stderr  # nothing else may write into the replies
    app = AppApi()
    try:
        serve(app, sys.stdin, replies)
    finally:
        app._close()


if __name__ == "__main__":
    main()
