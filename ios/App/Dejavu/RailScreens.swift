import RailKit
import SwiftUI
#if os(iOS)
import UIKit
#endif

enum RailRoute: Hashable {
    case detail(String)
}

struct RailRootView: View {
    @EnvironmentObject private var model: RailModel
    @State private var section: RailSection = .queue
    @State private var showSettings = false

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                Picker("Section", selection: $section) {
                    ForEach(RailSection.allCases) { item in
                        Text(item.title).tag(item)
                    }
                }
                .pickerStyle(.segmented)
                .padding(.horizontal, 20)
                .padding(.top, 12)
                Group {
                    switch section {
                    case .queue:
                        RailQueueScreen()
                    case .approvals:
                        RailApprovalsScreen()
                    case .overview:
                        RailOverviewScreen()
                    }
                }
            }
            .dejavuScreen()
            .navigationTitle("Rail")
            .navigationBarTitleDisplayMode(.large)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        showSettings = true
                    } label: {
                        Image(systemName: "person.crop.circle")
                    }
                    .accessibilityLabel("Rail settings")
                }
            }
            .sheet(isPresented: $showSettings) {
                RailSettingsView()
                    .environmentObject(model)
            }
            .navigationDestination(for: RailRoute.self) { route in
                switch route {
                case .detail(let id):
                    RailDetailScreen(requestID: id)
                }
            }
        }
    }
}

private enum RailSection: String, CaseIterable, Identifiable {
    case queue
    case approvals
    case overview

    var id: String { rawValue }

    var title: String {
        switch self {
        case .queue: return "Queue"
        case .approvals: return "Approvals"
        case .overview: return "Overview"
        }
    }
}

struct RailQueueScreen: View {
    @EnvironmentObject private var model: RailModel

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                Text("Open requests you own. GET /api/requests?lane=desk.")
                    .font(.subheadline)
                    .foregroundStyle(Theme.ink.opacity(0.72))
                if let failure = model.queue.failure {
                    RailErrorBanner(failure: failure)
                }
                if model.queue.requests.isEmpty {
                    Text(model.queue.isLoading ? "Loading the queue…" : "Nothing in your queue.")
                        .font(.subheadline)
                        .foregroundStyle(Theme.ink.opacity(0.65))
                } else {
                    ForEach(model.queue.requests, id: \.id) { request in
                        NavigationLink(value: RailRoute.detail(request.id)) {
                            RailRequestCard(request: request)
                        }
                        .buttonStyle(.plain)
                    }
                    if model.queue.canLoadMore {
                        Button("Load more") {
                            Task { await model.loadMoreQueue() }
                        }
                        .disabled(model.queue.isLoading)
                    }
                }
            }
            .padding(20)
        }
        .refreshable { await model.refreshQueue() }
        .task { await model.refreshQueue() }
    }
}

