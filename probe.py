"""A minimal stdio MCP endpoint. Exit immediately on EOF. No tools or work."""
import json
import os
from pathlib import Path
import signal
import sys

signal.alarm(90)
log = Path(sys.argv[1])
for line in sys.stdin:
    req = json.loads(line)
    method = req.get("method")
    if method == "initialize":
        result = {"protocolVersion": req["params"]["protocolVersion"],
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "shutdown-probe", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": []}
        with log.open("a") as f:
            print(os.getpid(), file=f)
    elif method == "ping":
        result = {}
    elif "id" not in req:
        continue
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"],
                          "error": {"code": -32601, "message": "unsupported"}}), flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}), flush=True)
