"""Launch the desktop app; --headless is available for local backend development."""
import argparse
import os
from pathlib import Path
import sys
import threading

from .server import Application, make_server
from .storage import Store
from .instance import InstanceGuard


def main(argv=None):
    parser = argparse.ArgumentParser(description='Agent Switch desktop')
    parser.add_argument('--port', type=int, default=19876)
    parser.add_argument('--data-dir', type=Path, default=Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'AgentSwitch')
    parser.add_argument('--codex-home', type=Path, help='Override the Codex directory (useful for isolated verification)')
    parser.add_argument('--codex-cli-home', type=Path, help='Override the isolated Codex CLI directory')
    parser.add_argument('--headless', '--no-browser', action='store_true', dest='headless', help='Run backend only (development)')
    parser.add_argument('--tray', action='store_true', help='Start the desktop app in the system tray')
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error('port must be between 1024 and 65535')
    from .desktop import DesktopHost, focus_existing, show_error
    def report(message):
        if args.headless:
            print(message, file=sys.stderr)
        else:
            show_error(message)
    try:
        store = Store(args.data_dir)
        guard = InstanceGuard(store.root)
    except (OSError, ValueError):
        report('无法打开应用数据目录。请检查目录是否可写，或使用 --data-dir 指定可写目录。')
        return 1
    try:
        guard.acquire()
    except ValueError:
        if not args.headless and (args.tray or focus_existing(store)):
            return 0
        report('Agent Switch 已在运行。请从系统托盘打开；如仍在启动，请稍后重试。')
        return 1
    except OSError:
        try:
            guard.close()
        except OSError:
            pass
        report('无法取得应用实例锁。请检查数据目录权限后重试。')
        return 1
    app = server = server_thread = None
    try:
        origin = f'http://127.0.0.1:{args.port}'
        app = Application(store, origin, codex_home=args.codex_home, codex_cli_home=args.codex_cli_home)
        try:
            server = make_server(app, args.port)
        except OSError:
            report('本地端口已被占用。请退出旧的 Agent Switch 或使用 --port 指定其他端口。')
            return 1
        app.start_scheduler()
        if args.headless:
            print('Headless development server: ' + origin + '/#token=' + app.token, flush=True)
            server.serve_forever()
        else:
            app.antigravity.cli.ensure_shim()
            server_thread = threading.Thread(target=server.serve_forever, name='agent-switch-service', daemon=True)
            server_thread.start()
            DesktopHost(app).run(start_in_tray=args.tray)
        return 0
    except KeyboardInterrupt:
        return 0
    except ImportError:
        report('缺少桌面依赖。请运行已打包的 Agent Switch.exe，或按 README 在项目 .venv 中安装 requirements-desktop.txt。')
        return 1
    except Exception as exc:
        report('桌面应用启动失败（' + type(exc).__name__ + '）。请检查 Microsoft Edge WebView2 Runtime、数据目录权限及端口占用。')
        return 1
    finally:
        cleanup_failed = False
        try:
            if app:
                try:
                    app.close()
                except Exception:
                    cleanup_failed = True
            if server:
                try:
                    if server_thread and server_thread.is_alive():
                        try:
                            server.shutdown()
                        finally:
                            server_thread.join(timeout=5)
                finally:
                    server.server_close()
        except Exception:
            cleanup_failed = True
        finally:
            try:
                guard.close()
            except Exception:
                cleanup_failed = True
        if cleanup_failed:
            report('本地服务清理未全部完成。请关闭残留的 Agent Switch 进程后重试。')
            return 1


if __name__ == '__main__':
    raise SystemExit(main())
