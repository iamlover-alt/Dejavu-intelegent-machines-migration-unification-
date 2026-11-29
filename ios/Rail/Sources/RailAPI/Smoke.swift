import Foundation
import OpenAPIRuntime
import OpenAPIURLSession

enum RailAPISmoke {
    /// Referenced so the generated client has to compile, not only be parsed.
    static func make(baseURL: URL = URL(string: "https://rail-ops-hub.fly.dev")!) throws -> Client {
        Client(
            serverURL: baseURL,
            transport: URLSessionTransport()
        )
    }
}
