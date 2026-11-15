// partslib for macOS (spec D8): a native window around the local dashboard.
//
// The app starts `partslib serve --exit-with-parent` inside `nix develop`, waits until it
// answers, and shows it in a WebKit view. Sidebar, toolbar, search and menus are native.
// The server's standard input is a pipe this process holds, so the server stops when the
// app quits or crashes. Nothing here edits parts: every change still goes through the
// dashboard's own forms and `edit.save`.

import AppKit
import Darwin
import SwiftUI
import WebKit

// MARK: - Pages

enum Page: String, CaseIterable, Identifiable {
    case overview, parts, boards, newPart, importPart
    var id: String { rawValue }

    var title: String {
        switch self {
        case .overview: "Overview"
        case .parts: "Parts"
        case .boards: "Boards"
        case .newPart: "New Part"
        case .importPart: "Import"
        }
    }

    var symbol: String {
        switch self {
        case .overview: "square.grid.2x2"
        case .parts: "cpu"
        case .boards: "rectangle.connected.to.line.below"
        case .newPart: "plus.circle"
        case .importPart: "square.and.arrow.down"
        }
    }

    var path: String {
        switch self {
        case .overview: "/"
        case .parts: "/parts"
        case .boards: "/boards"
        case .newPart: "/parts/new"
        case .importPart: "/import"
        }
    }

    var shortcut: KeyEquivalent {
        switch self {
        case .overview: "1"
        case .parts: "2"
        case .boards: "3"
        case .newPart: "n"
        case .importPart: "4"
        }
    }

    static func matching(_ path: String) -> Page? {
        if path == "/" { return .overview }
        if path.hasPrefix("/parts/new") { return .newPart }
        if path.hasPrefix("/parts") { return .parts }
        if path.hasPrefix("/boards") { return .boards }
        if path.hasPrefix("/import") { return .importPart }
        return nil
    }
}

// MARK: - Server

@MainActor
final class Server: ObservableObject {
    enum State: Equatable {
        case stopped
        case starting
        case running(URL)
        case failed(String)
    }

    @Published private(set) var state: State = .stopped
    @Published private(set) var log = ""

    private var process: Process?
    private var stdinPipe: Pipe?
    private var generation = 0

    static var defaultRoot: String {
        if let saved = UserDefaults.standard.string(forKey: "root"), !saved.isEmpty { return saved }
        if let built = Bundle.main.object(forInfoDictionaryKey: "PartslibRoot") as? String, !built.isEmpty { return built }
        return NSString(string: "~/code/partslib").expandingTildeInPath
    }

    var root: String { Server.defaultRoot }

    func start() {
        stop()
        generation += 1
        let run = generation
        log = ""
        state = .starting

        let root = self.root
        guard FileManager.default.fileExists(atPath: root + "/spec.md") else {
            state = .failed("No partslib library at \(root).\nChoose its folder in Settings (⌘,).")
            return
        }
        guard let port = Server.freePort() else {
            state = .failed("Could not find a free port on 127.0.0.1.")
            return
        }

        // A login shell gives the PATH the user's terminal has, including nix. Inside
        // nix develop the dashboard can commit 3D models through git LFS (spec 8.1).
        let script = """
        cd "$1" || exit 1
        if command -v nix >/dev/null 2>&1; then
          exec nix develop --command .venv/bin/partslib serve --port "$2" --exit-with-parent
        fi
        echo "nix not found on PATH; running without nix develop (3D model imports will not work)" >&2
        exec .venv/bin/partslib serve --port "$2" --exit-with-parent
        """
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/zsh")
        process.arguments = ["-l", "-c", script, "zsh", root, String(port)]
        process.currentDirectoryURL = URL(fileURLWithPath: root)

        let input = Pipe()
        let output = Pipe()
        process.standardInput = input
        process.standardOutput = output
        process.standardError = output
        output.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty, let text = String(data: data, encoding: .utf8) else { return }
            Task { @MainActor in self?.append(text) }
        }
        process.terminationHandler = { [weak self] finished in
            Task { @MainActor in
                guard let self, self.generation == run else { return }
                let status = finished.terminationStatus
                self.state = .failed("The partslib server stopped (exit status \(status)).")
            }
        }

