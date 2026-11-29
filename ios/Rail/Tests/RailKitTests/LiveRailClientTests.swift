import Foundation
import HTTPTypes
import OpenAPIRuntime
import XCTest

@testable import RailKit

final class LiveRailClientTests: XCTestCase {
    func testListSendsBearerAndDoesNotLogTheToken() async throws {
        let transport = ScriptedRailTransport { request, _ in
            XCTAssertEqual(request.headerFields[.authorization], "Bearer secret-token")
            let path = request.path ?? ""
            XCTAssertTrue(path.contains("/api/requests"), path)
            XCTAssertTrue(path.contains("lane=desk"), path)
            XCTAssertFalse(path.contains("ownerId="), path)
            XCTAssertFalse(path.contains("approverId="), path)
            XCTAssertFalse(path.contains("requesterEmail="), path)
            XCTAssertFalse(path.contains("stage="), path)
            XCTAssertFalse(path.contains("attention="), path)
            return (200, Data(Self.listJSON.utf8), "application/json")
        }
        let log = CaptureRailLog()
        let client = LiveRailClient(
            tokenStore: InMemoryRailTokenStore(credential: .init(token: "secret-token", tokenId: "clsess-test")),
            log: log,
            transport: transport
        )
        let page = try await client.listRequests(lane: .desk, page: 1, pageSize: 25)
        XCTAssertEqual(page.meta.total, 1)
        XCTAssertEqual(page.data.first?.key, "R-1048")
        XCTAssertNil(page.data.first?.owner)
        XCTAssertFalse(log.lines.joined().contains("secret-token"))
    }

    func testMissingTokenDoesNotCallTheNetwork() async throws {
        let transport = ScriptedRailTransport { _, _ in
            XCTFail("the request should not be sent")
            return (500, Data(), "application/json")
        }
        let client = LiveRailClient(tokenStore: InMemoryRailTokenStore(), transport: transport)
        do {
            _ = try await client.listRequests(lane: .approvals, page: nil, pageSize: nil)
            XCTFail("expected unauthorized")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.statusCode, 401)
            XCTAssertEqual(failure.code, "unauthorized")
        }
        let sent = await transport.requests
        XCTAssertTrue(sent.isEmpty)
    }

    func testErrorEnvelopeIsTheRailShape() async throws {
        let transport = ScriptedRailTransport { _, _ in
            let payload = #"{"error":{"code":"forbidden","message":"Only the named approver can approve.","fields":{"stage":"waiting"}}}"#
            return (403, Data(payload.utf8), "application/json")
        }
        let client = LiveRailClient(
            tokenStore: InMemoryRailTokenStore(credential: .init(token: "secret-token", tokenId: "clsess-test")),
            transport: transport
        )
        do {
            _ = try await client.approveRequest(id: "R-1048", note: nil)
            XCTFail("expected forbidden")
        } catch let failure as RailFailure {
            XCTAssertEqual(failure.statusCode, 403)
            XCTAssertEqual(failure.code, "forbidden")
            XCTAssertEqual(failure.fields["stage"], "waiting")
        }
    }

    func testMobileTokenIsNotCalledWhileTheFlagIsOff() async throws {
        let transport = ScriptedRailTransport { _, _ in
            XCTFail("the proposed endpoint should not be called")
            return (500, Data(), "application/json")
        }
        let client = LiveRailClient(
            configuration: RailConfiguration(mobileTokenExchangeEnabled: false),
            transport: transport
        )
        do {
            _ = try await client.createMobileToken(email: "alex.nguyen@rail.test", code: "482193", deviceName: "iPhone")
            XCTFail("expected the proposed operation")
        } catch let proposed as ProposedOperation {
            XCTAssertEqual(proposed, .mobileToken)
        }
        let sent = await transport.requests
        XCTAssertTrue(sent.isEmpty)
    }

    func testSignOutDeletesTheSessionAndDoesNotCallLogout() async throws {
        let transport = ScriptedRailTransport { request, _ in
            XCTAssertEqual(request.method, .delete)
            XCTAssertEqual(request.path, "/api/sessions/clsessjordanphone01")
            XCTAssertFalse((request.path ?? "").contains("/api/auth/logout"))
            return (200, Data(#"{"data":{"revoked":true}}"#.utf8), "application/json")
        }
        let client = LiveRailClient(
            tokenStore: InMemoryRailTokenStore(credential: .init(token: "secret-token", tokenId: "clsessjordanphone01")),
            transport: transport
        )
        try await client.revokeSession(id: "clsessjordanphone01")
    }

    private static let listJSON = """
    {"data":[{"id":"clreq1048","number":1048,"key":"R-1048","title":"Badge for the studio","description":"Two contractors need 4th floor access on Monday.","category":"FACILITIES","priority":"HIGH","stage":"NEW","requester":{"name":"Alex Nguyen","email":"alex.nguyen@rail.test"},"dueDate":"2026-11-24T00:00:00Z","approvalRequired":false,"approvalStatus":"NOT_REQUIRED","owner":null,"approver":null,"createdAt":"2026-11-28T15:04:00Z","updatedAt":"2026-11-28T15:04:00Z","lastActivityAt":"2026-11-28T15:04:00Z","overdue":false,"stale":false}],"meta":{"page":1,"pageSize":25,"total":1}}
    """
}

private final class CaptureRailLog: RailLog, @unchecked Sendable {
    private let lock = NSLock()
    private var stored: [String] = []

    var lines: [String] {
        lock.lock()
        defer { lock.unlock() }
        return stored
    }

    func log(_ line: String) {
        lock.lock()
        stored.append(line)
        lock.unlock()
    }
}

private actor ScriptedRailTransport: ClientTransport {
    typealias Handler = @Sendable (HTTPRequest, Data) throws -> (Int, Data, String)

    private let handler: Handler
    private(set) var requests: [HTTPRequest] = []

    init(handler: @escaping Handler) {
        self.handler = handler
    }

    func send(
        _ request: HTTPRequest,
        body: HTTPBody?,
        baseURL: URL,
        operationID: String
    ) async throws -> (HTTPResponse, HTTPBody?) {
        let data = try await Data(collecting: body ?? HTTPBody(), upTo: 1_000_000)
        let (status, payload, contentType) = try handler(request, data)
        requests.append(request)
        var headers = HTTPFields()
        headers[.contentType] = contentType
        return (HTTPResponse(status: .init(code: status), headerFields: headers), HTTPBody(payload))
    }
}