struct RailApprovalsScreen: View {
    @EnvironmentObject private var model: RailModel
    @State private var rejecting = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                Text("Waiting on you. Approve closes the request. Reject returns it to the owner and leaves it open.")
                    .font(.subheadline)
                    .foregroundStyle(Theme.ink.opacity(0.72))
                if let failure = model.approvals.failure {
                    RailErrorBanner(failure: failure)
                }
                if model.approvals.requests.isEmpty {
                    Text(model.approvals.isLoading ? "Loading approvals…" : "No approvals waiting on you.")
                        .font(.subheadline)
                        .foregroundStyle(Theme.ink.opacity(0.65))
                } else {
                    ForEach(model.approvals.requests, id: \.id) { request in
                        VStack(alignment: .leading, spacing: 10) {
                            NavigationLink(value: RailRoute.detail(request.id)) {
                                RailRequestCard(request: request)
                            }
                            .buttonStyle(.plain)
                            HStack(spacing: 10) {
                                Button("Approve") {
                                    rejecting = false
                                    model.beginApprove(request.id)
                                }
                                    .buttonStyle(.borderedProminent)
                                    .tint(Theme.pine)
                                    .disabled(!model.approvals.decisionsEnabled)
                                    .accessibilityLabel("Approve \(request.key)")
                                Button("Reject") {
                                    rejecting = true
                                    model.beginReject(request.id)
                                }
                                    .buttonStyle(.bordered)
                                    .tint(Theme.clay)
                                    .disabled(!model.approvals.decisionsEnabled)
                                    .accessibilityLabel("Reject \(request.key)")
                            }
                        }
                    }
                }
            }
            .padding(20)
        }
        .refreshable { await model.refreshApprovals() }
        .task { await model.refreshApprovals() }
        .sheet(isPresented: decisionPresented) {
            RailDecisionSheet(
                title: rejecting ? "Return this request" : "Approve and close",
                message: rejecting
                    ? "Reject sends it back to the owner. The request stays open, in progress. A note is required."
                    : "Approve marks it done. A note is optional.",
                note: Binding(
                    get: { model.approvals.note },
                    set: { model.editApprovalNote($0) }
                ),
                noteRequired: rejecting,
                inFlight: model.approvals.isInFlight,
                confirm: {
                    Task {
                        if rejecting {
                            await model.submitRejection()
                        } else {
                            await model.submitApproval()
                        }
                    }
                },
                cancel: {
                    rejecting = false
                    model.cancelApproval()
                }
            )
            .interactiveDismissDisabled(model.approvals.isInFlight)
        }
    }

    private var decisionPresented: Binding<Bool> {
        Binding(
            get: {
                switch model.approvals.phase {
                case .confirmingApprove, .confirmingReject, .submitting:
                    return true
                default:
                    return false
                }
            },
            set: { presented in
                if !presented && !model.approvals.isInFlight {
                    model.cancelApproval()
                }
            }
        )
    }

}

struct RailOverviewScreen: View {
    @EnvironmentObject private var model: RailModel

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text("Company board. GET /api/reports/overview.")
                    .font(.subheadline)
                    .foregroundStyle(Theme.ink.opacity(0.72))
                if let failure = model.overview.failure {
                    RailErrorBanner(failure: failure)
                }
                if let report = model.overview.report {
                    LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible())], spacing: 10) {
                        RailCountTile(title: "Open", value: report.counts.open)
                        RailCountTile(title: "Overdue", value: report.counts.overdue)
                        RailCountTile(title: "Waiting", value: report.counts.waiting)
                        RailCountTile(title: "Done this week", value: report.counts.doneThisWeek)
                    }
                    stageList(report.counts.byStage)
                    ownerList(report)
                    categoryList(report)
                    requestList("Overdue", report.overdue)
                    requestList("Stale", report.stale)
                    Text("Unassigned open requests: \(report.unassigned). Stale means no activity for \(report.staleDays) days.")
                        .font(.caption)
                        .foregroundStyle(Theme.ink.opacity(0.65))
                } else if model.overview.phase == .loading {
                    Text("Loading the board…")
                        .font(.subheadline)
                        .foregroundStyle(Theme.ink.opacity(0.65))
                }
            }
            .padding(20)
        }
        .refreshable { await model.refreshOverview() }
        .task { await model.refreshOverview() }
    }

    private func stageList(_ stages: Components.Schemas.OverviewCounts.ByStagePayload) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("By stage")
                .font(.headline)
            RailCountRow(title: "New", value: stages.new)
            RailCountRow(title: "In progress", value: stages.inProgress)
            RailCountRow(title: "Waiting on approval", value: stages.waitingOnApproval)
            RailCountRow(title: "Done", value: stages.done)
            RailCountRow(title: "Rejected", value: stages.rejected)
            RailCountRow(title: "Cancelled", value: stages.cancelled)
        }
    }

    private func ownerList(_ report: Components.Schemas.OverviewData) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("By owner")
                .font(.headline)
            if report.byOwner.isEmpty {
                Text("No open work is assigned.")
                    .font(.subheadline)
                    .foregroundStyle(Theme.ink.opacity(0.65))
            } else {
                ForEach(report.byOwner, id: \.id) { owner in
                    RailCountRow(title: owner.name, value: owner.open)
                }
            }
        }
    }

    private func categoryList(_ report: Components.Schemas.OverviewData) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("By category")
                .font(.headline)
            if report.byCategory.additionalProperties.isEmpty {
                Text("No open work.")
                    .font(.subheadline)
                    .foregroundStyle(Theme.ink.opacity(0.65))
            } else {
                ForEach(report.byCategory.additionalProperties.keys.sorted(), id: \.self) { key in
                    RailCountRow(title: key, value: report.byCategory.additionalProperties[key] ?? 0)
                }
            }
        }
    }

    private func requestList(_ title: String, _ requests: [Components.Schemas.Request]) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title)
                .font(.headline)
            if requests.isEmpty {
                Text("None.")
                    .font(.subheadline)
                    .foregroundStyle(Theme.ink.opacity(0.65))
            } else {
                ForEach(requests, id: \.id) { request in
                    NavigationLink(value: RailRoute.detail(request.id)) {
                        RailRequestCard(request: request)
                    }
                    .buttonStyle(.plain)
                }
            }
        }
    }
}

