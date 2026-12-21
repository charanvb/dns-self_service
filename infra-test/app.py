import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


METADATA_URL = "http://metadata.google.internal/computeMetadata/v1"


def metadata_get(path: str) -> str:
    request = urllib.request.Request(
        f"{METADATA_URL}/{path}",
        headers={"Metadata-Flavor": "Google"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.read().decode("utf-8")


def check_tcp(target: str) -> dict:
    host, separator, port_text = target.rpartition(":")
    if not separator or not host:
        return {"ok": False, "error": "Expected HOST:PORT"}
    try:
        port = int(port_text)
        started = time.monotonic()
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        address = addresses[0][4][0]
        with socket.create_connection((address, port), timeout=5):
            return {
                "ok": True,
                "resolved_ip": address,
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            }
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}


def check_https(url: str) -> dict:
    try:
        request = urllib.request.Request(url)
        with urllib.request.urlopen(request, timeout=10) as response:
            return {"ok": True, "status": response.status}
    except urllib.error.HTTPError as exc:
        # Any HTTP response confirms DNS, TCP, and TLS connectivity.
        return {"ok": True, "status": exc.code}
    except (OSError, urllib.error.URLError) as exc:
        return {"ok": False, "error": str(exc)}


def check_worker(url: str) -> dict:
    parsed_url = urlsplit(url)
    if parsed_url.scheme != "https" or not parsed_url.netloc:
        return {"ok": False, "error": "WORKER_URL must be an HTTPS service URL"}

    audience = f"{parsed_url.scheme}://{parsed_url.netloc}"
    encoded_audience = urllib.parse.quote(audience, safe="")
    try:
        token = metadata_get(
            "instance/service-accounts/default/identity"
            f"?audience={encoded_audience}"
        )
        request = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            return {"ok": True, "status": response.status}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status": exc.code, "error": "Worker returned an HTTP error"}
    except (OSError, urllib.error.URLError) as exc:
        return {"ok": False, "error": str(exc)}


def run_checks() -> dict:
    checks = {}
    for target in filter(None, os.environ.get("TCP_TARGETS", "").split(",")):
        target = target.strip()
        checks[f"tcp:{target}"] = check_tcp(target)

    for host in (
        "secretmanager.googleapis.com",
        "run.googleapis.com",
        "oauth2.googleapis.com",
    ):
        checks[f"https:{host}"] = check_https(f"https://{host}/")

    try:
        checks["metadata:service_account"] = {
            "ok": True,
            "email": metadata_get("instance/service-accounts/default/email"),
        }
    except (OSError, urllib.error.URLError) as exc:
        checks["metadata:service_account"] = {"ok": False, "error": str(exc)}

    worker_url = os.environ.get("WORKER_URL")
    if worker_url:
        worker_path = os.environ.get("WORKER_HEALTH_PATH", "/healthz")
        checks["worker"] = check_worker(
            f"{worker_url.rstrip('/')}/{worker_path.lstrip('/')}"
        )
    return checks


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/healthz":
            result = {"status": "ok"}
            status = 200
        elif self.path == "/check":
            result = run_checks()
            status = 200 if all(item.get("ok") for item in result.values()) else 503
        else:
            result = {"error": "Not found"}
            status = 404

        body = json.dumps(result, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        print(f"{self.address_string()} - {format % args}")


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler)
    server.serve_forever()
