import Foundation
import MidplaneGateway

/// Display for `task_type`.
///
/// On gateway `0169be4`, `RunStatusResponse.task_type` and `RunStartedData.task_type`
/// are unconstrained strings. The generated client types them as `String`, not a
/// closed enum, so a value such as `schema_agent` decodes as itself. `CreateRunRequest.task_type`
/// stays the const `code_review`, which is the only value this contract lets the app send.
/// Every decoded value, known or not, uses the same generic label.
public enum TaskTypeLabel {
    public static func display(_ raw: String) -> String {
        let words = raw.split(separator: "_").compactMap { part -> String? in
            guard let first = part.first else { return nil }
            return first.uppercased() + part.dropFirst().lowercased()
        }
        return words.isEmpty ? "Task" : words.joined(separator: " ")
    }
}

/// Display for `RunStatusResponse.status`.
///
/// The wire values are `queued`, `running`, `succeeded`, `failed`, and `not_executed`.
/// `not_executed` is terminal and is not a failure: the transport did not execute the run.
public enum RunStatusLabel {
    public static func display(_ status: Components.Schemas.RunStatusResponse.StatusPayload) -> String {
        switch status {
        case .queued:
            return "Queued"
        case .running:
            return "Running"
        case .succeeded:
            return "Succeeded"
        case .failed:
            return "Failed"
        case .notExecuted:
            return "Not executed"
        }
    }

    /// `nil` and an empty string stay the badge's existing "unknown" text.
    /// An unrecognized value is shown as sent.
    public static func display(_ raw: String?) -> String {
        guard let raw, !raw.isEmpty else {
            return "unknown"
        }
        guard let status = Components.Schemas.RunStatusResponse.StatusPayload(rawValue: raw) else {
            return raw
        }
        return display(status)
    }

    /// SF Symbol for the badge. Only `not_executed` has one, so it stays visually distinct
    /// from a failure without changing the other status chips.
    public static func symbolName(_ status: Components.Schemas.RunStatusResponse.StatusPayload) -> String? {
        switch status {
        case .notExecuted:
            return "minus.circle"
        case .queued, .running, .succeeded, .failed:
            return nil
        }
    }

    public static func symbolName(for raw: String?) -> String? {
        guard let raw, let status = Components.Schemas.RunStatusResponse.StatusPayload(rawValue: raw) else {
            return nil
        }
        return symbolName(status)
    }

    /// `succeeded`, `failed`, and `not_executed` are terminal. The event stream ends and
    /// the client does not reconnect. `queued` and `running` are not.
    public static func isTerminal(_ status: Components.Schemas.RunStatusResponse.StatusPayload) -> Bool {
        switch status {
        case .succeeded, .failed, .notExecuted:
            return true
        case .queued, .running:
            return false
        }
    }

    public static func isTerminal(_ raw: String?) -> Bool {
        guard let raw, let status = Components.Schemas.RunStatusResponse.StatusPayload(rawValue: raw) else {
            return false
        }
        return isTerminal(status)
    }
}