struct RailDetailScreen: View {
    @EnvironmentObject private var model: RailModel
    var requestID: String
    @State private var state = RailDetailState.empty
    @State private var rejecting = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                if let failure = state.failure {
                    RailErrorBanner(failure: failure)
                }
                if let request = state.detail?.request {
                    Text(request.key)
                        .font(.caption.monospaced())
                        .foregroundStyle(Theme.ink.opacity(0.6))
                    Text(request.title)
                        .font(.title2.weight(.semibold))
                    HStack(spacing: 8) {
                        RailStageBadge(stage: request.stage)
                        RailPriorityBadge(priority: request.priority)
                    }
                    Text(request.description)
                        .font(.body)
                    detailRow("Category", request.category.rawValue)
                    detailRow("Requester", "\(request.requester.name) · \(request.requester.email)")
                    detailRow("Owner", request.owner?.name ?? "Unassigned")
                    detailRow("Approver", request.approver?.name ?? "None")
                    detailRow("Approval", request.approvalStatus.rawValue)
                    if let due = railDate(request.dueDate) {
                        detailRow("Due", due)
                    }
                    if request.overdue {
                        Text("Overdue")
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(Theme.clay)
                    }
                    if request.stale {
                        Text("Stale")
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(Theme.copper)
                    }
                    if request.stage == .waitingOnApproval {
                        HStack(spacing: 10) {
                            Button("Approve") {
                                rejecting = false
                                state = RailDetailReducer.reduce(state, .confirmApprove)
                            }
                                .buttonStyle(.borderedProminent)
                                .tint(Theme.pine)
                                .disabled(!state.decisionsEnabled)
                            Button("Reject") {
                                rejecting = true
                                state = RailDetailReducer.reduce(state, .confirmReject)
                            }
                                .buttonStyle(.bordered)
                                .tint(Theme.clay)
                                .disabled(!state.decisionsEnabled)
                        }
                    }
                    Text("Activity")
                        .font(.headline)
                    ForEach(state.detail?.activities ?? [], id: \.id) { activity in
                        VStack(alignment: .leading, spacing: 4) {
                            Text(railActivityTitle(activity._type))
                                .font(.caption.weight(.semibold))
                            Text(activity.body)
                                .font(.subheadline)
                            Text(activity.actor?.name ?? "Rail")
                                .font(.caption)
                                .foregroundStyle(Theme.ink.opacity(0.6))
                        }
                        .padding(12)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(Theme.card)
                        .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                    }
                } else if state.phase == .loading {
                    Text("Loading the request…")
                        .font(.subheadline)
                        .foregroundStyle(Theme.ink.opacity(0.65))
                }
            }
            .padding(20)
        }
        .dejavuScreen()
        .navigationTitle("Request")
        .navigationBarTitleDisplayMode(.inline)
        .task { await reload() }
        .sheet(isPresented: decisionPresented) {
            RailDecisionSheet(
                title: rejecting ? "Return this request" : "Approve and close",
                message: rejecting
                    ? "Reject sends it back to the owner. The request stays open, in progress. A note is required."
                    : "Approve marks it done. A note is optional.",
                note: Binding(get: { state.note }, set: { state = RailDetailReducer.reduce(state, .editNote($0)) }),
                noteRequired: rejecting,
                inFlight: state.isInFlight,
                confirm: { Task { await submitDecision() } },
                cancel: {
                    rejecting = false
                    state = RailDetailReducer.reduce(state, .cancelConfirmation)
                }
            )
            .interactiveDismissDisabled(state.isInFlight)
        }
    }

    private var decisionPresented: Binding<Bool> {
        Binding(
            get: {
                switch state.phase {
                case .confirmingApprove, .confirmingReject, .submitting:
                    return true
                default:
                    return false
                }
            },
            set: { presented in
                if !presented && !state.isInFlight {
                    state = RailDetailReducer.reduce(state, .cancelConfirmation)
                }
            }
        )
    }

    private func reload() async {
        let actions = await RailDetailLoader.refresh(id: requestID, client: model.client())
        for action in actions {
            state = RailDetailReducer.reduce(state, action)
        }
    }

    private func submitDecision() async {
        let snapshot = state
        if snapshot.phase == .confirmingReject && snapshot.note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            state = RailDetailReducer.reduce(
                state,
                .failed(RailFailure(statusCode: 400, code: "invalid_body", message: "A note is required to return a request."))
            )
            return
        }
        guard snapshot.phase == .confirmingApprove || snapshot.phase == .confirmingReject else { return }
        state = RailDetailReducer.reduce(state, .submitStarted)
        let actions: [RailDetailAction]
        if !rejecting {
            actions = await RailDetailLoader.approve(snapshot, id: requestID, client: model.client())
        } else {
            actions = await RailDetailLoader.reject(snapshot, id: requestID, client: model.client())
        }
        for action in actions where action != .submitStarted {
            state = RailDetailReducer.reduce(state, action)
        }
    }

    private func detailRow(_ title: String, _ value: String) -> some View {
        HStack {
            Text(title)
                .foregroundStyle(Theme.ink.opacity(0.6))
            Spacer()
            Text(value)
                .multilineTextAlignment(.trailing)
        }
        .font(.subheadline)
    }
}

