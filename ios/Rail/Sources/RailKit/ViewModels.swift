import Foundation
import RailAPI

public struct RailQueueState: Equatable, Sendable {
    public static let pageSize = 25

    public enum Phase: Equatable, Sendable {
        case idle
        case loading
        case loaded
        case failed
    }

    public var phase: Phase
    public var requests: [Components.Schemas.Request]
    public var page: Int
    public var total: Int
    public var failure: RailFailure?

    public var isLoading: Bool { phase == .loading }
    public var canLoadMore: Bool { requests.count < total && !isLoading }

    public static let empty = RailQueueState(phase: .idle, requests: [], page: 1, total: 0, failure: nil)
}

public enum RailQueueAction: Equatable, Sendable {
    case loadStarted
    case loaded([Components.Schemas.Request], page: Int, total: Int, appending: Bool)
    case failed(RailFailure)
}

public enum RailQueueReducer {
    public static func reduce(_ state: RailQueueState, _ action: RailQueueAction) -> RailQueueState {
        var state = state
        switch action {
        case .loadStarted:
            state.phase = .loading
            state.failure = nil
        case .loaded(let requests, let page, let total, let appending):
            state.phase = .loaded
            state.failure = nil
            state.page = page
            state.total = total
            state.requests = appending ? state.requests + requests : requests
        case .failed(let failure):
            state.phase = .failed
            state.failure = failure
        }
        return state
    }
}

public enum RailQueueLoader {
    public static func refresh(_ client: any RailClient) async -> [RailQueueAction] {
        await load(client, page: 1, appending: false)
    }

    public static func loadMore(_ state: RailQueueState, client: any RailClient) async -> [RailQueueAction] {
        guard state.canLoadMore else { return [] }
        return await load(client, page: state.page + 1, appending: true)
    }

    private static func load(_ client: any RailClient, page: Int, appending: Bool) async -> [RailQueueAction] {
        var actions: [RailQueueAction] = [.loadStarted]
        do {
            let envelope = try await client.listRequests(lane: .desk, page: page, pageSize: RailQueueState.pageSize)
            actions.append(.loaded(envelope.data, page: envelope.meta.page, total: envelope.meta.total, appending: appending))
        } catch let failure as RailFailure {
            actions.append(.failed(failure))
        } catch {
            actions.append(.failed(RailFailure(statusCode: nil, code: nil, message: error.localizedDescription)))
        }
        return actions
    }
}

public struct RailApprovalsState: Equatable, Sendable {
    public enum Phase: Equatable, Sendable {
        case idle
        case loading
        case loaded
        case confirmingApprove(id: String)
        case confirmingReject(id: String)
        case submitting(id: String)
        case failed
    }

    public var phase: Phase
    public var requests: [Components.Schemas.Request]
    public var total: Int
    public var note: String
    public var failure: RailFailure?
    public var lastDecision: Components.Schemas.RequestDetail?

    public var isLoading: Bool { phase == .loading }

    public var isInFlight: Bool {
        if case .submitting = phase { return true }
        return false
    }

    public var decisionsEnabled: Bool { !isLoading && !isInFlight }

    public static let empty = RailApprovalsState(
        phase: .idle,
        requests: [],
        total: 0,
        note: "",
        failure: nil,
        lastDecision: nil
    )
}

public enum RailApprovalsAction: Equatable, Sendable {
    case loadStarted
    case loaded([Components.Schemas.Request], total: Int)
    case confirmApprove(id: String)
    case confirmReject(id: String)
    case cancelConfirmation
    case editNote(String)
    case submitStarted(id: String)
    case decided(Components.Schemas.RequestDetail)
    case failed(RailFailure)
}

