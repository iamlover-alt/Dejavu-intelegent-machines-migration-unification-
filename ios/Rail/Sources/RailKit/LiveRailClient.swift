import Foundation
import OpenAPIRuntime
import OpenAPIURLSession
import RailAPI

/// Generated client for Rail. Authenticated calls send `Authorization: Bearer` from the token store.
/// The token is never logged. `POST /api/auth/mobile-token` is not called unless the exchange flag is on.
public final class LiveRailClient: RailClient, @unchecked Sendable {
    private let client: Client
    private let configuration: RailConfiguration
    private let log: any RailLog

    public init(
        baseURL: URL = RailConfiguration.production,
        tokenStore: any RailTokenStore = InMemoryRailTokenStore(),
        configuration: RailConfiguration? = nil,
        log: any RailLog = StandardRailLog(),
        transport: (any ClientTransport)? = nil
    ) {
        let configuration = configuration ?? RailConfiguration(baseURL: baseURL)
        self.configuration = configuration
        self.log = log
        client = Client(
            serverURL: configuration.baseURL,
            configuration: .init(dateTranscoder: RailDateTranscoder()),
            transport: transport ?? URLSessionTransport(),
            middlewares: [
                RailMiddleware(
                    tokenStore: tokenStore,
                    exchangeEnabled: configuration.mobileTokenExchangeEnabled,
                    log: log
                )
            ]
        )
    }

    public func listRequests(
        lane: Operations.ListRequests.Input.Query.LanePayload,
        page: Int?,
        pageSize: Int?
    ) async throws -> Components.Schemas.RequestListEnvelope {
        let output = try await unwrapping {
            // Lane sets the caller filter. Do not also send ownerId, approverId, requesterEmail, stage, or attention.
            try await client.listRequests(.init(query: .init(lane: lane, page: page, pageSize: pageSize)))
        }
        switch output {
        case .ok(let ok):
            return try ok.body.json
        case .badRequest(let response):
            try fail(400, try response.body.json)
        case .unauthorized(let response):
            try fail(401, try response.body.json)
        case .undocumented(let statusCode, let payload):
            try await failUndocumented(statusCode, payload)
        }
    }

    public func getRequest(id: String) async throws -> Components.Schemas.RequestDetail {
        let output = try await unwrapping {
            try await client.getRequest(.init(path: .init(id: id)))
        }
        switch output {
        case .ok(let ok):
            return try ok.body.json.data
        case .unauthorized(let response):
            try fail(401, try response.body.json)
        case .notFound(let response):
            try fail(404, try response.body.json)
        case .undocumented(let statusCode, let payload):
            try await failUndocumented(statusCode, payload)
        }
    }

    public func approveRequest(id: String, note: String?) async throws -> Components.Schemas.RequestDetail {
        let trimmed = note?.trimmingCharacters(in: .whitespacesAndNewlines)
        let body: Operations.ApproveRequest.Input.Body? = (trimmed?.isEmpty == false) ? .json(.init(note: trimmed)) : nil
        let output = try await unwrapping {
            try await client.approveRequest(.init(path: .init(id: id), body: body))
        }
        switch output {
        case .ok(let ok):
            return try ok.body.json.data
        case .badRequest(let response):
            try fail(400, try response.body.json)
        case .unauthorized(let response):
            try fail(401, try response.body.json)
        case .forbidden(let response):
            try fail(403, try response.body.json)
        case .notFound(let response):
            try fail(404, try response.body.json)
        case .undocumented(let statusCode, let payload):
            try await failUndocumented(statusCode, payload)
        }
    }

    public func rejectRequest(id: String, note: String) async throws -> Components.Schemas.RequestDetail {
        let output = try await unwrapping {
            try await client.rejectRequest(.init(path: .init(id: id), body: .json(.init(note: note))))
        }
        switch output {
        case .ok(let ok):
            return try ok.body.json.data
        case .badRequest(let response):
            try fail(400, try response.body.json)
        case .unauthorized(let response):
            try fail(401, try response.body.json)
        case .forbidden(let response):
            try fail(403, try response.body.json)
        case .notFound(let response):
            try fail(404, try response.body.json)
        case .undocumented(let statusCode, let payload):
            try await failUndocumented(statusCode, payload)
        }
    }

