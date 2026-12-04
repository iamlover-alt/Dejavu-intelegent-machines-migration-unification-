import XCTest

@testable import MidplaneKit

final class ViewModelTests: XCTestCase {
    func testConnectionTransitions() async {
        let checking = ConnectionReducer.reduce(.unknown, .checkStarted)
        XCTAssertEqual(checking.phase, .checking)
        let reachable = ConnectionReducer.reduce(checking, .succeeded)
        XCTAssertEqual(reachable.phase, .reachable)

        let failure = GatewayFailure(statusCode: 500, code: "internal_error", message: "The request failed.", requestID: "req_abc")
        let failed = ConnectionReducer.reduce(checking, .failed(failure))
        XCTAssertEqual(failed.phase, .failed)
        XCTAssertEqual(failed.failure?.requestID, "req_abc")

        let client = MockMidplaneClient()
        let actions = await ConnectionLoader.refresh(client)
        XCTAssertEqual(actions, [.checkStarted, .succeeded])
        XCTAssertEqual(actions.reduce(ConnectionState.unknown, ConnectionReducer.reduce).phase, .reachable)
    }

    func testCreateRunTransitions() async throws {
        var state = CreateRunState.empty
        state = CreateRunReducer.reduce(state, .edit(diff: "", repo: "local", instructions: "Review this diff.", clientRef: ""))
        let empty = await CreateRunLoader.submit(state, client: MockMidplaneClient())
        let rejected = CreateRunReducer.fold(empty, from: state)
        XCTAssertEqual(rejected.phase, .failed)
        XCTAssertNil(rejected.failure?.requestID)

        state = CreateRunReducer.reduce(
            state,
            .edit(diff: "+print(\"ok\")\n", repo: "demo", instructions: "Look for bugs.", clientRef: "draft-1")
        )
        let actions = await CreateRunLoader.submit(state, client: MockMidplaneClient())
        XCTAssertEqual(actions.first, .submitStarted)
        let submitted = CreateRunReducer.fold(actions, from: state)
        guard case .created(let runID, let status) = submitted.phase else {
            return XCTFail("expected a created run")
        }
        XCTAssertEqual(status, "queued")
        XCTAssertFalse(runID.isEmpty)
    }

    func testValidationDetailsMatchFormFieldsAndRetryAfterBlocksCreate() async {
        let failure = GatewayFailure(
            statusCode: 422,
            code: "validation_error",
            message: "Request failed validation.",
            requestID: "req_validation",
            details: [
                FieldIssue(field: "input.diff", issue: "Field required"),
                FieldIssue(field: "client_ref", issue: "Must be at most 200 characters.")
            ]
        )
        XCTAssertEqual(ValidationDetails.issue(in: failure, matching: "diff"), "Field required")
        XCTAssertEqual(ValidationDetails.issue(in: failure, matching: "client_ref"), "Must be at most 200 characters.")
        XCTAssertNil(ValidationDetails.issue(in: failure, matching: "repo"))

        let limited = GatewayFailure(
            statusCode: 429,
            code: "rate_limited",
            message: "Too many requests.",
            requestID: "req_limited",
            retryAfterSeconds: 12,
            rateLimit: RateLimit(limit: 60, remaining: 0, resetSeconds: 12)
        )
        var state = CreateRunReducer.reduce(CreateRunState.empty, .failed(limited))
        XCTAssertNotNil(state.blockedUntil)
        state.diff = "+print(\"ok\")\n"
        let held = await CreateRunLoader.submit(state, client: MockMidplaneClient())
        XCTAssertEqual(held.count, 1)
        guard case .failed(let again) = held.first else {
            return XCTFail("expected the retry window to hold the create")
        }
        XCTAssertEqual(again.code, "rate_limited")
        XCTAssertTrue(again.message.hasPrefix("Try again in "))
        XCTAssertEqual(again.requestID, "req_limited")
    }

    func testRunDetailCollectsNodeEventsThenEpisode() async throws {
        let client = MockMidplaneClient()
        let created = try await client.createRun(
            .init(taskType: "code_review", input: .init(diff: "+print(\"ok\")\n"))
        )
        var actions: [RunDetailAction] = []
        for await action in RunDetailLoader.load(runID: created.runId, client: client) {
            actions.append(action)
        }
        let state = RunDetailReducer.fold(actions)
        XCTAssertEqual(state.phase, .finished)
        XCTAssertEqual(state.status, "succeeded")
        XCTAssertEqual(state.events.first?.name, "run.started")
        XCTAssertEqual(state.events.last?.name, "run.completed")
        let completedNodes = state.events.compactMap { event -> String? in
            guard event.name == "node.completed" else { return nil }
            return nodeName(event.data)
        }
        XCTAssertEqual(completedNodes, ["supervisor", "router", "code_review", "episode_writer"])
        XCTAssertEqual(state.episodeID, created.runId)
        XCTAssertNil(state.failure)
    }

