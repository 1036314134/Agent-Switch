"""Windows desktop host: native WebView2 window, tray and bounded file dialogs."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import re
import threading
import urllib.request
from urllib.parse import urlsplit

from . import __version__, chatflows
from .network import NoRedirect, validate_url
from .storage import atomic_write, find_item


PAGES = frozenset(('overview', 'codex', 'codex-cli', 'antigravity', 'antigravity-cli', 'claude', 'dsh',
                   'subagents', 'checkin', 'checkin-auto', 'usage', 'model-checks', 'settings'))


def webview2_available():
    """Read prerequisites before pywebview can select its legacy IE fallback."""
    if os.name != 'nt':
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full') as key:
            if int(winreg.QueryValueEx(key, 'Release')[0]) < 394802:
                return False
    except (OSError, ValueError, TypeError):
        return False
    runtime = r'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
    for hive, prefix in ((winreg.HKEY_CURRENT_USER, 'SOFTWARE\\'),
                         (winreg.HKEY_LOCAL_MACHINE, 'SOFTWARE\\WOW6432Node\\'),
                         (winreg.HKEY_LOCAL_MACHINE, 'SOFTWARE\\')):
        try:
            with winreg.OpenKey(hive, prefix + runtime) as key:
                version = tuple(int(part) for part in str(winreg.QueryValueEx(key, 'pv')[0]).split('.'))
                if version >= (86, 0, 622, 0):
                    return True
        except (OSError, ValueError, TypeError):
            continue
    return False


def local_document(url, origin):
    """Only the app document may host the native bridge, including across redirects."""
    if not isinstance(url, str):
        return False
    try:
        value = urlsplit(url)
        allowed = urlsplit(origin)
        return (value.scheme == allowed.scheme == 'http' and value.netloc == allowed.netloc
                and value.path in ('', '/', '/index.html') and not value.query
                and not value.username and not value.password)
    except ValueError:
        return False


def show_error(message):
    if os.name == 'nt':
        ctypes.windll.user32.MessageBoxW(None, str(message), 'Agent Switch', 0x10)
    else:
        print(message)


def focus_existing(store):
    """Wake this user's existing desktop process without putting its token in argv."""
    try:
        session = store.get_secret('desktop-session') or {}
        origin = session.get('origin', '')
        if not re.fullmatch(r'http://127\.0\.0\.1:[0-9]{4,5}', origin):
            return False
        request = urllib.request.Request(origin + '/api/desktop/show', data=b'{}', method='POST',
                                         headers={'Content-Type': 'application/json',
                                                  'X-Agent-Switch-Token': session['token']})
        with urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({})).open(request, timeout=3) as response:
            return response.status == 200
    except (OSError, ValueError, KeyError):
        return False


