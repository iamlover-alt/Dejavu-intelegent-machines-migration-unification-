import Foundation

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
