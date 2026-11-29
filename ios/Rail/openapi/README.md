# Rail OpenAPI

`rail-openapi.yaml` is owned by Neutral Ops. It is vendored here so the iOS app can generate a client. Do not hand-edit it. Propose changes to Neutral Ops, and replace this file only when they publish a new contract.

`ios/Rail/scripts/prepare_generator_spec.py` writes `Sources/RailAPI/openapi.yaml` for swift-openapi-generator. That file is a mechanical rewrite of constructs the generator cannot decode. It is not a second contract. Run the script after replacing the vendored YAML, and do not edit the generator input by hand.
