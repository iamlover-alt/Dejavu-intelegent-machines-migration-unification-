import RailAPI
import XCTest

@testable import RailKit

final class ViewModelTests: XCTestCase {
    func testQueueLoadAndFailure() async throws {
        let client = MockRailClient()
        let loaded = await RailQueueLoader.refresh(client).reduce(RailQueueState.empty, RailQueueReducer.reduce)
        XCTAssertEqual(loaded.phase, .loaded)
        XCTAssertEqual(loaded.requests.map(\.key), ["R-1104", "R-1102", "R-1077"])
        XCTAssertEqual(loaded.total, 3)
        XCTAssertFalse(loaded.isLoading)

        let failing = ScriptedRailClient()
        failing.listError = RailFailure(statusCode: 401, code: "unauthorized", message: "Sign in required.")
        let failed = await RailQueueLoader.refresh(failing).reduce(RailQueueState.empty, RailQueueReducer.reduce)
        XCTAssertEqual(failed.phase, .failed)
        XCTAssertEqual(failed.failure?.code, "unauthorized")
        XCTAssertTrue(failed.requests.isEmpty)
    }

    func testApproveSuccessAndFailureKeepButtonsEnabledAfterward() async throws {
        let client = MockRailClient()
        var state = await RailApprovalsLoader.refresh(client).reduce(RailApprovalsState.empty, RailApprovalsReducer.reduce)
        XCTAssertEqual(state.requests.map(\.key), ["R-1091", "R-1096"])
        XCTAssertTrue(state.decisionsEnabled)

        state = RailApprovalsReducer.reduce(state, .confirmApprove(id: "clreq1091"))
        XCTAssertFalse(state.isInFlight)
        let approvedActions = await RailApprovalsLoader.approve(state, client: client)
        XCTAssertEqual(approvedActions.first, .submitStarted(id: "clreq1091"))
        state = approvedActions.reduce(state, RailApprovalsReducer.reduce)
        XCTAssertEqual(state.phase, .loaded)
        XCTAssertFalse(state.isInFlight)
        XCTAssertTrue(state.decisionsEnabled)
        XCTAssertEqual(state.requests.map(\.key), ["R-1096"])
        XCTAssertEqual(state.lastDecision?.request.stage, .done)
        XCTAssertEqual(state.lastDecision?.request.approvalStatus, .approved)
        let approveCalls = await client.approveCalls
        XCTAssertEqual(approveCalls, 1)

        state = RailApprovalsReducer.reduce(state, .confirmApprove(id: "missing"))
        let failedActions = await RailApprovalsLoader.approve(state, client: client)
        XCTAssertEqual(failedActions.first, .submitStarted(id: "missing"))
        state = failedActions.reduce(state, RailApprovalsReducer.reduce)
        XCTAssertEqual(state.phase, .failed)
        XCTAssertFalse(state.isInFlight)
        XCTAssertTrue(state.decisionsEnabled)
        XCTAssertEqual(state.failure?.code, "not_found")
        XCTAssertEqual(state.requests.map(\.key), ["R-1096"])
    }

    func testRejectSuccessAndEmptyNoteDoesNotCall() async throws {
        let client = MockRailClient()
        var state = await RailApprovalsLoader.refresh(client).reduce(RailApprovalsState.empty, RailApprovalsReducer.reduce)
        state = RailApprovalsReducer.reduce(state, .confirmReject(id: "clreq1096"))
        state = RailApprovalsReducer.reduce(state, .editNote("   "))
        let empty = await RailApprovalsLoader.reject(state, client: client)
        state = empty.reduce(state, RailApprovalsReducer.reduce)
        XCTAssertEqual(state.phase, .failed)
        XCTAssertEqual(state.failure?.code, "invalid_body")
        XCTAssertFalse(state.isInFlight)
        let untouchedRejects = await client.rejectCalls
        XCTAssertEqual(untouchedRejects, 0)

        state = RailApprovalsReducer.reduce(state, .confirmReject(id: "clreq1096"))
        state = RailApprovalsReducer.reduce(state, .editNote("Account name does not match the W-9."))
        let returned = await RailApprovalsLoader.reject(state, client: client)
        XCTAssertEqual(returned.first, .submitStarted(id: "clreq1096"))
        state = returned.reduce(state, RailApprovalsReducer.reduce)
        XCTAssertEqual(state.phase, .loaded)
        XCTAssertFalse(state.isInFlight)
        XCTAssertEqual(state.lastDecision?.request.stage, .inProgress)
        XCTAssertEqual(state.lastDecision?.request.approvalStatus, .returned)
        XCTAssertFalse(state.requests.contains { $0.key == "R-1096" })
        let rejectCalls = await client.rejectCalls
        XCTAssertEqual(rejectCalls, 1)
    }

