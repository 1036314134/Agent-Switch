# Windows 桌面版

Agent Switch 使用 pywebview 的 Windows 原生窗口和 WebView2 渲染中文界面，pystray 提供系统托盘。已有账号切换、签到和用量服务在同一进程内运行。使用 `"Agent Switch.exe" --tray` 可以直接启动到系统托盘。托盘不可用时会显示主窗口。正常启动不调用系统浏览器，官方账号授权仍遵循客户端自身的登录流程。

## 启动与退出

- 便携版：解压整个目录，运行 `Agent Switch.exe`，保留旁边的 `_internal` 目录，以及首次连接 Chrome 所需的 `browser-extension\agentrouter` 目录。无需额外安装 Python。
- 源码版：使用项目 `.venv` 安装 `requirements-desktop.txt`，再执行 `.\.venv\Scripts\python.exe -m agent_switch`。
- 关闭窗口后隐藏至托盘，代理和已开启的自动签到、宽带重拨继续运行。从托盘菜单退出程序会停止这些服务。托盘创建失败时，关闭窗口会退出程序。
- `--headless` / `--no-browser` 供本地服务调试，不创建窗口。源码模式可在终端用 `Ctrl+C` 退出。

第三方客户端指向本地代理期间，需保持本程序运行。退出前请先停用这些会话或切换其他路由。应用数据位于 `%LOCALAPPDATA%\AgentSwitch` 或 `--data-dir` 指定的位置，不存储在便携程序目录中。复制程序目录不会带走登录态。

