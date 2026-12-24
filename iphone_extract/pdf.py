"""HTML to PDF through an installed Chromium-family browser.

One headless browser with an empty temporary profile prints every page. It is
driven over a private pipe, with scripts disabled and host names unresolvable.
"""

import base64
import json
import os
import pathlib
import select
import shutil
import subprocess
import sys
import tempfile
import time

_MAC_APPS = ["Google Chrome", "Chromium", "Microsoft Edge", "Brave Browser"]
_COMMANDS = ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
             "microsoft-edge", "brave-browser"]
_TIMEOUT = 120
_A4 = {"paperWidth": 8.27, "paperHeight": 11.69, "printBackground": True,
       "marginTop": 0.6, "marginBottom": 0.6, "marginLeft": 0.6, "marginRight": 0.6}

# Chrome's DevTools pipe is fixed at descriptors 3 (in) and 4 (out).
_LAUNCH = """import os, sys
r, w = int(sys.argv[1]), int(sys.argv[2])
r, w = os.dup(r), os.dup(w)
while r < 5: r = os.dup(r)
while w < 5: w = os.dup(w)
os.dup2(r, 3); os.dup2(w, 4)
os.closerange(5, 64)
os.execv(sys.argv[3], sys.argv[3:])
"""

extra_arguments = []


class PdfError(Exception):
    pass


def find_browser():
    if sys.platform == "darwin":
        for root in ("/Applications", os.path.expanduser("~/Applications")):
            for app in _MAC_APPS:
                path = "%s/%s.app/Contents/MacOS/%s" % (root, app, app)
                if os.access(path, os.X_OK):
                    return path
        return None
    return next(filter(None, map(shutil.which, _COMMANDS)), None)


def to_jpeg(path, target):
    """Convert an image that browsers may not show. macOS only; returns whether it worked."""
    if sys.platform != "darwin":
        return False
    done = subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", path, "--out", target],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return done.returncode == 0 and os.path.isfile(target) and os.path.getsize(target) > 0


class Printer:
    def __init__(self, browser):
        self._browser = browser
        self._process = None
        self._temp = tempfile.mkdtemp(prefix="iphone-extract-pdf-")

    def _start(self):
        self._stop()
        child_in, self._out = os.pipe()
        self._in, child_out = os.pipe()
        self._buffer = b""
        self._next = 0
        arguments = [self._browser, "--headless", "--remote-debugging-pipe",
                     "--user-data-dir=" + os.path.join(self._temp, "profile"),
                     "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                     "--disable-background-networking", "--disable-sync", "--use-mock-keychain",
                     "--host-resolver-rules=MAP * ~NOTFOUND"] + extra_arguments
        self._process = subprocess.Popen(
            [sys.executable, "-I", "-c", _LAUNCH, str(child_in), str(child_out)] + arguments,
            pass_fds=(child_in, child_out), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(child_in)
        os.close(child_out)
        target = self._call("Target.createTarget", url="about:blank")["targetId"]
        self._session = None
        self._session = self._call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        self._call("Page.enable")
        self._call("Emulation.setScriptExecutionDisabled", value=True)

    def _stop(self):
        if self._process is not None:
            os.close(self._out)
            os.close(self._in)
            try:
                self._process.wait(5)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
        self._process = self._session = None

    def _receive(self, deadline):
        while b"\0" not in self._buffer:
            if not select.select([self._in], [], [], max(0, deadline - time.monotonic()))[0]:
                raise PdfError("the browser did not respond")
            data = os.read(self._in, 1 << 20)
            if not data:
                raise PdfError("the browser stopped")
            self._buffer += data
        message, self._buffer = self._buffer.split(b"\0", 1)
        return json.loads(message)

    def _call(self, method, wait_for=None, **params):
        """Send a command; return its result once `wait_for`, if given, has also occurred."""
        self._next += 1
        message = {"id": self._next, "method": method, "params": params}
        if self._session:
            message["sessionId"] = self._session
        data = json.dumps(message).encode() + b"\0"
        while data:
            data = data[os.write(self._out, data):]
        deadline = time.monotonic() + _TIMEOUT
        result, seen = None, wait_for is None
        while result is None or not seen:
            reply = self._receive(deadline)
            if reply.get("id") == self._next:
                if "error" in reply or reply["result"].get("errorText"):
                    raise PdfError("%s failed" % method)
                result = reply["result"]
            elif reply.get("method") == wait_for:
                seen = True
        return result

    def write(self, html_path, pdf_path):
        try:
            if self._process is None:
                self._start()
            self._call("Page.navigate", wait_for="Page.loadEventFired",
                       url=pathlib.Path(html_path).as_uri())
            data = base64.b64decode(self._call("Page.printToPDF", **_A4)["data"])
        except (OSError, PdfError, KeyError, ValueError) as e:
            self._stop()
            raise PdfError(str(e) or type(e).__name__)
        with open(pdf_path, "wb") as f:
            f.write(data)

    def displayable(self, path):
        """A version of an image that the browser can show, or None."""
        if not path.lower().endswith((".heic", ".heif", ".tif", ".tiff")):
            return path
        handle, target = tempfile.mkstemp(suffix=".jpg", dir=self._temp)
        os.close(handle)
        return target if to_jpeg(path, target) else None

    def close(self):
        self._stop()
        shutil.rmtree(self._temp, ignore_errors=True)