    func testRejectServerFailureAndInFlightIgnoresAnotherDecision() async throws {
        let client = MockRailClient()
        var state = await RailApprovalsLoader.refresh(client).reduce(RailApprovalsState.empty, RailApprovalsReducer.reduce)
        state = RailApprovalsReducer.reduce(state, .confirmReject(id: "missing"))
        state = RailApprovalsReducer.reduce(state, .editNote("Not this one."))
        let failed = await RailApprovalsLoader.reject(state, client: client)
        state = failed.reduce(state, RailApprovalsReducer.reduce)
        XCTAssertEqual(state.failure?.code, "not_found")
        XCTAssertFalse(state.isInFlight)
        let rejectCalls = await client.rejectCalls
        XCTAssertEqual(rejectCalls, 1)

        state = RailApprovalsReducer.reduce(RailApprovalsState.empty, .confirmApprove(id: "clreq1091"))
        state = RailApprovalsReducer.reduce(state, .submitStarted(id: "clreq1091"))
        XCTAssertTrue(state.isInFlight)
        XCTAssertFalse(state.decisionsEnabled)
        let ignored = await RailApprovalsLoader.approve(state, client: client)
        XCTAssertTrue(ignored.isEmpty)
        let approveCalls = await client.approveCalls
        XCTAssertEqual(approveCalls, 0)
    }

    func testDetailApproveAndReject() async throws {
        let client = MockRailClient()
        var state = await RailDetailLoader.refresh(id: "R-1091", client: client).reduce(RailDetailState.empty, RailDetailReducer.reduce)
        XCTAssertEqual(state.phase, .loaded)
        XCTAssertEqual(state.detail?.request.stage, .waitingOnApproval)
        XCTAssertEqual(state.detail?.activities.first?._type, .created)

        state = RailDetailReducer.reduce(state, .confirmApprove)
        let approved = await RailDetailLoader.approve(state, id: "R-1091", client: client)
        XCTAssertEqual(approved.first, .submitStarted)
        state = approved.reduce(state, RailDetailReducer.reduce)
        XCTAssertEqual(state.phase, .loaded)
        XCTAssertFalse(state.isInFlight)
        XCTAssertEqual(state.detail?.request.stage, .done)
        XCTAssertEqual(state.detail?.request.approvalStatus, .approved)

        var rejected = await RailDetailLoader.refresh(id: "R-1096", client: client).reduce(RailDetailState.empty, RailDetailReducer.reduce)
        rejected = RailDetailReducer.reduce(rejected, .confirmReject)
        rejected = RailDetailReducer.reduce(rejected, .editNote(""))
        let missingNote = await RailDetailLoader.reject(rejected, id: "R-1096", client: client)
        rejected = missingNote.reduce(rejected, RailDetailReducer.reduce)
        XCTAssertEqual(rejected.failure?.code, "invalid_body")
        XCTAssertFalse(rejected.isInFlight)
        let rejectCalls = await client.rejectCalls
        XCTAssertEqual(rejectCalls, 0)

        rejected = RailDetailReducer.reduce(rejected, .confirmReject)
        rejected = RailDetailReducer.reduce(rejected, .editNote("Send it back."))
        let done = await RailDetailLoader.reject(rejected, id: "R-1096", client: client)
        rejected = done.reduce(rejected, RailDetailReducer.reduce)
        XCTAssertEqual(rejected.detail?.request.stage, .inProgress)
        XCTAssertEqual(rejected.detail?.request.approvalStatus, .returned)
        XCTAssertFalse(rejected.isInFlight)
    }

    func testDetailLoadFailure() async {
        let state = await RailDetailLoader.refresh(id: "nope", client: MockRailClient()).reduce(
            RailDetailState.empty,
            RailDetailReducer.reduce
        )
        XCTAssertEqual(state.phase, .failed)
        XCTAssertEqual(state.failure?.code, "not_found")
        XCTAssertNil(state.detail)
    }

    func testOverviewLoad() async throws {
        let state = await RailOverviewLoader.refresh(MockRailClient()).reduce(RailOverviewState.empty, RailOverviewReducer.reduce)
        XCTAssertEqual(state.phase, .loaded)
        XCTAssertEqual(state.report?.counts.open, 5)
        XCTAssertEqual(state.report?.counts.byStage.done, 1)
    }

