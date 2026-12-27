// mac-shell.swift — CYC Core macOS 原生窗口外壳（WKWebView）
//
// 来源审计：只用 Apple 系统框架 Cocoa + WebKit，零第三方依赖。
// 本机 Linux 无法编译 macOS 二进制，故源码随 CYC-Qt.app 发布，
// 启动器首次运行时用系统 xcrun swiftc 在用户 Mac 上编译并缓存到
// ~/Library/Application Support/CYC-Qt/（避开 AppTranslocation 只读挂载），
// 源码哈希变化自动重编。缺 Apple 命令行工具时启动器弹窗引导安装，
// 不偷偷打开浏览器冒充原生窗口。
//
// 行为（Bitcoin Core 模式）：
// - 双击 app 直接出原生窗口，无浏览器、无地址栏；节点内部通道地址
//   只在本文件内部使用，绝不显示在界面/标题/弹窗文案里。
// - 标题栏左侧蓝色 CY 图标 + 标题，跟随页面 document.title
//   （ui.html 设置为 "CYC Core - <钱包名>"）。
// - 健康旧节点已在运行则复用开窗；否则外壳亲自拉起节点子进程。
// - 关窗 / Cmd+Q = 先请节点优雅停止（停挖矿子进程、保存数据），
//   超时才 SIGTERM/SIGKILL 兜底，不留孤儿进程。
// - JS alert/confirm/prompt 走原生面板；备份下载走原生保存对话框；
//   新窗口链接在同窗打开（外部链接才交系统浏览器）。

import Cocoa
import Darwin
import Foundation
import WebKit

