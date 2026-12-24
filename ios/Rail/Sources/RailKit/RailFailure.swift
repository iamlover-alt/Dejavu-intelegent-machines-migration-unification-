import Foundation
import RailAPI

/// POST /api/auth/mobile-token is tagged x-status: pending-merge. The live server does not serve it
/// until ops-hub PR #1 is merged and deployed. This is not a Rail error envelope.
public struct ProposedOperation: Error, Equatable, Sendable, LocalizedError {
    public var operationID: String
    public var path: String
    public var message: String

    public static let mobileToken = ProposedOperation(
        operationID: "createMobileToken",
        path: "/api/auth/mobile-token",
        message: "POST /api/auth/mobile-token is marked x-status: pending-merge and is not called in this build."
    )

    public var errorDescription: String? { message }
}

/// A failed Rail call. The body is `{ "error": { "code", "message", "fields"? } }`.
public struct RailFailure: Error, Equatable, Sendable, LocalizedError {
    public var statusCode: Int?
    public var code: String?
    public var message: String
    public var fields: [String: String]

    public init(statusCode: Int?, code: String?, message: String, fields: [String: String] = [:]) {
        self.statusCode = statusCode
        self.code = code
        self.message = message
        self.fields = fields
    }

    public var errorDescription: String? { message }

    public static func decoded(statusCode: Int, envelope: Components.Schemas.ErrorEnvelope) -> RailFailure {
        RailFailure(
            statusCode: statusCode,
            code: envelope.error.code,
            message: envelope.error.message,
            fields: envelope.error.fields?.additionalProperties ?? [:]
        )
    }
}