struct RailSettingsView: View {
    @EnvironmentObject private var model: RailModel
    @Environment(\.dismiss) private var dismiss
    @State private var draftToken = ""
    @State private var showSignIn = false
    @State private var savedNote: String?

    var body: some View {
        NavigationStack {
            Form {
                Section("Client") {
                    Picker("Mode", selection: $model.mode) {
                        Text("Mock").tag(RailClientMode.mock)
                        Text("Live").tag(RailClientMode.live)
                    }
                    .pickerStyle(.segmented)
                    TextField("Base URL", text: $model.baseURL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .keyboardType(.URL)
                    Text("Default is https://rail-ops-hub.fly.dev. Rail is not the mid-plane gateway.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Section("Bearer token") {
                    SecureField("Rail bearer token", text: $draftToken)
                    Text(model.hasToken ? "A token is stored in the Keychain." : "No token stored.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    Button("Save token") {
                        model.saveToken(draftToken)
                        draftToken = ""
                        savedNote = model.hasToken ? "Saved. The token is not written into the repo." : "Cleared."
                    }
                    Button("Remove token", role: .destructive) {
                        model.clearToken()
                        draftToken = ""
                        savedNote = "Removed."
                    }
                    if let savedNote {
                        Text(savedNote)
                            .font(.caption)
                    }
                    Text("Until the mobile token exists, a live call needs an admin automation token. It acts as the admin who created it. The value stays in the Keychain.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Section("Sign in") {
                    Toggle("Call proposed POST /api/auth/mobile-token", isOn: $model.mobileTokenExchangeEnabled)
                    Text("That endpoint is marked x-status: proposed and is not built. Leave this off. Sign-in collects an email and a 6-digit code, then stops.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    Button("Sign in") { showSignIn = true }
                }
            }
            .navigationTitle("Rail")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") {
                        Task {
                            await model.applySettings()
                            dismiss()
                        }
                    }
                }
            }
            .sheet(isPresented: $showSignIn) {
                RailSignInView()
                    .environmentObject(model)
            }
        }
    }
}

struct RailSignInView: View {
    @EnvironmentObject private var model: RailModel
    @Environment(\.dismiss) private var dismiss
    @State private var state = RailSignInState.empty