// 节点内部通道（与 cycd.py 默认 rpcport 一致）。仅内部使用，不外显。
private let internalBase = "http://127.0.0.1:28332"
private let internalHost = "127.0.0.1"
private let internalPort = 28332

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate,
                         WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    private let appDir: String
    private let iconPath: String

    private var window: NSWindow!
    private var webView: WKWebView!
    private var titleLabel: NSTextField!
    private var titleObservation: NSKeyValueObservation?

    private var nodeProcess: Process?
    private var nodeLogHandle: FileHandle?
    private var ownsNode = false
    private var uiLoaded = false
    private var startupFinished = false
    private var reloadAttempted = false

    private var shutdownInProgress = false
    private var shutdownCompleted = false
    private var allowTerminateNow = false
    private var shutdownCompletions: [() -> Void] = []

    private var downloads: [ObjectIdentifier: WKDownload] = [:]
    private var downloadTargets: [ObjectIdentifier: (temp: URL, final: URL)] = [:]
    private var lockFD: Int32 = -1
    private var lockFailed = false

    init(appDir: String, iconPath: String) {
        self.appDir = appDir
        self.iconPath = iconPath
        super.init()
    }

    // MARK: - 路径

    private var cacheDir: String {
        let base = FileManager.default.urls(for: .applicationSupportDirectory,
                                            in: .userDomainMask).first
        let root = base?.path ?? NSHomeDirectory() + "/Library/Application Support"
        return root + "/CYC-Qt"
    }

    // MARK: - 启动

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        if let icon = NSImage(contentsOfFile: iconPath) {
            NSApp.applicationIconImage = icon
        }
        if !acquireSingleInstanceLock() {
            allowTerminateNow = true
            if lockFailed {
                showAlert(title: "CYC Core 无法启动",
                          message: "无法创建单实例锁。请检查 ~/Library/Application Support/CYC-Qt 权限后重试。钱包和链数据不会丢。")
            } else {
                showAlert(title: "CYC Core 已在运行",
                          message: "CYC Core 窗口已经打开。请切换到已有窗口，不要重复打开。")
            }
            NSApp.terminate(nil)
            return
        }
        buildMenu()
        buildWindow()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        loadLoadingPage()
        probeHealth { [weak self] healthy, _ in
            guard let self = self else { return }
            if healthy {
                // 健康旧节点：复用开窗（关窗时同样请它停止，见 beginShutdown）。
                self.ownsNode = false
                self.startupFinished = true
                self.loadUI()
            } else {
                self.spawnNodeAndWait()
            }
        }
    }

    private func ensurePrivateCacheDir() {
        try? FileManager.default.createDirectory(
            atPath: cacheDir, withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700])
        try? FileManager.default.setAttributes(
            [.posixPermissions: 0o700], ofItemAtPath: cacheDir)
    }

    private var uiToken: String? {
        let path = NSHomeDirectory()
            + "/Library/Application Support/CYC/.ui-token"
        guard let raw = try? String(contentsOfFile: path, encoding: .utf8)
        else { return nil }
        let token = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        return token.isEmpty ? nil : token
    }

    private func acquireSingleInstanceLock() -> Bool {
        ensurePrivateCacheDir()
        let lockPath = cacheDir + "/shell.lock"
        lockFD = open(lockPath, O_RDWR | O_CREAT | O_NOFOLLOW, 0o600)
        if lockFD < 0 { lockFailed = true; return false }
        // flock 随进程退出自动释放，不留陈旧锁。
        return flock(lockFD, LOCK_EX | LOCK_NB) == 0
    }

    private func buildMenu() {
        let mainMenu = NSMenu()

        let appItem = NSMenuItem()
        let appMenu = NSMenu(title: "CYC Core")
        appMenu.addItem(withTitle: "About CYC Core",
                        action: #selector(showAbout(_:)), keyEquivalent: "")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "Quit CYC Core",
                        action: #selector(NSApplication.terminate(_:)),
                        keyEquivalent: "q")
        appItem.submenu = appMenu
        mainMenu.addItem(appItem)

        // Edit 菜单保证输入框/私钥面板里 Cmd+C/V/X/A、撤销可用。
        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")),
                         keyEquivalent: "z")
        editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")),
                         keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "Cut", action: Selector(("cut:")),
                         keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: Selector(("copy:")),
                         keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: Selector(("paste:")),
                         keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All",
                         action: Selector(("selectAll:")), keyEquivalent: "a")
        editItem.submenu = editMenu
        mainMenu.addItem(editItem)

        let windowItem = NSMenuItem()
        let windowMenu = NSMenu(title: "Window")
        windowMenu.addItem(withTitle: "Minimize",
                           action: #selector(NSWindow.performMiniaturize(_:)),
                           keyEquivalent: "m")
        windowMenu.addItem(withTitle: "Zoom",
                           action: #selector(NSWindow.performZoom(_:)),
                           keyEquivalent: "")
        windowMenu.addItem(NSMenuItem.separator())
        windowMenu.addItem(withTitle: "Close",
                           action: #selector(NSWindow.performClose(_:)),
                           keyEquivalent: "w")
        windowItem.submenu = windowMenu
        mainMenu.addItem(windowItem)

        NSApp.mainMenu = mainMenu
        NSApp.windowsMenu = windowMenu
    }

    @objc private func showAbout(_ sender: Any?) {
        var options: [NSApplication.AboutPanelOptionKey: Any] = [
            .applicationName: "CYC Core",
            .applicationVersion: "1.0.27",
            .version: "",
        ]
        if let icon = NSImage(contentsOfFile: iconPath) {
            options[.applicationIcon] = icon
        }
        NSApp.orderFrontStandardAboutPanel(options: options)
    }

    private func buildWindow() {
        let rect = NSRect(x: 0, y: 0, width: 1024, height: 720)
        window = NSWindow(contentRect: rect,
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "CYC Core - Wallet"
        window.titleVisibility = .hidden // 可见标题由左侧图标+标签承担
        window.minSize = NSSize(width: 860, height: 560)
        _ = window.setFrameAutosaveName("CYCQtMainWindow")
        window.center()
        window.delegate = self
        window.isReleasedWhenClosed = false

        // 标题栏左侧：蓝色 CY 图标 + 标题（跟随 document.title）。
        let iconView = NSImageView()
        if let icon = NSImage(contentsOfFile: iconPath) {
            icon.size = NSSize(width: 18, height: 18)
            iconView.image = icon
        }
        iconView.imageScaling = .scaleProportionallyUpOrDown
        iconView.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            iconView.widthAnchor.constraint(equalToConstant: 18),
            iconView.heightAnchor.constraint(equalToConstant: 18),
        ])
        titleLabel = NSTextField(labelWithString: "CYC Core - Wallet")
        titleLabel.font = NSFont.systemFont(ofSize: 13, weight: .semibold)
        titleLabel.lineBreakMode = .byTruncatingTail
        titleLabel.maximumNumberOfLines = 1
        let stack = NSStackView(views: [iconView, titleLabel])
        stack.orientation = .horizontal
        stack.alignment = .centerY
        stack.spacing = 6
        stack.translatesAutoresizingMaskIntoConstraints = false
        let accessoryView = NSView(frame: NSRect(x: 0, y: 0, width: 340, height: 28))
        accessoryView.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: accessoryView.leadingAnchor,
                                           constant: 2),
            stack.centerYAnchor.constraint(equalTo: accessoryView.centerYAnchor),
            stack.trailingAnchor.constraint(
                lessThanOrEqualTo: accessoryView.trailingAnchor),
        ])
        let accessory = NSTitlebarAccessoryViewController()
        accessory.layoutAttribute = .leading
        accessory.view = accessoryView
        window.addTitlebarAccessoryViewController(accessory)

        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        webView = WKWebView(frame: rect, configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsBackForwardNavigationGestures = false
        webView.autoresizingMask = [.width, .height]
        window.contentView = webView

        titleObservation = webView.observe(\.title, options: [.new]) {
            [weak self] _, change in
            if let newTitle = change.newValue, let title = newTitle,
               !title.isEmpty {
                self?.setWindowTitle(title)
            }
        }
    }

    private func setWindowTitle(_ title: String) {
        window.title = title
        titleLabel.stringValue = title
    }

    private func loadLoadingPage() {
        var img = ""
        if let data = try? Data(contentsOf: URL(fileURLWithPath: iconPath)) {
            img = "<img width=\"72\" height=\"72\" src=\"data:image/png;base64,"
                + data.base64EncodedString() + "\">"
        }
        let html = "<html><head><meta charset=\"utf-8\"></head>"
            + "<body style=\"margin:0;height:100vh;display:flex;flex-direction:column;"
            + "align-items:center;justify-content:center;gap:14px;background:#f0f0f0;"
            + "font-family:-apple-system,sans-serif;color:#333\">"
            + img + "<div>Starting CYC Core…</div></body></html>"
        webView.loadHTMLString(html, baseURL: nil)
    }

    private func loadUI() {
        uiLoaded = true
        guard let url = URL(string: internalBase + "/") else { return }
        var request = URLRequest(url: url)
        // 防 WebView 缓存旧版 ui.html（升级后界面不更新）。
        request.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        // UI 令牌经 cookie 注入（JS 读不到 HttpOnly 语义由节点校验；
        // 敏感 /api 与备份下载自动带上，回环来源本身不再当身份）。
        if let token = uiToken,
           let cookie = HTTPCookie(properties: [
               .domain: internalHost, .path: "/",
               .name: "CYC_UI_TOKEN", .value: token,
               .expires: Date().addingTimeInterval(86400),
           ]) {
            webView.configuration.websiteDataStore.httpCookieStore
                .setCookie(cookie) { [weak self] in
                    self?.webView.load(request)
                }
        } else {
            webView.load(request)
        }
    }

    // MARK: - 节点探活 / 拉起

    /// healthy = 带本机 UI 令牌验明是当前版节点（whoami）；
    /// responded = 有 HTTP 应答。任一本地进程抢占端口冒充界面过不了。
    private func probeHealth(completion: @escaping (Bool, Bool) -> Void) {
        guard let url = URL(string: internalBase + "/api/whoami") else {
            completion(false, false)
            return
        }
        var request = URLRequest(url: url)
        if let token = uiToken {
            request.setValue(token, forHTTPHeaderField: "X-CYC-Token")
        }
        request.timeoutInterval = 2
        request.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        let config = URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary = [:] // 内部通道不走系统代理
        config.timeoutIntervalForRequest = 2
        let session = URLSession(configuration: config)
        session.dataTask(with: request) { data, response, _ in
            let responded = response is HTTPURLResponse
            var healthy = false
            if let http = response as? HTTPURLResponse, http.statusCode == 200,
               let data = data,
               let body = String(data: data, encoding: .utf8) {
                healthy = body.contains("\"1.0.27\"")
            }
            DispatchQueue.main.async { completion(healthy, responded) }
            session.finishTasksAndInvalidate()
        }.resume()
    }

    private func spawnNodeAndWait() {
        let nodeScript = appDir + "/cycd.py"
        guard FileManager.default.fileExists(atPath: nodeScript) else {
            failStartup(message: "CYC Core 节点文件缺失。请把解压出来的文件夹整个删掉，"
                        + "重新解压后再打开 CYC-Qt，不要和旧文件夹合并。"
                        + "钱包和链数据不在这个文件夹里，删掉不会丢币。")
            return
        }
        ensurePrivateCacheDir()
        let logPath = cacheDir + "/node.log"
        let logFD = open(logPath, O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW,
                         0o600)
        nodeLogHandle = logFD >= 0
            ? FileHandle(fileDescriptor: logFD, closeOnDealloc: true) : nil
        if let handle = nodeLogHandle {
            _ = try? handle.seekToEnd()
        }

        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = [nodeScript] // 不带 -open-browser：原生窗口就是界面
        // 环境白名单：PYTHONPATH/PYTHONHOME/DYLD_* 等投毒变量不进节点。
        var env: [String: String] = [:]
        for key in ["PATH", "HOME", "USER", "LOGNAME", "TMPDIR",
                    "LANG", "LC_ALL"] {
            if let value = ProcessInfo.processInfo.environment[key] {
                env[key] = value
            }
        }
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONNOUSERSITE"] = "1"
        process.environment = env
        process.currentDirectoryURL = URL(fileURLWithPath: appDir)
        process.standardInput = FileHandle.nullDevice
        if let handle = nodeLogHandle {
            process.standardOutput = handle
            process.standardError = handle
        }
        process.terminationHandler = { [weak self] proc in
            DispatchQueue.main.async { self?.nodeDidExit(proc) }
        }
        do {
            try process.run()
        } catch {
            failStartup(message: "CYC Core 节点启动失败。请确认已安装 Apple 命令行工具"
                        + "（终端执行 xcode-select --install）后重新打开 CYC-Qt。")
            return
        }
        nodeProcess = process
        ownsNode = true
        pollStartup(deadline: Date().addingTimeInterval(30))
    }

    private func pollStartup(deadline: Date) {
        if shutdownInProgress || allowTerminateNow { return }
        if let process = nodeProcess, !process.isRunning {
            failStartup(message: "CYC Core 节点启动失败（可能被其他程序阻止，"
                        + "或数据目录不可写）。日志在 ~/Library/Application "
                        + "Support/CYC-Qt/node.log。钱包和链数据不会丢。")
            return
        }
        probeHealth { [weak self] healthy, _ in
            guard let self = self else { return }
            if self.shutdownInProgress || self.allowTerminateNow { return }
            if healthy {
                self.startupFinished = true
                self.loadUI()
            } else if Date() >= deadline {
                self.failStartup(message: "CYC Core 节点启动超时。请退出占用程序后"
                                 + "重新打开 CYC-Qt；日志在 ~/Library/Application "
                                 + "Support/CYC-Qt/node.log。钱包和链数据不会丢。")
            } else {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                    self.pollStartup(deadline: deadline)
                }
            }
        }
    }

    private func failStartup(message: String) {
        startupFinished = true
        allowTerminateNow = true
        if let process = nodeProcess, process.isRunning {
            process.terminate() // 启动失败不留半死节点孤儿
        }
        showAlert(title: "CYC Core 无法启动", message: message)
        NSApp.terminate(nil)
    }

    private func nodeDidExit(_ process: Process) {
        if shutdownInProgress || allowTerminateNow { return }
        if !startupFinished { return } // 启动期由 pollStartup 统一报错
        allowTerminateNow = true
        if process.terminationReason == .exit && process.terminationStatus == 0 {
            // 界面里 Exit / 控制台 stop：节点已优雅停止，窗口随之关闭。
            NSApp.terminate(nil)
        } else {
            showAlert(title: "CYC Core 节点已停止",
                      message: "节点意外退出，窗口将关闭。重新打开 CYC-Qt 可继续；"
                        + "日志在 ~/Library/Application Support/CYC-Qt/node.log。"
                        + "钱包和链数据不会丢。")
            NSApp.terminate(nil)
        }
    }

    // MARK: - 关窗 = 停节点退出

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        beginShutdown { NSApp.terminate(nil) }
        return false
    }

    func applicationShouldTerminate(_ sender: NSApplication)
        -> NSApplication.TerminateReply {
        if shutdownCompleted || allowTerminateNow { return .terminateNow }
        beginShutdown { NSApp.reply(toApplicationShouldTerminate: true) }
        return .terminateLater
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication)
        -> Bool {
        return true
    }

    private func beginShutdown(completion: @escaping () -> Void) {
        shutdownCompletions.append(completion)
        if shutdownInProgress { return }
        shutdownInProgress = true
        setWindowTitle("CYC Core - Shutting down…")
        postStop { [weak self] in
            guard let self = self else { return }
            self.waitForNodeStop(deadline: Date().addingTimeInterval(20)) {
                stopped in
                if stopped {
                    self.finishShutdown()
                } else if self.ownsNode, let process = self.nodeProcess,
                          process.isRunning {
                    // 优雅停止超时才强杀：先 SIGTERM，再 SIGKILL。
                    // 矿工子进程的 stdout 管道随节点断开会自动退出，
                    // 且节点 stop 路径本身先停矿工，这里只是兜底。
                    process.terminate()
                    self.waitForNodeStop(
                        deadline: Date().addingTimeInterval(3)) { stopped2 in
                        if !stopped2, process.isRunning {
                            kill(process.processIdentifier, SIGKILL)
                        }
                        self.waitForNodeStop(
                            deadline: Date().addingTimeInterval(2)) { _ in
                            self.finishShutdown()
                        }
                    }
                } else {
                    // 复用的旧节点没停下来：如实告知，不假装已停。
                    self.showAlert(title: "CYC Core 节点仍在运行",
                                   message: "窗口将关闭，但节点没有停下来。"
                                     + "请重新打开 CYC-Qt，在控制台执行 stop 停止它。")
                    self.finishShutdown()
                }
            }
        }
    }

    private func finishShutdown() {
        shutdownCompleted = true
        let completions = shutdownCompletions
        shutdownCompletions = []
        for completion in completions { completion() }
        if completions.isEmpty { NSApp.terminate(nil) }
    }

    private func postStop(completion: @escaping () -> Void) {
        if ownsNode, let process = nodeProcess, !process.isRunning {
            completion()
            return
        }
        guard let url = URL(string: internalBase + "/api/console") else {
            completion()
            return
        }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.timeoutInterval = 3
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if let token = uiToken {
            request.setValue(token, forHTTPHeaderField: "X-CYC-Token")
        }
        request.httpBody = Data("{\"method\":\"stop\",\"params\":[]}".utf8)
        let config = URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary = [:]
        config.timeoutIntervalForRequest = 3
        let session = URLSession(configuration: config)
        session.dataTask(with: request) { _, _, _ in
            DispatchQueue.main.async { completion() }
            session.finishTasksAndInvalidate()
        }.resume()
    }

    private func waitForNodeStop(deadline: Date,
                                 completion: @escaping (Bool) -> Void) {
        if ownsNode {
            let running = nodeProcess?.isRunning ?? false
            if !running {
                completion(true)
            } else if Date() >= deadline {
                completion(false)
            } else {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
                    self.waitForNodeStop(deadline: deadline, completion: completion)
                }
            }
        } else {
            probeHealth { healthy, responded in
                if !healthy && !responded {
                    completion(true)
                } else if Date() >= deadline {
                    completion(false)
                } else {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
                        self.waitForNodeStop(deadline: deadline,
                                             completion: completion)
                    }
                }
            }
        }
    }

    // MARK: - 导航：同窗打开，备份走下载

    private func isInternalURL(_ url: URL) -> Bool {
        return url.scheme == "http" && url.host == internalHost
            && (url.port ?? 80) == internalPort
    }

    func webView(_ webView: WKWebView,
                 decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = navigationAction.request.url else {
            decisionHandler(.cancel)
            return
        }
        if navigationAction.shouldPerformDownload {
            decisionHandler(isInternalURL(url) ? .download : .cancel)
            return
        }
        if isInternalURL(url) || url.scheme == "about" {
            decisionHandler(.allow)
        } else if url.scheme == "http" || url.scheme == "https" {
            // 外部链接不冲掉钱包界面，交系统浏览器。
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
        } else {
            decisionHandler(.cancel)
        }
    }

    func webView(_ webView: WKWebView,
                 decidePolicyFor navigationResponse: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        // /api/backup 返回 Content-Disposition: attachment，必须走下载
        // （其 Content-Type 是 JSON，canShowMIMEType 为 true，光靠它不够）。
        guard let url = navigationResponse.response.url, isInternalURL(url)
        else {
            decisionHandler(.cancel)
            return
        }
        if let http = navigationResponse.response as? HTTPURLResponse,
           let disposition = http.value(forHTTPHeaderField: "Content-Disposition"),
           disposition.lowercased().contains("attachment") {
            decisionHandler(.download)
            return
        }
        decisionHandler(navigationResponse.canShowMIMEType ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction,
                 didBecome download: WKDownload) {
        downloads[ObjectIdentifier(download)] = download
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse,
                 didBecome download: WKDownload) {
        downloads[ObjectIdentifier(download)] = download
        download.delegate = self
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        reloadAttempted = false
        if let title = webView.title, !title.isEmpty {
            setWindowTitle(title)
        }
    }

    func webView(_ webView: WKWebView,
                 didFailProvisionalNavigation navigation: WKNavigation!,
                 withError error: Error) {
        handleNavigationFailure(error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!,
                 withError error: Error) {
        handleNavigationFailure(error)
    }

    private func handleNavigationFailure(_ error: Error) {
        if shutdownInProgress || allowTerminateNow || !uiLoaded { return }
        if (error as NSError).code == NSURLErrorCancelled { return }
        probeHealth { [weak self] healthy, _ in
            guard let self = self else { return }
            if self.shutdownInProgress || self.allowTerminateNow { return }
            if healthy && !self.reloadAttempted {
                self.reloadAttempted = true
                self.loadUI()
            } else if !healthy && !self.ownsNode {
                // 复用节点已停（界面 Exit / 控制台 stop）：关窗退出。
                self.allowTerminateNow = true
                NSApp.terminate(nil)
            }
            // ownsNode 时节点死亡由 nodeDidExit 统一处理。
        }
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        if shutdownInProgress || allowTerminateNow || !uiLoaded { return }
        loadUI()
    }

    // MARK: - 下载：原生保存对话框（wallet.dat 备份）

    func download(_ download: WKDownload,
                  decideDestinationUsing response: URLResponse,
                  suggestedFilename: String,
                  completionHandler: @escaping (URL?) -> Void) {
        let panel = NSSavePanel()
        panel.title = "Backup Wallet"
        panel.prompt = "Save"
        panel.message = "wallet.dat 含全部私钥，只能存本机，切勿发送给任何人。"
        panel.nameFieldStringValue = "wallet.dat"  // 不信 suggestedFilename
        panel.canCreateDirectories = true
        panel.isExtensionHidden = false
        let finish: (NSApplication.ModalResponse) -> Void = { [weak self] response in
            if response == .OK, let url = panel.url {
                // 先下载到同目录临时文件，成功才替换原备份：
                // 下载失败不许把旧备份先删掉。
                let temp = url.deletingLastPathComponent()
                    .appendingPathComponent(
                        ".wallet.dat.cyc-download-" + UUID().uuidString)
                self?.downloadTargets[ObjectIdentifier(download)] =
                    (temp: temp, final: url)
                completionHandler(temp)
            } else {
                completionHandler(nil)
            }
        }
        if let window = window, window.isVisible {
            panel.beginSheetModal(for: window, completionHandler: finish)
        } else {
            finish(panel.runModal())
        }
    }

    func downloadDidFinish(_ download: WKDownload) {
        downloads.removeValue(forKey: ObjectIdentifier(download))
        guard let target = downloadTargets.removeValue(
            forKey: ObjectIdentifier(download)) else { return }
        do {
            if FileManager.default.fileExists(atPath: target.final.path) {
                try FileManager.default.removeItem(at: target.final)
            }
            try FileManager.default.moveItem(at: target.temp,
                                             to: target.final)
            try? FileManager.default.setAttributes(
                [.posixPermissions: 0o600], ofItemAtPath: target.final.path)
        } catch {
            try? FileManager.default.removeItem(at: target.temp)
            showAlert(title: "备份保存失败",
                      message: "wallet.dat 没有保存成功（原备份未动）。请重新点 Backup Wallet 再试一次。")
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error,
                  resumeData: Data?) {
        downloads.removeValue(forKey: ObjectIdentifier(download))
        if let target = downloadTargets.removeValue(
            forKey: ObjectIdentifier(download)) {
            try? FileManager.default.removeItem(at: target.temp)
        }
        if (error as NSError).code == NSURLErrorCancelled { return }
        showAlert(title: "备份保存失败",
                  message: "wallet.dat 没有保存成功。请重新点 Backup Wallet 再试一次。")
    }

    // MARK: - JS 原生面板 / 新窗口

    func webView(_ webView: WKWebView,
                 createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        // window.open / target=_blank：内部链接同窗打开，不跳浏览器。
        if let url = navigationAction.request.url {
            if isInternalURL(url) {
                webView.load(navigationAction.request)
            } else if url.scheme == "http" || url.scheme == "https" {
                NSWorkspace.shared.open(url)
            }
        }
        return nil
    }

    func webView(_ webView: WKWebView,
                 runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping () -> Void) {
        guard let url = frame.request.url, isInternalURL(url) else {
            completionHandler(); return
        }
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "OK")
        present(alert) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView,
                 runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping (Bool) -> Void) {
        guard let url = frame.request.url, isInternalURL(url) else {
            completionHandler(false); return
        }
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        present(alert) { response in
            completionHandler(response == .alertFirstButtonReturn)
        }
    }

    func webView(_ webView: WKWebView,
                 runJavaScriptTextInputPanelWithPrompt prompt: String,
                 defaultText: String?,
                 initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping (String?) -> Void) {
        guard let url = frame.request.url, isInternalURL(url) else {
            completionHandler(nil); return
        }
        let alert = NSAlert()
        alert.messageText = prompt
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 420, height: 24))
        field.stringValue = defaultText ?? ""
        field.isEditable = true
        field.isSelectable = true // 私钥 WIF 可选中复制
        alert.accessoryView = field
        present(alert) { response in
            if response == .alertFirstButtonReturn {
                completionHandler(field.stringValue)
            } else {
                completionHandler(nil)
            }
        }
        DispatchQueue.main.async { field.selectText(nil) }
    }

    private func present(_ alert: NSAlert,
                         completion: @escaping (NSApplication.ModalResponse) -> Void) {
        if let window = window, window.isVisible {
            alert.beginSheetModal(for: window, completionHandler: completion)
        } else {
            completion(alert.runModal())
        }
    }

    private func showAlert(title: String, message: String) {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = message
        alert.addButton(withTitle: "OK")
        alert.runModal()
    }
}

// MARK: - 入口

var appDir = ""
var iconPath = ""
var args = Array(CommandLine.arguments.dropFirst())
while !args.isEmpty {
    let arg = args.removeFirst()
    if arg == "--app-dir", !args.isEmpty {
        appDir = args.removeFirst()
    } else if arg == "--icon", !args.isEmpty {
        iconPath = args.removeFirst()
    }
}
if appDir.isEmpty {
    appDir = (CommandLine.arguments.first as NSString?)?
        .deletingLastPathComponent ?? ""
}
if iconPath.isEmpty {
    iconPath = appDir + "/cyc-coin.png"
}

ProcessInfo.processInfo.processName = "CYC Core"
let app = NSApplication.shared
let delegate = AppDelegate(appDir: appDir, iconPath: iconPath)
app.delegate = delegate
app.run()
