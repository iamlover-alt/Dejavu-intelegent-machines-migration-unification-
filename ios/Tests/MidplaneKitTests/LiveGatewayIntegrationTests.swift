import Foundation
import XCTest

@testable import MidplaneKit

/// Opt-in checks of `LiveMidplaneClient` against a process that is actually
/// serving Gateway API v0.
///
/// The suite does nothing unless both `MIDPLANE_LIVE_BASE_URL` and
/// `MIDPLANE_LIVE_API_KEY` are set. `ios/scripts/run-live-integration.sh` boots
/// the public gateway with a throwaway `ios-dev` token and sets those variables.
/// CI leaves them unset, so these tests skip there.
final class LiveGatewayIntegrationTests: XCTestCase {
    private struct LiveGateway {
        var baseURL: URL
        var apiKey: String

        static let skipMessage = """
        Live gateway integration tests are opt-in. Set MIDPLANE_LIVE_BASE_URL and \
        MIDPLANE_LIVE_API_KEY, or run ios/scripts/run-live-integration.sh.
        """

        static var isEnabled: Bool {
            let env = ProcessInfo.processInfo.environment
            let base = env["MIDPLANE_LIVE_BASE_URL"]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let key = env["MIDPLANE_LIVE_API_KEY"]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return !base.isEmpty && !key.isEmpty && URL(string: base) != nil
        }

        static func open() throws -> LiveGateway {
            guard isEnabled else {
                throw XCTSkip(skipMessage)
            }
            let env = ProcessInfo.processInfo.environment
            let base = env["MIDPLANE_LIVE_BASE_URL"]!.trimmingCharacters(in: .whitespacesAndNewlines)
            let key = env["MIDPLANE_LIVE_API_KEY"]!.trimmingCharacters(in: .whitespacesAndNewlines)
            let url = try XCTUnwrap(URL(string: base), "MIDPLANE_LIVE_BASE_URL is not a URL")
            return LiveGateway(baseURL: url, apiKey: key)
        }

        func client(apiKey override: String? = nil) -> LiveMidplaneClient {
            LiveMidplaneClient(
                baseURL: baseURL,
                keyStore: InMemoryAPIKeyStore(key: override ?? apiKey)
            )
        }
    }

    func testLiveHealthz() async throws {
        let gateway = try LiveGateway.open()
        let health = try await gateway.client().healthz()
        XCTAssertEqual(health.status, .ok)
    }

    func testLiveListAgents() async throws {
        let gateway = try LiveGateway.open()
        let client = gateway.client()
        let page = try await client.listAgents(limit: 50, cursor: nil)
        XCTAssertFalse(page.data.isEmpty)
        XCTAssertNil(page.nextCursor)
        let names = page.data.map(\.name)
        XCTAssertTrue(names.contains("schema-agent"), "roster names=\(names)")
        for agent in page.data {
            XCTAssertFalse(agent.id.isEmpty)
            XCTAssertFalse(agent.name.isEmpty)
            XCTAssertFalse(agent.title.isEmpty)
            XCTAssertFalse(agent.kind.isEmpty)
            XCTAssertFalse(agent.status.isEmpty)
        }
        let rate = await client.latestRateLimit()
        XCTAssertNotNil(rate)
    }