class DesktopBridge:
    """Only these four methods are exposed to the embedded document."""
    def __init__(self, host):
        self._host = host
        self._dialog_lock = threading.Lock()

    def _require_local(self):
        window = self._host.window
        if window is None or not local_document(window.get_current_url(), self._host.app.origin):
            raise ValueError('此操作仅允许由 Agent Switch 本地窗口发起。')

    def desktop_info(self):
        self._require_local()
        return {'desktop': True, 'version': __version__, 'close_to_tray': self._host.tray_ready.is_set()}

    def choose_path(self, kind):
        self._require_local()
        choices = {
            'codex_log': ('OPEN', ('Codex 日志 (*.jsonl;*.jsonl.zst)',)),
            'antigravity_log': ('FOLDER', ()),
            'subagent_workspace': ('FOLDER', ()),
            'anyrouter_script': ('OPEN', ('AnyRouter 脚本 (*.cjs)',)),
            'antigravity_executable': ('OPEN', ('Antigravity 程序 (*.exe)',)),
        }
        if kind not in choices:
            raise ValueError('不支持此文件选择类型。')
        if not self._dialog_lock.acquire(blocking=False):
            return None
        try:
            dialog_type, filters = choices[kind]
            result = self._host.file_dialog(
                getattr(self._host.webview.FileDialog, dialog_type), allow_multiple=False,
                directory=str(Path.home()), file_types=filters)
            return str(result[0]) if result else None
        finally:
            self._dialog_lock.release()

    def export_csv(self, csv_text, suggested_name):
        self._require_local()
        if not isinstance(csv_text, str) or len(csv_text.encode('utf-8')) > 10 * 1024 * 1024:
            raise ValueError('导出内容超过 10 MiB，请缩小筛选范围。')
        if not isinstance(suggested_name, str) or not re.fullmatch(r'[A-Za-z0-9_. -]{1,120}\.csv', suggested_name):
            suggested_name = 'agent-switch-usage.csv'
        if not self._dialog_lock.acquire(blocking=False):
            return False
        try:
            result = self._host.file_dialog(self._host.webview.FileDialog.SAVE,
                         directory=str(Path.home()),
                         save_filename=suggested_name, file_types=('CSV 文件 (*.csv)',))
            if not result:
                return False
            selected = result if isinstance(result, str) else result[0]
            path = Path(selected)
            if path.suffix.lower() != '.csv':
                raise ValueError('请使用 .csv 扩展名保存。')
            text = csv_text if csv_text.startswith('\ufeff') else '\ufeff' + csv_text
            atomic_write(path, text.encode('utf-8'))
            return True
        finally:
            self._dialog_lock.release()

    def open_data_folder(self):
        self._require_local()
        if os.name != 'nt':
            raise ValueError('此桌面版本支持 Windows。')
        os.startfile(str(self._host.app.store.root))
        return True

    def open_checkin_site(self, site_id):
        self._require_local()
        site = find_item(self._host.app.store, 'sites', site_id)
        url = validate_url(site['base_url'])
        if site['adapter'] == 'wududu' or (site['adapter'] == 'anyrouter' and url == 'https://anyrouter.top'):
            url += '/profile'
        elif site['adapter'] in chatflows.FORMATS:
            url += chatflows.settings(site)['page_path']
        elif url == 'https://agentrouter.org':
            url += '/login'
        os.startfile(url)
        return True


