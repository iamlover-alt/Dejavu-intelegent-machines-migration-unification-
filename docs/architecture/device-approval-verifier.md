# Device-bound approval verifier v0

A gated step (a Clearance step, or an ops action such as publish, deploy, post, or spend) is approved only when an enrolled device signs a challenge bound to that step. The signature is checked here. The module does not approve the step, does not write the approval queue, and does not open a socket.

`APPROVAL_DEVICE_BINDING` is `off|warn|block`. The default is `off`. Unset is `off`. The gateway does not call `verify_device_approval`. Setting the variable does nothing on a request until a caller passes `mode=binding_mode_from_env()`. `warn` is allowed only when `MIDPLANE_ENV=test`. Outside test, a read returns `block` and logs an error, and gateway startup raises. v0 still has no caller that verifies a signature.

This is the verify half of the device-bound owner check named in [integration points](integration-points.md) and in [R-009](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/23) (draft risk register). R-009 stays open: `MIDPLANE_APPROVALS` stays off in any shared environment, and `POST /v1/approvals/{id}/decision` still fails closed when no `ApprovalVerifier` is configured. This module does not implement `ApprovalVerifier`. That protocol takes a credential string and a client id. It cannot carry `run_id`, the step, the action digest, or a nonce, so a string compare cannot bind the approval to the step.

