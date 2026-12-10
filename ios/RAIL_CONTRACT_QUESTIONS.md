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
- ops-hub PR #1 (`feat/mobile-token`) is unmerged and undeployed, so the live server does not serve `POST /api/auth/mobile-token` yet. The app's `mobileTokenExchangeEnabled` flag stays off. Draft PR #29 (`cursor/rail-mobile-token-spec-7c1`) adopts the republished spec.

## Answered: drift from ops-hub PR #1

Neutral Ops answered on Dec 9, 2026. The lines below are what `ios/Rail/openapi/rail-openapi.yaml` says on `cursor/rail-mobile-token-spec-7c1` (draft PR #29).

- `createMobileToken` is `x-status: pending-merge`. The info description says `POST /api/auth/mobile-token` is built on ops-hub PR #1 (branch `feat/mobile-token`, head `5b4b450`) and tagged `x-status: pending-merge`. It is not merged or deployed, so the live server does not serve it yet.
- `MobileTokenRequest` has `required: [email, code]`. `device_name` is optional. It is stored on the session's `userAgent` (trimmed, 400 characters). Omitted or blank falls back to the request User-Agent.
- This operation's responses are 201, 400, 401, 403, and 429. 400 is bad input (`invalid_body` or `invalid_json`): a missing email, a non-string field, or a code that is not six digits. A code that is not six digits is `400` `invalid_body` and is not counted as an attempt. 401 is `invalid_code` for an invalid, expired, or already-used code, and the same body when the email is not on the roster. 403 is `inactive`, returned only after the code matches. 429 is `rate_limited`: the sixth attempt inside the window, after five counted failures. Code-entry errors are 401 `invalid_code` and 429 `rate_limited`. 400 is bad input.
- The 201 body is `{ "data": { "token", "tokenId", "user" } }`. `token` is the secret, returned once. The token has no `expiresAt` and stays valid until revoked. The device revokes itself with `DELETE /api/sessions/{tokenId}`. The response does not set or clear the `rail_session` cookie and does not revoke any other session.
- `GET /api/sessions` sets `current` true only for the cookie session on this request. A Bearer caller (admin automation token or per-user mobile session token) gets `current: false` on every row. The spec does not mark a bearer session current. A mobile client keeps `tokenId`.
- The operation description says CORS is not enabled.

The Dec 9 summary and this file differ in these places. The file wins.

- The status value is `pending-merge`. The file says the route is built on the PR and that the live server does not serve it yet. It does not say the live server serves it only once the PR is merged and deployed.
- 400 is `invalid_body` or `invalid_json`, and it also covers a missing email and a non-string field. "Not counted as an attempt" is stated for a code that is not six digits.
- 403 `inactive` is a response on this operation, returned only after the code matches.
- `device_name` omitted or blank falls back to the request User-Agent, trimmed to 400 characters. The response does not set or clear the cookie, and it does not revoke any other session.

## Generator input, not a contract change

swift-openapi-generator 1.14 still skips `anyOf: [ref, {type: null}]` and a property whose only type is `null`. `RequestDetail` is still `allOf`, so the generated `Request` decoder would reject `activities` while `additionalProperties` is false.

`ios/Rail/scripts/prepare_generator_spec.py` still rewrites only the generator input:

- nullable refs (`owner`, `approver`, `createdBy`, `actor`) become the `$ref` and drop out of `required`
- `expiresAt` and `idleTimeout` (`type: null`) become `type: [string, null]` so a JSON null is accepted
- `additionalProperties: false` is removed from `Request` only

The vendored YAML is unchanged. No operations or properties were added. The app does not call `POST /api/events/mid-plane`, `POST /api/auth/logout`, `POST /api/auth/refresh`, `GET /api/auth/me`, or `POST /api/sessions/revoke-others`.
