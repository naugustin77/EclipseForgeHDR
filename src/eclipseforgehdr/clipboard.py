"""A PICTURE ONTO THE SYSTEM CLIPBOARD (lab, 2026-11-27).

"Copy image" on the page's right-click menu first asks the browser to put
the picture on the clipboard. The app's own window (the system's web view)
may refuse that, so the page then sends the PNG here and this machine's own
clipboard is written -- the server always runs on the computer the window
is on.

  macOS    the pasteboard through AppKit where the app carries it, else
           through osascript
  Windows  PowerShell (System.Windows.Forms.Clipboard)
  Linux    wl-copy, else xclip

copy_png(data) returns (True, how) or (False, why).
"""
import os
import subprocess
import sys
import tempfile

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_BYTES = 300 * 1024 * 1024


def _run(cmd, data=None, timeout=30):
    r = subprocess.run(cmd, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or b"").decode("utf-8", "replace").strip()[:200] or f"exit {r.returncode}")


def _mac(data):
    try:
        from AppKit import NSPasteboard, NSPasteboardTypePNG
        from Foundation import NSData
        pb = NSPasteboard.generalPasteboard()
        pb.clearContents()
        if pb.setData_forType_(NSData.dataWithBytes_length_(data, len(data)), NSPasteboardTypePNG):
            return "pasteboard"
    except Exception:
        pass
    fd, fn = tempfile.mkstemp(suffix=".png")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        _run(["osascript", "-e",
              'set the clipboard to (read (POSIX file "%s") as «class PNGf»)' % fn.replace('"', '\\"')])
    finally:
        try:
            os.remove(fn)
        except Exception:
            pass
    return "osascript"


def _windows(data):
    fd, fn = tempfile.mkstemp(suffix=".png")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        ps = ("Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
              "$i=[System.Drawing.Image]::FromFile('%s'); "
              "[System.Windows.Forms.Clipboard]::SetImage($i); $i.Dispose()" % fn.replace("'", "''"))
        _run(["powershell", "-NoProfile", "-STA", "-Command", ps])
    finally:
        try:
            os.remove(fn)
        except Exception:
            pass
    return "powershell"


def _linux(data):
    last = "no clipboard tool found (wl-copy or xclip)"
    for cmd, how in ((["wl-copy", "--type", "image/png"], "wl-copy"),
                     (["xclip", "-selection", "clipboard", "-t", "image/png", "-i"], "xclip")):
        try:
            _run(cmd, data=data)
            return how
        except FileNotFoundError:
            continue
        except Exception as e:
            last = str(e)
    raise RuntimeError(last)


def copy_png(data):
    """Put PNG bytes on this machine's clipboard as a picture."""
    if not isinstance(data, (bytes, bytearray)) or not bytes(data[:8]) == PNG_MAGIC:
        return False, "not a PNG picture"
    if len(data) > MAX_BYTES:
        return False, "picture too large for the clipboard"
    data = bytes(data)
    try:
        if sys.platform == "darwin":
            return True, _mac(data)
        if sys.platform.startswith("win"):
            return True, _windows(data)
        return True, _linux(data)
    except Exception as e:
        return False, str(e) or type(e).__name__
