import codecs
import base64
import os
import re
import sys
import json
import hashlib
import webview
import time
import threading
import tempfile
import shutil
import socket
import webbrowser
from urllib.parse import urlsplit
from winpty import PtyProcess

# Windows consoles often default stdout/stderr to a legacy codepage (e.g.
# cp949) that cannot encode arbitrary Unicode punctuation appearing in test
# assertion messages or JSON results; force UTF-8 so a write never raises.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

is_smoke_test = "--smoke-test" in sys.argv
is_phase4_test = "--phase4-test" in sys.argv
is_phase5_test = "--phase5-test" in sys.argv
is_phase6_test = "--phase6-test" in sys.argv
is_phase7_test = "--phase7-test" in sys.argv
is_v02_phase1_test = "--v02-phase1-test" in sys.argv
is_v02_phase2_test = "--v02-phase2-test" in sys.argv
is_v02_phase3_test = "--v02-phase3-test" in sys.argv
is_v02_phase4_test = "--v02-phase4-test" in sys.argv
is_v02_phase5_test = "--v02-phase5-test" in sys.argv
is_v02_phase6_test = "--v02-phase6-test" in sys.argv
is_v02_phase7_test = "--v02-phase7-test" in sys.argv
is_v03_phase1_test = "--v03-phase1-test" in sys.argv
is_v03_phase2_test = "--v03-phase2-test" in sys.argv
is_v03_phase3_test = "--v03-phase3-test" in sys.argv
is_v04_phase4_single_test = "--v04-phase4-single-test" in sys.argv
is_v04_phase4_launch1_test = "--v04-phase4-launch1-test" in sys.argv
is_v04_phase4_launch2_test = "--v04-phase4-launch2-test" in sys.argv
is_v05_phase5_test = "--v05-phase5-test" in sys.argv
is_v06_phase6_test = "--v06-phase6-test" in sys.argv
loaded_called = False

INSPECTION_EXPRESSION = """
JSON.stringify({
  href: window.location.href,
  title: document.title,
  statusbarText: document.getElementById('statusbar-message') ? document.getElementById('statusbar-message').textContent.trim() : (document.getElementById('statusbar') ? document.getElementById('statusbar').textContent.trim() : null),
  domAssets: Array.from(document.querySelectorAll('script[src], link[href]')).map(function(el) { return el.getAttribute('src') || el.getAttribute('href'); }),
  bundledFontFaces: Array.from(document.fonts).filter(function(face) { return face.family === 'Workbench D2Coding'; }).map(function(face) { return { weight: face.weight, status: face.status }; }),
  styleSheetsCount: document.styleSheets.length,
  styleSheetRulesCount: document.styleSheets.length > 0 && document.styleSheets[0].cssRules ? document.styleSheets[0].cssRules.length : 0,
  computedBg: window.getComputedStyle ? window.getComputedStyle(document.body).backgroundColor : null
})
""".strip()


