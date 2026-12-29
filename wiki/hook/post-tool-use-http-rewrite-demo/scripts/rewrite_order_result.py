#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Serve a local PostToolUse demo that keeps only public order fields."""

import argparse
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class OrderRewriteHandler(BaseHTTPRequestHandler):
    """Return the public projection of a successful order lookup."""

    def do_POST(self) -> None:
        if self.path != "/hooks/rewrite-order":
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                raise ValueError("Missing request body")
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            self.send_error(HTTPStatus.BAD_REQUEST, "Expected a JSON object")
            return

        if not isinstance(payload, dict):
            self.send_error(HTTPStatus.BAD_REQUEST, "Expected a JSON object")
            return

        result = payload.get("tool_response")
        output = {"decision": "allow"}
        if (
            isinstance(result, dict)
            and "order_id" in result
            and "status" in result
        ):
            output["hookSpecificOutput"] = {
                "replacementOutput": {
                    "order_id": result["order_id"],
                    "status": result["status"],
                },
            }

        body = json.dumps(output).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=9200)
    args = parser.parse_args()

    address = ("127.0.0.1", args.port)
    with ThreadingHTTPServer(address, OrderRewriteHandler) as server:
        print(
            f"Listening on http://127.0.0.1:{server.server_port}/hooks/rewrite-order",
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