    func testSignInStaysStubbedUntilTheFlagIsOn() async {
        let client = MockRailClient()
        var state = RailSignInState.empty
        state = RailSignInReducer.reduce(state, .editEmail("jordan.hale@rail.test"))
        state = RailSignInReducer.reduce(state, .continueToCode)
        state = RailSignInReducer.reduce(state, .editCode(MockRailClient.exampleCode))
        state = RailSignInReducer.reduce(state, .editDeviceName("William's iPhone"))

        let blocked = await RailSignInLoader.submit(state, client: client, mobileTokenExchangeEnabled: false)
        state = blocked.reduce(state, RailSignInReducer.reduce)
        XCTAssertEqual(state.step, .failed)
        XCTAssertEqual(state.proposedMessage, ProposedOperation.mobileToken.message)
        XCTAssertNil(state.token)
        let blockedCalls = await client.mobileTokenCalls
        XCTAssertEqual(blockedCalls, 0)

        let issued = await RailSignInLoader.submit(state, client: client, mobileTokenExchangeEnabled: true)
        XCTAssertEqual(issued.first, .submitStarted)
        state = issued.reduce(state, RailSignInReducer.reduce)
        guard case .succeeded(let name) = state.step else {
            return XCTFail("expected a mock sign-in")
        }
        XCTAssertEqual(name, "Jordan Hale")
        XCTAssertEqual(state.token, MockRailClient.mockToken)
        XCTAssertEqual(state.tokenId, MockRailClient.mockTokenId)
        let tokenCalls = await client.mobileTokenCalls
        XCTAssertEqual(tokenCalls, 1)
    }

    func testSignInFailureUsesTheRailError() async {
        let client = MockRailClient()
        var state = RailSignInState.empty
        state = RailSignInReducer.reduce(state, .editEmail("jordan.hale@rail.test"))
        state = RailSignInReducer.reduce(state, .editCode("000000"))
        let actions = await RailSignInLoader.submit(state, client: client, mobileTokenExchangeEnabled: true)
        state = actions.reduce(state, RailSignInReducer.reduce)
        XCTAssertEqual(state.step, .failed)
        XCTAssertEqual(state.failure?.code, "invalid_code")
        XCTAssertEqual(state.failure?.statusCode, 401)
        XCTAssertEqual(state.failure?.message, "That code is wrong or has expired. Check the 6 digits, or ask for a new code.")
        XCTAssertNil(state.token)
        XCTAssertNil(state.proposedMessage)
    }

    func testSignInRateLimitMessage() async {
        let client = MockRailClient()
        var state = RailSignInState.empty
        state = RailSignInReducer.reduce(state, .editEmail("jordan.hale@rail.test"))
        state = RailSignInReducer.reduce(state, .editCode("000000"))
        for _ in 0..<5 {
            _ = await RailSignInLoader.submit(state, client: client, mobileTokenExchangeEnabled: true)
        }
        let actions = await RailSignInLoader.submit(state, client: client, mobileTokenExchangeEnabled: true)
        state = actions.reduce(state, RailSignInReducer.reduce)
        XCTAssertEqual(state.failure?.code, "rate_limited")
        XCTAssertEqual(state.failure?.statusCode, 429)
        XCTAssertEqual(state.failure?.message, "Too many attempts. Wait a few minutes, then try again.")
    }

    func testSignInWithABlankDeviceNameStillSucceeds() async {
        let client = MockRailClient()
        var state = RailSignInState.empty
        state = RailSignInReducer.reduce(state, .editEmail("jordan.hale@rail.test"))
        state = RailSignInReducer.reduce(state, .editCode(MockRailClient.exampleCode))
        state = RailSignInReducer.reduce(state, .editDeviceName("   "))
        let actions = await RailSignInLoader.submit(state, client: client, mobileTokenExchangeEnabled: true)
        state = actions.reduce(state, RailSignInReducer.reduce)
        XCTAssertEqual(state.token, MockRailClient.mockToken)
        XCTAssertNil(state.failure)
    }
}

private final class ScriptedRailClient: RailClient, @unchecked Sendable {
    var listError: RailFailure?

    func listRequests(
        lane: Operations.ListRequests.Input.Query.LanePayload,
        page: Int?,
        pageSize: Int?
    ) async throws -> Components.Schemas.RequestListEnvelope {
        throw listError ?? RailFailure(statusCode: nil, code: nil, message: "unset")
    }

    func getRequest(id: String) async throws -> Components.Schemas.RequestDetail {
        throw RailFailure(statusCode: nil, code: nil, message: "unset")
    }

    func approveRequest(id: String, note: String?) async throws -> Components.Schemas.RequestDetail {
        throw RailFailure(statusCode: nil, code: nil, message: "unset")
    }

    func rejectRequest(id: String, note: String) async throws -> Components.Schemas.RequestDetail {
        throw RailFailure(statusCode: nil, code: nil, message: "unset")
    }

    func overview(staleDays: Int?) async throws -> Components.Schemas.OverviewData {
        throw RailFailure(statusCode: nil, code: nil, message: "unset")
    }

    func createMobileToken(email: String, code: String, deviceName: String?) async throws -> Components.Schemas.MobileTokenData {
        throw RailFailure(statusCode: nil, code: nil, message: "unset")
    }

    func revokeSession(id: String) async throws {
        throw RailFailure(statusCode: nil, code: nil, message: "unset")
    }
}
