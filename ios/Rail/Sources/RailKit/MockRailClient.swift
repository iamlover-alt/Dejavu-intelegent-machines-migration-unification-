import Foundation
import RailAPI

/// In-process stand-in for Rail. Fixture data follows the vendored contract. It does not open a network connection.
public actor MockRailClient: RailClient {
    /// The signed-in person the desk and approvals lanes are scoped to.
    public static let callerID = "cluserapprover0001"

    /// The 6-digit code from the OpenAPI example for `POST /api/auth/mobile-token`. Not a live credential.
    public static let exampleCode = "482193"

    /// Returned by the mock exchange. Not a live credential.
    public static let mockToken = "mock-mobile-token"

    /// Session id returned with the mock mobile token. `DELETE /api/sessions/{id}` uses it.
    public static let mockTokenId = "clsessjordanphone01"

    public private(set) var approveCalls = 0
    public private(set) var rejectCalls = 0
    public private(set) var mobileTokenCalls = 0

    private var records: [Record]
    private var failedCodes = 0
    private let now: Date

    public init(now: Date? = nil) {
        let now = now ?? RailFixtures.clock
        self.now = now
        records = RailFixtures.records(now: now)
    }

    public func listRequests(
        lane: Operations.ListRequests.Input.Query.LanePayload,
        page: Int?,
        pageSize: Int?
    ) async throws -> Components.Schemas.RequestListEnvelope {
        let page = page ?? 1
        let pageSize = pageSize ?? 25
        if page < 1 {
            throw RailFailure(statusCode: 400, code: "invalid_filter", message: "page must be at least 1.")
        }
        if pageSize < 1 || pageSize > 100 {
            throw RailFailure(statusCode: 400, code: "invalid_filter", message: "pageSize must be from 1 to 100.")
        }
        let matched = records
            .map { flagged($0.request) }
            .filter { matches($0, lane: lane) }
            .sorted { lhs, rhs in
                if lhs.updatedAt != rhs.updatedAt { return lhs.updatedAt > rhs.updatedAt }
                return lhs.number > rhs.number
            }
        let start = (page - 1) * pageSize
        let window = start < matched.count ? Array(matched.dropFirst(start).prefix(pageSize)) : []
        return Components.Schemas.RequestListEnvelope(
            data: window.map { listed($0) },
            meta: .init(page: page, pageSize: pageSize, total: matched.count)
        )
    }

    public func getRequest(id: String) async throws -> Components.Schemas.RequestDetail {
        guard let record = find(id) else {
            throw RailFailure(statusCode: 404, code: "not_found", message: "Request not found.")
        }
        return detail(record)
    }

    public func approveRequest(id: String, note: String?) async throws -> Components.Schemas.RequestDetail {
        approveCalls += 1
        guard let index = indexOf(id) else {
            throw RailFailure(statusCode: 404, code: "not_found", message: "Request not found.")
        }
        var record = records[index]
        if record.request.stage != .waitingOnApproval {
            throw RailFailure(
                statusCode: 400,
                code: "invalid_transition",
                message: "The request must be waiting on approval."
            )
        }
        let callerIsApprover = record.request.approver?.id == Self.callerID
        if !callerIsApprover {
            throw RailFailure(statusCode: 403, code: "forbidden", message: "Only the named approver or an admin can approve.")
        }
        let trimmed = note?.trimmingCharacters(in: .whitespacesAndNewlines)
        let body = (trimmed?.isEmpty == false) ? trimmed! : "Approved."
        record.request.stage = .done
        record.request.approvalStatus = .approved
        record.request.updatedAt = now
        record.request.lastActivityAt = now
        record.activities.append(
            Components.Schemas.Activity(
                id: "clact\(record.request.number)approval",
                _type: .approval,
                body: body,
                createdAt: now,
                actor: RailFixtures.jordanActor
            )
        )
        records[index] = record
        return detail(record)
    }

    public func rejectRequest(id: String, note: String) async throws -> Components.Schemas.RequestDetail {
        rejectCalls += 1
        let trimmed = note.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty {
            throw RailFailure(statusCode: 400, code: "invalid_body", message: "A note is required to return a request.")
        }
        guard let index = indexOf(id) else {
            throw RailFailure(statusCode: 404, code: "not_found", message: "Request not found.")
        }
        var record = records[index]
        if record.request.stage != .waitingOnApproval {
            throw RailFailure(
                statusCode: 400,
                code: "invalid_transition",
                message: "The request must be waiting on approval."
            )
        }
        let callerIsApprover = record.request.approver?.id == Self.callerID
        if !callerIsApprover {
            throw RailFailure(statusCode: 403, code: "forbidden", message: "Only the named approver or an admin can return a request.")
        }
        record.request.stage = .inProgress
        record.request.approvalStatus = .returned
        record.request.updatedAt = now
        record.request.lastActivityAt = now
        record.activities.append(
            Components.Schemas.Activity(
                id: "clact\(record.request.number)rejection",
                _type: .rejection,
                body: trimmed,
                createdAt: now,
                actor: RailFixtures.jordanActor
            )
        )
        records[index] = record
        return detail(record)
    }

    public func overview(staleDays: Int?) async throws -> Components.Schemas.OverviewData {
        let days = staleDays ?? 5
        if days < 1 {
            throw RailFailure(statusCode: 400, code: "invalid_filter", message: "staleDays must be at least 1.")
        }
        let openStages: Set<Components.Schemas.Stage> = [.new, .inProgress, .waitingOnApproval]
        let visible = records.map { flagged($0.request) }
        let open = visible.filter { openStages.contains($0.stage) }
        func count(_ stage: Components.Schemas.Stage) -> Int {
            visible.filter { $0.stage == stage }.count
        }
        var byOwner: [String: (Components.Schemas.User, Int)] = [:]
        for request in open {
            guard let owner = request.owner else { continue }
            var entry = byOwner[owner.id] ?? (owner, 0)
            entry.1 += 1
            byOwner[owner.id] = entry
        }
        var byCategory: [String: Int] = [:]
        for request in open {
            byCategory[request.category.rawValue, default: 0] += 1
        }
        let weekAgo = now.addingTimeInterval(-7 * 24 * 60 * 60)
        let doneThisWeek = visible.filter { $0.stage == .done && $0.updatedAt >= weekAgo }.count
        return Components.Schemas.OverviewData(
            staleDays: days,
            counts: .init(
                open: open.count,
                overdue: open.filter(\.overdue).count,
                waiting: visible.filter { $0.stage == .waitingOnApproval }.count,
                doneThisWeek: doneThisWeek,
                byStage: .init(
                    new: count(.new),
                    inProgress: count(.inProgress),
                    waitingOnApproval: count(.waitingOnApproval),
                    done: count(.done),
                    rejected: count(.rejected),
                    cancelled: count(.cancelled)
                )
            ),
            byOwner: byOwner.values
                .map { Components.Schemas.OwnerOpenCount(id: $0.0.id, name: $0.0.name, email: $0.0.email, open: $0.1) }
                .sorted { $0.name < $1.name },
            unassigned: open.filter { $0.owner == nil }.count,
            byCategory: .init(additionalProperties: byCategory),
            overdue: open.filter(\.overdue).sorted { $0.number > $1.number },
            stale: open.filter(\.stale).sorted { $0.number > $1.number }
        )
    }

    public func createMobileToken(
        email: String,
        code: String,
        deviceName: String?
    ) async throws -> Components.Schemas.MobileTokenData {
        mobileTokenCalls += 1
        // device_name is optional, so a nil or blank value is accepted.
        let normalizedCode = code.filter { !$0.isWhitespace }
        let trimmedEmail = email.trimmingCharacters(in: .whitespacesAndNewlines)
        // A missing email or a code that is not six digits is 400 invalid_body, and is not counted as an attempt.
        if trimmedEmail.isEmpty || normalizedCode.range(of: #"^\d{6}$"#, options: .regularExpression) == nil {
            throw RailFailure(statusCode: 400, code: "invalid_body", message: "Email and a 6-digit code are required.")
        }
        if failedCodes >= 5 {
            throw RailFailure(
                statusCode: 429,
                code: "rate_limited",
                message: "Too many sign-in attempts. Wait a few minutes and try again."
            )
        }
        let inactive = trimmedEmail.caseInsensitiveCompare("inactive.person@rail.test") == .orderedSame
        let knownEmail = inactive || trimmedEmail.caseInsensitiveCompare(RailFixtures.jordan.email) == .orderedSame
        // An unknown email and a wrong code return the same 401 invalid_code.
        guard knownEmail, normalizedCode == Self.exampleCode else {
            failedCodes += 1
            throw RailFailure(statusCode: 401, code: "invalid_code", message: "That code is invalid or has expired.")
        }
        // 403 inactive is returned only after the code matches.
        if inactive {
            throw RailFailure(statusCode: 403, code: "inactive", message: "This account is not active.")
        }
        return Components.Schemas.MobileTokenData(
            token: Self.mockToken,
            tokenId: Self.mockTokenId,
            user: RailFixtures.jordan
        )
    }

    public func revokeSession(id: String) async throws {
        guard id == Self.mockTokenId else {
            throw RailFailure(statusCode: 404, code: "not_found", message: "Session not found.")
        }
    }

    private func matches(
        _ request: Components.Schemas.Request,
        lane: Operations.ListRequests.Input.Query.LanePayload
    ) -> Bool {
        let open = Self.openStages.contains(request.stage)
        switch lane {
        case .desk:
            return request.owner?.id == Self.callerID && open
        case .approvals:
            return request.approver?.id == Self.callerID && request.stage == .waitingOnApproval
        case .opened:
            return request.requester.email.caseInsensitiveCompare(RailFixtures.jordan.email) == .orderedSame && open
        }
    }

    private func flagged(_ request: Components.Schemas.Request) -> Components.Schemas.Request {
        var request = request
        let open = Self.openStages.contains(request.stage)
        if let due = request.dueDate {
            request.overdue = open && due < now
        } else {
            request.overdue = false
        }
        request.stale = open && request.lastActivityAt.addingTimeInterval(5 * 24 * 60 * 60) < now
        return request
    }

    private func listed(_ request: Components.Schemas.Request) -> Components.Schemas.Request {
        var request = request
        request.createdBy = nil
        return request
    }

    private func detail(_ record: Record) -> Components.Schemas.RequestDetail {
        Components.Schemas.RequestDetail(
            value1: flagged(record.request),
            value2: .init(activities: record.activities)
        )
    }

    private func find(_ id: String) -> Record? {
        guard let index = indexOf(id) else { return nil }
        return records[index]
    }

    private func indexOf(_ id: String) -> Int? {
        if let index = records.firstIndex(where: { $0.request.id == id }) {
            return index
        }
        if let index = records.firstIndex(where: { $0.request.key.caseInsensitiveCompare(id) == .orderedSame }) {
            return index
        }
        if let number = Int(id), let index = records.firstIndex(where: { $0.request.number == number }) {
            return index
        }
        return nil
    }

    private static let openStages: Set<Components.Schemas.Stage> = [.new, .inProgress, .waitingOnApproval]
}

