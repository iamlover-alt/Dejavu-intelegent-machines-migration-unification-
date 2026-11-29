import Foundation

/// Reads a generated field that is either a string enum or an open `String`.
///
/// Gateway main types `CreateRunRequest.task_type` as a one-case enum and
/// `RunInput.diff` as a required string. A later contract turns both into `String?`.
/// These overloads accept either shape, so the mock does not call `rawValue` on an optional.
enum WireValue {
    static func string(_ value: String?) -> String {
        value ?? ""
    }

    static func string<T: RawRepresentable>(_ value: T) -> String where T.RawValue == String {
        value.rawValue
    }

    static func taskType(_ value: String?) -> String {
        let trimmed = (value ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? "code_review" : trimmed
    }

    static func taskType<T: RawRepresentable>(_ value: T) -> String where T.RawValue == String {
        value.rawValue
    }
}