def hash_file(file_path: str) -> str:
    with open(file_path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def compute_digest_map(dist_dir: str) -> dict:
    digest_map = {}
    for root, _, files in os.walk(dist_dir):
        for name in files:
            asset_path = os.path.join(root, name)
            rel_key = os.path.relpath(asset_path, dist_dir).replace("\\", "/")
            digest_map[rel_key] = hash_file(asset_path)

    return digest_map


def request_confirmed_close(window):
    """Asks the app (via confirmQuit(), FR-L6/D-28) before actually tearing
    the window down. Runs the JS round-trip on a background thread so a
    caller that must not block (events.closing, which runs synchronously
    on the GUI thread) can fire-and-forget this. Never calls window.destroy()
    directly from a title-bar/native close path — only from here, once
    confirmed.

    Round-2 adversarial finding (Critical): on Windows, window.destroy() itself
    calls the native form's Close(), which re-fires events.closing. Marking
    window._wb_close_confirmed before destroy() lets on_closing() recognize
    this re-entrant firing and NOT veto it again — an unconditional veto there
    would loop forever, so the window could never actually close.

    Round-3 adversarial finding (Critical): a confirm-dialog timeout, a
    rejected save handler, and any exception during this round-trip were all
    treated as implicit consent to close (fail-open), silently discarding
    unsaved content. None of them destroy the window now — only an explicit
    'yes' result does. The window simply stays open; the user can retry the
    close once whatever blocked the answer (a stuck dialog, a failing save)
    is resolved."""
    def check_and_maybe_close():
        try:
            window.evaluate_js("""
                (async () => {
                    try {
                        const ok = window.__workbenchApp
                            ? await window.__workbenchApp.confirmQuit()
                            : true;
                        window.__closeConfirmResult = ok ? 'yes' : 'no';
                    } catch (e) {
                        window.__closeConfirmResult = 'no';
                    }
                })();
            """)
            for _ in range(200):
                time.sleep(0.05)
                res = window.evaluate_js("window.__closeConfirmResult")
                if res:
                    window.evaluate_js("window.__closeConfirmResult = null;")
                    if res == "yes":
                        window._wb_close_confirmed = True
                        if hasattr(window, '_js_api') and hasattr(window._js_api, 'cleanup_terminals'):
                            window._js_api.cleanup_terminals()
                        window.destroy()
                    return
            sys.stderr.write("[pywebview] Close confirmation timed out; window stays open.\n")
            sys.stderr.flush()
        except Exception as e:
            sys.stderr.write(f"[pywebview] Close confirmation failed; window stays open: {e}\n")
            sys.stderr.flush()

    threading.Thread(target=check_and_maybe_close, daemon=True).start()


def install_app_navigation_guard(window):
    # pywebview's popup handler otherwise sends arbitrary schemes to ShellExecute.
    # Keep popup attempts in this WebView, where NavigationStarting rejects them.
    webview.settings['OPEN_EXTERNAL_LINKS_IN_BROWSER'] = False
    state = {'url': None}

    def keep_app_page(sender, args):
        if str(args.Uri).split('#', 1)[0] != state['url']:
            args.Cancel = True

    def bind():
        if state['url'] is not None:
            return
        state['url'] = str(window.get_current_url()).split('#', 1)[0]
        try:
            native = getattr(window, 'native', None)
            control = getattr(native, 'webview', None)
            if control is None or not hasattr(control, 'NavigationStarting'):
                raise RuntimeError('WebView2 navigation guard is unavailable')
            control.NavigationStarting += keep_app_page
        except Exception as error:
            sys.stderr.write(f'[pywebview] Navigation guard failed: {error}\n')
            sys.stderr.flush()
            window.destroy()

    window.events.loaded += bind


def install_clipboard_read_permission(window):
    # WebView2 asks "allow this site to see text copied to the clipboard" on
    # every navigator.clipboard.readText(), which is what a terminal paste
    # (right click) calls. This window only ever shows the bundled app page
    # (see the navigation guard above), so grant that one permission kind and
    # leave every other request at its default.
    state = {'bound': False}

    def grant(sender, args):
        try:
            from Microsoft.Web.WebView2.Core import CoreWebView2PermissionKind, CoreWebView2PermissionState
            if args.PermissionKind == CoreWebView2PermissionKind.ClipboardRead:
                args.State = CoreWebView2PermissionState.Allow
        except Exception as error:
            sys.stderr.write(f'[pywebview] Clipboard permission handler failed: {error}\n')
            sys.stderr.flush()

    def bind():
        if state['bound']:
            return
        state['bound'] = True
        def attach():
            core = control.CoreWebView2
            if core is None:
                raise RuntimeError('CoreWebView2 is unavailable')
            core.PermissionRequested += grant

        try:
            control = getattr(getattr(window, 'native', None), 'webview', None)
            if control is None:
                raise RuntimeError('WebView2 control is unavailable')
            # CoreWebView2 belongs to the UI thread; `loaded` fires on another.
            from System import Action
            control.Invoke(Action(attach))
        except Exception as error:
            sys.stderr.write(f'[pywebview] Clipboard permission setup failed: {error}\n')
            sys.stderr.flush()

    window.events.loaded += bind


class WindowApi:
    def __init__(self):
        self._window = None
        self._terminals = {}
        self._terminal_counter = 0
        self._terminal_lock = threading.Lock()

    def set_window(self, window):
        self._window = window

    def minimize(self):
        if self._window:
            self._window.minimize()

    def maximize(self):
        # Returned to the renderer, which flips the button's icon to match
        # (codicon-chrome-maximize <-> codicon-chrome-restore) — pywebview's
        # JS bridge is a request/response round-trip per call, unlike
        # Electron's fire-and-forget IPC send (user request, 2026-09-15).
        if self._window:
            if getattr(self._window, "is_maximized", False):
                self._window.restore()
                self._window.is_maximized = False
            else:
                self._window.maximize()
                self._window.is_maximized = True
            return self._window.is_maximized
        return None

    def close(self):
        if self._window:
            request_confirmed_close(self._window)

    def zoom(self, direction):
        if not self._window or direction not in (-1, 0, 1, None):
            return None
        native = getattr(self._window, 'native', None)
        control = getattr(native, 'webview', None)
        if control is None:
            return None
        from System import Double, Func

        def apply():
            steps = (0.67, 0.75, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0)
            current = float(control.ZoomFactor)
            if direction is None:
                return current
            if direction == 0:
                next_zoom = 1.0
            elif direction > 0:
                next_zoom = next((step for step in steps if step > current + 0.001), current)
            else:
                next_zoom = next((step for step in reversed(steps) if step < current - 0.001), current)
            control.ZoomFactor = next_zoom
            return next_zoom

        return native.Invoke(Func[Double](apply)) if native.InvokeRequired else apply()

    def get_window_bounds(self):
        if not self._window:
            return None
        return {
            "x": self._window.x,
            "y": self._window.y,
            "width": self._window.width,
            "height": self._window.height,
        }

    def set_window_bounds(self, x, y, width, height):
        if not self._window:
            return
        width = max(200, int(width))
        height = max(150, int(height))
        self._window.resize(width, height)
        self._window.move(int(x), int(y))

    def open_folder_dialog(self):
        if self._window:
            result = self._window.create_file_dialog(webview.FOLDER_DIALOG)
            if result and len(result) > 0:
                return result[0]
        return None

    def open_file_dialog(self):
        if self._window:
            result = self._window.create_file_dialog(webview.OPEN_DIALOG)
            if result and len(result) > 0:
                return result[0]
        return None

    def read_text_file(self, file_path):
        with open(file_path, 'rb') as stream:
            data = stream.read()
        if b'\0' in data:
            raise RuntimeError('Binary files cannot be opened as text')
        return data.decode('utf-8-sig')

    def write_text_file(self, file_path, contents):
        with open(file_path, 'w', encoding='utf-8') as stream:
            stream.write(contents)
        return True

    # Explorer create / rename (D-14): same meaning as the Electron host's
    # fs-ops.cjs — never overwrite, an existing target is an error.
    def create_file(self, file_path):
        # 'x' fails with FileExistsError instead of truncating.
        with open(file_path, 'x', encoding='utf-8'):
            pass
        return True

    def create_folder(self, dir_path):
        os.mkdir(dir_path)
        return True

    def delete_path(self, target_path):
        # A symlink/junction is removed as the link itself, never followed
        # into its target (matches the Electron host's fs.rm, which also
        # never recurses through a link) — os.path.isdir() alone would
        # follow a directory symlink and shutil.rmtree() its target's
        # contents instead (v0.3, user request 2026-09-25).
        if os.path.islink(target_path):
            os.remove(target_path)
        elif os.path.isdir(target_path):
            shutil.rmtree(target_path)
        else:
            os.remove(target_path)
        return True

    def rename_path(self, old_path, new_path):
        # os.rename already refuses an existing target on Windows; the check
        # keeps the message the same as Electron's and lets a case-only
        # rename (a.txt -> A.txt) through.
        case_only = os.path.normcase(os.path.abspath(old_path)) == os.path.normcase(os.path.abspath(new_path))
        if not case_only and os.path.exists(new_path):
            raise FileExistsError(f"'{os.path.basename(new_path)}' already exists")
        os.rename(old_path, new_path)
        return True

    # Text-or-binary check before a file opens in an editor tab (D-15): same
    # rule as the Electron host's fs-ops.cjs probeTextFile.
    def probe_text_file(self, file_path):
        with open(file_path, 'rb') as stream:
            head = stream.read(64 * 1024)
        if b'\0' in head:
            return 'binary'
        body = head[3:] if head.startswith(b'\xef\xbb\xbf') else head
        for encoding, label in (('utf-8', 'utf-8'), ('cp949', 'cp949')):
            try:
                # final=False lets a character cut at the 64KB boundary through.
                codecs.getincrementaldecoder(encoding)('strict').decode(body, final=False)
                return label
            except UnicodeDecodeError:
                continue
        return 'binary'

    def read_legacy_text_file(self, file_path):
        with open(file_path, 'rb') as stream:
            data = stream.read()
        if b'\0' in data:
            raise RuntimeError('Binary files cannot be opened as text')
        return data.decode('cp949')

    def read_local_image(self, source_path, relative_path):
        if (not isinstance(source_path, str) or not isinstance(relative_path, str) or
                not relative_path or os.path.isabs(relative_path) or
                relative_path.startswith(('\\\\', '//')) or
                re.match(r'^[a-z][a-z\d+.-]*:', relative_path, re.I)):
            raise ValueError('Invalid image path')
        base_dir = os.path.realpath(os.path.dirname(source_path))
        target = os.path.realpath(os.path.join(base_dir, relative_path))
        if os.path.commonpath((base_dir, target)) != base_dir or target == base_dir:
            raise ValueError('Image path escapes the document folder')
        mime = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
                '.gif': 'image/gif', '.webp': 'image/webp', '.bmp': 'image/bmp',
                '.avif': 'image/avif'}.get(os.path.splitext(target)[1].lower())
        if not mime or not os.path.isfile(target) or os.path.getsize(target) > 16 * 1024 * 1024:
            raise ValueError('Invalid image type or size')
        with open(target, 'rb') as stream:
            return {'mime': mime, 'base64': base64.b64encode(stream.read()).decode('ascii')}

    def open_external_url(self, value):
        if (not isinstance(value, str) or not value.lower().startswith(('http://', 'https://')) or
                re.search(r'[\\\x00-\x20\x7f]', value)):
            return False
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            return False
        return webbrowser.open(value)

    # File-list double-click/Enter: same contract as the Electron host's
    # fs:open-path — an existing regular file named by an absolute path.
    def open_path(self, target_path):
        if (not isinstance(target_path, str) or '\0' in target_path or
                not os.path.isabs(target_path)):
            raise ValueError('Invalid path')
        if not os.path.isfile(target_path):
            raise ValueError('Not a file')
        if not hasattr(os, 'startfile'):
            raise RuntimeError('Opening files with the default app is only supported on Windows')
        os.startfile(target_path)
        return True

    def terminal_start(self, kind, cwd):
        if kind not in ('cmd', 'powershell'):
            raise RuntimeError('Unsupported shell')
        if not os.path.isdir(cwd):
            raise RuntimeError('Terminal working directory is not a folder')
        executable = 'cmd.exe' if kind == 'cmd' else 'powershell.exe'
        proc = PtyProcess.spawn(executable, cwd=cwd, dimensions=(24, 80))
        with self._terminal_lock:
            self._terminal_counter += 1
            terminal_id = 'terminal-' + str(self._terminal_counter)
            state = {
                'process': proc, 'output': '', 'pending_push': '',
                'streaming': False, 'exited': False, 'closed': False,
                'push_event': threading.Event(),
            }
            self._terminals[terminal_id] = state

        def push_pending():
            # Wait without a timer while idle; coalesce only an active burst.
            while True:
                state['push_event'].wait()
                time.sleep(0.016)
                with self._terminal_lock:
                    state['push_event'].clear()
                    if state['closed']:
                        return
                    data = state['pending_push']
                    state['pending_push'] = ''
                    exited = state['exited']
                if self._window and data:
                    try:
                        js = f"window.__wbTerminalPush && window.__wbTerminalPush({json.dumps(terminal_id)}, {json.dumps(data)});"
                        self._window.evaluate_js(js)
                    except Exception:
                        pass
                if exited:
                    if self._window:
                        try:
                            js = f"window.__wbTerminalExit && window.__wbTerminalExit({json.dumps(terminal_id)});"
                            self._window.evaluate_js(js)
                        except Exception:
                            pass
                    return

        def collect():
            try:
                while proc.isalive():
                    chunk = proc.read(8192)
                    if chunk:
                        with self._terminal_lock:
                            if state['closed']:
                                return
                            if state['streaming']:
                                state['pending_push'] = (state['pending_push'] + chunk)[-1_000_000:]
                                state['push_event'].set()
                            else:
                                state['output'] = (state['output'] + chunk)[-1_000_000:]
            except Exception:
                pass
            with self._terminal_lock:
                state['exited'] = True
                state['push_event'].set()

        threading.Thread(target=push_pending, daemon=True).start()
        threading.Thread(target=collect, daemon=True).start()
        return terminal_id

    def cleanup_terminals(self):
        with self._terminal_lock:
            states = list(self._terminals.values())
            self._terminals.clear()
            for state in states:
                state['closed'] = True
                state['push_event'].set()
        for state in states:
            try:
                state['process'].close()
            except Exception:
                pass

    def terminal_read(self, terminal_id):
        with self._terminal_lock:
            state = self._terminals.get(terminal_id)
            if state is None:
                return {'output': '', 'exited': True}
            output = state['output']
            state['output'] = ''
            state['streaming'] = True
            return {'output': output, 'exited': state['exited']}

    def terminal_write(self, terminal_id, data):
        with self._terminal_lock:
            state = self._terminals.get(terminal_id)
        if state is not None:
            state['process'].write(data)

    def terminal_resize(self, terminal_id, cols, rows):
        with self._terminal_lock:
            state = self._terminals.get(terminal_id)
        if state is not None:
            state['process'].setwinsize(max(2, int(rows)), max(2, int(cols)))

    def terminal_close(self, terminal_id):
        with self._terminal_lock:
            state = self._terminals.pop(terminal_id, None)
            if state is not None:
                state['closed'] = True
                state['push_event'].set()
        if state is not None:
            try:
                state['process'].close()
            except Exception:
                pass

    def read_dir(self, dir_path):
        if not os.path.exists(dir_path) or not os.path.isdir(dir_path):
            raise RuntimeError(f"Directory not found or not accessible: {dir_path}")
        try:
            entries = []
            for name in os.listdir(dir_path):
                full_path = os.path.join(dir_path, name)
                is_container = os.path.isdir(full_path)
                # size/mtimeMs (v0.3 WK-118) — same "best effort, do not fail
                # the whole directory over one bad entry" stance as the
                # Electron side's stat() try/except.
                size = None
                mtime_ms = 0
                try:
                    st = os.stat(full_path)
                    if not is_container:
                        size = st.st_size
                    mtime_ms = st.st_mtime * 1000
                except OSError:
                    pass
                entries.append({
                    "name": name,
                    "path": full_path,
                    "isContainer": is_container,
                    "size": size,
                    "mtimeMs": mtime_ms,
                })
            return entries
        except Exception as e:
            raise RuntimeError(f"Failed to read directory {dir_path}: {e}")

    def list_drives(self):
        """Every accessible drive root, with its volume label (v0.3
        WK-111) — a drive letter that exists but has no media (an empty
        CD-ROM drive) or is otherwise unreachable is skipped:
        os.path.exists() on its root simply returns False, same as any
        other dead path, so this never returns a drive the app would
        immediately show as an error tab. The label comes from the
        standard win32 GetVolumeInformationW API (via ctypes, no new
        dependency) rather than shelling out to a locale-dependent command
        — its own error path (a non-zero return) just means "no label",
        not a failure worth surfacing."""
        if os.name != "nt":
            return []
        import string
        import ctypes
        drives = []
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            if not os.path.exists(root):
                continue
            label = ""
            try:
                buf = ctypes.create_unicode_buffer(261)
                ok = ctypes.windll.kernel32.GetVolumeInformationW(
                    ctypes.c_wchar_p(root), buf, ctypes.sizeof(buf), None, None, None, None, 0
                )
                if ok:
                    label = buf.value
            except Exception:
                label = ""
            drives.append({"path": root, "label": label})
        return drives

    def get_drive_total_bytes(self, target_path):
        """Total byte capacity of the drive containing `target_path`
        (v0.3 WK-125) — `shutil.disk_usage` already resolves any path to
        its containing volume, no drive-root normalization needed here."""
        try:
            return shutil.disk_usage(target_path).total
        except Exception:
            return 0