fileprivate struct Record {
    var request: Components.Schemas.Request
    var activities: [Components.Schemas.Activity]
}

enum RailFixtures {
    static let clock = date("2026-11-29T12:00:00Z")

    static let jordan = Components.Schemas.User(
        id: MockRailClient.callerID,
        name: "Jordan Hale",
        email: "jordan.hale@rail.test",
        role: .approver,
        title: "Ops",
        active: true
    )

    static let lena = Components.Schemas.User(
        id: "cluserowner0001",
        name: "Lena Ortiz",
        email: "lena.ortiz@rail.test",
        role: .agent,
        title: "Facilities",
        active: true
    )

    static let jordanActor = Components.Schemas.ActivityActor(
        id: jordan.id,
        name: jordan.name,
        email: jordan.email
    )

    static let lenaActor = Components.Schemas.ActivityActor(
        id: lena.id,
        name: lena.name,
        email: lena.email
    )

    fileprivate static func records(now: Date) -> [Record] {
        [
            record(
                number: 1104,
                title: "New hire laptop",
                description: "Sam starts Monday and needs a studio laptop.",
                category: .it,
                priority: .medium,
                stage: .new,
                requesterName: "Sam Patel",
                requesterEmail: "sam.patel@rail.test",
                due: "2026-12-10T00:00:00Z",
                approvalRequired: false,
                approvalStatus: .notRequired,
                owner: jordan,
                approver: nil,
                created: "2026-11-28T16:00:00Z",
                activity: "Opened by Sam Patel. Routed to Jordan Hale.",
                actor: jordanActor
            ),
            record(
                number: 1102,
                title: "Replace the studio door reader",
                description: "The 4th floor reader rejects new badges.",
                category: .it,
                priority: .high,
                stage: .inProgress,
                requesterName: "Alex Nguyen",
                requesterEmail: "alex.nguyen@rail.test",
                due: "2026-12-02T00:00:00Z",
                approvalRequired: false,
                approvalStatus: .notRequired,
                owner: jordan,
                approver: nil,
                created: "2026-11-27T15:00:00Z",
                activity: "Opened by Alex Nguyen. Routed to Jordan Hale.",
                actor: jordanActor
            ),
            record(
                number: 1096,
                title: "Contractor badges for Monday",
                description: "Two contractors need 4th floor access on Monday.",
                category: .facilities,
                priority: .high,
                stage: .waitingOnApproval,
                requesterName: "Alex Nguyen",
                requesterEmail: "alex.nguyen@rail.test",
                due: "2026-11-24T00:00:00Z",
                approvalRequired: true,
                approvalStatus: .pending,
                owner: lena,
                approver: jordan,
                created: "2026-11-10T15:00:00Z",
                activity: "Sent to Jordan Hale for approval.",
                actor: lenaActor
            ),
            record(
                number: 1091,
                title: "Vendor payment for the lens kit",
                description: "The W-9 name should match the invoice.",
                category: .finance,
                priority: .urgent,
                stage: .waitingOnApproval,
                requesterName: "Alex Nguyen",
                requesterEmail: "alex.nguyen@rail.test",
                due: "2026-11-20T00:00:00Z",
                approvalRequired: true,
                approvalStatus: .pending,
                owner: lena,
                approver: jordan,
                created: "2026-11-27T18:00:00Z",
                activity: "Sent to Jordan Hale for approval.",
                actor: lenaActor
            ),
            record(
                number: 1088,
                title: "Badge for the studio",
                description: "Two contractors need 4th floor access on Monday.",
                category: .facilities,
                priority: .high,
                stage: .done,
                requesterName: "Alex Nguyen",
                requesterEmail: "alex.nguyen@rail.test",
                due: "2026-11-24T00:00:00Z",
                approvalRequired: false,
                approvalStatus: .approved,
                owner: lena,
                approver: jordan,
                created: "2026-11-28T15:04:00Z",
                activity: "Opened by Alex Nguyen. Routed to Lena Ortiz.",
                actor: lenaActor
            ),
            record(
                number: 1077,
                title: "Replace the lobby sign",
                description: "The lobby still shows the old studio name.",
                category: .facilities,
                priority: .low,
                stage: .waitingOnApproval,
                requesterName: "Sam Patel",
                requesterEmail: "sam.patel@rail.test",
                due: "2026-12-15T00:00:00Z",
                approvalRequired: true,
                approvalStatus: .pending,
                owner: jordan,
                approver: lena,
                created: "2026-11-26T12:00:00Z",
                activity: "Sent to Lena Ortiz for approval.",
                actor: jordanActor
            ),
        ]
    }