    func testLiveRunReachesTerminalStatusEventsAndEpisode() async throws {
        let gateway = try LiveGateway.open()
        let client = gateway.client()
        let created = try await client.createRun(
            .init(
                taskType: "code_review",
                input: .init(diff: Self.sampleDiff),
                clientRef: "ios-live"
            )
        )
        XCTAssertEqual(created.status, .queued)
        XCTAssertFalse(created.runId.isEmpty)

        let run = try await Self.poll(client, id: created.runId)
        XCTAssertEqual(run.runId, created.runId)
        XCTAssertEqual(run.taskType, "code_review")
        XCTAssertEqual(run.clientRef, "ios-live")
        XCTAssertEqual(run.status, .succeeded, "error=\(run.error ?? "nil")")
        switch run.status {
        case .succeeded, .failed, .notExecuted:
            break
        default:
            XCTFail("run \(created.runId) status=\(run.status) error=\(run.error ?? "nil")")
        }

        let events = try await Self.collectEvents(client, id: created.runId)
        let decoded = events.compactMap { RunEventDecoder.decode(name: $0.name, data: $0.data) }
        let terminal = decoded.filter(\.isTerminal)
        XCTAssertEqual(
            terminal.count,
            1,
            "events=\(events.map { "\($0.id ?? "-"):\($0.name ?? "-")" })"
        )
        let names = events.map(\.name)
        switch run.status {
        case .succeeded:
            XCTAssertEqual(names.last, "run.completed")
            guard case .runCompleted(let payload) = terminal[0] else {
                return XCTFail("expected run.completed")
            }
            XCTAssertEqual(payload.status, .succeeded)
            XCTAssertEqual(payload.runId, created.runId)
            XCTAssertEqual(payload.episodeId, run.episodeId)
        case .failed:
            XCTAssertEqual(names.last, "run.failed")
            guard case .runFailed(let payload) = terminal[0] else {
                return XCTFail("expected run.failed")
            }
            XCTAssertEqual(payload.status, .failed)
            XCTAssertEqual(payload.runId, created.runId)
        case .notExecuted:
            XCTAssertEqual(names.last, "run.not_executed")
            guard case .runNotExecuted(let payload) = terminal[0] else {
                return XCTFail("expected run.not_executed")
            }
            XCTAssertEqual(payload.status, .notExecuted)
            XCTAssertEqual(payload.runId, created.runId)
        default:
            XCTFail("non-terminal status \(run.status) passed the terminal check")
        }

        if let episodeID = run.episodeId {
            let episode = try await client.getEpisode(id: episodeID)
            XCTAssertEqual(episode.episodeId, episodeID)
            XCTAssertFalse(episode.source.isEmpty)
        }
    }

    func testLiveBadKeyIsUnauthorized() async throws {
        let gateway = try LiveGateway.open()
        let client = gateway.client(apiKey: "mp_not_a_real_key")
        let health = try await client.healthz()
        XCTAssertEqual(health.status, .ok)

        do {
            _ = try await client.listAgents(limit: 1, cursor: nil)
            XCTFail("expected unauthorized")
        } catch let failure as GatewayFailure {
            XCTAssertEqual(failure.statusCode, 401, "\(failure)")
            XCTAssertEqual(failure.code, "unauthorized", "\(failure)")
            XCTAssertFalse(failure.message.isEmpty)
        } catch {
            XCTFail("expected GatewayFailure, got \(type(of: error)): \(error)")
        }
    }

    private static func poll(
        _ client: LiveMidplaneClient,
        id: String
    ) async throws -> Components.Schemas.RunStatusResponse {
        let deadline = Date().addingTimeInterval(60)
        var latest: Components.Schemas.RunStatusResponse?
        while Date() < deadline {
            let run = try await client.getRun(id: id)
            latest = run
            switch run.status {
            case .succeeded, .failed, .notExecuted:
                return run
            default:
                try await Task.sleep(for: .milliseconds(200))
            }
        }
        XCTFail("run \(id) did not finish; last status=\(String(describing: latest?.status))")
        return try XCTUnwrap(latest)
    }

    private static func collectEvents(
        _ client: LiveMidplaneClient,
        id: String
    ) async throws -> [RunStreamEvent] {
        try await withThrowingTaskGroup(of: [RunStreamEvent].self) { group in
            group.addTask {
                var events: [RunStreamEvent] = []
                for try await event in await client.runEvents(id: id, lastEventID: nil) {
                    events.append(event)
                }
                return events
            }
            group.addTask {
                try await Task.sleep(for: .seconds(60))
                throw LiveTimeout()
            }
            let events = try await group.next() ?? []
            group.cancelAll()
            return events
        }
    }

    private static let sampleDiff = """
    diff --git a/app.py b/app.py
    index 111..222 100644
    --- a/app.py
    +++ b/app.py
    @@ -1,2 +1,3 @@
     def hello():
    -    return "hi"
    +    return "hello"
    """
}

private struct LiveTimeout: Error, CustomStringConvertible {
    var description: String { "timed out waiting for the live run event stream" }
}