    func testRunDetailFailureKeepsTheRequestID() async {
        var actions: [RunDetailAction] = []
        for await action in RunDetailLoader.load(runID: "missing", client: MockMidplaneClient()) {
            actions.append(action)
        }
        let state = RunDetailReducer.fold(actions)
        XCTAssertEqual(state.phase, .failed)
        XCTAssertEqual(state.failure?.code, "not_found")
        XCTAssertNotNil(state.failure?.requestID)
        XCTAssertEqual(actions.first, .loadStarted(resuming: false))
    }

    func testUnknownTaskTypeUsesAGenericLabelAndAnUnknownRosterEntryIsKept() throws {
        XCTAssertEqual(TaskTypeLabel.display("code_review"), "Code Review")
        XCTAssertEqual(TaskTypeLabel.display("schema_agent"), "Schema Agent")
        XCTAssertEqual(TaskTypeLabel.display(""), "Task")

        let record = Components.Schemas.RunStatusResponse(
            runId: "run-9",
            status: .running,
            taskType: "schema_agent"
        )
        let detail = RunDetailReducer.reduce(.idle, .snapshot(record))
        XCTAssertEqual(detail.taskType, "schema_agent")
        XCTAssertEqual(TaskTypeLabel.display(detail.taskType ?? ""), "Schema Agent")

        let started = RunEventDecoder.decode(
            name: Components.Schemas.RunEvent.EventPayload.run_started.rawValue,
            data: #"{"at":"2026-11-25T00:00:00Z","run_id":"run-9","task_type":"schema_agent"}"#
        )
        guard case .runStarted(let payload) = started else {
            return XCTFail("expected run.started to decode")
        }
        XCTAssertEqual(payload.taskType, "schema_agent")

        let page = Components.Schemas.AgentPage(
            data: [.init(id: "agt-schema-keeper", name: "schema-keeper", title: "Schema Keeper", kind: "clearance", status: "standby")],
            nextCursor: nil,
            limit: 1
        )
        let agents = AgentsReducer.apply(.empty, page: page, appending: false)
        XCTAssertEqual(agents.rows.map(\.id), ["agt-schema-keeper"])
        XCTAssertEqual(agents.rows.map(\.name), ["schema-keeper"])
        XCTAssertEqual(agents.rows.map(\.title), ["Schema Keeper"])
        XCTAssertEqual(agents.rows.map(\.kind), ["clearance"])
        XCTAssertEqual(agents.rows.map(\.status), ["standby"])
    }

    func testAgentsPagingAppendsAndClearsTheCursor() async throws {
        let client = MockMidplaneClient()
        var state = AgentsState.empty
        state = AgentsReducer.loading(state)
        XCTAssertTrue(state.isLoading)
        let first = try await client.listAgents(limit: 4, cursor: nil)
        state = AgentsReducer.apply(state, page: first, appending: false)
        XCTAssertEqual(state.rows.count, 4)
        XCTAssertNotNil(state.nextCursor)
        let second = try await client.listAgents(limit: 4, cursor: state.nextCursor)
        state = AgentsReducer.apply(state, page: second, appending: true)
        XCTAssertEqual(state.rows.count, 8)
        XCTAssertEqual(state.rows[4].title, "Money Desk")
        let third = try await client.listAgents(limit: 4, cursor: state.nextCursor)
        state = AgentsReducer.apply(state, page: third, appending: true)
        XCTAssertEqual(state.rows.count, 11)
        XCTAssertNil(state.nextCursor)
        XCTAssertFalse(state.isLoading)

        let invalid = GatewayFailure(statusCode: 400, code: "invalid_cursor", message: "The cursor is not valid.", requestID: "req_page")
        let failed = AgentsReducer.failed(state, invalid)
        XCTAssertEqual(failed.rows.count, 11)
        XCTAssertEqual(failed.failure?.requestID, "req_page")
    }

