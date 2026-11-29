# Questions for Neutral Ops

The iOS client treats `ios/Rail/openapi/rail-openapi.yaml` as the contract. The sketch in the handoff is not. These are the points where that file is ambiguous, or where the app had to stop.

## Sign-in

1. `POST /api/auth/mobile-token` is `x-status: proposed`. The app collects an email and a 6-digit code, then does not call it unless a debug switch is on. That switch is off. The sketch says the code is emailed by `POST /api/auth/magic-link`, and that `GET /api/auth/me`, logout, refresh, sessions, and tokens exist. None of those operations are in the OpenAPI file. How should a phone get a code, and how should it revoke the device token, once the proposed exchange exists? The success body is `{ "data": { "token", "user" } }` and has no session id.

2. `GET /api/auth/me` is cookie-only and does not accept a bearer token. After the one-time mobile-token response, is `user` the only profile the app will ever get?

3. Until that endpoint exists, a live bearer token is an admin automation token. The description says those tokens act as the admin who created them. `lane=desk` and `lane=approvals` are scoped to the caller. Confirm that a live admin token therefore shows that admin's queue and approvals.

## Requests and reports

4. `Request.dueDate` is `type: [string, null]` with `format: date-time`. `CreateRequest.dueDate` and `UpdateRequest.dueDate` are plain strings, and the sketch says a due date is `YYYY-MM-DD` or an ISO timestamp. Which form do list and detail responses use? A date-only value will not decode as `date-time`.

5. `owner`, `approver`, and `actor` are required and nullable (`anyOf` a ref or `null`). `createdBy` uses the same shape but is not required, and its description says it is omitted on list and report items. Confirm that list items always include `owner` and `approver` (null when unassigned) and omit `createdBy`, and that detail always includes `activities` plus a nullable `actor`.

6. The file has request-body examples and no response examples for list, detail, overview, or the error envelope. The sketch's list and detail JSON omit required fields. Please add full response examples, including one error with `fields` and one without.

7. `error.fields` is an open map of strings, "present on some validation failures." What are the keys: a body property, a query parameter, or a pointer? There is no example.

8. `GET /api/requests` does not document a default `sort` or `direction`. Pages can move if the order is unstable. What is the default?

9. `lane=desk` "sets ownerId and defaults attention to open." `lane=approvals` "sets approverId and stage to WAITING_ON_APPROVAL." If the client also sends `stage`, `attention`, or `ownerId`, which one wins?

10. Approve's body is optional. Are an omitted body, `{}`, and `{ "note": "" }` all accepted? Reject requires `note` with `minLength: 1`. Is a whitespace-only note `invalid_body`?

11. `GET /api/reports/overview` returns `overdue` and `stale` as arrays of `Request` with no `meta` and no documented cap. Are they bounded? `byCategory` may omit empty categories. Confirm the keys are only the `Category` enum.

12. `byStage` requires all six stages. Confirm the counts are integers and include zeroes.

## Generator input, not a contract change

swift-openapi-generator 1.14 skips `anyOf: [ref, {type: null}]` and a property whose only type is `null`. Because `additionalProperties: false` is set, a skipped key then fails decoding, and `RequestDetail`'s `allOf` makes the generated `Request` decoder reject `activities`.

`ios/Rail/scripts/prepare_generator_spec.py` rewrites only the generator input:

- nullable refs become the `$ref` and drop out of `required`, so the Swift property is optional and accepts null or the object
- `expiresAt` and `idleTimeout` (`type: null`, always null) become `type: [string, null]` so a JSON null is accepted
- `additionalProperties: false` is removed from `Request` only, so detail payloads that also contain `activities` decode

The vendored YAML is unchanged. No operations or properties were added. The app still will not call `POST /api/events/mid-plane`, which is also `x-status: proposed`.
