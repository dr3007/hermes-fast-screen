// Iris Test Browser: one WKWebView window for computer-use benchmarks.
// Non-persistent data store (no cookies, no accounts), fixed size, URL from argv[1].
// Accepts only http://127.0.0.1 URLs, so nothing outside the local fixture can load.
import Cocoa
import WebKit

final class Delegate: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    var window: NSWindow!
    var web: WKWebView!
    var titleWatch: NSKeyValueObservation?

    func applicationDidFinishLaunching(_ n: Notification) {
        let start = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "http://127.0.0.1:18765/shop"
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .nonPersistent()
        web = WKWebView(frame: NSRect(x: 0, y: 0, width: 1200, height: 780), configuration: cfg)
        web.navigationDelegate = self
        window = NSWindow(contentRect: NSRect(x: 80, y: 120, width: 1200, height: 780),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "Iris Test Browser"
        window.contentView = web
        // the window title follows the page title, like a real browser (agents use it to know which page this is)
        titleWatch = web.observe(\.title, options: [.new]) { [weak self] w, _ in
            self?.window.title = "Iris Test Browser — " + (w.title ?? "")
        }
        window.makeKeyAndOrderFront(nil)
        if let u = URL(string: start) { web.load(URLRequest(url: u)) }
        NSApp.activate(ignoringOtherApps: false)
    }

    func webView(_ w: WKWebView, decidePolicyFor a: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let host = a.request.url?.host ?? ""
        decisionHandler(host == "127.0.0.1" ? .allow : .cancel)
    }

    func webView(_ w: WKWebView, didFinish nav: WKNavigation!) {
        window.title = "Iris Test Browser — " + (w.title ?? "")
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ s: NSApplication) -> Bool { true }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let d = Delegate()
app.delegate = d
app.run()