    private static func record(
        number: Int,
        title: String,
        description: String,
        category: Components.Schemas.Category,
        priority: Components.Schemas.Priority,
        stage: Components.Schemas.Stage,
        requesterName: String,
        requesterEmail: String,
        due: String?,
        approvalRequired: Bool,
        approvalStatus: Components.Schemas.ApprovalStatus,
        owner: Components.Schemas.User?,
        approver: Components.Schemas.User?,
        created: String,
        activity: String,
        actor: Components.Schemas.ActivityActor?
    ) -> Record {
        let createdAt = date(created)
        let request = Components.Schemas.Request(
            id: "clreq\(number)",
            number: number,
            key: "R-\(number)",
            title: title,
            description: description,
            category: category,
            priority: priority,
            stage: stage,
            requester: .init(name: requesterName, email: requesterEmail),
            dueDate: due.map(date),
            approvalRequired: approvalRequired,
            approvalStatus: approvalStatus,
            owner: owner,
            approver: approver,
            createdBy: owner,
            createdAt: createdAt,
            updatedAt: createdAt,
            lastActivityAt: createdAt,
            overdue: false,
            stale: false
        )
        let createdActivity = Components.Schemas.Activity(
            id: "clact\(number)created",
            _type: .created,
            body: activity,
            createdAt: createdAt,
            actor: actor
        )
        return Record(request: request, activities: [createdActivity])
    }

    private static func date(_ value: String) -> Date {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        return formatter.date(from: value)!
    }
}