public enum RailApprovalsReducer {
    public static func reduce(_ state: RailApprovalsState, _ action: RailApprovalsAction) -> RailApprovalsState {
        var state = state
        switch action {
        case .loadStarted:
            state.phase = .loading
            state.failure = nil
        case .loaded(let requests, let total):
            state.phase = .loaded
            state.requests = requests
            state.total = total
            state.failure = nil
        case .confirmApprove(let id):
            state.phase = .confirmingApprove(id: id)
            state.note = ""
            state.failure = nil
        case .confirmReject(let id):
            state.phase = .confirmingReject(id: id)
            state.note = ""
            state.failure = nil
        case .cancelConfirmation:
            if !state.isInFlight {
                state.phase = .loaded
            }
        case .editNote(let note):
            state.note = note
        case .submitStarted(let id):
            state.phase = .submitting(id: id)
            state.failure = nil
        case .decided(let detail):
            state.phase = .loaded
            state.failure = nil
            state.lastDecision = detail
            state.note = ""
            state.requests.removeAll { $0.id == detail.request.id }
            state.total = state.requests.count
        case .failed(let failure):
            state.phase = .failed
            state.failure = failure
        }
        return state
    }
}

public enum RailApprovalsLoader {
    public static func refresh(_ client: any RailClient) async -> [RailApprovalsAction] {
        var actions: [RailApprovalsAction] = [.loadStarted]
        do {
            let envelope = try await client.listRequests(lane: .approvals, page: 1, pageSize: 100)
            actions.append(.loaded(envelope.data, total: envelope.meta.total))
        } catch let failure as RailFailure {
            actions.append(.failed(failure))
        } catch {
            actions.append(.failed(RailFailure(statusCode: nil, code: nil, message: error.localizedDescription)))
        }
        return actions
    }

    public static func approve(_ state: RailApprovalsState, client: any RailClient) async -> [RailApprovalsAction] {
        guard case .confirmingApprove(let id) = state.phase else { return [] }
        return await decide(id: id, note: state.note, kind: .approve, client: client)
    }

    public static func reject(_ state: RailApprovalsState, client: any RailClient) async -> [RailApprovalsAction] {
        guard case .confirmingReject(let id) = state.phase else { return [] }
        let note = state.note.trimmingCharacters(in: .whitespacesAndNewlines)
        if note.isEmpty {
            return [
                .failed(
                    RailFailure(statusCode: 400, code: "invalid_body", message: "A note is required to return a request.")
                )
            ]
        }
        return await decide(id: id, note: note, kind: .reject, client: client)
    }

    private enum Kind {
        case approve
        case reject
    }

    private static func decide(
        id: String,
        note: String,
        kind: Kind,
        client: any RailClient
    ) async -> [RailApprovalsAction] {
        var actions: [RailApprovalsAction] = [.submitStarted(id: id)]
        do {
            let detail: Components.Schemas.RequestDetail
            switch kind {
            case .approve:
                let trimmed = note.trimmingCharacters(in: .whitespacesAndNewlines)
                detail = try await client.approveRequest(id: id, note: trimmed.isEmpty ? nil : trimmed)
            case .reject:
                detail = try await client.rejectRequest(id: id, note: note)
            }
            actions.append(.decided(detail))
        } catch let failure as RailFailure {
            actions.append(.failed(failure))
        } catch {
            actions.append(.failed(RailFailure(statusCode: nil, code: nil, message: error.localizedDescription)))
        }
        return actions
    }
}

public struct RailDetailState: Equatable, Sendable {
    public enum Phase: Equatable, Sendable {
        case idle
        case loading
        case loaded
        case confirmingApprove
        case confirmingReject
        case submitting
        case failed
    }

    public var phase: Phase
    public var detail: Components.Schemas.RequestDetail?
    public var note: String
    public var failure: RailFailure?

    public var isInFlight: Bool { phase == .submitting }
    public var decisionsEnabled: Bool { phase != .loading && !isInFlight }

    public static let empty = RailDetailState(phase: .idle, detail: nil, note: "", failure: nil)
}

public enum RailDetailAction: Equatable, Sendable {
    case loadStarted
    case loaded(Components.Schemas.RequestDetail)
    case confirmApprove
    case confirmReject
    case cancelConfirmation
    case editNote(String)
    case submitStarted
    case decided(Components.Schemas.RequestDetail)
    case failed(RailFailure)
}

