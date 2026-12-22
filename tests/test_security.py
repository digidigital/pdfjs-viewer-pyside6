"""Security regression tests (1.5.0).

The integration test starts the viewer offscreen in a subprocess, because
QtWebEngine cannot be torn down cleanly inside the pytest process. A local
TCP server records whether a WebSocket handshake leaves the viewer.

Run with:  QT_QPA_PLATFORM=offscreen python -m pytest -q tests
"""

import json
import os
import subprocess
import sys
import textwrap
import warnings
from pathlib import Path

import pytest

QT = "PySide6"
SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from pdfjs_viewer.config import ConfigPresets, PDFSecurityConfig  # noqa: E402


def _minimal_pdf() -> bytes:
    """A valid one-page PDF with one line of text, without any dependencies."""
    content = b"BT /F1 18 Tf 20 150 Td (Copy all works) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, xref)
    return bytes(out)


# --------------------------------------------------------------------------
# Unit tests: configuration
# --------------------------------------------------------------------------

def test_defaults_are_secure():
    config = PDFSecurityConfig()
    assert config.allow_foreign_pages is False
    assert config.restrict_file_access is True
    assert config.enable_pdf_scripting is False
    assert config.block_remote_content is True
    assert config.weakened_options() == []


def test_weakening_options_warn():
    config = PDFSecurityConfig(
        allow_foreign_pages=True,
        restrict_file_access=False,
        enable_pdf_scripting=True,
        block_remote_content=False,
    )
    assert len(config.weakened_options()) == 4
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        config.warn_if_weakened()
    assert len(caught) == 4
    assert all(issubclass(w.category, UserWarning) for w in caught)


def test_form_preset_enables_pdf_scripting_only():
    config = ConfigPresets.form()
    assert config.security.enable_pdf_scripting is True
    assert config.security.allow_foreign_pages is False
    assert config.security.restrict_file_access is True


def test_bridge_ignores_untrusted_pages():
    pytest.importorskip(f"{QT}.QtCore")
    from pdfjs_viewer.bridge import PDFJavaScriptBridge

    bridge = PDFJavaScriptBridge()
    trusted = {"value": False}
    bridge.set_trust_check(lambda: trusted["value"])
    emitted = []
    bridge.print_requested.connect(lambda data: emitted.append(data))

    # Untrusted page: slots return their neutral default and emit nothing
    assert bridge.get_theme() == ""
    bridge.print_pdf("JVBERi0=")
    assert emitted == []

    # Viewer page: normal behaviour
    trusted["value"] = True
    assert bridge.get_theme() == "light"
    bridge.print_pdf("JVBERi0=")
    assert emitted == [b"%PDF-"]


# --------------------------------------------------------------------------
# Integration test: the running viewer
# --------------------------------------------------------------------------