        do {
            try process.run()
        } catch {
            state = .failed("Could not start the server: \(error.localizedDescription)")
            return
        }
        self.process = process
        self.stdinPipe = input

        let url = URL(string: "http://127.0.0.1:\(port)/")!
        Task { await waitForServer(url, run: run) }
    }

    func stop() {
        generation += 1
        if let process, process.isRunning { process.terminate() }
        try? stdinPipe?.fileHandleForWriting.close()  // the server exits on end of input
        process = nil
        stdinPipe = nil
        state = .stopped
    }

    private func append(_ text: String) {
        log += text
        if log.count > 200_000 { log = String(log.suffix(150_000)) }
    }

    private func waitForServer(_ url: URL, run: Int) async {
        // The first `nix develop` after a flake change can take minutes.
        let deadline = Date().addingTimeInterval(300)
        var request = URLRequest(url: url)
        request.timeoutInterval = 2
        while Date() < deadline {
            guard generation == run, case .starting = state else { return }
            if let (_, response) = try? await URLSession.shared.data(for: request),
               let http = response as? HTTPURLResponse, http.statusCode < 500 {
                if generation == run { state = .running(url) }
                return
            }
            try? await Task.sleep(nanoseconds: 300_000_000)
        }
        if generation == run { state = .failed("The server did not answer within five minutes.") }
    }

    static func freePort() -> Int? {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        var address = sockaddr_in()
        address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        address.sin_family = sa_family_t(AF_INET)
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        address.sin_port = 0
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) }
        }
        guard bound == 0 else { return nil }
        var length = socklen_t(MemoryLayout<sockaddr_in>.size)
        let named = withUnsafeMutablePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { getsockname(fd, $0, &length) }
        }
        guard named == 0 else { return nil }
        return Int(UInt16(bigEndian: address.sin_port))
    }
}

// MARK: - Browser

