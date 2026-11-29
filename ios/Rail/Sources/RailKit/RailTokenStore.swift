import Foundation

/// A per-user mobile credential. `tokenId` is the session id from `POST /api/auth/mobile-token`.
/// A bare admin automation token is not a credential and is not stored.
public struct RailDeviceCredential: Codable, Equatable, Sendable {
    public var token: String
    public var tokenId: String

    public init(token: String, tokenId: String) {
        self.token = token
        self.tokenId = tokenId
    }
}

/// Stores the Rail device credential outside the repository. Rail does not share the mid-plane key.
public protocol RailTokenStore: Sendable {
    func load() throws -> RailDeviceCredential?
    func save(_ credential: RailDeviceCredential) throws
    func clear() throws
}

public final class InMemoryRailTokenStore: RailTokenStore, @unchecked Sendable {
    private let lock = NSLock()
    private var stored: RailDeviceCredential?

    public init(credential: RailDeviceCredential? = nil) {
        stored = credential
    }

    public func load() throws -> RailDeviceCredential? {
        lock.lock()
        defer { lock.unlock() }
        return stored
    }

    public func save(_ credential: RailDeviceCredential) throws {
        lock.lock()
        defer { lock.unlock() }
        stored = credential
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

    public func load() throws -> RailDeviceCredential? {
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
        guard let credential = try? JSONDecoder().decode(RailDeviceCredential.self, from: data),
              !credential.token.isEmpty,
              !credential.tokenId.isEmpty
        else {
            try clear()
            return nil
        }
        return credential
    }

    public func save(_ credential: RailDeviceCredential) throws {
        try clear()
        var query = baseQuery()
        query[kSecValueData as String] = try JSONEncoder().encode(credential)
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
