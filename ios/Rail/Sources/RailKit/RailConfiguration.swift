import Foundation

/// Rail is a separate service from the mid-plane gateway. It has its own base URL.
public struct RailConfiguration: Sendable, Equatable {
    /// `servers[0]` in the vendored Rail OpenAPI document.
    public static let production = URL(string: "https://rail-ops-hub.fly.dev")!

    /// `servers[1]` in that document.
    public static let local = URL(string: "http://127.0.0.1:4317")!

    public var baseURL: URL

    /// POST /api/auth/mobile-token is tagged x-status: pending-merge. It is built on ops-hub PR #1,
    /// which is not merged or deployed, so the live server does not serve it yet.
    /// While this is false, the live client does not call it.
    public var mobileTokenExchangeEnabled: Bool

    public init(baseURL: URL = RailConfiguration.production, mobileTokenExchangeEnabled: Bool = false) {
        self.baseURL = baseURL
        self.mobileTokenExchangeEnabled = mobileTokenExchangeEnabled
    }
}

public enum RailClientMode: String, Sendable, Equatable, CaseIterable {
    case mock
    case live
}

public protocol RailLog: Sendable {
    func log(_ line: String)
}

public struct StandardRailLog: RailLog {
    public init() {}

    public func log(_ line: String) {
        print("rail \(line)")
    }
}