运行环境是 Windows 10 / 11 x64、.NET Framework 4.6.2 或更新版本和 WebView2 Runtime。安装普通 Edge 浏览器不能替代对 WebView2 Runtime 的检查。Microsoft 提供共享的 Evergreen Runtime 与随应用分发的 Fixed Version；本项目使用系统 Evergreen Runtime，不捆绑大型浏览器运行库，也不自动安装或修改系统设置。[Microsoft 运行库分发说明](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/distribution)、[pywebview Windows 引擎要求](https://pywebview.flowrl.com/guide/web_engine.html)。

## 构建

使用 Windows x64 Python 3.13，在项目目录执行：

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt
powershell -NoProfile -File scripts\build-desktop.ps1 -BundleName "Agent Switch 4.3.5"
# 同时生成可分发的 ZIP
powershell -NoProfile -File scripts\build-desktop.ps1 -BundleName "Agent Switch 4.3.5" -Zip
```

依赖版本从本项目虚拟环境的实际安装结果固定，主依赖为 pywebview 6.2.1、pythonnet 3.2.1、pystray 0.19.5、Pillow 13.0.0、PyInstaller 6.22.3，并包含用于保留 DeepSeek Harness 配置注释的 ruamel.yaml 0.19.1 和供 Windows 使用 IANA 时区的 tzdata 2026.6。构建脚本仅使用 `.venv`，不安装全局包。`AgentSwitch.spec` 生成无控制台窗口的目录版，按上例构建后程序位于 `dist\Agent Switch 4.3.5\Agent Switch.exe`。ZIP 文件名包含构建时间。已有同名输出会保留为 `Agent Switch 4.3.5.previous-时间`，依赖分析报告和中间文件保留在 `.scratch\desktop-build`。

PyInstaller 按 `AgentSwitch.spec` 的清单收集 Python 解释器、界面与浏览器连接页、客户端图标和本地主题资源，不扫描仓库中的运行数据。主题和筛选样式位于 `web/appearance.css` 与 `web/filters.css`，总览插画位于 `web/scenery.svg` 与 `web/courier.svg`。三套界面均可离线加载，在「设置与恢复」里切换主题和选择显示的客户端。

构建脚本将整个 `browser-extension/agentrouter` 复制到便携包根目录的同名位置，供 Chrome 加载连接组件。构建发布步骤拒绝含 `state.json`、`auth.json`、DPAPI 文件或用量数据库的产物。依赖随附的许可文本收集在 `_internal/third_party_licenses` 中。项目图标由 `scripts/make-icon.py` 按双箭头几何生成。[PyInstaller spec 文件说明](https://pyinstaller.org/en/stable/spec-files.html)。

pywebview 6.2.1 自带 `hook-webview.py`，收集 `webview/lib` 中的 WebView2 托管程序集、架构对应的加载器，以及 `webview/js`。PyInstaller 的 `clr` / `clr_loader` hooks 收集 Python.NET 运行程序集和 CLR 加载器。spec 显式标记 Windows 后端的动态导入，排除 Qt、GTK、CEF、macOS 等未使用后端，不使用 `collect_all` 收集整套开发环境。[pywebview 自带 hook](https://github.com/r0x0r/pywebview/blob/6.2.1/webview/__pyinstaller/hook-webview.py)、[Python.NET hook](https://github.com/pyinstaller/pyinstaller-hooks-contrib/blob/master/_pyinstaller_hooks_contrib/stdhooks/hook-clr.py)、[CLR loader hook](https://github.com/pyinstaller/pyinstaller-hooks-contrib/blob/master/_pyinstaller_hooks_contrib/stdhooks/hook-clr_loader.py)、[pywebview 冻结说明](https://pywebview.flowrl.com/guide/freezing.html)。

## 窗口、托盘和边界

pywebview 的 `start()` 必须在主线程。Windows 上 pystray 的 `Icon.run()` 可以在另一个线程运行；`Icon.stop()` 用于结束托盘循环。窗口 `closing` 事件返回 `False` 可以取消关闭，因此只有托盘已就绪时才将关闭操作转为隐藏。完整退出需要一并结束窗口、托盘、HTTP 服务、签到调度和单实例锁；GUI 线程不能等待自身退出。[pywebview API](https://pywebview.flowrl.com/api/)、[pystray 用法](https://pystray.readthedocs.io/en/latest/usage.html)。

桌面界面继续使用仅监听回环地址的管理服务与会话令牌校验。嵌入网页并不替代后端对身份、来源和 Host 的检查。导航只允许本应用的本机地址，阻止第三方页面获得本地窗口和桥接能力；新窗口、下载和开发工具按用途单独约束。[pywebview 安全说明](https://pywebview.flowrl.com/guide/security.html)。

原生桥通过 `window.expose()` 提供桌面状态、文件选择、CSV 导出、打开数据目录和打开签到站点。每次调用都检查当前窗口来源。`open_checkin_site` 仅接受已保存的站点 ID，由后端校验 HTTPS 地址后交给系统浏览器。账号凭据只在后端读取。

AgentRouter 的「账号密码」使用官网邮箱或用户名和密码。保存后，手动签到和定时签到都通过独立的临时 Chrome 会话登录官网，无需浏览器扩展。首次核对账号后自动绑定用户 ID。查询余额只复用已保存的查询会话，失效时可显示最近一次余额和读取时间。若需验证码或二次验证，请在官网核对签到状态。

使用「第三方官网登录」时，在 GitHub 或 Linux DO 卡片上选择「单独登录」，也可通过「连接已有 Chrome」导入授权会话。后者需要安装随附的扩展，步骤见[连接组件说明](../browser-extension/agentrouter/README.md)。每日签到先请求 AgentRouter 官网退出，再通过所选提供商重新完成 OAuth 登录。会话失效或需要额外验证时，请重新连接或单独登录。

两种登录方式都要核对官网签到结果，以及余额与累计使用量之和相对此前基线的变化。没有基线时显示「到账未确认」。已绑定同一官网账号的卡片共用当日签到结果。

管理页面保留 `script-src 'self'`，不添加 `unsafe-eval`。pywebview 6.2.1 的桥代码经 `run_js` 注入，Windows 后端最终调用 WebView2 `ExecuteScriptAsync`；`evaluate_js` 也使用这条原生执行路径。[pywebview 注入逻辑](https://github.com/r0x0r/pywebview/blob/6.2.1/webview/util.py)、[求值实现](https://github.com/r0x0r/pywebview/blob/6.2.1/webview/window.py)、[Microsoft 脚本执行说明](https://learn.microsoft.com/en-us/microsoft-edge/webview2/howto/js)。本机隔离验证中，网页自身调用 `eval` 和 `new Function` 均被 CSP 拒绝，而原生注入中的同类操作、`evaluate_js` 以及 `window.expose` 的往返调用成功。这是当前 pywebview / WebView2 组合的实测结果，升级运行库后应继续验证，不能推广为所有浏览器环境下的行为。

升级 pywebview 时应重新检查以下行为：

- `gui='edgechromium'` 在 6.2.1 中仍可能因运行库探测失败而进入旧引擎分支，需验证最终 renderer，不能依靠参数名称推定成功。
- `OPEN_EXTERNAL_LINKS_IN_BROWSER=False` 会将新窗口链接加载到当前窗口；还需要 WebView2 `NavigationStarting` 对 scheme、host、port 进行校验。`before_load` 不是可取消的导航事件。
- `ALLOW_DOWNLOADS=False` 会取消普通下载。CSV 导出应使用应用受限的保存入口，不能通过放开任意外站导航解决。

这些行为来自 [Windows 窗口源码](https://github.com/r0x0r/pywebview/blob/6.2.1/webview/platforms/winforms.py) 与 [EdgeChromium 源码](https://github.com/r0x0r/pywebview/blob/6.2.1/webview/platforms/edgechromium.py)。

## 本机验证

Windows 源码版及冻结 EXE 均已实际显示原生窗口并完成桌面桥连接。源码版关闭窗口后隐藏，后台服务继续响应，重复启动重新显示同一窗口。冻结 EXE 已通过原生另存为对话框导出 CSV；隔离测试文件含 UTF-8 BOM 和 25 列表头，空记录筛选对应零行数据。源码版另存为按 Esc 取消后恢复可操作状态。文件对话框和退出确认在 WinForms UI 线程执行，避免从桥接工作线程启动对话框而挂起。112 项测试通过，其中 27 项覆盖桌面行为。验证未切换真实账号、执行实际签到或请求付费模型。

## cc-switch 参考

本次核对的 cc-switch 主分支采用 Tauri 2、Rust 和 React/TypeScript。它配置原生可调整窗口，先隐藏，在 Windows 首页加载完成后显示；主窗口默认尺寸为 1000 × 650，最小 900 × 600。关闭事件读取 `minimize_to_tray_on_close` 设置，决定隐藏到托盘或退出；托盘提供打开主窗口及独立退出菜单，退出经应用清理流程处理。[Tauri 窗口配置](https://github.com/farion1231/cc-switch/blob/main/src-tauri/tauri.conf.json)、[窗口与关闭事件](https://github.com/farion1231/cc-switch/blob/main/src-tauri/src/lib.rs)、[托盘菜单](https://github.com/farion1231/cc-switch/blob/main/src-tauri/src/tray.rs)。

Agent Switch 沿用现有 Python 服务，通过原生窗口和托盘提供相同类型的桌面入口，无需迁移账号与签到逻辑到 Rust。上述链接中未固定版本的主分支内容可能继续变化；本项目依赖版本以 `requirements-desktop.txt` 为准。