@MainActor
final class Browser: NSObject, ObservableObject, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    @Published private(set) var title = "partslib"
    @Published private(set) var path = "/"
    @Published private(set) var canGoBack = false
    @Published private(set) var canGoForward = false
    @Published private(set) var isLoading = false

    let webView: WKWebView
    private(set) var base: URL?
    private var observations: [NSKeyValueObservation] = []
    private var popups: [NSWindow] = []
    private var downloads: [WKDownload: URL] = [:]

    override init() {
        let configuration = WKWebViewConfiguration()
        configuration.applicationNameForUserAgent = "partslib-app"
        configuration.userContentController.addUserScript(Browser.appScript())
        webView = WKWebView(frame: .zero, configuration: configuration)
        webView.allowsBackForwardNavigationGestures = true
        webView.allowsMagnification = true
        webView.setValue(false, forKey: "drawsBackground")
        super.init()
        webView.navigationDelegate = self
        webView.uiDelegate = self
        observations = [
            webView.observe(\.title) { [weak self] view, _ in Task { @MainActor in self?.refresh() } },
            webView.observe(\.url) { [weak self] view, _ in Task { @MainActor in self?.refresh() } },
            webView.observe(\.canGoBack) { [weak self] view, _ in Task { @MainActor in self?.refresh() } },
            webView.observe(\.canGoForward) { [weak self] view, _ in Task { @MainActor in self?.refresh() } },
            webView.observe(\.isLoading) { [weak self] view, _ in Task { @MainActor in self?.refresh() } },
        ]
    }

    /// Marks pages as shown in the app, so the dashboard hides its own sidebar, and passes on
    /// the system accent colour.
    static func appScript() -> WKUserScript {
        let accent = NSColor.controlAccentColor.usingColorSpace(.sRGB) ?? .systemBlue
        let hex = String(format: "#%02x%02x%02x", Int(accent.redComponent * 255), Int(accent.greenComponent * 255), Int(accent.blueComponent * 255))
        let source = """
        document.documentElement.classList.add('in-app');
        document.documentElement.style.setProperty('--accent', '\(hex)');
        """
        return WKUserScript(source: source, injectionTime: .atDocumentStart, forMainFrameOnly: true)
    }

    func attach(_ base: URL) {
        let first = self.base == nil || self.base != base
        self.base = base
        if first {
            webView.load(URLRequest(url: base))
        }
    }

    func open(_ path: String) {
        guard let base, let url = URL(string: path, relativeTo: base) else { return }
        webView.load(URLRequest(url: url))
    }

    func open(_ page: Page) { open(page.path) }

    func search(_ query: String) {
        var components = URLComponents()
        components.path = "/parts"
        let trimmed = query.trimmingCharacters(in: .whitespaces)
        if !trimmed.isEmpty { components.queryItems = [URLQueryItem(name: "q", value: trimmed)] }
        open(components.string ?? "/parts")
    }

    func back() { webView.goBack() }
    func forward() { webView.goForward() }
    func reload() { webView.reload() }
    func zoom(by factor: CGFloat) { webView.pageZoom = factor == 0 ? 1 : max(0.5, min(3, webView.pageZoom * factor)) }

    func openInBrowser() {
        if let url = webView.url { NSWorkspace.shared.open(url) }
    }

    private func refresh() {
        let raw = webView.title ?? ""
        title = raw.replacingOccurrences(of: " · partslib", with: "").isEmpty ? "partslib" : raw.replacingOccurrences(of: " · partslib", with: "")
        path = webView.url?.path ?? "/"
        canGoBack = webView.canGoBack
        canGoForward = webView.canGoForward
        isLoading = webView.isLoading
    }

    private func isDashboard(_ url: URL?) -> Bool {
        guard let url, let base else { return false }
        return url.host == base.host && url.port == base.port
    }

    // Links that leave the dashboard, such as datasheets, open in the default browser.
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction) async -> WKNavigationActionPolicy {
        guard let url = action.request.url else { return .cancel }
        if url.scheme == "about" || isDashboard(url) {
            return action.shouldPerformDownload ? .download : .allow
        }
        NSWorkspace.shared.open(url)
        return .cancel
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse) async -> WKNavigationResponsePolicy {
        let disposition = (response.response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Disposition") ?? ""
        if disposition.lowercased().hasPrefix("attachment") || !response.canShowMIMEType {
            return .download
        }
        return .allow
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    // CSV exports land in Downloads, as they would from Safari.
    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String) async -> URL? {
        let folder = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask)[0]
        let name = suggestedFilename as NSString
        var destination = folder.appendingPathComponent(suggestedFilename)
        var counter = 2
        while FileManager.default.fileExists(atPath: destination.path) {
            let stem = name.deletingPathExtension
            let ext = name.pathExtension
            destination = folder.appendingPathComponent(ext.isEmpty ? "\(stem) \(counter)" : "\(stem) \(counter).\(ext)")
            counter += 1
        }
        downloads[download] = destination
        return destination
    }

    func downloadDidFinish(_ download: WKDownload) {
        if let file = downloads.removeValue(forKey: download) {
            NSWorkspace.shared.activateFileViewerSelecting([file])
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        downloads.removeValue(forKey: download)
        NSAlert(error: error).runModal()
    }

    // Links with target=_blank: dashboard pages open in a new window, keeping the form
    // underneath as it was; anything else opens in the default browser.
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        guard let url = action.request.url else { return nil }
        guard isDashboard(url) else {
            NSWorkspace.shared.open(url)
            return nil
        }
        let popup = WKWebView(frame: NSRect(x: 0, y: 0, width: 960, height: 720), configuration: configuration)
        popup.navigationDelegate = self
        popup.uiDelegate = self
        popup.setValue(false, forKey: "drawsBackground")
        let window = NSWindow(contentRect: popup.frame, styleMask: [.titled, .closable, .resizable, .miniaturizable],
                              backing: .buffered, defer: false)
        window.contentView = popup
        window.isReleasedWhenClosed = false
        window.title = "partslib"
        window.backgroundColor = NSColor(name: nil) { appearance in
            appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua ? NSColor(white: 0.11, alpha: 1) : NSColor(white: 0.96, alpha: 1)
        }
        window.center()
        window.makeKeyAndOrderFront(nil)
        popups.append(window)
        let titleWatch = popup.observe(\.title) { view, _ in
            Task { @MainActor in window.title = (view.title ?? "partslib").replacingOccurrences(of: " · partslib", with: "") }
        }
        objc_setAssociatedObject(window, "titleWatch", titleWatch, .OBJC_ASSOCIATION_RETAIN)
        NotificationCenter.default.addObserver(forName: NSWindow.willCloseNotification, object: window, queue: .main) { [weak self] _ in
            Task { @MainActor in self?.popups.removeAll { $0 === window } }
        }
        return popup
    }

    func webViewDidClose(_ webView: WKWebView) {
        webView.window?.close()
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo) async {
        let alert = NSAlert()
        alert.messageText = message
        alert.runModal()
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo) async -> Bool {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        return alert.runModal() == .alertFirstButtonReturn
    }
}