class DesktopHost:
    def __init__(self, app, *, webview_module=None, tray_module=None):
        self.app = app
        self.webview = webview_module
        self.tray_module = tray_module
        self.window = None
        self.tray = None
        self.tray_ready = threading.Event()
        self.exiting = False
        self._notified = False
        self._native_hooks = []
        self._hook_error = False
        self._tray_thread = None
        self.icon_path = Path(__file__).parent.parent / 'assets' / 'app.ico'
        self.bridge = DesktopBridge(self)

    def file_dialog(self, *args, **kwargs):
        """WinForms dialogs must run on its STA UI thread, not a JS bridge worker."""
        return self._on_ui(lambda: self.window.create_file_dialog(*args, **kwargs))

    def _on_ui(self, callback):
        native = getattr(self.window, 'native', None)
        if native is None or not native.InvokeRequired:
            return callback()
        from System import Action
        result, errors = [], []
        def show_dialog():
            try:
                result.append(callback())
            except Exception as exc:
                errors.append(exc)
        native.Invoke(Action(show_dialog))
        if errors:
            raise errors[0]
        return result[0] if result else None

    def notify(self, title, message):
        if not self.exiting and self.tray_ready.is_set() and self.tray:
            try:
                self.tray.notify(str(message), str(title))
            except Exception:
                pass

    def show(self, page=None):
        if page is not None and page not in PAGES:
            raise ValueError('未知页面。')
        if self.window is None or self.exiting:
            return
        self.window.show()
        self.window.restore()
        if page:
            self.window.evaluate_js('window.AgentSwitchDesktop && window.AgentSwitchDesktop.navigate(' + json.dumps(page) + ')')

    def on_closing(self):
        if not self.exiting and self.tray_ready.is_set():
            self.window.hide()
            if not self._notified and self.tray:
                self._notified = True
                try:
                    self.tray.notify('应用已留在系统托盘，代理和签到继续运行。右键托盘图标可退出。', 'Agent Switch')
                except Exception:
                    pass
            return False
        return True

    def request_exit(self, force=False):
        if self.exiting:
            return
        if not force:
            self.show()
            if not self._on_ui(lambda: self.window.create_confirmation_dialog('退出 Agent Switch', '退出将停止本地 API 代理、自动签到和宽带重拨。确定退出吗？')):
                return
        self.exiting = True
        self.window.destroy()

    def _navigation_starting(self, sender, args):
        if not local_document(str(args.Uri), self.app.origin):
            args.Cancel = True

    def _before_show(self):
        try:
            native = self.window.native
            native.webview.NavigationStarting += self._navigation_starting
            self._native_hooks.append(self._navigation_starting)
        except Exception:
            self._hook_error = True
            return
        try:
            if self.icon_path.exists():
                from System.Drawing import Icon
                native.Icon = Icon(str(self.icon_path))
        except Exception:
            pass

    def _initialized(self, renderer):
        if renderer != 'edgechromium':
            self._hook_error = True
            return False

    def _on_loaded(self):
        if self._hook_error or not local_document(self.window.get_current_url(), self.app.origin):
            self.request_exit(force=True)
            return
        if not self.tray_ready.is_set():
            self.window.evaluate_js("document.documentElement.dataset.trayUnavailable = 'true'")

    def _start_tray(self):
        from PIL import Image
        tray_module = self.tray_module
        menu = tray_module.Menu(
            tray_module.MenuItem('打开 Agent Switch', lambda icon, item: self.show(), default=True),
            tray_module.Menu.SEPARATOR,
            tray_module.MenuItem('Codex 账号', lambda icon, item: self.show('codex')),
            tray_module.MenuItem('Antigravity 账号', lambda icon, item: self.show('antigravity')),
            tray_module.MenuItem('Subagent 调度', lambda icon, item: self.show('subagents')),
            tray_module.MenuItem('公益签到', lambda icon, item: self.show('checkin')),
            tray_module.MenuItem('调用明细', lambda icon, item: self.show('usage')),
            tray_module.MenuItem('模型检测', lambda icon, item: self.show('model-checks')),
            tray_module.Menu.SEPARATOR,
            tray_module.MenuItem('退出', lambda icon, item: self.request_exit()),
        )
        self.tray = tray_module.Icon('AgentSwitch', Image.open(self.icon_path), 'Agent Switch · 本地代理运行中', menu)
        def ready(icon):
            icon.visible = True
            self.tray_ready.set()
        def loop():
            try:
                self.tray.run(setup=ready)
            except Exception:
                pass
            finally:
                self.tray_ready.clear()
        self._tray_thread = threading.Thread(target=loop, name='agent-switch-tray', daemon=True)
        self._tray_thread.start()
        self.tray_ready.wait(3)

    def run(self, *, start_in_tray=False):
        if os.name != 'nt':
            raise ValueError('桌面发行版目前支持 Windows。')
        if not webview2_available():
            raise ValueError('需要 Microsoft Edge WebView2 Runtime 和 .NET Framework 4.6.2 或更高版本。')
        if self.webview is None:
            import webview
            self.webview = webview
        if self.tray_module is None:
            try:
                import pystray
                self.tray_module = pystray
            except ImportError:
                pass
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('AgentSwitch.Desktop')
        self.webview.settings['OPEN_EXTERNAL_LINKS_IN_BROWSER'] = False
        self.webview.settings['ALLOW_DOWNLOADS'] = False
        self.webview.settings['OPEN_DEVTOOLS_IN_DEBUG'] = False
        self.window = self.webview.create_window(
            'Agent Switch', self.app.origin + '/#token=' + self.app.token,
            width=1180, height=780, min_size=(960, 640), text_select=True,
            background_color='#f5f6fa', confirm_close=False, hidden=start_in_tray)
        self.window.expose(self.bridge.desktop_info, self.bridge.choose_path,
                           self.bridge.export_csv, self.bridge.open_data_folder, self.bridge.open_checkin_site)
        self.window.events.initialized += self._initialized
        self.window.events.closing += self.on_closing
        self.window.events.before_show += self._before_show
        self.window.events.loaded += self._on_loaded
        self.app.desktop_show = self.show
        self.app.desktop_notify = self.notify
        try:
            try:
                self._start_tray()
            except Exception:
                self.tray_ready.clear()
            if start_in_tray and not self.tray_ready.is_set():
                self.window.hidden = False
            self.app.store.put_secret('desktop-session', {'origin': self.app.origin, 'token': self.app.token})
            self.webview.start(gui='edgechromium', debug=False, private_mode=True,
                               storage_path=str(self.app.store.root / 'webview'))
            if self._hook_error:
                raise ValueError('WebView2 窗口初始化失败，已停止启动。')
        finally:
            self.exiting = True
            self.app.desktop_show = None
            self.app.desktop_notify = None
            if self.tray:
                try:
                    self.tray.stop()
                except Exception:
                    pass
            self.tray_ready.clear()
            self.app.store.put_secret('desktop-session', {'inactive': True})
