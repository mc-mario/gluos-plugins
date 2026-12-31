"""A stand-in for api.github.com for the visual check: the latest release of a few repositories,
dated relative to the moment of the request, with ETags (a 304 when they match); one repository
fails and one has no release. Usage: stub.py <port>"""

import json
import sys
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

HOURS = {
    "n8n-io/n8n": (
        5,
        "n8n@3.7.9",
        "## [3.7.9](https://x.y) (2026-12-31)\n\nFixes in the API and the core\n\n### Bug Fixes",
    ),
    "tangency-labs/solidcraft": (
        21,
        "v0.78.0",
        "## 0.78.0\n\nParametric 3D CAD in Rust: sketch, constraints, extrusion",
    ),
    "anomalyco/opencode": (48, "v2.7.0", "Call OpenCode from **Code Mode**"),
    "nousresearch/hermes-agent": (72, "v1.1.2", "Patch release: 343 changes since the last one"),
}


class Stub(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        parts = self.path.split("/")  # /repos/<owner>/<name>/releases/latest
        repo = "/".join(parts[2:4]).lower() if len(parts) > 5 else ""
        if repo == "pingdotgg/t3code":
            self.send_error(502)
        elif repo not in HOURS:
            self.send_error(404)
        else:
            hours, tag, body = HOURS[repo]
            etag = f'W/"{tag}"'
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.end_headers()
                return
            at = (datetime.now(UTC) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
            data = json.dumps(
                {
                    "tag_name": tag,
                    "name": tag,
                    "body": body,
                    "published_at": at,
                    "html_url": f"https://github.com/{repo}/releases/tag/{tag}",
                }
            ).encode()
            self.send_response(200)
            self.send_header("ETag", etag)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


HTTPServer(("127.0.0.1", int(sys.argv[1])), Stub).serve_forever()