struct WebView: NSViewRepresentable {
    let webView: WKWebView
    func makeNSView(context: Context) -> WKWebView { webView }
    func updateNSView(_ view: WKWebView, context: Context) {}
}

// MARK: - Views

struct ContentView: View {
    @EnvironmentObject var server: Server
    @EnvironmentObject var browser: Browser
    @State private var query = ""
    @State private var showLog = false

    private var selection: Binding<Page?> {
        Binding(
            get: { Page.matching(browser.path) },
            set: { page in if let page, page != Page.matching(browser.path) { browser.open(page) } }
        )
    }

    var body: some View {
        NavigationSplitView {
            List(selection: selection) {
                Section("Library") {
                    ForEach([Page.overview, .parts, .boards]) { page in
                        Label(page.title, systemImage: page.symbol).tag(page)
                    }
                }
                Section("Add") {
                    ForEach([Page.newPart, .importPart]) { page in
                        Label(page.title, systemImage: page.symbol).tag(page)
                    }
                }
            }
            .navigationSplitViewColumnWidth(min: 170, ideal: 200, max: 260)
            .disabled(!isRunning)
        } detail: {
            ZStack {
                WebView(webView: browser.webView)
                    .opacity(isRunning ? 1 : 0)
                if !isRunning { status }
            }
            .navigationTitle(isRunning ? browser.title : "partslib")
            .toolbar { toolbar }
        }
        .searchable(text: $query, placement: .toolbar, prompt: "Search parts: 1 kΩ, 0603, ≤ 1%")
        .onSubmit(of: .search) { browser.search(query) }
        .onChange(of: server.state) { _, state in
            if case .running(let url) = state { browser.attach(url) }
        }
        .sheet(isPresented: $showLog) { LogView(log: server.log) }
    }

    private var isRunning: Bool {
        if case .running = server.state { return true }
        return false
    }

    @ToolbarContentBuilder
    private var toolbar: some ToolbarContent {
        ToolbarItemGroup(placement: .navigation) {
            Button { browser.back() } label: { Label("Back", systemImage: "chevron.left") }
                .disabled(!browser.canGoBack)
                .help("Back")
            Button { browser.forward() } label: { Label("Forward", systemImage: "chevron.right") }
                .disabled(!browser.canGoForward)
                .help("Forward")
        }
        ToolbarItemGroup(placement: .primaryAction) {
            Button { browser.reload() } label: {
                Label("Reload", systemImage: browser.isLoading ? "xmark" : "arrow.clockwise")
            }
            .help("Reload")
            .disabled(!isRunning)
            Button { browser.open(.newPart) } label: { Label("New Part", systemImage: "plus") }
                .help("New part")
                .disabled(!isRunning)
        }
    }