    var body: some View {
        NavigationStack {
            Form {
                if state.step == .email || state.step == .failed && state.code.isEmpty {
                    Section("Email") {
                        TextField("Email", text: emailBinding)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                            .keyboardType(.emailAddress)
                        Button("Continue") {
                            state = RailSignInReducer.reduce(state, .continueToCode)
                        }
                    }
                } else if case .succeeded(let name) = state.step {
                    Section {
                        Text("Signed in as \(name). The token is in the Keychain.")
                    }
                } else {
                    Section("6-digit code") {
                        Text(state.email)
                            .font(.subheadline)
                        TextField("Code", text: codeBinding)
                            .keyboardType(.numberPad)
                        Text("Device name: \(state.deviceName)")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        Button("Submit") {
                            Task { await submit() }
                        }
                        .disabled(state.code.count != 6)
                    }
                }
                if let proposed = state.proposedMessage {
                    Section {
                        Text(proposed)
                            .foregroundStyle(Theme.copper)
                    }
                }
                if let failure = state.failure {
                    Section {
                        RailErrorBanner(failure: failure)
                    }
                }
            }
            .navigationTitle("Rail sign-in")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Close") { dismiss() }
                }
            }
            .onAppear {
                state = RailSignInReducer.reduce(state, .editDeviceName(railDeviceName()))
            }
        }
    }

    private var emailBinding: Binding<String> {
        Binding(get: { state.email }, set: { state = RailSignInReducer.reduce(state, .editEmail($0)) })
    }

    private var codeBinding: Binding<String> {
        Binding(
            get: { state.code },
            set: { state = RailSignInReducer.reduce(state, .editCode(String($0.filter(\.isNumber).prefix(6)))) }
        )
    }

    private func submit() async {
        let actions = await RailSignInLoader.submit(
            state,
            client: model.client(),
            mobileTokenExchangeEnabled: model.mobileTokenExchangeEnabled
        )
        for action in actions {
            state = RailSignInReducer.reduce(state, action)
        }
        if let token = state.token {
            model.storeIssuedToken(token)
            state = RailSignInReducer.reduce(state, .editCode(state.code))
            var cleared = state
            cleared.token = nil
            state = cleared
        }
    }
}

struct RailRequestCard: View {
    var request: Components.Schemas.Request

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(request.key)
                    .font(.caption.monospaced())
                    .foregroundStyle(Theme.ink.opacity(0.6))
                Spacer()
                RailPriorityBadge(priority: request.priority)
            }
            Text(request.title)
                .font(.body.weight(.semibold))
                .foregroundStyle(Theme.ink)
            HStack {
                RailStageBadge(stage: request.stage)
                Text(request.owner?.name ?? "Unassigned")
                    .font(.caption)
                    .foregroundStyle(Theme.ink.opacity(0.65))
                if request.overdue {
                    Text("Overdue")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(Theme.clay)
                }
                if request.stale {
                    Text("Stale")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(Theme.copper)
                }
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Theme.card)
        .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
    }
}