The consent recorder in [draft PR #20](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/20) is a different gate. A device signature does not record consent for a face, a voice, a recording, or a likeness. A consent row does not sign an approval. This branch does not import that recorder.

Approvers are recorded by role only. The enrollment row stores `role` (a slug such as `owner`). The verified result returns that slug and the `device_id`. It does not return a person's name, an Apple subject, or an `owner_id`.

Real-money trading and brokerage payloads are still rejected by the approval queue at creation. This module does not add a kind, does not call the trading control service, and does not change paper mode. It does not enable `python -m midplane.export`.

## Threat model

The attacker can submit a signed approval, or a modified copy, to a caller that has set `mode` to `block`. The enrolled public keys and the expected step are inputs the caller already holds. v0 does not fetch them.

| Threat | What is wrong | Code |
| --- | --- | --- |
| Replay | The same nonce was already accepted | `nonce_reused` |
| Forged | The signature was made with a key other than the enrolled public key, or the challenge bytes were edited | `bad_signature` |
| Expired | `expires_at` is at or before `now` | `approval_expired` |
| Long-lived | `expires_at` is more than the maximum TTL after `now` | `expiry_too_long` |
| Wrong device | `device_id` is not in the enrollment list | `unknown_device` |
| Wrong device key | `device_id` is enrolled and the signature is under a different key | `bad_signature` |
| Revoked device | `revoked_at` is set | `device_revoked` |
| Not yet enrolled | `enrolled_at` is after `now` | `not_yet_enrolled` |
| Wrong run | `run_id` differs from the stored step | `run_mismatch` |
| Wrong step | `step` differs from the stored step | `step_mismatch` |
| Wrong digest | `action_digest` differs from the stored payload digest | `digest_mismatch` |
| Wrong client | `client_id` differs from the stored step | `client_mismatch` |
| Wrong role | The signed role, the enrolled role, and the role the step requires are not the same slug | `role_mismatch` |
| Flag off | Any of the above, while mode is `off` | `binding_off` |

`binding_off` is not an approval. `verified` is true only when `code` is `ok`. `blocks` is true only when `mode` is `block` and `code` is not `ok`. A caller that treats `blocks is False` as consent will accept a skipped check. The decision route, when it is later wired, has to require `code == "ok"`.

Checks run in this order. The first failure is the code. The nonce is consumed only after every check has passed.

1. Mode `off` returns `binding_off` and does not read the signature or the ledger.
2. The approval, the expected step, and the enrollment rows parse. A duplicate `device_id` is `validation_error`.
3. `run_id`, `step`, `action_digest`, and `client_id` match the expected step.
4. `expires_at` is after `now` and at most `max_ttl_seconds` after `now` (default 300).
5. The device is enrolled, `revoked_at` is null, and `enrolled_at` is at or before `now`.
6. The role slug matches on the challenge, the enrollment, and the expected step.
7. The signature verifies.
8. The nonce has not been consumed. A success consumes it.

The action digest is compared as a hex string. The module does not recompute it and does not read the action payload. The caller passes the digest it stored when the step was requested. That digest is `payload_digest` from `midplane.ids`, the same function the approval queue uses.

These cases are outside what v0 claims:

- A stolen unlocked phone. The Secure Enclave signs what the app asks. The biometric prompt is the device's job. This module never sees it.
- Malware on the phone that can invoke the enclave while the owner is present. App Attest would speak to that. v0 does not check an attestation statement.
- An enrollment list that already contains an attacker's public key. The verifier trusts the list it is given. There is no enrollment store in v0.
- Replay across processes. `MemoryNonceLedger` is one process, in memory, and it is empty after a restart. Used nonces must be persisted before `block` is enabled in production. `block` on more than one worker, or after a restart, does not stop a replay that the memory set has forgotten. v0 does not add that store.
- A device that mints its own `expires_at` a year out. The default maximum TTL rejects that. A caller that raises `max_ttl_seconds` widens the window on purpose.

`warn` runs the same checks when `MIDPLANE_ENV=test`. A failure keeps its code, and `blocks` stays false. A success still consumes the nonce, so the same signature cannot be accepted again. Outside test, `warn` is refused: `binding_mode_from_env` returns `block` and logs an error, and `refuse_device_binding_warn_outside_test` raises. Gateway startup calls that check, next to the consent warn check. An explicit `mode="warn"` on `verify_device_approval` is held to the same rule, so a caller cannot pass `warn` in a process that is not `MIDPLANE_ENV=test`. `warn` is not an operating mode.

## Signature scheme

**P-256 / ECDSA with SHA-256 (ES256).** The wire signature is the 64-byte IEEE P1363 encoding `r || s`, unpadded base64url. `r` and `s` are in `1 .. N-1`, with `N` the NIST P-256 order. CryptoKit's `ECDSASignature.rawRepresentation` does not normalize `s`. About half of real Secure Enclave signatures have `s > N/2`. The verifier folds those: if `s > N/2`, it uses `N - s`, then verifies. A high-s rewrite of a valid signature is accepted. It is the same signature, so it carries the same nonce. Replay of either encoding is `nonce_reused` after the first success. The run, step, and digest binding still have to match.

The iOS Secure Enclave holds NIST P-256 keys only (`kSecAttrKeyTypeECSECPrimeRandom`, 256-bit). CryptoKit's `SecureEnclave.P256.Signing.PrivateKey` signs inside the enclave. The private key is not exportable. `signature(for:)` hashes the message with SHA-256. `ECDSASignature.rawRepresentation` is the 64-byte `r || s` form, high-s or low-s. The public key's `x963Representation` is the 65-byte uncompressed point `0x04 || x || y`.

This repository has no Swift signer. A later client can send `rawRepresentation` unchanged. The server normalizes `s`. The client may also fold `s` before it sends, and does not have to.

Ed25519 (`Curve25519.Signing`) is available in CryptoKit and is a simpler signature, and it is not a Secure Enclave key. A software key can leave the device in a backup or on a jailbroken phone. The point of device binding is that the approving key does not leave the enclave, so v0 uses P-256. Passkeys and WebAuthn also use ES256, which leaves a later App Attest or passkey enrollment on the same verify path. Those are out of scope here.

The signed message is the UTF-8 of the challenge's canonical JSON: `sort_keys`, separators `( ",", ":" )`, the same `canonical_json` as the rest of the mid-plane. The server never holds the private key. `cryptography==51.0.1` verifies. This module does not sign.

A device that already has a Secure Enclave key signs the canonical bytes like this. This repository does not add that Swift:

```swift
let key = try SecureEnclave.P256.Signing.PrivateKey()
let signature = try key.signature(for: canonicalUTF8)
let raw = signature.rawRepresentation          // 64 bytes, r || s
let point = key.publicKey.x963Representation   // 65 bytes, 0x04 || x || y
```

Enrollment stores `encode_p256_public_key` of that point: unpadded base64url, 87 characters. The signature is unpadded base64url, 86 characters.

## Challenge

`ApprovalChallenge` is the signed object. `v` is `1`.

| Field | Rule |
| --- | --- |
| `v` | Integer `1`. |
| `run_id` | Slug, 1–128 characters, `[A-Za-z0-9][A-Za-z0-9._:-]*`. The run this approval is for. |
| `step` | Same slug form. The gated step id the server stored (a Clearance step id, or the approval id). |
| `action_digest` | 64 lowercase hex characters. SHA-256 of the canonical action payload. |
| `client_id` | Same slug form. Approval rows are scoped to a client. A signature for `ios-dev` does not verify for another client. |
| `device_id` | Same slug form. Opaque device slug, not a person's name. |
| `role` | Lowercase slug, `[a-z][a-z0-9_]{0,31}`. The step's expected role defaults to `owner`. |
| `nonce` | 22–128 characters from `[A-Za-z0-9_-]`. 128 bits of local randomness is the floor (`secrets.token_urlsafe(16)` is 22 characters). One nonce is accepted once, across every device. |
| `expires_at` | `YYYY-MM-DDTHH:MM:SS.ffffffZ`. Compared to the `now` the caller passes. The verifier does not read the system clock. |

`build_challenge` mints this object with a TTL of 1 to 300 seconds. There is no HTTP route that returns it. A future issuer should be the server, so the phone does not choose `expires_at` or the nonce. The signature covers both, which stops the phone from extending them after the server has chosen them.

Canonical form for `payload_digest({"step_id": "step-1"})`, client `ios-dev`, device `iphone-1`, nonce `nonce-0123456789abcdef`, expiry `2026-12-08T20:05:00.000000Z`:

```text
{"action_digest":"f1cfe7373e141b9b66711b6b668dcb90a914ac4f8079c6d84a16f4a6fb39501c","client_id":"ios-dev","device_id":"iphone-1","expires_at":"2026-12-08T20:05:00.000000Z","nonce":"nonce-0123456789abcdef","role":"owner","run_id":"run-1","step":"step-1","v":1}
```

## Signed approval

`SignedDeviceApproval` is the object a caller verifies.

| Field | Rule |
| --- | --- |
| `challenge` | An `ApprovalChallenge`. Extra fields are rejected. |
| `signature` | Unpadded base64url of the 64-byte `r \|\| s` signature. High-s is accepted after the server folds `s`. |

```json
{
  "challenge": {
    "action_digest": "f1cfe7373e141b9b66711b6b668dcb90a914ac4f8079c6d84a16f4a6fb39501c",
    "client_id": "ios-dev",
    "device_id": "iphone-1",
    "expires_at": "2026-12-08T20:05:00.000000Z",
    "nonce": "nonce-0123456789abcdef",
    "role": "owner",
    "run_id": "run-1",
    "step": "step-1",
    "v": 1
  },
  "signature": "<86-character unpadded base64url>"
}
```

The models are `ApprovalChallenge` and `SignedDeviceApproval` in `midplane/integrations/device_approval.py`. JSON Schema drafts live next to the other internal snapshots:

- `contracts/snapshots/device-approval-challenge-v0.schema.json`
- `contracts/snapshots/device-approval-signed-v0.schema.json`
- `contracts/snapshots/device-enrollment-v0.schema.json`

They are internal. They are not served and they are not part of the OpenAPI drift check. `tests/test_device_approval.py` fails if a snapshot drifts from the schema function.

## Device enrollment

One row is one device. The verifier does not enroll, does not persist, and does not revoke. The caller passes the rows.

| Field | Rule |
| --- | --- |
| `device_id` | Slug, as on the challenge. |
| `public_key` | Unpadded base64url of the 65-byte uncompressed P-256 point. The point has to be on the curve. |
| `role` | Lowercase role slug. `owner` is the role a gated step expects unless the caller passes another. |
| `enrolled_at` | `YYYY-MM-DDTHH:MM:SS.ffffffZ`. A future timestamp is `not_yet_enrolled`. |
| `revoked_at` | The same timestamp form, or null. Any non-null value revokes the device, including a timestamp in the future. Revocation is not a schedule. |

There is no name column, no Apple identifier, and no private key. A duplicate `device_id` in one call is `validation_error`. The module does not pick a row.

## Verify API

```python
verify_device_approval(
    approval,
    *,
    expected,          # ExpectedStep: run_id, step, action_digest, client_id, role="owner"
    enrollments,       # sequence of DeviceEnrollment
    ledger,            # NonceLedger
    now,               # timezone-aware datetime; naive is validation_error
    mode="off",        # off | warn | block
    max_ttl_seconds=300,
) -> VerificationResult
```

`VerificationResult` carries `mode`, `code`, `device_id`, and `role`. `role` is set only when `code` is `ok`. `device_id` on a failure is the id from the challenge after it has parsed, which is not proof the device is enrolled.

`binding_mode_from_env` reads `APPROVAL_DEVICE_BINDING`. Missing is `off`. `off`, `warn`, and `block` are the only accepted values, case-insensitive. Anything else, including `on` and `true`, raises `DeviceApprovalConfigError`. A typo must not look like a chosen mode. `warn` with `MIDPLANE_ENV=test` stays `warn`. `warn` without that environment returns `block` and logs an error. `refuse_device_binding_warn_outside_test` raises `DeviceBindingModeRefused` in that same case. Gateway startup calls it. The decision route still does not verify a signature.

`MemoryNonceLedger` implements `seen` and `consume` with a lock. `consume` returns false when the nonce is already present. The ledger is in memory. Consumed nonces stay in that set until the process exits, and they are not written anywhere. Used nonces must be persisted before `block` mode is enabled in production. v0 does not add that store.

| Code | When |
| --- | --- |
| `ok` | Every check passed and the nonce was consumed. `role` is the enrollment slug. |
| `binding_off` | Mode is `off`. No check ran. |
| `validation_error` | The approval, the expected step, the enrollment list, the clock, or `max_ttl_seconds` is malformed. |
| `run_mismatch` | `run_id` differs. |
| `step_mismatch` | `step` differs. |
| `digest_mismatch` | `action_digest` differs. |
| `client_mismatch` | `client_id` differs. |
| `approval_expired` | `expires_at` is at or before `now`. |
| `expiry_too_long` | `expires_at` is more than `max_ttl_seconds` after `now`. |
| `unknown_device` | `device_id` is not in the list. |
| `device_revoked` | `revoked_at` is set. |
| `not_yet_enrolled` | `enrolled_at` is after `now`. |
| `role_mismatch` | Challenge, enrollment, and expected role are not the same slug. |
| `bad_signature` | The encoding is not a 64-byte signature with `r` and `s` in range, or it does not verify under the enrolled key after low-s normalization. |
| `nonce_reused` | This nonce was already consumed. |

## Config

| Variable | Values | Default |
| --- | --- | --- |
| `APPROVAL_DEVICE_BINDING` | `off` \| `warn` \| `block` | `off` |

`verify_device_approval` defaults `mode` to `off`. A process that exports `APPROVAL_DEVICE_BINDING=block` still gets `binding_off` from a call that omits `mode`. That is deliberate: the flag cannot turn verification on by itself. A call that passes `mode="warn"` still reads `MIDPLANE_ENV`. Outside test that call runs as `block`.

`MIDPLANE_APPROVALS` is a different flag. It stays off. This spec does not change it.

## What this version does not do

- No enrollment UI, no enrollment table, and no revoke API.
- No key attestation and no App Attest. A public key in the list is trusted because the caller passed it.
- No Sign in with Apple and no change to bearer API keys.
- No change to `POST /v1/approvals/{id}/decision`, to `X-Owner-Credential`, or to `FakeOwnerVerifier`.
- No iOS signing code in this repository.
- No persisted nonce store, and no HTTP route that issues a challenge. The in-memory ledger is not enough for production `block`.
- No second signature. One enrolled device is enough for `ok`.
- No trading-control change and no training export.

## Owner questions

- P-256 is the scheme because the Secure Enclave can hold it. Confirm that Ed25519 is not required for a device that will not use the enclave.
- The proposed approval window is 300 seconds, the same order as the Rail signature window. The verifier enforces that as `max_ttl_seconds` unless a caller overrides it. Confirm the window.
- v0 accepts a single enrolled device. Confirm whether a lost phone needs a second enrolled device, and whether any step needs two signatures.
- Who may put a public key on the enrollment list before attestation exists, and which `role` slugs other than `owner` may ever satisfy a gated step.

## Related documents

- [Integration points](integration-points.md)
- [Gateway API v0](../api/gateway-v0.md)
- [Mid-plane architecture](mid-plane.md)
- [90-day tracker](../plan/90-day-tracker.md)
- [R-009 in the draft risk register](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/23)