    func testEpisodeDetailShowsTheRecordedFields() async throws {
        let client = MockMidplaneClient()
        let created = try await client.createRun(
            .init(taskType: "code_review", input: .init(diff: "+print(\"ok\")\n"))
        )
        for try await _ in await client.runEvents(id: created.runId, lastEventID: nil) {}
        let actions = await EpisodeDetailLoader.load(id: created.runId, client: client)
        let state = EpisodeDetailReducer.fold(actions)
        XCTAssertEqual(state.phase, .loaded)
        XCTAssertEqual(state.source, "app")
        XCTAssertEqual(state.outcome, "success")
        XCTAssertEqual(state.qualityScore, "0.5")
        XCTAssertEqual(state.scoreVersion, "heuristic-v0")
        XCTAssertEqual(state.createdAt, "2026-11-25T00:00:00.000000Z")
        XCTAssertEqual(state.latencyMS, 1280)
        XCTAssertTrue(state.outputs?.contains("findings") == true)
        XCTAssertTrue(state.cost?.contains("total_usd") == true)
        XCTAssertTrue(state.trace?.contains("code_review") == true)
    }

    func testDebugSettingsKeepsTheBaseURLWhenTheModeChanges() {
        var state = DebugSettingsState(mode: .mock, baseURL: "http://localhost:8000", hasAPIKey: false)
        state = DebugSettingsReducer.reduce(state, .setMode(.live))
        state = DebugSettingsReducer.reduce(state, .apiKeyStored)
        XCTAssertEqual(state.mode, .live)
        XCTAssertEqual(state.baseURL, "http://localhost:8000")
        XCTAssertTrue(state.hasAPIKey)
        state = DebugSettingsReducer.reduce(state, .apiKeyCleared)
        XCTAssertFalse(state.hasAPIKey)
        XCTAssertEqual(state.baseURL, "http://localhost:8000")
    }