struct RailDecisionSheet: View {
    var title: String
    var message: String
    @Binding var note: String
    var noteRequired: Bool
    var inFlight: Bool
    var confirm: () -> Void
    var cancel: () -> Void

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    Text(message)
                    TextField(noteRequired ? "Note" : "Note (optional)", text: $note, axis: .vertical)
                        .lineLimit(3...6)
                        .disabled(inFlight)
                }
            }
            .navigationTitle(title)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel", action: cancel)
                        .disabled(inFlight)
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button(inFlight ? "Sending…" : "Confirm", action: confirm)
                        .disabled(inFlight || (noteRequired && note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty))
                }
            }
        }
        .presentationDetents([.medium])
    }
}

struct RailErrorBanner: View {
    var failure: RailFailure

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(failure.message)
                .font(.subheadline)
                .foregroundStyle(Theme.clay)
            if let code = failure.code {
                Text(code)
                    .font(.caption.monospaced())
                    .foregroundStyle(Theme.ink.opacity(0.7))
            }
            ForEach(failure.fields.keys.sorted(), id: \.self) { key in
                Text("\(key): \(failure.fields[key] ?? "")")
                    .font(.caption)
                    .foregroundStyle(Theme.clay)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(12)
        .background(Theme.clay.opacity(0.08))
        .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
    }
}

struct RailStageBadge: View {
    var stage: Components.Schemas.Stage

    var body: some View {
        Text(railStageTitle(stage))
            .font(.caption.weight(.semibold))
            .padding(.horizontal, 8)
            .padding(.vertical, 4)
            .background(color.opacity(0.14))
            .foregroundStyle(color)
            .clipShape(Capsule())
    }

    private var color: Color {
        switch stage {
        case .done: return Theme.pine
        case .rejected, .cancelled: return Theme.clay
        case .waitingOnApproval: return Theme.copper
        case .new, .inProgress: return Theme.ink.opacity(0.7)
        }
    }
}

struct RailPriorityBadge: View {
    var priority: Components.Schemas.Priority

    var body: some View {
        Text(railPriorityTitle(priority))
            .font(.caption.weight(.semibold))
            .foregroundStyle(Theme.ink.opacity(0.7))
    }
}

struct RailCountTile: View {
    var title: String
    var value: Int

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text("\(value)")
                .font(.title2.weight(.semibold))
            Text(title)
                .font(.caption)
                .foregroundStyle(Theme.ink.opacity(0.65))
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Theme.card)
        .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
    }
}

struct RailCountRow: View {
    var title: String
    var value: Int

    var body: some View {
        HStack {
            Text(title)
            Spacer()
            Text("\(value)")
                .font(.body.monospaced())
        }
        .font(.subheadline)
        .padding(.vertical, 4)
    }
}

private func railStageTitle(_ stage: Components.Schemas.Stage) -> String {
    switch stage {
    case .new: return "New"
    case .inProgress: return "In progress"
    case .waitingOnApproval: return "Waiting on approval"
    case .done: return "Done"
    case .rejected: return "Rejected"
    case .cancelled: return "Cancelled"
    }
}

private func railPriorityTitle(_ priority: Components.Schemas.Priority) -> String {
    switch priority {
    case .low: return "Low"
    case .medium: return "Medium"
    case .high: return "High"
    case .urgent: return "Urgent"
    }
}

private func railActivityTitle(_ type: Components.Schemas.ActivityType) -> String {
    switch type {
    case .created: return "Opened"
    case .comment: return "Comment"
    case .stageChange: return "Stage change"
    case .reassignment: return "Reassignment"
    case .approval: return "Approval"
    case .rejection: return "Returned"
    case .update: return "Update"
    }
}

private func railDate(_ date: Date?) -> String? {
    guard let date else { return nil }
    let formatter = DateFormatter()
    formatter.calendar = Calendar(identifier: .gregorian)
    formatter.timeZone = TimeZone(secondsFromGMT: 0)
    formatter.dateStyle = .medium
    formatter.timeStyle = .none
    return formatter.string(from: date)
}

private func railDeviceName() -> String {
    #if os(iOS)
    UIDevice.current.name
    #else
    "iPhone"
    #endif
}
