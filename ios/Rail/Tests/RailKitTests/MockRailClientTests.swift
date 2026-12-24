import RailAPI
import XCTest

@testable import RailKit

final class MockRailClientTests: XCTestCase {
    func testDeskLaneIsTheCallerOpenWork() async throws {
        let client = MockRailClient()
        let page = try await client.listRequests(lane: .desk, page: 1, pageSize: 25)
        XCTAssertEqual(page.meta.total, 3)
        XCTAssertEqual(page.data.map(\.key), ["R-1104", "R-1102", "R-1077"])
        XCTAssertTrue(page.data.allSatisfy { $0.owner?.id == MockRailClient.callerID })
        XCTAssertTrue(page.data.allSatisfy { $0.createdBy == nil })
        XCTAssertTrue(page.data.allSatisfy { [.new, .inProgress, .waitingOnApproval].contains($0.stage) })
    }

    func testApprovalsLaneIsWaitingOnTheCaller() async throws {
        let client = MockRailClient()
        let page = try await client.listRequests(lane: .approvals, page: 1, pageSize: 25)
        XCTAssertEqual(page.meta.total, 2)
        XCTAssertEqual(page.data.map(\.key), ["R-1091", "R-1096"])
        XCTAssertTrue(page.data.allSatisfy { $0.stage == .waitingOnApproval })
        XCTAssertTrue(page.data.allSatisfy { $0.approver?.id == MockRailClient.callerID })
        XCTAssertTrue(page.data.contains { $0.overdue && $0.stale && $0.key == "R-1096" })
    }

