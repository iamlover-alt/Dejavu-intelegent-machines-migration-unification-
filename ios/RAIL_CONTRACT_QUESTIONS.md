# Questions for Neutral Ops

The iOS client treats `ios/Rail/openapi/rail-openapi.yaml` as the contract. The answers below are closed. What remains is at the end.

## Closed

- Auth and session routes are in the spec. The proposed mobile-token body is `{ "data": { "token", "tokenId", "user" } }`. The device revokes itself with `DELETE /api/sessions/{tokenId}`. `POST /api/auth/logout` only reads the cookie, and the app does not call it.
- `GET /api/auth/me` stays cookie-only. The app does not call it. The user on a future mobile-token response is the profile it keeps.
- The app stays on the mock until the mobile token ships. It does not accept a pasted admin automation token.
- Response `dueDate` is an ISO-8601 date-time or null. Create and update may still send `YYYY-MM-DD`. The client does not treat a date-only string as a response value.
- List items include `owner` and `approver` (null when absent) and omit `createdBy`. Detail adds `createdBy` and `activities`, and `actor` may be null. The published examples show this.
- List, detail, overview, and the error envelope now have examples. Validation `fields` keys in those examples are `title`, `requesterEmail`, `note`, and `body`.
- The default list sort is `updatedAt` descending. `direction=asc` is the only ascending value. `lane=desk` forces the owner to the caller and defaults attention to open. `lane=approvals` forces the approver and overwrites stage to `WAITING_ON_APPROVAL`. `lane=opened` forces the requester. The app sends `lane` and paging only.
- Overview `overdue` and `stale` are uncapped. The screen scrolls those lists. `byStage` includes zeroes. Desk report lists are capped at 5 while their counts are full totals. The app uses `GET /api/requests` for the queue, not the desk report.
- `byCategory` may omit an empty category. The overview example uses the `Category` values.

## Still open

- Approve's body is optional and `note` has no `minLength`. Are an omitted body, `{}`, and `{ "note": "" }` all accepted?
- The email step does not call the built `POST /api/auth/magic-link`, because the 6-digit redeem (`POST /api/auth/mobile-token`) is still proposed and the app leaves that call off. Should the email step send the magic link now, or wait until the redeem exists?

## Generator input, not a contract change

swift-openapi-generator 1.14 still skips `anyOf: [ref, {type: null}]` and a property whose only type is `null`. `RequestDetail` is still `allOf`, so the generated `Request` decoder would reject `activities` while `additionalProperties` is false.

`ios/Rail/scripts/prepare_generator_spec.py` still rewrites only the generator input:

- nullable refs (`owner`, `approver`, `createdBy`, `actor`) become the `$ref` and drop out of `required`
- `expiresAt` and `idleTimeout` (`type: null`) become `type: [string, null]` so a JSON null is accepted
- `additionalProperties: false` is removed from `Request` only

The vendored YAML is unchanged. No operations or properties were added. The app does not call `POST /api/events/mid-plane`, `POST /api/auth/logout`, `POST /api/auth/refresh`, `GET /api/auth/me`, or `POST /api/sessions/revoke-others`.
