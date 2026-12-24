import Foundation
import RailAPI
import RailKit
import XCTest

/// Decodes the examples published in the vendored OpenAPI document.
/// Response bodies for list, detail, and overview have no examples there, so those
/// cases use a fixture built only from the schema's fields.
final class ContractDecodingTests: XCTestCase {
    func testHealthExamples() throws {
        let ok = try JSONDecoder().decode(Components.Schemas.HealthResponse.self, from: Data(#"{"ok":true}"#.utf8))
        XCTAssertTrue(ok.ok)
        let down = try JSONDecoder().decode(Components.Schemas.HealthResponse.self, from: Data(#"{"ok":false}"#.utf8))
        XCTAssertFalse(down.ok)
    }

    func testMobileTokenRequestExample() throws {
        let json = """
        {"email":"alex.nguyen@rail.test","code":"482193","device_name":"William's iPhone"}
        """
        let decoded = try JSONDecoder().decode(Components.Schemas.MobileTokenRequest.self, from: Data(json.utf8))
        XCTAssertEqual(decoded.email, "alex.nguyen@rail.test")
        XCTAssertEqual(decoded.code, "482193")
        XCTAssertEqual(decoded.deviceName, "William's iPhone")
    }

    func testMobileTokenRequestWithoutDeviceName() throws {
        let json = #"{"email":"alex.nguyen@rail.test","code":"482193"}"#
        let decoded = try JSONDecoder().decode(Components.Schemas.MobileTokenRequest.self, from: Data(json.utf8))
        XCTAssertEqual(decoded.code, "482193")
        XCTAssertNil(decoded.deviceName)
    }

    func testCreateRequestExample() throws {
        let json = """
        {"title":"Badge for the studio","description":"Two contractors need 4th floor access on Monday.","category":"FACILITIES","priority":"HIGH","requesterName":"Alex Nguyen","requesterEmail":"alex.nguyen@rail.test","dueDate":"2026-11-24","approvalRequired":false}
        """
        let decoded = try JSONDecoder().decode(Components.Schemas.CreateRequest.self, from: Data(json.utf8))
        XCTAssertEqual(decoded.title, "Badge for the studio")
        XCTAssertEqual(decoded.category, .facilities)
        XCTAssertEqual(decoded.priority, .high)
        XCTAssertEqual(decoded.requesterEmail, "alex.nguyen@rail.test")
        XCTAssertEqual(decoded.dueDate, "2026-11-24")
        XCTAssertEqual(decoded.approvalRequired, false)
        XCTAssertNil(decoded.ownerId)
    }

    func testCommentApprovalAndReturnExamples() throws {
        let comment = try JSONDecoder().decode(
            Components.Schemas.CommentBody.self,
            from: Data(#"{"body":"Vendor can come Tuesday."}"#.utf8)
        )
        XCTAssertEqual(comment.body, "Vendor can come Tuesday.")

        let approval = try JSONDecoder().decode(
            Components.Schemas.ApprovalBody.self,
            from: Data(#"{"note":"Account name matches the W-9."}"#.utf8)
        )
        XCTAssertEqual(approval.note, "Account name matches the W-9.")

        let returned = try JSONDecoder().decode(
            Components.Schemas.ReturnBody.self,
            from: Data(#"{"note":"Account name does not match the W-9."}"#.utf8)
        )
        XCTAssertEqual(returned.note, "Account name does not match the W-9.")
    }

    func testUpdateRequestExamples() throws {
        let assign = try JSONDecoder().decode(
            Components.Schemas.UpdateRequest.self,
            from: Data(#"{"ownerId":"cluserowner0001"}"#.utf8)
        )
        XCTAssertEqual(assign.ownerId, "cluserowner0001")
        XCTAssertNil(assign.stage)

        let stage = try JSONDecoder().decode(
            Components.Schemas.UpdateRequest.self,
            from: Data(#"{"stage":"IN_PROGRESS"}"#.utf8)
        )
        XCTAssertEqual(stage.stage, .inProgress)
        XCTAssertNil(stage.ownerId)
    }

    func testMidPlaneEventExample() throws {
        let json = """
        {"specversion":"1.0","id":"01JBQK7X4R8N2M6P3C9T5V0WYA","type":"midplane.run.failed","source":"midplane/orchestrator","time":"2026-11-28T21:30:00Z","severity":"critical","subject":"run/abc123","data":{"reason":"contract check failed"}}
        """
        let decoded = try Self.decoder.decode(Components.Schemas.MidPlaneEvent.self, from: Data(json.utf8))
        XCTAssertEqual(decoded.specversion, "1.0")
        XCTAssertEqual(decoded.id, "01JBQK7X4R8N2M6P3C9T5V0WYA")
        XCTAssertEqual(decoded._type, .midplane_run_failed)
        XCTAssertEqual(decoded.source, "midplane/orchestrator")
        XCTAssertEqual(decoded.severity, .critical)
        XCTAssertEqual(decoded.subject, "run/abc123")
        XCTAssertEqual(decoded.data.additionalProperties.value["reason"] as? String, "contract check failed")
    }

    func testErrorEnvelopeWithAndWithoutFields() throws {
        let withFields = """
        {"error":{"code":"invalid_body","message":"Note is required.","fields":{"note":"Required"}}}
        """
        let decoded = try JSONDecoder().decode(Components.Schemas.ErrorEnvelope.self, from: Data(withFields.utf8))
        XCTAssertEqual(decoded.error.code, "invalid_body")
        XCTAssertEqual(decoded.error.message, "Note is required.")
        XCTAssertEqual(decoded.error.fields?.additionalProperties["note"], "Required")
        let failure = RailFailure.decoded(statusCode: 400, envelope: decoded)
        XCTAssertEqual(failure.fields["note"], "Required")

        let plain = try JSONDecoder().decode(
            Components.Schemas.ErrorEnvelope.self,
            from: Data(#"{"error":{"code":"unauthorized","message":"Sign in required."}}"#.utf8)
        )
        XCTAssertEqual(plain.error.code, "unauthorized")
        XCTAssertNil(plain.error.fields)
    }

    func testRequestDecodesNullOwnerAndDetailActivities() throws {
        let listed = """
        {"id":"clreq1048","number":1048,"key":"R-1048","title":"Badge for the studio","description":"Two contractors need 4th floor access on Monday.","category":"FACILITIES","priority":"HIGH","stage":"NEW","requester":{"name":"Alex Nguyen","email":"alex.nguyen@rail.test"},"dueDate":"2026-11-24T00:00:00Z","approvalRequired":false,"approvalStatus":"NOT_REQUIRED","owner":null,"approver":null,"createdAt":"2026-11-28T15:04:00Z","updatedAt":"2026-11-28T15:04:00Z","lastActivityAt":"2026-11-28T15:04:00Z","overdue":false,"stale":false}
        """
        let request = try Self.decoder.decode(Components.Schemas.Request.self, from: Data(listed.utf8))
        XCTAssertEqual(request.key, "R-1048")
        XCTAssertNil(request.owner)
        XCTAssertNil(request.approver)
        XCTAssertNil(request.createdBy)
        XCTAssertEqual(request.stage, .new)

        let detail = """
        {"data":{"id":"clreq1048","number":1048,"key":"R-1048","title":"Badge for the studio","description":"Two contractors need 4th floor access on Monday.","category":"FACILITIES","priority":"HIGH","stage":"WAITING_ON_APPROVAL","requester":{"name":"Alex Nguyen","email":"alex.nguyen@rail.test"},"dueDate":null,"approvalRequired":true,"approvalStatus":"PENDING","owner":{"id":"cluserowner0001","name":"Lena Ortiz","email":"lena.ortiz@rail.test","role":"AGENT","title":"Facilities","active":true},"approver":{"id":"cluserapprover0001","name":"Jordan Hale","email":"jordan.hale@rail.test","role":"APPROVER","title":null,"active":true},"createdBy":null,"createdAt":"2026-11-28T15:04:00Z","updatedAt":"2026-11-28T15:04:00Z","lastActivityAt":"2026-11-28T15:04:00Z","overdue":false,"stale":false,"activities":[{"id":"clact1","type":"CREATED","body":"Opened by Alex Nguyen. Routed to Lena Ortiz.","createdAt":"2026-11-28T15:04:00Z","actor":null}]}}
        """
        let envelope = try Self.decoder.decode(Components.Schemas.RequestDetailEnvelope.self, from: Data(detail.utf8))
        XCTAssertEqual(envelope.data.request.owner?.name, "Lena Ortiz")
        XCTAssertEqual(envelope.data.request.approver?.role, .approver)
        XCTAssertNil(envelope.data.request.approver?.title)
        XCTAssertEqual(envelope.data.activities.count, 1)
        XCTAssertEqual(envelope.data.activities[0]._type, .created)
        XCTAssertNil(envelope.data.activities[0].actor)
    }

    func testPublishedListDetailOverviewAndErrorExamples() throws {
        let list = try Self.decoder.decode(Components.Schemas.RequestListEnvelope.self, from: Data(Self.listExample.utf8))
        XCTAssertEqual(list.meta.total, 2)
        XCTAssertEqual(list.data.map(\.key), ["R-1042", "R-1043"])
        XCTAssertEqual(list.data[0].owner?.name, "Jordan Hale")
        XCTAssertNil(list.data[0].approver)
        XCTAssertNil(list.data[0].createdBy)
        XCTAssertEqual(list.data[1].overdue, true)

        let detail = try Self.decoder.decode(Components.Schemas.RequestDetailEnvelope.self, from: Data(Self.detailExample.utf8))
        XCTAssertEqual(detail.data.request.createdBy?.name, "Alex Nguyen")
        XCTAssertEqual(detail.data.activities.map(\._type), [.comment, .stageChange, .created])
        XCTAssertEqual(detail.data.activities[0].actor?.email, "jordan.hale@rail.test")

        let overview = try Self.decoder.decode(Components.Schemas.OverviewEnvelope.self, from: Data(Self.overviewExample.utf8))
        XCTAssertEqual(overview.data.counts.byStage.rejected, 0)
        XCTAssertEqual(overview.data.counts.byStage.cancelled, 1)
        XCTAssertEqual(overview.data.overdue.map(\.key), ["R-1043"])
        XCTAssertTrue(overview.data.stale.isEmpty)
        XCTAssertEqual(overview.data.byCategory.additionalProperties["IT"], 3)
        XCTAssertEqual(overview.data.byCategory.additionalProperties["OTHER"], 1)

        let envelope = try JSONDecoder().decode(Components.Schemas.ErrorEnvelope.self, from: Data(Self.errorExample.utf8))
        XCTAssertEqual(envelope.error.fields?.additionalProperties["title"], "Title must be at least 3 characters.")
        XCTAssertEqual(envelope.error.fields?.additionalProperties["requesterEmail"], "Enter a valid email.")

        let note = try JSONDecoder().decode(Components.Schemas.ErrorEnvelope.self, from: Data(Self.noteErrorExample.utf8))
        XCTAssertEqual(note.error.fields?.additionalProperties["note"], "Add a note explaining the return.")

        let comment = try JSONDecoder().decode(Components.Schemas.ErrorEnvelope.self, from: Data(Self.commentErrorExample.utf8))
        XCTAssertEqual(comment.error.fields?.additionalProperties["body"], "Write a comment.")
    }

    func testOverviewFixtureDecodesStageCounts() throws {
        let json = """
        {"data":{"staleDays":5,"counts":{"open":2,"overdue":1,"waiting":1,"doneThisWeek":0,"byStage":{"NEW":1,"IN_PROGRESS":0,"WAITING_ON_APPROVAL":1,"DONE":0,"REJECTED":0,"CANCELLED":0}},"byOwner":[{"id":"cluserowner0001","name":"Lena Ortiz","email":"lena.ortiz@rail.test","open":1}],"unassigned":1,"byCategory":{"FACILITIES":1},"overdue":[],"stale":[]}}
        """
        let envelope = try JSONDecoder().decode(Components.Schemas.OverviewEnvelope.self, from: Data(json.utf8))
        XCTAssertEqual(envelope.data.staleDays, 5)
        XCTAssertEqual(envelope.data.counts.open, 2)
        XCTAssertEqual(envelope.data.counts.byStage.waitingOnApproval, 1)
        XCTAssertEqual(envelope.data.byCategory.additionalProperties["FACILITIES"], 1)
        XCTAssertNil(envelope.data.byCategory.additionalProperties["HR"])
        XCTAssertEqual(envelope.data.unassigned, 1)
    }

    private static let listExample = """
    {"data":[{"id":"clreq1042laptop01","number":1042,"key":"R-1042","title":"Replacement laptop for Avery Cole","description":"Avery starts Thursday on the brand team. They need a 14-inch machine, imaged with the design stack, before orientation.","category":"IT","priority":"HIGH","stage":"IN_PROGRESS","requester":{"name":"Alex Nguyen","email":"alex.nguyen@rail.test"},"dueDate":"2026-12-01T23:59:59.999Z","approvalRequired":false,"approvalStatus":"NOT_REQUIRED","owner":{"id":"cluserjordan0001","name":"Jordan Hale","email":"jordan.hale@rail.test","role":"AGENT","title":"IT lead","active":true},"approver":null,"createdAt":"2026-11-26T21:15:00.000Z","updatedAt":"2026-11-28T18:12:00.000Z","lastActivityAt":"2026-11-28T18:12:00.000Z","overdue":false,"stale":false},{"id":"clreq1043badge01","number":1043,"key":"R-1043","title":"Badge access for the 4th floor studio","description":"The spring campaign team is using Studio B for the next three weeks. Alex and two contractors need badge access before Monday's shoot.","category":"FACILITIES","priority":"MEDIUM","stage":"NEW","requester":{"name":"Alex Nguyen","email":"alex.nguyen@rail.test"},"dueDate":"2026-11-27T23:59:59.999Z","approvalRequired":false,"approvalStatus":"NOT_REQUIRED","owner":{"id":"cluserlena0000001","name":"Lena Ortiz","email":"lena.ortiz@rail.test","role":"AGENT","title":"Workplace","active":true},"approver":null,"createdAt":"2026-11-26T21:20:00.000Z","updatedAt":"2026-11-26T21:20:00.000Z","lastActivityAt":"2026-11-26T21:20:00.000Z","overdue":true,"stale":false}],"meta":{"page":1,"pageSize":25,"total":2}}
    """

    private static let detailExample = """
    {"data":{"id":"clreq1042laptop01","number":1042,"key":"R-1042","title":"Replacement laptop for Avery Cole","description":"Avery starts Thursday on the brand team. They need a 14-inch machine, imaged with the design stack, before orientation. The old loaner they used last month has a failing battery.","category":"IT","priority":"HIGH","stage":"IN_PROGRESS","requester":{"name":"Alex Nguyen","email":"alex.nguyen@rail.test"},"dueDate":"2026-12-01T23:59:59.999Z","approvalRequired":false,"approvalStatus":"NOT_REQUIRED","owner":{"id":"cluserjordan0001","name":"Jordan Hale","email":"jordan.hale@rail.test","role":"AGENT","title":"IT lead","active":true},"approver":null,"createdBy":{"id":"cluseralex0000001","name":"Alex Nguyen","email":"alex.nguyen@rail.test","role":"REQUESTER","title":"Account manager","active":true},"createdAt":"2026-11-26T21:15:00.000Z","updatedAt":"2026-11-28T18:12:00.000Z","lastActivityAt":"2026-11-28T18:12:00.000Z","overdue":false,"stale":false,"activities":[{"id":"clact1042comment1","type":"COMMENT","body":"Ordered a 14-inch. It arrives Thursday morning and I'll image it before handoff.","createdAt":"2026-11-28T18:12:00.000Z","actor":{"id":"cluserjordan0001","name":"Jordan Hale","email":"jordan.hale@rail.test"}},{"id":"clact1042stage01","type":"STAGE_CHANGE","body":"Stage changed from New to In progress.","createdAt":"2026-11-27T09:15:00.000Z","actor":{"id":"cluserjordan0001","name":"Jordan Hale","email":"jordan.hale@rail.test"}},{"id":"clact1042create1","type":"CREATED","body":"Opened by Alex Nguyen. Routed to Jordan Hale.","createdAt":"2026-11-26T21:15:00.000Z","actor":{"id":"cluseralex0000001","name":"Alex Nguyen","email":"alex.nguyen@rail.test"}}]}}
    """

    private static let overviewExample = """
    {"data":{"staleDays":5,"counts":{"open":9,"overdue":2,"waiting":2,"doneThisWeek":1,"byStage":{"NEW":3,"IN_PROGRESS":4,"WAITING_ON_APPROVAL":2,"DONE":3,"REJECTED":0,"CANCELLED":1}},"byOwner":[{"id":"cluserjordan0001","name":"Jordan Hale","email":"jordan.hale@rail.test","open":3},{"id":"cluserlena0000001","name":"Lena Ortiz","email":"lena.ortiz@rail.test","open":2}],"unassigned":1,"byCategory":{"IT":3,"FACILITIES":2,"FINANCE":2,"HR":1,"OTHER":1},"overdue":[{"id":"clreq1043badge01","number":1043,"key":"R-1043","title":"Badge access for the 4th floor studio","description":"The spring campaign team is using Studio B for the next three weeks.","category":"FACILITIES","priority":"MEDIUM","stage":"NEW","requester":{"name":"Alex Nguyen","email":"alex.nguyen@rail.test"},"dueDate":"2026-11-27T23:59:59.999Z","approvalRequired":false,"approvalStatus":"NOT_REQUIRED","owner":{"id":"cluserlena0000001","name":"Lena Ortiz","email":"lena.ortiz@rail.test","role":"AGENT","title":"Workplace","active":true},"approver":null,"createdAt":"2026-11-26T21:20:00.000Z","updatedAt":"2026-11-26T21:20:00.000Z","lastActivityAt":"2026-11-26T21:20:00.000Z","overdue":true,"stale":false}],"stale":[]}}
    """

    private static let errorExample = """
    {"error":{"code":"invalid_body","message":"Invalid request.","fields":{"title":"Title must be at least 3 characters.","requesterEmail":"Enter a valid email."}}}
    """

    private static let noteErrorExample = """
    {"error":{"code":"invalid_body","message":"A note is required.","fields":{"note":"Add a note explaining the return."}}}
    """

    private static let commentErrorExample = """
    {"error":{"code":"invalid_body","message":"Invalid comment.","fields":{"body":"Write a comment."}}}
    """

    private static let decoder: JSONDecoder = {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .custom { decoder in
            let value = try decoder.singleValueContainer().decode(String.self)
            let formatter = ISO8601DateFormatter()
            formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
            if let date = formatter.date(from: value) { return date }
            formatter.formatOptions = [.withInternetDateTime]
            if let date = formatter.date(from: value) { return date }
            throw DecodingError.dataCorruptedError(
                in: try decoder.singleValueContainer(),
                debugDescription: "Expected an ISO-8601 date-time."
            )
        }
        return decoder
    }()
}