_SCRIPT = textwrap.dedent(r'''
    import json, os, socket, sys, threading
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    sys.path.insert(0, sys.argv[1])
    workdir = sys.argv[2]
    QT = sys.argv[3]
    hits = []
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0)); srv.listen(5)
    port = srv.getsockname()[1]
    def accept():
        while True:
            try:
                conn, _ = srv.accept(); hits.append(conn.recv(200).split(b"\r\n")[0].decode()); conn.close()
            except Exception:
                break
    threading.Thread(target=accept, daemon=True).start()
    if QT == "PySide6":
        from PySide6.QtCore import QTimer, QUrl, Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication
        from PySide6.QtWebEngineCore import QWebEngineSettings
    else:
        from PyQt6.QtCore import QTimer, QUrl, Qt
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtWebEngineCore import QWebEngineSettings
    # QtWebEngineWidgets (imported by pdfjs_viewer) must be loaded before QApplication
    from pdfjs_viewer import PDFViewerWidget
    from pdfjs_viewer.config import PDFViewerConfig
    app = QApplication(sys.argv[:1])
    viewer = PDFViewerWidget(config=PDFViewerConfig()); viewer.resize(600, 400); viewer.show()
    backend = viewer.backend; view = backend.web_view
    A = QWebEngineSettings.WebAttribute
    result = {"loaded": False, "errors": [],
              "plugins": view.settings().testAttribute(A.PluginsEnabled),
              "js_clipboard": view.settings().testAttribute(A.JavascriptCanAccessClipboard),
              "js_paste": view.settings().testAttribute(A.JavascriptCanPaste)}
    clipboard = QApplication.clipboard()
    def key(k, mod=Qt.KeyboardModifier.NoModifier):
        QTest.keyClick(view.focusProxy() or view, k, mod)
    viewer.pdf_loaded.connect(lambda meta: result.__setitem__("loaded", True))
    viewer.error_occurred.connect(lambda msg: result["errors"].append(msg))
    secret = os.path.join(workdir, "secret.txt")
    probe = r"""(function(){var r={};
      try{var x=new XMLHttpRequest();x.open("GET",%s,false);x.send();r.secret=x.status;}catch(e){r.secret="blocked";}
      try{var y=new XMLHttpRequest();y.open("GET",PDFViewerApplication.url,false);y.send();r.pdf=y.status;}catch(e){r.pdf="blocked";}
      try{new WebSocket("ws://127.0.0.1:%d/ws");}catch(e){}
      r.scripting=PDFViewerApplicationOptions.get("enableScripting");
      return JSON.stringify(r);})()""" % (json.dumps(QUrl.fromLocalFile(secret).toString()), port)
    def step1():
        viewer.load_pdf(os.path.join(workdir, "doc.pdf")); QTimer.singleShot(4000, step2)
    def step2():
        view.page().runJavaScript(probe, 0, lambda r: (result.update(json.loads(r)), QTimer.singleShot(1500, step_copy_all)))
    def step_copy_all():
        # PDF.js "copy all" writes via navigator.clipboard.writeText()
        clipboard.setText("UNCHANGED")
        view.setFocus()
        view.page().runJavaScript(
            "document.getSelection().removeAllRanges();document.querySelector('#viewerContainer').focus();1", 0,
            lambda _: (key(Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier),
                       QTimer.singleShot(500, lambda: (key(Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier),
                                                       QTimer.singleShot(2000, step_read)))))
    def step_read():
        result["copy_all"] = clipboard.text()
        # Scripts must not be able to read the clipboard, even inside a user gesture
        clipboard.setText("SECRET-CLIPBOARD")
        code = (r"window.__r=[];document.addEventListener('keydown',function(){"
                r"navigator.clipboard.readText().then(function(t){__r.push('read:'+t)},function(e){__r.push('denied')});"
                r"try{__r.push('paste:'+document.execCommand('paste'))}catch(e){__r.push('paste:error')}"
                r"},{once:true});1")
        view.page().runJavaScript(code, 0, lambda _: (key(Qt.Key.Key_Shift), QTimer.singleShot(1500, step_read_result)))
    def step_read_result():
        view.page().runJavaScript("JSON.stringify(window.__r)", 0,
            lambda r: (result.__setitem__("clipboard_read", json.loads(r)), step3()))
    def step3():
        view.setUrl(QUrl.fromLocalFile(os.path.join(workdir, "foreign.html")))
        QTimer.singleShot(2500, step4)
    def step4():
        result["viewer_still_shown"] = view.url().path().endswith("/web/viewer.html")
        result["ws_hits"] = hits
        print("RESULT " + json.dumps(result), flush=True)
        app.quit()
    QTimer.singleShot(2000, step1)
    QTimer.singleShot(30000, app.quit)
    app.exec()
    sys.stdout.flush()
    os._exit(0)
''')


@pytest.fixture(scope="module")
def viewer_run(tmp_path_factory):
    pytest.importorskip(f"{QT}.QtWebEngineWidgets")
    workdir = tmp_path_factory.mktemp("security")
    (workdir / "doc.pdf").write_bytes(_minimal_pdf())
    (workdir / "secret.txt").write_text("top secret")
    (workdir / "foreign.html").write_text(
        "<!doctype html><title>foreign</title><script>document.title='JS_RAN'</script>")
    script = workdir / "run_viewer.py"
    script.write_text(_SCRIPT)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    proc = subprocess.run(
        [sys.executable, "-I", "-u", str(script), str(SRC), str(workdir), QT],
        capture_output=True, text=True, timeout=120, env=env)
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT "):
            return json.loads(line[len("RESULT "):])
    pytest.fail("viewer subprocess produced no result:\n" + proc.stdout + proc.stderr)


def test_pdf_still_loads(viewer_run):
    assert viewer_run["loaded"] is True
    assert viewer_run["pdf"] == 200


def test_local_files_outside_allowlist_are_blocked(viewer_run):
    assert viewer_run["secret"] == "blocked"


def test_websocket_is_blocked(viewer_run):
    assert viewer_run["ws_hits"] == []


def test_pdf_scripting_disabled(viewer_run):
    assert viewer_run["scripting"] is False


def test_foreign_page_is_refused(viewer_run):
    assert viewer_run["viewer_still_shown"] is True
    assert any("Navigation blocked" in e for e in viewer_run["errors"])
    assert not any("Failed to load PDF.js viewer" in e for e in viewer_run["errors"])


def test_unneeded_features_off(viewer_run):
    assert viewer_run["plugins"] is False
    assert viewer_run["js_paste"] is False


def test_copy_all_writes_clipboard(viewer_run):
    # Ctrl+A, Ctrl+C in PDF.js uses navigator.clipboard.writeText()
    assert viewer_run["js_clipboard"] is True
    assert "Copy all works" in viewer_run["copy_all"]


def test_scripts_cannot_read_clipboard(viewer_run):
    assert not any(entry.startswith("read:") for entry in viewer_run["clipboard_read"])
    assert "paste:true" not in viewer_run["clipboard_read"]