public enum RailDetailReducer {
    public static func reduce(_ state: RailDetailState, _ action: RailDetailAction) -> RailDetailState {
        var state = state
        switch action {
        case .loadStarted:
            state.phase = .loading
            state.failure = nil
        case .loaded(let detail):
            state.phase = .loaded
            state.detail = detail
            state.failure = nil
        case .confirmApprove:
            state.phase = .confirmingApprove
            state.note = ""
            state.failure = nil
        case .confirmReject:
            state.phase = .confirmingReject
            state.note = ""
            state.failure = nil
        case .cancelConfirmation:
            if !state.isInFlight {
                state.phase = .loaded
            }
        case .editNote(let note):
            state.note = note
        case .submitStarted:
            state.phase = .submitting
            state.failure = nil
        case .decided(let detail):
            state.phase = .loaded
            state.detail = detail
            state.note = ""
            state.failure = nil
        case .failed(let failure):
            state.phase = .failed
            state.failure = failure
        }
        return state
    }
}

public enum RailDetailLoader {
    public static func refresh(id: String, client: any RailClient) async -> [RailDetailAction] {
        var actions: [RailDetailAction] = [.loadStarted]
        do {
            actions.append(.loaded(try await client.getRequest(id: id)))
        } catch let failure as RailFailure {
            actions.append(.failed(failure))
        } catch {
            actions.append(.failed(RailFailure(statusCode: nil, code: nil, message: error.localizedDescription)))
        }
        return actions
    }

    public static func approve(_ state: RailDetailState, id: String, client: any RailClient) async -> [RailDetailAction] {
        guard state.phase == .confirmingApprove else { return [] }
        return await decide(id: id, note: state.note, kind: .approve, client: client)
    }

    public static func reject(_ state: RailDetailState, id: String, client: any RailClient) async -> [RailDetailAction] {
        guard state.phase == .confirmingReject else { return [] }
        let note = state.note.trimmingCharacters(in: .whitespacesAndNewlines)
        if note.isEmpty {
            return [
                .failed(
                    RailFailure(statusCode: 400, code: "invalid_body", message: "A note is required to return a request.")
                )
            ]
        }
        return await decide(id: id, note: note, kind: .reject, client: client)
    }

    private enum Kind { case approve, reject }

    private static func decide(
        id: String,
        note: String,
        kind: Kind,
        client: any RailClient
    ) async -> [RailDetailAction] {
        var actions: [RailDetailAction] = [.submitStarted]
        do {
            let detail: Components.Schemas.RequestDetail
            switch kind {
            case .approve:
                let trimmed = note.trimmingCharacters(in: .whitespacesAndNewlines)
                detail = try await client.approveRequest(id: id, note: trimmed.isEmpty ? nil : trimmed)
            case .reject:
                detail = try await client.rejectRequest(id: id, note: note)
            }
            actions.append(.decided(detail))
        } catch let failure as RailFailure {
            actions.append(.failed(failure))
        } catch {
            actions.append(.failed(RailFailure(statusCode: nil, code: nil, message: error.localizedDescription)))
        }
        return actions
    }
}

public struct RailOverviewState: Equatable, Sendable {
    public enum Phase: Equatable, Sendable {
        case idle
        case loading
        case loaded
        case failed
    }

    public var phase: Phase
    public var report: Components.Schemas.OverviewData?
    public var failure: RailFailure?

    public static let empty = RailOverviewState(phase: .idle, report: nil, failure: nil)
}

public enum RailOverviewAction: Equatable, Sendable {
    case loadStarted
    case loaded(Components.Schemas.OverviewData)
    case failed(RailFailure)
}

public enum RailOverviewReducer {
    public static func reduce(_ state: RailOverviewState, _ action: RailOverviewAction) -> RailOverviewState {
        switch action {
        case .loadStarted:
            return RailOverviewState(phase: .loading, report: state.report, failure: nil)
        case .loaded(let report):
            return RailOverviewState(phase: .loaded, report: report, failure: nil)
        case .failed(let failure):
            return RailOverviewState(phase: .failed, report: state.report, failure: failure)
        }
    }
}

public enum RailOverviewLoader {
    public static func refresh(_ client: any RailClient) async -> [RailOverviewAction] {
        var actions: [RailOverviewAction] = [.loadStarted]
        do {
            actions.append(.loaded(try await client.overview(staleDays: nil)))
        } catch let failure as RailFailure {
            actions.append(.failed(failure))
        } catch {
            actions.append(.failed(RailFailure(statusCode: nil, code: nil, message: error.localizedDescription)))
        }
        return actions
    }
}