    func testPagingAndInvalidPageSize() async throws {
        let client = MockRailClient()
        let first = try await client.listRequests(lane: .desk, page: 1, pageSize: 2)
        XCTAssertEqual(first.data.map(\.key), ["R-1104", "R-1102"])
        XCTAssertEqual(first.meta.total, 3)
        let second = try await client.listRequests(lane: .desk, page: 2, pageSize: 2)
        XCTAssertEqual(second.data.map(\.key), ["R-1077"])
        do {
            _ = try await client.listRequests(lane: .desk, page: 1, pageSize: 101)
            XCTFail("expected invalid_filter")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.statusCode, 400)
            XCTAssertEqual(failure.code, "invalid_filter")
        }
    }

    func testGetByCuidNumberOrKeyIncludesActivity() async throws {
        let client = MockRailClient()
        let byKey = try await client.getRequest(id: "R-1102")
        let byNumber = try await client.getRequest(id: "1102")
        let byID = try await client.getRequest(id: "clreq1102")
        XCTAssertEqual(byKey.request.id, byNumber.request.id)
        XCTAssertEqual(byID.request.key, "R-1102")
        XCTAssertEqual(byKey.activities.first?._type, .created)
        XCTAssertNotNil(byKey.request.createdBy)
        do {
            _ = try await client.getRequest(id: "R-9999")
            XCTFail("expected not_found")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.code, "not_found")
            XCTAssertEqual(failure.statusCode, 404)
        }
    }

    func testApproveClosesAndRejectReturns() async throws {
        let client = MockRailClient()
        let approved = try await client.approveRequest(id: "R-1091", note: "Account name matches the W-9.")
        XCTAssertEqual(approved.request.stage, .done)
        XCTAssertEqual(approved.request.approvalStatus, .approved)
        XCTAssertEqual(approved.activities.last?._type, .approval)
        XCTAssertEqual(approved.activities.last?.body, "Account name matches the W-9.")

        let returned = try await client.rejectRequest(id: "R-1096", note: "Account name does not match the W-9.")
        XCTAssertEqual(returned.request.stage, .inProgress)
        XCTAssertEqual(returned.request.approvalStatus, .returned)
        XCTAssertEqual(returned.activities.last?._type, .rejection)
        XCTAssertNotEqual(returned.request.stage, .rejected)

        let approvals = try await client.listRequests(lane: .approvals, page: nil, pageSize: nil)
        XCTAssertEqual(approvals.meta.total, 0)
    }

    func testApproveAndRejectFailures() async throws {
        let client = MockRailClient()
        do {
            _ = try await client.approveRequest(id: "R-1102", note: nil)
            XCTFail("expected invalid_transition")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.code, "invalid_transition")
        }
        do {
            _ = try await client.approveRequest(id: "R-1077", note: nil)
            XCTFail("expected forbidden")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.statusCode, 403)
            XCTAssertEqual(failure.code, "forbidden")
        }
        do {
            _ = try await client.rejectRequest(id: "R-1091", note: "   ")
            XCTFail("expected invalid_body")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.code, "invalid_body")
        }
        do {
            _ = try await client.approveRequest(id: "missing", note: nil)
            XCTFail("expected not_found")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.code, "not_found")
        }
    }

    func testOverviewCountsMatchTheFixture() async throws {
        let report = try await MockRailClient().overview(staleDays: nil)
        XCTAssertEqual(report.staleDays, 5)
        XCTAssertEqual(report.counts.open, 5)
        XCTAssertEqual(report.counts.waiting, 3)
        XCTAssertEqual(report.counts.overdue, 2)
        XCTAssertEqual(report.counts.doneThisWeek, 1)
        XCTAssertEqual(report.counts.byStage.new, 1)
        XCTAssertEqual(report.counts.byStage.inProgress, 1)
        XCTAssertEqual(report.counts.byStage.waitingOnApproval, 3)
        XCTAssertEqual(report.counts.byStage.done, 1)
        XCTAssertEqual(report.counts.byStage.rejected, 0)
        XCTAssertEqual(report.unassigned, 0)
        XCTAssertEqual(report.byCategory.additionalProperties["IT"], 2)
        XCTAssertEqual(report.byCategory.additionalProperties["FINANCE"], 1)
        XCTAssertEqual(report.byCategory.additionalProperties["FACILITIES"], 2)
        XCTAssertNil(report.byCategory.additionalProperties["HR"])
        XCTAssertEqual(report.byOwner.map(\.name), ["Jordan Hale", "Lena Ortiz"])
        XCTAssertEqual(report.overdue.map(\.key), ["R-1096", "R-1091"])
        XCTAssertEqual(report.stale.map(\.key), ["R-1096"])
    }

    func testMobileTokenMockUsesTheExampleCode() async throws {
        let client = MockRailClient()
        let issued = try await client.createMobileToken(
            email: "jordan.hale@rail.test",
            code: MockRailClient.exampleCode,
            deviceName: "William's iPhone"
        )
        XCTAssertEqual(issued.token, MockRailClient.mockToken)
        XCTAssertEqual(issued.tokenId, MockRailClient.mockTokenId)
        XCTAssertEqual(issued.user.name, "Jordan Hale")
        XCTAssertEqual(issued.user.role, .approver)

        do {
            _ = try await client.createMobileToken(email: "jordan.hale@rail.test", code: "000000", deviceName: "iPhone")
            XCTFail("expected invalid_code")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.code, "invalid_code")
            XCTAssertEqual(failure.statusCode, 401)
        }
        do {
            _ = try await client.createMobileToken(email: "nobody@rail.test", code: MockRailClient.exampleCode, deviceName: nil)
            XCTFail("expected the same invalid_code for an unknown email")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.code, "invalid_code")
            XCTAssertEqual(failure.statusCode, 401)
        }
        do {
            _ = try await client.createMobileToken(email: "jordan.hale@rail.test", code: "12345", deviceName: nil)
            XCTFail("expected invalid_body")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.code, "invalid_body")
            XCTAssertEqual(failure.statusCode, 400)
        }
        do {
            _ = try await client.createMobileToken(email: "inactive.person@rail.test", code: "482193", deviceName: "iPhone")
            XCTFail("expected inactive")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.code, "inactive")
            XCTAssertEqual(failure.statusCode, 403)
        }
        try await client.revokeSession(id: MockRailClient.mockTokenId)
        do {
            try await client.revokeSession(id: "missing")
            XCTFail("expected not_found")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.code, "not_found")
        }
    }

    func testMobileTokenDeviceNameIsOptional() async throws {
        let client = MockRailClient()
        let withoutName = try await client.createMobileToken(
            email: "jordan.hale@rail.test",
            code: MockRailClient.exampleCode,
            deviceName: nil
        )
        XCTAssertEqual(withoutName.tokenId, MockRailClient.mockTokenId)
        let blankName = try await client.createMobileToken(
            email: "jordan.hale@rail.test",
            code: MockRailClient.exampleCode,
            deviceName: "  "
        )
        XCTAssertEqual(blankName.token, MockRailClient.mockToken)
    }

    func testMobileTokenBadInputIsNotCountedAsAnAttempt() async throws {
        let client = MockRailClient()
        for _ in 0..<6 {
            do {
                _ = try await client.createMobileToken(email: "jordan.hale@rail.test", code: "abc", deviceName: nil)
                XCTFail("expected invalid_body")
            } catch let failure as RailFailure {
                XCTAssertEqual(failure.code, "invalid_body")
            }
        }
        let issued = try await client.createMobileToken(
            email: "jordan.hale@rail.test",
            code: MockRailClient.exampleCode,
            deviceName: nil
        )
        XCTAssertEqual(issued.token, MockRailClient.mockToken)
    }

    func testMobileTokenRateLimitsTheSixthAttempt() async throws {
        let client = MockRailClient()
        for _ in 0..<5 {
            do {
                _ = try await client.createMobileToken(email: "jordan.hale@rail.test", code: "000000", deviceName: nil)
                XCTFail("expected invalid_code")
            } catch let failure as RailFailure {
                XCTAssertEqual(failure.code, "invalid_code")
            }
        }
        do {
            _ = try await client.createMobileToken(email: "jordan.hale@rail.test", code: MockRailClient.exampleCode, deviceName: nil)
            XCTFail("expected rate_limited")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.code, "rate_limited")
            XCTAssertEqual(failure.statusCode, 429)
        }
    }
}
