# Dejavú iOS

SwiftUI client for the Mid-plane Gateway API v0. It starts a `code_review` run, follows the run's event stream, and reads the episode the gateway writes. The agent runtime stays on the mid-plane: the app does not choose a model or a tool list, and it does not send `source`.

The app targets iOS 17. The generated gateway package requires Swift 6.

## Layout

| Path | Role |
| --- | --- |
| `ios/Package.swift` | `MidplaneKit`: protocol, mock, live client, view models, tests |
| `ios/Rail/Package.swift` | `RailKit`: a separate package. Protocol, mock, live client, view models, tests |
| `ios/Rail/openapi/rail-openapi.yaml` | Rail contract, vendored read-only. Neutral Ops owns it |
| `ios/App/Dejavu.xcodeproj` | SwiftUI app. Mid-plane and Rail are separate tabs |
| `clients/swift` | Generated `MidplaneGateway` client. The app depends on it as a local package. Rail does not |
| `openapi/midplane-v0.yaml` | Mid-plane contract. Do not edit it from the iOS app |

`MidplaneClient` is the app boundary. `LiveMidplaneClient` calls the generated client, including the `text/event-stream` body. `MockMidplaneClient` implements the same protocol with fixture data and no network. The generator returns the event stream as bytes, so the app parses frames locally and decodes `RunStartedData`, `NodeStartedData`, `NodeCompletedData`, `RunCompletedData`, `RunNotExecutedData`, and `RunFailedData`. `run.completed`, `run.not_executed`, and `run.failed` end the stream. The client stops reading after the first of those frames and does not open another connection for that load. Reconnect sends `Last-Event-ID`. An unknown id replays the whole log. A mock diff containing `force-not-executed` ends in `not_executed`.

Errors are `GatewayErrorEnvelope`: `error.code`, `error.message`, `error.request_id`, and `error.details` on `validation_error`. The client sends `X-Request-ID` and shows the echoed id. Authenticated responses expose `RateLimit-Limit`, `RateLimit-Remaining`, and `RateLimit-Reset`. A 429 keeps `Retry-After` and does not send another create until that wait has passed. This matches gateway `0169be4`.

`task_type` on a run and on `run.started` is an open string in that contract, so the generated type is `String`. An unknown value such as `schema_agent` decodes and the UI shows one generic label for every value. The create form still sends `code_review`, because that request field is `const`. `GET /v1/agents` is the only roster. Each entry is `id`, `name`, `title`, `kind`, and `status`. `kind` is an open string. `POST /v1/retrieve` is not a client call.

`clients/swift` generates its symbols as `public` so this package can import them. The OpenAPI file is unchanged.

## Rail

Rail is the ops hub at `https://rail-ops-hub.fly.dev`. It is not behind the mid-plane gateway. The Rail tab stays on the mock until `POST /api/auth/mobile-token` ships. It does not offer a live mode and it does not accept a pasted admin automation token. A device credential, when that proposed exchange is turned on, is a token plus a `tokenId` in the Keychain (`com.dejavu.intelligentmachines.ios.rail` / `rail-bearer`). That item is not the mid-plane key. Do not commit a token.

The Rail tab has three sections. List calls send `lane` and paging only. The server default sort is `updatedAt` descending.

- **Queue** calls `GET /api/requests?lane=desk`.
- **Approvals** calls `GET /api/requests?lane=approvals`. Approve calls `POST /api/requests/{id}/approve` and closes the request. Reject calls `POST /api/requests/{id}/reject`, which returns the request to its owner and leaves it open. Both ask for confirmation first. Reject requires a note. The buttons stay disabled while a request is in flight.
- **Overview** calls `GET /api/reports/overview`. The overdue and stale arrays are uncapped and scroll with the page.
- A request row opens `GET /api/requests/{id}`.

`POST /api/auth/mobile-token` is tagged `x-status: proposed` and is not built. Sign-in collects an email and a 6-digit code, then stops. The call is behind the setting "Call proposed POST /api/auth/mobile-token", which is off. Sign-out calls `DELETE /api/sessions/{tokenId}`. It does not call `POST /api/auth/logout`, which only reads the cookie.

`RailKit` generates its client with swift-openapi-generator. The plugin reads `ios/Rail/Sources/RailAPI/openapi.yaml`, which `ios/Rail/scripts/prepare_generator_spec.py` derives from the vendored file. The script does not add operations or properties. See `ios/RAIL_CONTRACT_QUESTIONS.md` for the shapes the generator cannot consume as written, and for the questions still open with Neutral Ops.

## Open and run

Requirements: Xcode 16 or newer, iOS 17 simulator.

```bash
open ios/App/Dejavu.xcodeproj
```

The scheme is `Dejavu`. The mid-plane tab defaults to **Mock**, so it runs without a gateway and without an API key. Debug settings (the sliders button) switch between Mock and Live. The Rail tab is mock-only. Its settings are the person button on that tab.

Live mode:

```bash
docker compose up --build
```

Compose listens on port 8000 and prints a dev key as `dev api key:`. Paste that into Debug settings. The default base URL is `http://localhost:8000`. The key is stored in the Keychain and is not part of the repo. Mint another with:

```bash
python -m midplane.gateway.keys mint --client ios-dev
```

`GET /healthz` is open. Every `/v1` call sends `Authorization: Bearer`.

The agents list asks for 4 at a time and follows `next_cursor`. Recent runs on the home screen are this session only. The contract has no list-runs route.

This project does not upload to TestFlight or the App Store.

## Test

From the repo root, with Swift 6:

```bash
swift test --package-path ios
swift test --package-path ios/Rail
```

The first command builds `MidplaneKit` and `clients/swift` and runs the package tests: the mock client, the SSE line parser, live request headers against a scripted transport, and view-model state transitions. The second generates the Rail client and runs the Rail mock, the view-model transitions (including approve and reject success and failure), and decoding of the examples in the vendored OpenAPI file. The SwiftUI target is built by Xcode, not by `swift test`.

After replacing `ios/Rail/openapi/rail-openapi.yaml`, regenerate the generator input and check it:

```bash
python3 -m pip install 'pyyaml==6.0.1'
python3 ios/Rail/scripts/prepare_generator_spec.py
python3 ios/Rail/scripts/prepare_generator_spec.py --check
```

## CI

`.github/workflows/ios.yml` runs on a macOS runner when `ios/**`, the workflow, `clients/swift/**`, or `openapi/midplane-v0.yaml` changes. It checks the Rail generator input, runs both package test suites, and builds the app with an iOS Simulator `xcodebuild`. It does not modify the Python test workflow. It does not upload to TestFlight or the App Store.