    public func overview(staleDays: Int?) async throws -> Components.Schemas.OverviewData {
        let output = try await unwrapping {
            try await client.getOverviewReport(.init(query: .init(staleDays: staleDays)))
        }
        switch output {
        case .ok(let ok):
            return try ok.body.json.data
        case .unauthorized(let response):
            try fail(401, try response.body.json)
        case .undocumented(let statusCode, let payload):
            try await failUndocumented(statusCode, payload)
        }
    }

    public func revokeSession(id: String) async throws {
        let output = try await unwrapping {
            try await client.revokeSession(.init(path: .init(id: id)))
        }
        switch output {
        case .ok(let ok):
            _ = try ok.body.json
        case .unauthorized(let response):
            try fail(401, try response.body.json)
        case .forbidden(let response):
            try fail(403, try response.body.json)
        case .notFound(let response):
            try fail(404, try response.body.json)
        case .undocumented(let statusCode, let payload):
            try await failUndocumented(statusCode, payload)
        }
    }

    public func createMobileToken(
        email: String,
        code: String,
        deviceName: String?
    ) async throws -> Components.Schemas.MobileTokenData {
        guard configuration.mobileTokenExchangeEnabled else {
            log.log("createMobileToken skipped, exchange flag is off")
            throw ProposedOperation.mobileToken
        }
        let output = try await unwrapping {
            try await client.createMobileToken(
                .init(body: .json(.init(email: email, code: code, deviceName: Self.optionalDeviceName(deviceName))))
            )
        }
        switch output {
        case .created(let created):
            return try created.body.json.data
        case .badRequest(let response):
            // 400 invalid_body (or invalid_json).
            try fail(400, try response.body.json)
        case .unauthorized(let response):
            // 401 invalid_code: wrong, expired, or already-used code, or an email not on the roster.
            try fail(401, try response.body.json)
        case .forbidden(let response):
            try fail(403, try response.body.json)
        case .tooManyRequests(let response):
            try fail(429, try response.body.json)
        case .undocumented(let statusCode, let payload):
            try await failUndocumented(statusCode, payload)
        }
    }

    /// device_name is optional. A blank value is omitted so the server falls back to the User-Agent.
    private static func optionalDeviceName(_ name: String?) -> String? {
        guard let trimmed = name?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty else {
            return nil
        }
        return trimmed
    }

    private func fail(_ status: Int, _ envelope: Components.Schemas.ErrorEnvelope) throws -> Never {
        let failure = RailFailure.decoded(statusCode: status, envelope: envelope)
        log.log("code=\(failure.code ?? "-") status=\(status)")
        throw failure
    }

    private func failUndocumented(_ status: Int, _ payload: OpenAPIRuntime.UndocumentedPayload) async throws -> Never {
        let data = try await Data(collecting: payload.body ?? HTTPBody(), upTo: 1_000_000)
        if let envelope = try? JSONDecoder().decode(Components.Schemas.ErrorEnvelope.self, from: data) {
            try fail(status, envelope)
        }
        throw RailFailure(statusCode: status, code: nil, message: "Unexpected response status \(status).")
    }

    private func unwrapping<T>(_ operation: () async throws -> T) async throws -> T {
        do {
            return try await operation()
        } catch let proposed as ProposedOperation {
            throw proposed
        } catch let failure as RailFailure {
            throw failure
        } catch let error as ClientError {
            if let proposed = error.underlyingError as? ProposedOperation {
                throw proposed
            }
            if let failure = error.underlyingError as? RailFailure {
                throw failure
            }
            throw RailFailure(statusCode: nil, code: nil, message: error.causeDescription)
        }
    }
}

/// Response `dueDate` values are ISO-8601 date-time, including fractional seconds.
/// A `YYYY-MM-DD` string is not a response value and does not decode.
struct RailDateTranscoder: DateTranscoder {
    private static let fractional = ISO8601DateTranscoder.iso8601WithFractionalSeconds
    private static let wholeSeconds = ISO8601DateTranscoder.iso8601

    func encode(_ date: Date) throws -> String {
        try Self.fractional.encode(date)
    }

    func decode(_ dateString: String) throws -> Date {
        if let parsed = try? Self.fractional.decode(dateString) {
            return parsed
        }
        return try Self.wholeSeconds.decode(dateString)
    }
}
