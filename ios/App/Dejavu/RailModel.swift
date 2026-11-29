import Foundation
import RailKit

@MainActor
final class RailModel: ObservableObject {
    @Published var mobileTokenExchangeEnabled = false
    @Published var queue = RailQueueState.empty
    @Published var approvals = RailApprovalsState.empty
    @Published var overview = RailOverviewState.empty
    @Published var hasSession = false

    let tokenStore: any RailTokenStore
    private var clientCache: (any RailClient)?

    init(tokenStore: (any RailTokenStore)? = nil) {
        if let tokenStore {
            self.tokenStore = tokenStore
        } else {
            self.tokenStore = KeychainRailTokenStore()
        }
        refreshTokenPresence()
    }

    /// The app stays on the mock until `POST /api/auth/mobile-token` ships. There is no live mode and no pasted admin token.
    func client() -> any RailClient {
        if let clientCache {
            return clientCache
        }
        let made = MockRailClient()
        clientCache = made
        return made
    }

    func applySettings() async {
        clientCache = nil
        refreshTokenPresence()
        await refreshQueue()
        await refreshApprovals()
        await refreshOverview()
    }

    func refreshTokenPresence() {
        let stored = try? tokenStore.load()
        hasSession = stored?.tokenId.isEmpty == false
    }

    func clearSession() {
        try? tokenStore.clear()
        refreshTokenPresence()
    }

    func storeIssuedCredential(token: String, tokenId: String) {
        try? tokenStore.save(RailDeviceCredential(token: token, tokenId: tokenId))
        refreshTokenPresence()
    }

    /// Revokes the device session with `DELETE /api/sessions/{tokenId}`. Does not call cookie logout.
    func signOut() async {
        if let tokenId = (try? tokenStore.load())?.tokenId, !tokenId.isEmpty {
            try? await client().revokeSession(id: tokenId)
        }
        clearSession()
    }

    func refreshQueue() async {
        let actions = await RailQueueLoader.refresh(client())
        apply(actions, to: &queue, RailQueueReducer.reduce)
    }

    func loadMoreQueue() async {
        let actions = await RailQueueLoader.loadMore(queue, client: client())
        apply(actions, to: &queue, RailQueueReducer.reduce)
    }

    func refreshApprovals() async {
        let actions = await RailApprovalsLoader.refresh(client())
        apply(actions, to: &approvals, RailApprovalsReducer.reduce)
    }

    func beginApprove(_ id: String) {
        approvals = RailApprovalsReducer.reduce(approvals, .confirmApprove(id: id))
    }

    func beginReject(_ id: String) {
        approvals = RailApprovalsReducer.reduce(approvals, .confirmReject(id: id))
    }

    func editApprovalNote(_ note: String) {
        approvals = RailApprovalsReducer.reduce(approvals, .editNote(note))
    }

    func cancelApproval() {
        approvals = RailApprovalsReducer.reduce(approvals, .cancelConfirmation)
    }

    func submitApproval() async {
        guard case .confirmingApprove(let id) = approvals.phase else { return }
        let snapshot = approvals
        approvals = RailApprovalsReducer.reduce(approvals, .submitStarted(id: id))
        let actions = await RailApprovalsLoader.approve(snapshot, client: client())
        applyDecision(actions)
    }

    func submitRejection() async {
        guard case .confirmingReject(let id) = approvals.phase else { return }
        let snapshot = approvals
        let note = approvals.note.trimmingCharacters(in: .whitespacesAndNewlines)
        if note.isEmpty {
            approvals = RailApprovalsReducer.reduce(
                approvals,
                .failed(RailFailure(statusCode: 400, code: "invalid_body", message: "A note is required to return a request."))
            )
            return
        }
        approvals = RailApprovalsReducer.reduce(approvals, .submitStarted(id: id))
        let actions = await RailApprovalsLoader.reject(snapshot, client: client())
        applyDecision(actions)
    }

    func refreshOverview() async {
        let actions = await RailOverviewLoader.refresh(client())
        apply(actions, to: &overview, RailOverviewReducer.reduce)
    }

    private func applyDecision(_ actions: [RailApprovalsAction]) {
        for action in actions {
            if case .submitStarted = action { continue }
            approvals = RailApprovalsReducer.reduce(approvals, action)
        }
    }

    private func apply<State, Action>(
        _ actions: [Action],
        to state: inout State,
        _ reducer: (State, Action) -> State
    ) {
        for action in actions {
            state = reducer(state, action)
        }
    }
}