public struct RailSignInState: Equatable, Sendable {
    public enum Step: Equatable, Sendable {
        case email
        case code
        case succeeded(name: String)
        case failed
    }

    public var email: String
    public var code: String
    public var deviceName: String
    public var step: Step
    public var failure: RailFailure?
    public var proposedMessage: String?
    /// Set only after a successful exchange. The app stores both in the Keychain and does not log them.
    public var token: String?
    public var tokenId: String?

    public static let empty = RailSignInState(
        email: "",
        code: "",
        deviceName: "iPhone",
        step: .email,
        failure: nil,
        proposedMessage: nil,
        token: nil,
        tokenId: nil
    )
}

public enum RailSignInAction: Equatable, Sendable {
    case editEmail(String)
    case editCode(String)
    case editDeviceName(String)
    case continueToCode
    case submitStarted
    case succeeded(token: String, tokenId: String, name: String)
    case failed(RailFailure)
    case proposed(String)
}

public enum RailSignInReducer {
    public static func reduce(_ state: RailSignInState, _ action: RailSignInAction) -> RailSignInState {
        var state = state
        switch action {
        case .editEmail(let email):
            state.email = email
            if state.step == .failed {
                state.step = .email
                state.failure = nil
                state.proposedMessage = nil
            }
        case .editCode(let code):
            state.code = code
            if state.step == .failed {
                state.step = .code
                state.failure = nil
                state.proposedMessage = nil
            }
        case .editDeviceName(let name):
            state.deviceName = name
        case .continueToCode:
            state.step = .code
            state.failure = nil
            state.proposedMessage = nil
        case .submitStarted:
            state.failure = nil
            state.proposedMessage = nil
            state.token = nil
            state.tokenId = nil
        case .succeeded(let token, let tokenId, let name):
            state.step = .succeeded(name: name)
            state.token = token
            state.tokenId = tokenId
            state.failure = nil
            state.proposedMessage = nil
        case .failed(let failure):
            state.step = .failed
            state.failure = failure
            state.token = nil
            state.tokenId = nil
        case .proposed(let message):
            state.step = .failed
            state.proposedMessage = message
            state.failure = nil
            state.token = nil
            state.tokenId = nil
        }
        return state
    }
}

public enum RailSignInLoader {
    public static func submit(
        _ state: RailSignInState,
        client: any RailClient,
        mobileTokenExchangeEnabled: Bool
    ) async -> [RailSignInAction] {
        let email = state.email.trimmingCharacters(in: .whitespacesAndNewlines)
        if !email.contains("@") || !email.contains(".") {
            return [.failed(RailFailure(statusCode: nil, code: nil, message: "Enter the email address Rail uses for sign-in."))]
        }
        if state.code.range(of: #"^\d{6}$"#, options: .regularExpression) == nil {
            return [.failed(RailFailure(statusCode: nil, code: nil, message: "Enter the 6-digit code."))]
        }
        if !mobileTokenExchangeEnabled {
            return [.proposed(ProposedOperation.mobileToken.message)]
        }
        var actions: [RailSignInAction] = [.submitStarted]
        do {
            let device = state.deviceName.trimmingCharacters(in: .whitespacesAndNewlines)
            let issued = try await client.createMobileToken(
                email: email,
                code: state.code,
                deviceName: device.isEmpty ? nil : device
            )
            actions.append(.succeeded(token: issued.token, tokenId: issued.tokenId, name: issued.user.name))
        } catch let proposed as ProposedOperation {
            actions.append(.proposed(proposed.message))
        } catch let failure as RailFailure {
            actions.append(.failed(signInFailure(failure)))
        } catch {
            actions.append(.failed(RailFailure(statusCode: nil, code: nil, message: error.localizedDescription)))
        }
        return actions
    }

    /// Plain wording for the sign-in screen. The status code and the Rail error code are kept.
    static func signInFailure(_ failure: RailFailure) -> RailFailure {
        var shown = failure
        switch failure.code {
        case "invalid_code":
            shown.message = "That code is wrong or has expired. Check the 6 digits, or ask for a new code."
        case "invalid_body":
            shown.message = "Enter your email and the 6-digit code."
        case "rate_limited":
            shown.message = "Too many attempts. Wait a few minutes, then try again."
        default:
            break
        }
        return shown
    }
}