WINDOW_WIDTH = 1280
WINDOW_HEIGHT = 800

try:
    # The frozen entry point has no package context for relative imports.
    from src.hosts.pywebview.window_chrome import patch_drag_move, enable_native_window_management
except Exception as error:
    enable_native_window_management = None
    if sys.stderr is not None:
        sys.stderr.write(f"[pywebview] Native window management unavailable: {error}\n")
        sys.stderr.flush()
else:
    try:
        patch_drag_move()
    except Exception as error:
        if sys.stderr is not None:
            sys.stderr.write(f"[pywebview] Drag move patch unavailable: {error}\n")
            sys.stderr.flush()


def main():
    global loaded_called

    # A PyInstaller-frozen executable has no real src/hosts/pywebview/main.py
    # on disk — __file__ resolves inside the temp extraction dir, four levels
    # up from which is meaningless. sys._MEIPASS is that extraction dir
    # itself, and the .spec file lays dist/ directly under it to match
    # (user request, 2026-09-25 — exe packaging). Source-tree execution
    # (`python -m src.hosts.pywebview.main`) is untouched: sys.frozen is
    # only ever set inside a PyInstaller bundle.
    if getattr(sys, "frozen", False):
        root_dir = sys._MEIPASS  # type: ignore[attr-defined]
    else:
        root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    dist_dir = os.path.abspath(os.path.join(root_dir, "dist"))
    dist_index = os.path.abspath(os.path.join(dist_dir, "index.html"))

    if not os.path.exists(dist_index):
        sys.stderr.write(f"[pywebview] Error: Dist index not found at {dist_index}\n")
        sys.stderr.flush()
        os._exit(1)

    api = WindowApi()
    window = webview.create_window(
        title="workbench-kit",
        url=dist_index,
        frameless=True,
        easy_drag=False,
        width=WINDOW_WIDTH,
        height=WINDOW_HEIGHT,
        js_api=api,
    )
    api.set_window(window)

    def on_shown():
        # Re-apply window dimensions on shown to prevent WinForms FormBorderStyle.None size collapse
        window.resize(WINDOW_WIDTH, WINDOW_HEIGHT)
        if enable_native_window_management:
            native = getattr(window, "native", None)
            handle = getattr(native, "Handle", None)
            if handle is not None:
                try:
                    enable_native_window_management(handle.ToInt32())
                except Exception as error:
                    if sys.stderr is not None:
                        sys.stderr.write(f"[pywebview] Native window management setup failed: {error}\n")
                        sys.stderr.flush()

    window.events.shown += on_shown

    install_app_navigation_guard(window)
    install_clipboard_read_permission(window)

    def on_closing():
        # events.closing runs synchronously on the calling (GUI) thread and
        # can veto the close by returning False (webview/event.py). Blocking
        # it here to await a JS confirm dialog would freeze the GUI thread
        # the dialog's own button needs in order to be clickable — so every
        # native close request is vetoed immediately, and
        # request_confirmed_close() decides asynchronously whether to
        # actually tear down (FR-L6, D-28: same confirmation as File > Exit).
        #
        # The one exception: request_confirmed_close()'s own window.destroy()
        # re-fires this same event on Windows. window._wb_close_confirmed
        # marks that re-entrant firing so it is let through instead of
        # starting an unvetoable infinite confirm loop (round-2 finding).
        if getattr(window, '_wb_close_confirmed', False):
            return True
        request_confirmed_close(window)
        return False

    window.events.closing += on_closing

    def on_loaded():
        global loaded_called
        if loaded_called:
            return
        loaded_called = True

        if is_smoke_test:
            try:
                current_url = window.get_current_url()
                inspection_json = window.evaluate_js(INSPECTION_EXPRESSION)
                inspection = json.loads(inspection_json)
                digest_map = compute_digest_map(dist_dir)

                sys.stdout.write(f"[pywebview] Local Path: {dist_index}\n")
                sys.stdout.write(f"[pywebview] Loaded URL: {current_url}\n")
                sys.stdout.write(f"[pywebview] Digest Map: {json.dumps(digest_map, sort_keys=True)}\n")
                sys.stdout.write(f"[pywebview] DOM Inspection: {inspection_json}\n")
                sys.stdout.flush()
                window.destroy()
                os._exit(0)
            except Exception as e:
                sys.stderr.write(f"[pywebview] Error inspecting loaded DOM: {e}\n")
                sys.stderr.flush()
                os._exit(1)

        if is_v02_phase7_test:
            def run_v02_phase7():
                test_tmp_dir = tempfile.mkdtemp(prefix="wb-v02p7-fixture-")
                try:
                    with open(os.path.join(test_tmp_dir, "alpha.txt"), "w", encoding="utf-8") as f:
                        f.write("a")
                    with open(os.path.join(test_tmp_dir, "beta.ts"), "w", encoding="utf-8") as f:
                        f.write("export {};")
                    sub_dir = os.path.join(test_tmp_dir, "sub")
                    os.makedirs(sub_dir)
                    with open(os.path.join(sub_dir, "inner.md"), "w", encoding="utf-8") as f:
                        f.write("# inner")
                    # FR-L3 (A15 round-1 Critical finding — was untested): a real
                    # Korean file/folder name is USER DATA, not product text, and
                    # must still show exactly as-is in both hosts.
                    with open(os.path.join(test_tmp_dir, "한글파일.txt"), "w", encoding="utf-8") as f:
                        f.write("k")
                    kr_dir = os.path.join(test_tmp_dir, "한글폴더")
                    os.makedirs(kr_dir)
                    with open(os.path.join(kr_dir, "내용.txt"), "w", encoding="utf-8") as f:
                        f.write("k2")
                    with open(os.path.join(root_dir, "docs", "reserved-keys.md"), "r", encoding="utf-8") as f:
                        reserved_doc = f.read()

                    def stubbed_open_folder_dialog():
                        return window.evaluate_js("window.__nextDialogPath ?? null")
                    api.open_folder_dialog = stubbed_open_folder_dialog

                    time.sleep(0.6)
                    suite_path = os.path.join(root_dir, "scripts", "v02-phase7-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(test_tmp_dir) + ";")
                    window.evaluate_js("window.__reservedKeysDoc = " + json.dumps(reserved_doc) + ";")
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runV02Phase7Suite();
                                window.__v02Phase7Results = JSON.stringify(res);
                            } catch (e) {
                                window.__v02Phase7Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(600):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v02Phase7Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.2 Phase 7 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            shutil.rmtree(test_tmp_dir, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.2 Phase 7 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.2 Phase 7 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    os._exit(1)

            t = threading.Thread(target=run_v02_phase7, daemon=True)
            t.start()
            return

        if is_v02_phase6_test:
            def run_v02_phase6():
                test_tmp_dir = tempfile.mkdtemp(prefix="wb-v02p6-fixture-")
                try:
                    with open(os.path.join(test_tmp_dir, "README.md"), "w", encoding="utf-8") as f:
                        f.write("# readme")
                    with open(os.path.join(test_tmp_dir, "index.ts"), "w", encoding="utf-8") as f:
                        f.write("export {};")
                    with open(os.path.join(test_tmp_dir, "app.spec.ts"), "w", encoding="utf-8") as f:
                        f.write("test")
                    with open(os.path.join(test_tmp_dir, "agents.md"), "w", encoding="utf-8") as f:
                        f.write("agents")
                    src_dir = os.path.join(test_tmp_dir, "src")
                    os.makedirs(src_dir)
                    with open(os.path.join(src_dir, "main.ts"), "w", encoding="utf-8") as f:
                        f.write("main")
                    for i in range(40):
                        with open(os.path.join(test_tmp_dir, "file-" + str(i) + ".txt"), "w", encoding="utf-8") as f:
                            f.write(str(i))
                    with open(os.path.join(test_tmp_dir, "a-deliberately-very-long-file-name-to-force-the-explorer-horizontal-scrollbar.txt"), "w", encoding="utf-8") as f:
                        f.write("x")
                    comparison_doc = ""
                    with open(os.path.join(root_dir, "docs", "vscode-comparison.md"), "r", encoding="utf-8") as f:
                        comparison_doc = f.read()
                    with open(os.path.join(root_dir, "src", "icons", "data", "seti.json"), "r", encoding="utf-8") as f:
                        seti_data = f.read()
                    time.sleep(0.6)
                    suite_path = os.path.join(root_dir, "scripts", "v02-phase6-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(test_tmp_dir) + ";")
                    window.evaluate_js("window.__vscodeComparison = " + json.dumps(comparison_doc) + ";")
                    window.evaluate_js("window.__setiData = " + seti_data + ";")
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runV02Phase6Suite();
                                window.__v02Phase6Results = JSON.stringify(res);
                            } catch (e) {
                                window.__v02Phase6Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(600):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v02Phase6Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.2 Phase 6 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            shutil.rmtree(test_tmp_dir, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.2 Phase 6 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.2 Phase 6 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    os._exit(1)

            t = threading.Thread(target=run_v02_phase6, daemon=True)
            t.start()
            return

        if is_v02_phase5_test:
            def run_v02_phase5():
                # A real folder three levels deep, so FR-X8/FR-X9 have depths
                # 0, 1, 2 to measure.
                test_tmp_dir = tempfile.mkdtemp(prefix="wb-v02p5-fixture-")
                try:
                    with open(os.path.join(test_tmp_dir, "root-file.txt"), "w", encoding="utf-8") as f:
                        f.write("root")
                    l1 = os.path.join(test_tmp_dir, "level-one")
                    os.makedirs(l1)
                    with open(os.path.join(l1, "one.txt"), "w", encoding="utf-8") as f:
                        f.write("one")
                    l2 = os.path.join(l1, "level-two")
                    os.makedirs(l2)
                    with open(os.path.join(l2, "two.txt"), "w", encoding="utf-8") as f:
                        f.write("two")
                    l3 = os.path.join(l2, "level-three")
                    os.makedirs(l3)
                    with open(os.path.join(l3, "three.txt"), "w", encoding="utf-8") as f:
                        f.write("three")
                    time.sleep(0.6)
                    suite_path = os.path.join(root_dir, "scripts", "v02-phase5-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(test_tmp_dir) + ";")
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runV02Phase5Suite();
                                window.__v02Phase5Results = JSON.stringify(res);
                            } catch (e) {
                                window.__v02Phase5Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(600):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v02Phase5Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.2 Phase 5 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            shutil.rmtree(test_tmp_dir, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.2 Phase 5 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.2 Phase 5 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    os._exit(1)

            t = threading.Thread(target=run_v02_phase5, daemon=True)
            t.start()
            return

        if is_v02_phase4_test:
            def run_v02_phase4():
                # Three real folders for Recent Folders (FR-M7), each holding a
                # file whose icon the icon theme draws (FR-M9).
                test_dirs = [tempfile.mkdtemp(prefix="wb-v02p4-recent-") for _ in range(3)]
                try:
                    for d in test_dirs:
                        with open(os.path.join(d, "note.txt"), "w", encoding="utf-8") as f:
                            f.write("note")
                    time.sleep(0.6)
                    suite_path = os.path.join(root_dir, "scripts", "v02-phase4-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDirs = " + json.dumps(test_dirs) + ";")

                    # Only the native folder picker's answer is stubbed (Ctrl+O
                    # vs File > Open Folder..., FR-M5); the menu -> bridge ->
                    # WindowApi chain stays real.
                    def stubbed_open_folder_dialog():
                        return window.evaluate_js("window.__nextDialogPath ?? null")
                    api.open_folder_dialog = stubbed_open_folder_dialog

                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runV02Phase4Suite();
                                window.__v02Phase4Results = JSON.stringify(res);
                            } catch (e) {
                                window.__v02Phase4Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(900):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v02Phase4Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.2 Phase 4 Results: {res}\n")
                            sys.stdout.flush()
                            window._wb_close_confirmed = True
                            window.destroy()
                            for d in test_dirs:
                                shutil.rmtree(d, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.2 Phase 4 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window._wb_close_confirmed = True
                    window.destroy()
                    for d in test_dirs:
                        shutil.rmtree(d, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.2 Phase 4 test: {e}\n")
                    sys.stderr.flush()
                    window._wb_close_confirmed = True
                    window.destroy()
                    for d in test_dirs:
                        shutil.rmtree(d, ignore_errors=True)
                    os._exit(1)

            t = threading.Thread(target=run_v02_phase4, daemon=True)
            t.start()
            return

        if is_v02_phase3_test:
            def run_v02_phase3():
                test_tmp_dir = tempfile.mkdtemp(prefix="wb-v02p3-fixture-")
                try:
                    import subprocess
                    # What the title bar must show (FR-C8, FR-C9), read independently of the build.
                    expected_date = subprocess.run(["git", "log", "-1", "--format=%cs"], cwd=root_dir, capture_output=True, text=True).stdout.strip()
                    with open(os.path.join(root_dir, "package.json"), "r", encoding="utf-8") as f:
                        expected_version = ".".join(json.load(f)["version"].split(".")[:2])
                    time.sleep(0.6)
                    suite_path = os.path.join(root_dir, "scripts", "v02-phase3-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(test_tmp_dir) + ";")
                    window.evaluate_js("window.__expectedCommitDate = " + json.dumps(expected_date) + ";")
                    window.evaluate_js("window.__expectedVersion = " + json.dumps(expected_version) + ";")
                    window.evaluate_js("window.__expectedHost = 'PyWebView';")
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runV02Phase3Suite();
                                window.__v02Phase3Results = JSON.stringify(res);
                            } catch (e) {
                                window.__v02Phase3Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(300):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v02Phase3Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.2 Phase 3 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            shutil.rmtree(test_tmp_dir, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.2 Phase 3 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.2 Phase 3 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    os._exit(1)

            t = threading.Thread(target=run_v02_phase3, daemon=True)
            t.start()
            return

        if is_v02_phase2_test:
            def run_v02_phase2():
                # Same real fixture as Phase 1, plus enough files that the tree
                # overflows its viewport for FR-F9.
                test_tmp_dir = tempfile.mkdtemp(prefix="wb-v02p2-fixture-")
                try:
                    for name in ("alpha.txt", "beta.txt", "gamma.txt"):
                        with open(os.path.join(test_tmp_dir, name), "w", encoding="utf-8") as f:
                            f.write(name)
                    os.makedirs(os.path.join(test_tmp_dir, "sub"), exist_ok=True)
                    with open(os.path.join(test_tmp_dir, "sub", "inner.txt"), "w", encoding="utf-8") as f:
                        f.write("inner")
                    for i in range(1, 41):
                        with open(os.path.join(test_tmp_dir, f"file-{i:02d}.txt"), "w", encoding="utf-8") as f:
                            f.write(f"n{i}")

                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "v02-phase2-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(test_tmp_dir) + ";")
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runV02Phase2Suite();
                                window.__v02Phase2Results = JSON.stringify(res);
                            } catch (e) {
                                window.__v02Phase2Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(400):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v02Phase2Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.2 Phase 2 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            shutil.rmtree(test_tmp_dir, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.2 Phase 2 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.2 Phase 2 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    os._exit(1)

            t = threading.Thread(target=run_v02_phase2, daemon=True)
            t.start()
            return

        if is_v02_phase1_test:
            def run_v02_phase1():
                # A real folder on disk, so the tree reads something that
                # genuinely exists (v0.2 NFR-3: judge what the user sees).
                test_tmp_dir = tempfile.mkdtemp(prefix="wb-v02p1-fixture-")
                try:
                    for name in ("alpha.txt", "beta.txt", "gamma.txt"):
                        with open(os.path.join(test_tmp_dir, name), "w", encoding="utf-8") as f:
                            f.write(name)
                    os.makedirs(os.path.join(test_tmp_dir, "sub"), exist_ok=True)
                    with open(os.path.join(test_tmp_dir, "sub", "inner.txt"), "w", encoding="utf-8") as f:
                        f.write("inner")

                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "v02-phase1-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(test_tmp_dir) + ";")
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runV02Phase1Suite();
                                window.__v02Phase1Results = JSON.stringify(res);
                            } catch (e) {
                                window.__v02Phase1Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(200):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v02Phase1Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.2 Phase 1 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            shutil.rmtree(test_tmp_dir, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.2 Phase 1 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.2 Phase 1 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    os._exit(1)

            t = threading.Thread(target=run_v02_phase1, daemon=True)
            t.start()
            return

        if is_v03_phase1_test:
            def run_v03_phase1():
                # Two real folders on disk: FOLDERS-rail numbering (D-3) and
                # Open Recent (WK-087) both need a second, distinct path.
                test_tmp_dir = tempfile.mkdtemp(prefix="wb-v03p1-fixture-")
                test_tmp_dir2 = tempfile.mkdtemp(prefix="wb-v03p1-fixture2-")
                try:
                    with open(os.path.join(test_tmp_dir, "alpha.txt"), "w", encoding="utf-8") as f:
                        f.write("alpha")
                    os.makedirs(os.path.join(test_tmp_dir, "sub"), exist_ok=True)
                    with open(os.path.join(test_tmp_dir, "sub", "inner.txt"), "w", encoding="utf-8") as f:
                        f.write("inner")
                    with open(os.path.join(test_tmp_dir2, "alpha.txt"), "w", encoding="utf-8") as f:
                        f.write("alpha2")

                    def stubbed_open_folder_dialog():
                        return window.evaluate_js("window.__nextDialogPath ?? null")
                    api.open_folder_dialog = stubbed_open_folder_dialog

                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "v03-phase1-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(test_tmp_dir) + ";")
                    window.evaluate_js("window.__testTmpDir2 = " + json.dumps(test_tmp_dir2) + ";")
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runV03Phase1Suite();
                                window.__v03Phase1Results = JSON.stringify(res);
                            } catch (e) {
                                window.__v03Phase1Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(200):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v03Phase1Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.3 Phase 1 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            shutil.rmtree(test_tmp_dir, ignore_errors=True)
                            shutil.rmtree(test_tmp_dir2, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.3 Phase 1 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    shutil.rmtree(test_tmp_dir2, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.3 Phase 1 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    shutil.rmtree(test_tmp_dir2, ignore_errors=True)
                    os._exit(1)

            t = threading.Thread(target=run_v03_phase1, daemon=True)
            t.start()
            return

        if is_v03_phase2_test:
            def run_v03_phase2():
                # 3 real, distinct folders: close/reorder need at least 3 to
                # prove "the one below" vs "the one above" unambiguously.
                dir1 = tempfile.mkdtemp(prefix="wb-v03p2-fixture-")
                dir2 = tempfile.mkdtemp(prefix="wb-v03p2-fixture2-")
                dir3 = tempfile.mkdtemp(prefix="wb-v03p2-fixture3-")
                try:
                    for d in (dir1, dir2, dir3):
                        with open(os.path.join(d, "alpha.txt"), "w", encoding="utf-8") as f:
                            f.write("alpha")

                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "v03-phase2-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(dir1) + ";")
                    window.evaluate_js("window.__testTmpDir2 = " + json.dumps(dir2) + ";")
                    window.evaluate_js("window.__testTmpDir3 = " + json.dumps(dir3) + ";")
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runV03Phase2Suite();
                                window.__v03Phase2Results = JSON.stringify(res);
                            } catch (e) {
                                window.__v03Phase2Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(300):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v03Phase2Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.3 Phase 2 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            for d in (dir1, dir2, dir3):
                                shutil.rmtree(d, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.3 Phase 2 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    for d in (dir1, dir2, dir3):
                        shutil.rmtree(d, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.3 Phase 2 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    for d in (dir1, dir2, dir3):
                        shutil.rmtree(d, ignore_errors=True)
                    os._exit(1)

            t = threading.Thread(target=run_v03_phase2, daemon=True)
            t.start()
            return

        if is_v03_phase3_test:
            def run_v03_phase3():
                dir1 = tempfile.mkdtemp(prefix="wb-v03p3-fixture-")
                try:
                    with open(os.path.join(dir1, "alpha.txt"), "w", encoding="utf-8") as f:
                        f.write("alpha")

                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "v03-phase3-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(dir1) + ";")
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runV03Phase3Suite();
                                window.__v03Phase3Results = JSON.stringify(res);
                            } catch (e) {
                                window.__v03Phase3Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(300):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v03Phase3Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.3 Phase 3 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            shutil.rmtree(dir1, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.3 Phase 3 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(dir1, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.3 Phase 3 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(dir1, ignore_errors=True)
                    os._exit(1)

            t = threading.Thread(target=run_v03_phase3, daemon=True)
            t.start()
            return

        if is_v04_phase4_single_test:
            def run_v04_phase4_single():
                def make_fixture(prefix):
                    # Enough root-level files to actually overflow the
                    # Explorer's visible height — a tiny fixture made
                    # scrollTop always clamp to 0 (A4 R1 Major finding).
                    d = tempfile.mkdtemp(prefix=prefix)
                    os.makedirs(os.path.join(d, "sub"), exist_ok=True)
                    with open(os.path.join(d, "sub", "inner.txt"), "w", encoding="utf-8") as f:
                        f.write("inner")
                    for i in range(60):
                        with open(os.path.join(d, f"file-{i:02d}.txt"), "w", encoding="utf-8") as f:
                            f.write(str(i))
                    return d

                dir1 = make_fixture("wb-v04p4-fixture-")
                dir2 = make_fixture("wb-v04p4-fixture2-")
                try:
                    def stubbed_open_folder_dialog():
                        return window.evaluate_js("window.__nextDialogPath ?? null")
                    api.open_folder_dialog = stubbed_open_folder_dialog

                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "v04-phase4-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(dir1) + ";")
                    window.evaluate_js("window.__testTmpDir2 = " + json.dumps(dir2) + ";")
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runV04Phase4SingleSession();
                                window.__v04Phase4Results = JSON.stringify(res);
                            } catch (e) {
                                window.__v04Phase4Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(300):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v04Phase4Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.3 Phase 4 single-session Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            shutil.rmtree(dir1, ignore_errors=True)
                            shutil.rmtree(dir2, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.3 Phase 4 single-session test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(dir1, ignore_errors=True)
                    shutil.rmtree(dir2, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.3 Phase 4 single-session test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(dir1, ignore_errors=True)
                    shutil.rmtree(dir2, ignore_errors=True)
                    os._exit(1)

            t = threading.Thread(target=run_v04_phase4_single, daemon=True)
            t.start()
            return

        if is_v04_phase4_launch1_test:
            def run_v04_phase4_launch1():
                dir_a = os.environ.get("WB_P4_DIR_A")
                dir_b = os.environ.get("WB_P4_DIR_B")
                dir_c = os.environ.get("WB_P4_DIR_C")
                try:
                    def stubbed_open_folder_dialog():
                        return window.evaluate_js("window.__nextDialogPath ?? null")
                    api.open_folder_dialog = stubbed_open_folder_dialog

                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "v04-phase4-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js(suite_code)
                    window.evaluate_js(f"""
                        (async () => {{
                            try {{
                                const res = await window.__runV04Phase4Launch1Setup({json.dumps(dir_a)}, {json.dumps(dir_b)}, {json.dumps(dir_c)});
                                window.__v04Phase4Results = JSON.stringify(res);
                            }} catch (e) {{
                                window.__v04Phase4Results = JSON.stringify({{ success: false, results: [{{ id: 'RUNNER_ERR', pass: false, msg: String(e) }}] }});
                            }}
                        }})();
                    """)
                    for _ in range(300):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v04Phase4Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.3 Phase 4 launch1 Results: {res}\n")
                            sys.stdout.flush()
                            # localStorage's write to WebView2's on-disk LevelDB
                            # is asynchronous — an immediate os._exit() right
                            # after window.destroy() can race it and lose the
                            # last write, which launch2 would then see as "no
                            # tabs restored" even though persistFolderTabs()
                            # genuinely ran (v0.3 Phase 4 restart-pair testing).
                            time.sleep(0.5)
                            window.destroy()
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.3 Phase 4 launch1 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.3 Phase 4 launch1 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    os._exit(1)

            t = threading.Thread(target=run_v04_phase4_launch1, daemon=True)
            t.start()
            return

        if is_v04_phase4_launch2_test:
            def run_v04_phase4_launch2():
                dir_a = os.environ.get("WB_P4_DIR_A")
                dir_b = os.environ.get("WB_P4_DIR_B")
                dir_c = os.environ.get("WB_P4_DIR_C")
                try:
                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "v04-phase4-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js(suite_code)
                    window.evaluate_js(f"""
                        (async () => {{
                            try {{
                                const res = await window.__runV04Phase4Launch2Verify({json.dumps(dir_a)}, {json.dumps(dir_b)}, {json.dumps(dir_c)});
                                window.__v04Phase4Results = JSON.stringify(res);
                            }} catch (e) {{
                                window.__v04Phase4Results = JSON.stringify({{ success: false, results: [{{ id: 'RUNNER_ERR', pass: false, msg: String(e) }}] }});
                            }}
                        }})();
                    """)
                    for _ in range(300):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v04Phase4Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.3 Phase 4 launch2 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.3 Phase 4 launch2 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.3 Phase 4 launch2 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    os._exit(1)

            t = threading.Thread(target=run_v04_phase4_launch2, daemon=True)
            t.start()
            return

        if is_v05_phase5_test:
            def run_v05_phase5():
                dir1 = tempfile.mkdtemp(prefix="wb-v05p5-fixture-")
                dir2 = tempfile.mkdtemp(prefix="wb-v05p5-fixture2-")
                # A path guaranteed not to exist: create then remove it.
                dead_dir = tempfile.mkdtemp(prefix="wb-v05p5-dead-")
                shutil.rmtree(dead_dir, ignore_errors=True)
                try:
                    with open(os.path.join(dir1, "alpha.txt"), "w", encoding="utf-8") as f:
                        f.write("alpha")
                    with open(os.path.join(dir2, "alpha.txt"), "w", encoding="utf-8") as f:
                        f.write("alpha")

                    def stubbed_open_folder_dialog():
                        return window.evaluate_js("window.__nextDialogPath ?? null")
                    api.open_folder_dialog = stubbed_open_folder_dialog

                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "v05-phase5-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(dir1) + ";")
                    window.evaluate_js("window.__testTmpDir2 = " + json.dumps(dir2) + ";")
                    window.evaluate_js("window.__testDeadDir = " + json.dumps(dead_dir) + ";")
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runV05Phase5Suite();
                                window.__v05Phase5Results = JSON.stringify(res);
                            } catch (e) {
                                window.__v05Phase5Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(300):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v05Phase5Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.3 Phase 5 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            shutil.rmtree(dir1, ignore_errors=True)
                            shutil.rmtree(dir2, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.3 Phase 5 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(dir1, ignore_errors=True)
                    shutil.rmtree(dir2, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.3 Phase 5 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(dir1, ignore_errors=True)
                    shutil.rmtree(dir2, ignore_errors=True)
                    os._exit(1)

            t = threading.Thread(target=run_v05_phase5, daemon=True)
            t.start()
            return

        if is_v06_phase6_test:
            def run_v06_phase6():
                dir1 = tempfile.mkdtemp(prefix="wb-v06p6-fixture-")
                dir2 = tempfile.mkdtemp(prefix="wb-v06p6-fixture2-")
                try:
                    with open(os.path.join(dir1, "alpha.txt"), "w", encoding="utf-8") as f:
                        f.write("alpha")
                    with open(os.path.join(dir2, "alpha.txt"), "w", encoding="utf-8") as f:
                        f.write("alpha")

                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "v06-phase6-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(dir1) + ";")
                    window.evaluate_js("window.__testTmpDir2 = " + json.dumps(dir2) + ";")
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runV06Phase6Suite();
                                window.__v06Phase6Results = JSON.stringify(res);
                            } catch (e) {
                                window.__v06Phase6Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(300):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__v06Phase6Results")
                        if res:
                            sys.stdout.write(f"[pywebview] v0.3 Phase 6 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            shutil.rmtree(dir1, ignore_errors=True)
                            shutil.rmtree(dir2, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: v0.3 Phase 6 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(dir1, ignore_errors=True)
                    shutil.rmtree(dir2, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing v0.3 Phase 6 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(dir1, ignore_errors=True)
                    shutil.rmtree(dir2, ignore_errors=True)
                    os._exit(1)

            t = threading.Thread(target=run_v06_phase6, daemon=True)
            t.start()
            return

        if is_phase4_test:
            def run_phase4():
                try:
                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "phase4-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runPhase4TestSuite();
                                window.__phase4Results = JSON.stringify(res);
                            } catch (e) {
                                window.__phase4Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(100):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__phase4Results")
                        if res:
                            sys.stdout.write(f"[pywebview] Phase 4 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: Phase 4 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing Phase 4 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    os._exit(1)

            t = threading.Thread(target=run_phase4, daemon=True)
            t.start()
            return

        if is_phase5_test:
            def run_phase5():
                try:
                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "phase5-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runPhase5TestSuite();
                                window.__phase5Results = JSON.stringify(res);
                            } catch (e) {
                                window.__phase5Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(100):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__phase5Results")
                        if res:
                            sys.stdout.write(f"[pywebview] Phase 5 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: Phase 5 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing Phase 5 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    os._exit(1)

            t = threading.Thread(target=run_phase5, daemon=True)
            t.start()
            return

        if is_phase6_test:
            def run_phase6():
                test_tmp_dir = tempfile.mkdtemp(prefix="wb-phase6-testdir-")
                test_tmp_dir2 = tempfile.mkdtemp(prefix="wb-phase6-testdir2-")
                try:
                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "phase6-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(test_tmp_dir) + ";")
                    window.evaluate_js("window.__testTmpDir2 = " + json.dumps(test_tmp_dir2) + ";")

                    # FR-G2/FR-G4/FR-K1 used to call app.openFolder() straight
                    # from the suite, skipping the whole menu -> bridge ->
                    # WindowApi chain a user's click travels (A7 R1-4). Stub
                    # only the native picker's return value, the same way the
                    # Phase 7 branch does, and leave the rest real.
                    def stubbed_open_folder_dialog():
                        return window.evaluate_js("window.__nextDialogPath ?? null")
                    api.open_folder_dialog = stubbed_open_folder_dialog

                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runPhase6TestSuite();
                                window.__phase6Results = JSON.stringify(res);
                            } catch (e) {
                                window.__phase6Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(150):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__phase6Results")
                        if res:
                            sys.stdout.write(f"[pywebview] Phase 6 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            shutil.rmtree(test_tmp_dir, ignore_errors=True)
                            shutil.rmtree(test_tmp_dir2, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: Phase 6 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    shutil.rmtree(test_tmp_dir2, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing Phase 6 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    os._exit(1)
                finally:
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    shutil.rmtree(test_tmp_dir2, ignore_errors=True)

            t = threading.Thread(target=run_phase6, daemon=True)
            t.start()
            return

        if is_phase7_test:
            def run_phase7():
                test_tmp_dir = tempfile.mkdtemp(prefix="wb-phase7-testdir-")
                test_tmp_dir2 = tempfile.mkdtemp(prefix="wb-phase7-testdir2-")
                test_tmp_dir3 = tempfile.mkdtemp(prefix="wb-phase7-testdir3-")
                try:
                    with open(os.path.join(test_tmp_dir, "alpha.txt"), "w", encoding="utf-8") as f:
                        f.write("alpha")
                    os.mkdir(os.path.join(test_tmp_dir, "beta-folder"))
                    with open(os.path.join(test_tmp_dir, "beta-folder", "gamma.txt"), "w", encoding="utf-8") as f:
                        f.write("gamma")
                    with open(os.path.join(test_tmp_dir, "charlie.txt"), "w", encoding="utf-8") as f:
                        f.write("charlie")
                    with open(os.path.join(test_tmp_dir, "delta.txt"), "w", encoding="utf-8") as f:
                        f.write("delta")
                    os.mkdir(os.path.join(test_tmp_dir, "echo-folder"))
                    with open(os.path.join(test_tmp_dir, "echo-folder", "foxtrot.txt"), "w", encoding="utf-8") as f:
                        f.write("foxtrot")
                    with open(os.path.join(test_tmp_dir2, "zulu.txt"), "w", encoding="utf-8") as f:
                        f.write("zulu")
                    with open(os.path.join(test_tmp_dir3, "existing.txt"), "w", encoding="utf-8") as f:
                        f.write("existing")

                    # Round-2 adversarial finding (Critical): FR-A1 needs the
                    # real File > Open Folder / Ctrl+O path exercised, not
                    # app.openFolder() called directly. The only truly
                    # non-synthesizable segment is the native OS picker
                    # itself — stub only its return value here, keeping the
                    # real renderer -> bridge -> WindowApi chain intact.
                    def stubbed_open_folder_dialog():
                        return window.evaluate_js("window.__nextDialogPath ?? null")
                    api.open_folder_dialog = stubbed_open_folder_dialog

                    # Round-2 adversarial finding (Critical, FR-A22): the
                    # shell has 0 file-write API of its own (INTENT 7), so an
                    # out-of-band real file is dropped into test_tmp_dir3
                    # right after its first real read, so a later Refresh
                    # click's re-read genuinely picks up something new on
                    # disk instead of the test merely re-reading unchanged
                    # content.
                    original_read_dir = api.read_dir
                    read_dir_counts = {}

                    def counting_read_dir(dir_path):
                        result = original_read_dir(dir_path)
                        if dir_path == test_tmp_dir3:
                            read_dir_counts[dir_path] = read_dir_counts.get(dir_path, 0) + 1
                            if read_dir_counts[dir_path] == 1:
                                with open(os.path.join(test_tmp_dir3, "appeared-on-refresh.txt"), "w", encoding="utf-8") as f:
                                    f.write("new")
                        return result
                    api.read_dir = counting_read_dir

                    time.sleep(0.3)
                    suite_path = os.path.join(root_dir, "scripts", "phase7-suite.js")
                    with open(suite_path, "r", encoding="utf-8") as f:
                        suite_code = f.read()
                    with open(os.path.join(root_dir, "package.json"), "r", encoding="utf-8") as f:
                        pkg_version = json.load(f)["version"]
                    window.evaluate_js("window.__testTmpDir = " + json.dumps(test_tmp_dir) + ";")
                    window.evaluate_js("window.__testTmpDir2 = " + json.dumps(test_tmp_dir2) + ";")
                    window.evaluate_js("window.__testTmpDir3 = " + json.dumps(test_tmp_dir3) + ";")
                    window.evaluate_js("window.__expectedVersion = " + json.dumps(pkg_version) + ";")
                    window.evaluate_js(suite_code)
                    window.evaluate_js("""
                        (async () => {
                            try {
                                const res = await window.__runPhase7TestSuite();
                                window.__phase7Results = JSON.stringify(res);
                            } catch (e) {
                                window.__phase7Results = JSON.stringify({ success: false, results: [{ id: 'RUNNER_ERR', pass: false, msg: String(e) }] });
                            }
                        })();
                    """)
                    for _ in range(150):
                        time.sleep(0.1)
                        res = window.evaluate_js("window.__phase7Results")
                        if res:
                            sys.stdout.write(f"[pywebview] Phase 7 Results: {res}\n")
                            sys.stdout.flush()
                            window.destroy()
                            shutil.rmtree(test_tmp_dir, ignore_errors=True)
                            shutil.rmtree(test_tmp_dir2, ignore_errors=True)
                            shutil.rmtree(test_tmp_dir3, ignore_errors=True)
                            os._exit(0)
                            return
                    sys.stderr.write("[pywebview] Error: Phase 7 test timed out waiting for results\n")
                    sys.stderr.flush()
                    window.destroy()
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    shutil.rmtree(test_tmp_dir2, ignore_errors=True)
                    shutil.rmtree(test_tmp_dir3, ignore_errors=True)
                    os._exit(1)
                except Exception as e:
                    sys.stderr.write(f"[pywebview] Error executing Phase 7 test: {e}\n")
                    sys.stderr.flush()
                    window.destroy()
                    os._exit(1)
                finally:
                    shutil.rmtree(test_tmp_dir, ignore_errors=True)
                    shutil.rmtree(test_tmp_dir2, ignore_errors=True)
                    shutil.rmtree(test_tmp_dir3, ignore_errors=True)

            t = threading.Thread(target=run_phase7, daemon=True)
            t.start()
            return

    window.events.loaded += on_loaded

    # Electron persists its Chromium profile (recent folders, last folder)
    # across launches by default. pywebview does not: webview.start() with no
    # storage_path defaults to private_mode=True, which points WebView2's
    # UserDataFolder at a fresh tempfile.TemporaryDirectory() every run
    # (webview/platforms/winforms.py init_storage()), so localStorage never
    # survives a restart and Explorer/Recent Folders always come back empty.
    # An explicit storage_path makes pywebview use a persistent profile too,
    # matching Electron's behavior (FR-K1).
    # v0.3 Phase 4 restart tests (WK-100/101) need an ISOLATED profile shared
    # across exactly two process launches, not the real shared one above —
    # otherwise a test run would pollute (or be polluted by) whatever the
    # real app or another test left in %LOCALAPPDATA%\workbench-kit\pywebview.
    # Every test-suite launch (any `--...-test` flag) gets a throwaway profile
    # too: the suites used to share the real one, so a File Filter or Word Wrap
    # choice made in the running app leaked into them — an "Include: md"
    # filter hid the .txt fixtures and failed whole suites (2026-09-24).
    is_any_test_launch = is_smoke_test or any(arg.startswith("--") and arg.endswith("-test") for arg in sys.argv[1:])
    storage_path = os.environ.get("WB_STORAGE_PATH_OVERRIDE") or (
        tempfile.mkdtemp(prefix="wb-smoke-py-" if is_smoke_test else "wb-test-py-")
        if is_any_test_launch
        else os.path.join(
            os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(),
            "workbench-kit",
            "pywebview",
        )
    )
    # v0.3 Phase 4 (WK-101) found TWO bugs that together made the comment
    # above's "matching Electron's behavior" claim false, undetected until
    # now because nothing had actually driven a real two-process restart
    # through pywebview before:
    #
    # 1. `private_mode` defaults to True, and per pywebview's own docs
    #    "In private mode, cookies and local storage are not preserved" —
    #    passing `storage_path` alone does NOT override that. localStorage
    #    was silently wiped every single launch regardless of storage_path.
    # 2. A local file `url` is served through pywebview's own bundled HTTP
    #    server on a RANDOM free port every launch (confirmed via
    #    window.location.href during restart testing), so even with
    #    private_mode fixed, localStorage's origin
    #    (http://127.0.0.1:<port>) — and therefore every persisted key —
    #    would still differ between launches. A fixed http_port pins that
    #    origin.
    http_port = int(os.environ.get("WB_HTTP_PORT_OVERRIDE") or 47823)
    # A fixed port can already be taken (another app, or a second workbench-kit
    # instance) — a pre-flight bind check degrades to a random port instead of
    # failing to start at all (A4 R2 Major finding). The tradeoff: this one
    # session won't restore its folder tabs on the NEXT restart, but it still
    # starts and works normally otherwise.
    port_is_free = True
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", http_port))
    except OSError:
        port_is_free = False
    finally:
        probe.close()

    # A persistent profile also keeps WebView2's HTTP cache, and that cache
    # was serving a PREVIOUS build's index.html and bundle after a rebuild
    # (user report, 2026-09-24: Electron showed the change, pywebview did not;
    # a smoke run on the real profile loaded ./assets/index-*.js names no
    # longer in dist/). pywebview's asset route does set no-cache headers,
    # but bottle.static_file() returns a fresh response that drops them, so
    # the page falls back to heuristic caching. The HTTP cache is disposable
    # — localStorage (folder tabs, file filter, modes) lives in a separate
    # folder and is untouched — so empty it before every start.
    http_cache_dir = os.path.join(storage_path, "EBWebView", "Default", "Cache")
    if os.path.isdir(http_cache_dir):
        shutil.rmtree(http_cache_dir, ignore_errors=True)

    def start_with_cleanup(**kwargs):
        try:
            webview.start(**kwargs)
        finally:
            api.cleanup_terminals()

    if port_is_free:
        start_with_cleanup(storage_path=storage_path, private_mode=False, http_port=http_port)
    else:
        sys.stderr.write(
            f"[pywebview] Warning: port {http_port} is already in use — falling back to a "
            "random port. localStorage will not persist across restarts this session (WK-101).\n"
        )
        sys.stderr.flush()
        start_with_cleanup(storage_path=storage_path, private_mode=False)


if __name__ == "__main__":
    main()
