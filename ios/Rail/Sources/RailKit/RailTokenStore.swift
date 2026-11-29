import Foundation

/// Stores the Rail bearer token outside the repository. Rail does not share the mid-plane key.
public protocol RailTokenStore: Sendable {
    func load() throws -> String?
    func save(_ token: String) throws
    func clear() throws
}

public final class InMemoryRailTokenStore: RailTokenStore, @unchecked Sendable {
    private let lock = NSLock()
    private var stored: String?

    public init(token: String? = nil) {
        stored = token
    }

    public func load() throws -> String? {
        lock.lock()
        defer { lock.unlock() }
        return stored
    }

    public func save(_ token: String) throws {
        lock.lock()
        defer { lock.unlock() }
        stored = token
    }

    public func clear() throws {
        lock.lock()
        defer { lock.unlock() }
        stored = nil
    }
}

#if os(iOS)
import Security

/// Keychain item for the Rail bearer token. The token is never written into the repo.
public struct KeychainRailTokenStore: RailTokenStore {
    public static let service = "com.dejavu.intelligentmachines.ios.rail"
    public static let account = "rail-bearer"

    public init() {}

    public func load() throws -> String? {
        var query = baseQuery()
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecItemNotFound {
            return nil
        }
        guard status == errSecSuccess, let data = item as? Data else {
            throw RailKeychainFailure(status: status)
        }
        return String(data: data, encoding: .utf8)
    }

    public func save(_ token: String) throws {
        try clear()
        var query = baseQuery()
        query[kSecValueData as String] = Data(token.utf8)
        let status = SecItemAdd(query as CFDictionary, nil)
        guard status == errSecSuccess else {
            throw RailKeychainFailure(status: status)
        }
    }

    public func clear() throws {
        let status = SecItemDelete(baseQuery() as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw RailKeychainFailure(status: status)
        }
    }

    private func baseQuery() -> [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: Self.service,
            kSecAttrAccount as String: Self.account,
        ]
    }
}

public struct RailKeychainFailure: Error, Equatable, Sendable {
    public var status: OSStatus
}
#endif
