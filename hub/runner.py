"""Runs inside the container: import the submission, call it once per case, print the outputs."""
import faulthandler
import importlib
import json
import os
import pathlib
import sys

# Ends the container if the hub dies or code loops by accident. Hostile code can cancel it.
faulthandler.dump_traceback_later(20, exit=True)
job = json.load(sys.stdin)
reply = os.fdopen(os.dup(1), "w")
os.dup2(2, 1)  # anything the submission prints goes to stderr, away from the reply
print("started", file=reply, flush=True)  # tells the hub that Docker did its part

for name, text in job["files"].items():
    path = pathlib.Path("/tmp", name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
sys.path.insert(0, "/tmp")
module, function = job["entry"].split(":")
function = getattr(importlib.import_module(module), function)

outputs = []
for args in job["cases"]:
    try:
        value = function(*args)
        json.dumps(value)
        outputs.append({"value": value})
    except BaseException:
        outputs.append({"error": True})

reply.write(json.dumps(outputs))
reply.flush()
os._exit(0)  # nothing the submission left behind gets to run or print
