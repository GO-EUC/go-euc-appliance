#!/usr/bin/env python3
"""GO-EUC appliance: serves the Windows installation ISOs to Prism Central over plain HTTP (port 8090).

Separate from nginx and its login on purpose: Prism Central downloads an ISO by URL and cannot log in. To keep that
safe it is read-only (GET and HEAD), serves only the four published ISOs, and answers only private, loopback and
link-local addresses (the LAN); anything else gets 403. Runs as an unprivileged dynamic user (go-euc-iso-server.service).

    /                                 a plain list of the ISOs and their URLs
    /<slot>.iso                       the current file
    /<version>/<slot>.iso             the same file, only while <version> is its current version (first 12 characters
                                      of its SHA-256); benchmarkle gets this URL, so an updated ISO has a new URL
Range requests are supported, so an interrupted download can resume.
"""

import html
import http.server
import ipaddress
import json
import os
import re
import socketserver
import sys

ISO_DIR = "/var/lib/go-euc/iso"
META_DIR = os.path.join(ISO_DIR, "meta")
SLOTS = ("windows_server_2022", "windows_server_2025", "windows_11", "nutanix_virtio")
PATH_RE = re.compile(r"^/(?:([0-9a-f]{12})/)?(" + "|".join(SLOTS) + r")\.iso$")
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def lan_client(address):
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback or ip.is_link_local


def meta(slot):
    try:
        with open(os.path.join(META_DIR, f"{slot}.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "go-euc-iso"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def plain(self, code, text, head=False):
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8" if text.startswith("<") else "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def index(self, head):
        host = self.headers.get("Host") or "appliance"
        rows = []
        for slot in SLOTS:
            m = meta(slot)
            if m and os.path.exists(os.path.join(ISO_DIR, f"{slot}.iso")):
                url = f"http://{host}/{m['version']}/{slot}.iso"
                rows.append(f"<li><a href=\"{html.escape(url)}\">{html.escape(url)}</a> &middot; {m['size'] / 1e9:.1f} GB"
                            f" &middot; SHA-256 <code>{html.escape(m['sha256'])}</code></li>")
        listing = "".join(rows) or "<li>No ISOs yet: add them on the appliance's landing page (On-Prem Providers &gt; Installation ISOs).</li>"
        self.plain(200, f"<!DOCTYPE html><title>GO-EUC appliance ISOs</title><h1>GO-EUC appliance ISOs</h1><ul>{listing}</ul>", head)

    def serve(self, head):
        if not lan_client(self.client_address[0]):
            self.plain(403, "Only clients on the local network may download ISOs from this appliance.\n", head)
            return
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self.index(head)
            return
        m = PATH_RE.match(path)
        info = meta(m.group(2)) if m else None
        file = os.path.join(ISO_DIR, f"{m.group(2)}.iso") if m else None
        if not m or not info or (m.group(1) and m.group(1) != info.get("version")):
            self.plain(404, "Not found. The ISO may have been updated: its URL changes with each version.\n", head)
            return
        try:
            fh = open(file, "rb")
        except OSError:
            self.plain(404, "Not found.\n", head)
            return
        with fh:
            size = os.fstat(fh.fileno()).st_size
            start, end, code = 0, size - 1, 200
            rng = RANGE_RE.match(self.headers.get("Range", "").strip())
            if rng and (rng.group(1) or rng.group(2)):
                if rng.group(1):
                    start = int(rng.group(1))
                    end = min(int(rng.group(2)), size - 1) if rng.group(2) else size - 1
                else:
                    start = max(0, size - int(rng.group(2)))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
            self.send_response(code)
            self.send_header("Content-Type", "application/x-iso9660-image")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", f"\"{info['sha256']}\"")
            self.send_header("Content-Disposition", f"attachment; filename=\"{m.group(2)}.iso\"")
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if not head:
                try:
                    self.connection.sendfile(fh, start, end - start + 1)
                except (BrokenPipeError, ConnectionResetError):
                    pass

    def do_GET(self):
        self.serve(False)

    def do_HEAD(self):
        self.serve(True)

    def _refuse(self):
        self.plain(405, "Read-only.\n")

    do_POST = do_PUT = do_DELETE = do_PATCH = _refuse

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{self.client_address[0]} {fmt % args}\n")


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    port = int(os.environ.get("ISO_PORT", "8090"))
    with Server(("0.0.0.0", port), Handler) as httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
