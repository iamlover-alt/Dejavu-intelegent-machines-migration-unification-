import Foundation
import HTTPTypes
import OpenAPIRuntime
import RailAPI

struct RailMiddleware: ClientMiddleware {
    let tokenStore: any RailTokenStore
    let exchangeEnabled: Bool
    let log: any RailLog

    func intercept(
        _ request: HTTPRequest,
        body: HTTPBody?,
        baseURL: URL,
        operationID: String,
        next: @Sendable (HTTPRequest, HTTPBody?, URL) async throws -> (HTTPResponse, HTTPBody?)
    ) async throws -> (HTTPResponse, HTTPBody?) {
        if operationID == Operations.CreateMobileToken.id && !exchangeEnabled {
            log.log("\(operationID) skipped proposed")
            throw ProposedOperation.mobileToken
        }

        var request = request
        if operationID != Operations.GetHealth.id && operationID != Operations.CreateMobileToken.id {
            let credential = try tokenStore.load()
            guard let credential, !credential.token.isEmpty, !credential.tokenId.isEmpty else {
                log.log("\(operationID) failed code=unauthorized")
                throw RailFailure(
                    statusCode: 401,
                    code: "unauthorized",
                    message: "Missing or invalid bearer token."
                )
            }
            request.headerFields[.authorization] = "Bearer \(credential.token)"
        }

        do {
            let (response, responseBody) = try await next(request, body, baseURL)
            log.log("\(operationID) status=\(response.status.code)")
            return (response, responseBody)
        } catch let failure as RailFailure {
            throw failure
        } catch let proposed as ProposedOperation {
            throw proposed
        } catch {
            log.log("\(operationID) failed")
            throw RailFailure(statusCode: nil, code: nil, message: error.localizedDescription)
        }
    }
}