    @ViewBuilder
    private var status: some View {
        switch server.state {
        case .starting, .stopped:
            VStack(spacing: 14) {
                ProgressView().controlSize(.large)
                Text("Starting partslib…").font(.title3.weight(.medium))
                Text(server.root).font(.callout).foregroundStyle(.secondary).textSelection(.enabled)
                Button("Show Log") { showLog = true }.buttonStyle(.link)
            }
            .padding(40)
        case .failed(let message):
            VStack(spacing: 14) {
                Image(systemName: "exclamationmark.triangle.fill")
                    .font(.system(size: 40)).foregroundStyle(.orange)
                Text("The dashboard isn't running").font(.title2.weight(.semibold))
                Text(message).multilineTextAlignment(.center).foregroundStyle(.secondary).textSelection(.enabled)
                if !server.log.isEmpty {
                    ScrollView {
                        Text(String(server.log.suffix(4000)))
                            .font(.system(.caption, design: .monospaced))
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .textSelection(.enabled)
                            .padding(10)
                    }
                    .frame(maxWidth: 640, maxHeight: 220)
                    .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 8))
                }
                HStack {
                    Button("Settings…") { NSApp.sendAction(Selector(("showSettingsWindow:")), to: nil, from: nil) }
                    Button("Try Again") { server.start() }.keyboardShortcut(.defaultAction)
                }
            }
            .padding(40)
        case .running:
            EmptyView()
        }
    }
}

struct LogView: View {
    let log: String
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Server Log").font(.headline)
            ScrollView {
                Text(log.isEmpty ? "Nothing yet." : log)
                    .font(.system(.caption, design: .monospaced))
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .textSelection(.enabled)
            }
            .frame(minWidth: 620, minHeight: 360)
            HStack {
                Spacer()
                Button("Done") { dismiss() }.keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
    }
}

struct SettingsView: View {
    @EnvironmentObject var server: Server
    @State private var root = Server.defaultRoot

    var body: some View {
        Form {
            Section {
                LabeledContent("Library folder") {
                    HStack {
                        Text(root).truncationMode(.middle).lineLimit(1).textSelection(.enabled)
                        Button("Choose…", action: choose)
                    }
                }
            } footer: {
                Text("The partslib repository. The app runs `partslib serve` there inside `nix develop`.")
                    .foregroundStyle(.secondary)
            }
        }
        .formStyle(.grouped)
        .frame(width: 520)
        .fixedSize()
    }

    private func choose() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.directoryURL = URL(fileURLWithPath: root)
        panel.prompt = "Use This Folder"
        guard panel.runModal() == .OK, let url = panel.url else { return }
        root = url.path
        UserDefaults.standard.set(url.path, forKey: "root")
        server.start()
    }
}

// MARK: - App

final class AppDelegate: NSObject, NSApplicationDelegate {
    var onQuit: (() -> Void)?
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
    func applicationWillTerminate(_ notification: Notification) { onQuit?() }
}

@main
struct PartslibApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @StateObject private var server = Server()
    @StateObject private var browser = Browser()

    var body: some Scene {
        Window("partslib", id: "main") {
            ContentView()
                .environmentObject(server)
                .environmentObject(browser)
                .frame(minWidth: 820, minHeight: 520)
                .onAppear {
                    delegate.onQuit = { [server] in MainActor.assumeIsolated { server.stop() } }
                    if case .stopped = server.state { server.start() }
                }
        }
        .defaultSize(width: 1280, height: 840)
        .windowToolbarStyle(.unified)
        .commands {
            CommandGroup(replacing: .newItem) {
                Button("New Part") { browser.open(.newPart) }.keyboardShortcut("n")
            }
            CommandGroup(after: .toolbar) {
                Button("Reload Page") { browser.reload() }.keyboardShortcut("r")
                Button("Restart Server") { server.start() }.keyboardShortcut("r", modifiers: [.command, .shift])
                Divider()
                Button("Actual Size") { browser.zoom(by: 0) }.keyboardShortcut("0")
                Button("Zoom In") { browser.zoom(by: 1.1) }.keyboardShortcut("+")
                Button("Zoom Out") { browser.zoom(by: 1 / 1.1) }.keyboardShortcut("-")
                Divider()
            }
            CommandMenu("Go") {
                Button("Back") { browser.back() }.keyboardShortcut("[")
                Button("Forward") { browser.forward() }.keyboardShortcut("]")
                Divider()
                ForEach([Page.overview, .parts, .boards, .importPart]) { page in
                    Button(page.title) { browser.open(page) }.keyboardShortcut(page.shortcut)
                }
                Divider()
                Button("Open in Browser") { browser.openInBrowser() }.keyboardShortcut("o", modifiers: [.command, .shift])
            }
        }

        Settings {
            SettingsView().environmentObject(server)
        }
    }
}