    func testResumeAppendsNewerIDsAndReplacesTheTimelineOnAFullReplay() {
        let first = RunStreamEvent(id: "1", name: "run.started", data: #"{"at":"t","run_id":"r","task_type":"code_review"}"#)
        let second = RunStreamEvent(id: "2", name: "node.started", data: #"{"at":"t","node":"supervisor"}"#)
        let third = RunStreamEvent(id: "3", name: "node.completed", data: #"{"at":"t","node":"supervisor","status":"completed"}"#)
        var state = RunDetailReducer.fold([.event(first), .event(second)])
        state = RunDetailReducer.reduce(state, .loadStarted(resuming: true))
        state = RunDetailReducer.reduce(state, .event(third))
        XCTAssertEqual(state.events.map(\.id), ["1", "2", "3"])
        XCTAssertFalse(state.expectingResume)

        state = RunDetailReducer.reduce(state, .loadStarted(resuming: true))
        state = RunDetailReducer.reduce(state, .event(first))
        state = RunDetailReducer.reduce(state, .event(second))
        XCTAssertEqual(state.events.map(\.id), ["1", "2"])
    }

    func testRunNotExecutedFrameDecodesAndEndsTheDetail() async throws {
        let withEpisode = #"{"at":"2026-11-25T00:00:00Z","episode_id":"ep-1","run_id":"run-1","status":"not_executed"}"#
        let decoded = try XCTUnwrap(
            RunEventDecoder.decode(
                name: Components.Schemas.RunEvent.EventPayload.run_notExecuted.rawValue,
                data: withEpisode
            )
        )
        guard case .runNotExecuted(let payload) = decoded else {
            return XCTFail("expected run.not_executed")
        }
        XCTAssertEqual(payload.runId, "run-1")
        XCTAssertEqual(payload.status, .notExecuted)
        XCTAssertEqual(payload.status.rawValue, "not_executed")
        XCTAssertEqual(payload.episodeId, "ep-1")
        XCTAssertEqual(payload.at, "2026-11-25T00:00:00Z")
        XCTAssertTrue(decoded.isTerminal)
        XCTAssertEqual(
            Components.Schemas.RunEvent.EventPayload.run_notExecuted.rawValue,
            "run.not_executed"
        )

        let nulled = #"{"at":"2026-11-25T00:00:00Z","episode_id":null,"run_id":"run-1","status":"not_executed"}"#
        guard case .runNotExecuted(let missingEpisode) = RunEventDecoder.decode(name: "run.not_executed", data: nulled) else {
            return XCTFail("expected a null episode_id to decode")
        }
        XCTAssertNil(missingEpisode.episodeId)

        let omitted = #"{"at":"2026-11-25T00:00:00Z","run_id":"run-1","status":"not_executed"}"#
        guard case .runNotExecuted(let omittedEpisode) = RunEventDecoder.decode(name: "run.not_executed", data: omitted) else {
            return XCTFail("expected an omitted episode_id to decode")
        }
        XCTAssertNil(omittedEpisode.episodeId)

        XCTAssertNil(
            RunEventDecoder.decode(
                name: "run.not_executed",
                data: #"{"at":"2026-11-25T00:00:00Z","run_id":"run-1","status":"succeeded"}"#
            )
        )

        let record = try JSONDecoder().decode(
            Components.Schemas.RunStatusResponse.self,
            from: Data(
                #"{"run_id":"run-1","status":"not_executed","task_type":"clearance","result":null,"episode_id":null,"client_ref":null,"error":null}"#
                    .utf8
            )
        )
        XCTAssertEqual(record.status, .notExecuted)
        XCTAssertNil(record.error)
        XCTAssertNil(record.result)

        let frame = RunStreamEvent(id: "9", name: "run.not_executed", data: nulled)
        XCTAssertTrue(RunEventDecoder.isTerminal(frame))
        var state = RunDetailReducer.reduce(.idle, .event(frame))
        XCTAssertEqual(state.status, "not_executed")
        XCTAssertNil(state.runError)
        XCTAssertNil(state.failure)
        XCTAssertEqual(state.phase, .streaming)
        let later = RunStreamEvent(id: "10", name: "node.started", data: #"{"at":"t","node":"clearance"}"#)
        state = RunDetailReducer.reduce(state, .event(later))
        XCTAssertEqual(state.status, "not_executed")
        state = RunDetailReducer.reduce(state, .streamEnded)
        XCTAssertEqual(state.phase, .finished)

        let client = MockMidplaneClient()
        let created = try await client.createRun(
            .init(taskType: "code_review", input: .init(diff: "force-not-executed\n"))
        )
        var actions: [RunDetailAction] = []
        for await action in RunDetailLoader.load(runID: created.runId, client: client) {
            actions.append(action)
        }
        let loaded = RunDetailReducer.fold(actions)
        XCTAssertEqual(loaded.phase, .finished)
        XCTAssertEqual(loaded.status, "not_executed")
        XCTAssertNil(loaded.runError)
        XCTAssertNil(loaded.failure)
        XCTAssertEqual(loaded.events.last?.name, "run.not_executed")
        XCTAssertFalse(loaded.events.contains { $0.name == "run.completed" || $0.name == "run.failed" })
        XCTAssertEqual(loaded.episodeID, created.runId)
    }

    func testRunStatusLabelsMapNotExecutedAsTerminalAndNotAFailure() {
        XCTAssertEqual(RunStatusLabel.display(.queued), "Queued")
        XCTAssertEqual(RunStatusLabel.display(.running), "Running")
        XCTAssertEqual(RunStatusLabel.display(.succeeded), "Succeeded")
        XCTAssertEqual(RunStatusLabel.display(.failed), "Failed")
        XCTAssertEqual(RunStatusLabel.display(.notExecuted), "Not executed")
        XCTAssertEqual(RunStatusLabel.display("not_executed"), "Not executed")
        XCTAssertEqual(RunStatusLabel.display(nil as String?), "unknown")
        XCTAssertEqual(RunStatusLabel.display("schema_agent"), "schema_agent")

        XCTAssertEqual(RunStatusLabel.symbolName(.notExecuted), "minus.circle")
        XCTAssertNil(RunStatusLabel.symbolName(.failed))
        XCTAssertNil(RunStatusLabel.symbolName(.succeeded))
        XCTAssertEqual(RunStatusLabel.symbolName(for: "not_executed"), "minus.circle")
        XCTAssertNil(RunStatusLabel.symbolName(for: "failed"))

        XCTAssertTrue(RunStatusLabel.isTerminal(.notExecuted))
        XCTAssertTrue(RunStatusLabel.isTerminal(.succeeded))
        XCTAssertTrue(RunStatusLabel.isTerminal(.failed))
        XCTAssertFalse(RunStatusLabel.isTerminal(.queued))
        XCTAssertFalse(RunStatusLabel.isTerminal(.running))
        XCTAssertTrue(RunStatusLabel.isTerminal("not_executed"))
        XCTAssertFalse(RunStatusLabel.isTerminal("running"))
    }

    func testFactorySwitchesBetweenMockAndLive() {
        let store = InMemoryAPIKeyStore()
        let mock = MidplaneClientFactory.make(mode: .mock, baseURL: MidplaneConfiguration.localCompose, keyStore: store)
        let live = MidplaneClientFactory.make(mode: .live, baseURL: MidplaneConfiguration.localCompose, keyStore: store)
        XCTAssertTrue(mock is MockMidplaneClient)
        XCTAssertTrue(live is LiveMidplaneClient)
    }

    private func nodeName(_ data: String) -> String? {
        guard let raw = data.data(using: .utf8),
            let object = try? JSONSerialization.jsonObject(with: raw) as? [String: Any]
        else {
            return nil
        }
        return object["node"] as? String
    }

}
