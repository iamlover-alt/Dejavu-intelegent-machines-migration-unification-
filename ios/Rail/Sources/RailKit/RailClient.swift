import Foundation
import RailAPI

@_exported import RailAPI

extension Components.Schemas.RequestDetail {
    /// The request half of the `allOf` detail schema.
    public var request: Components.Schemas.Request { value1 }

    /// The activity log. Present on detail, create, update, comment, approve, and reject.
    public var activities: [Components.Schemas.Activity] { value2.activities }
}

/// App-facing Rail API. Calls go through the generated client.
public protocol RailClient: Sendable {
    func listRequests(
        lane: Operations.ListRequests.Input.Query.LanePayload,
        page: Int?,
        pageSize: Int?
    ) async throws -> Components.Schemas.RequestListEnvelope

    func getRequest(id: String) async throws -> Components.Schemas.RequestDetail

    func approveRequest(id: String, note: String?) async throws -> Components.Schemas.RequestDetail

    func rejectRequest(id: String, note: String) async throws -> Components.Schemas.RequestDetail

    func overview(staleDays: Int?) async throws -> Components.Schemas.OverviewData

    /// Proposed. `LiveRailClient` throws `ProposedOperation` unless the exchange flag is on.
    func createMobileToken(email: String, code: String, deviceName: String?) async throws -> Components.Schemas.MobileTokenData

    /// `DELETE /api/sessions/{id}`. This is how a device revokes its own mobile token.
    /// `POST /api/auth/logout` is cookie-only and is not a client call.
    func revokeSession(id: String) async throws
}
