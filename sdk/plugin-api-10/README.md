# Python Plugin API 10.0

Run these consumers in their own Python 3.12 environment. The wire SDK in
`sdk/python` uses the same import name and remains pinned to the released
Plugin Base support package. Only one SDK should be on the worker's import path.

Public SDK types, the manifest parser, the test registry and the two consumers
come from [Yuki 4.2.1 main](https://github.com/YuanYeYouTao/Yuki/tree/704dd0bb48d25cd2997aa7cb1deb61aa456221d8)
under AGPL-3.0-only. Their Git blob IDs and the upstream test entry point are
recorded in [the source lock](../../tests/fixtures/CORE-074/plugin-api-10/sources.lock.json).

The SDK test helper loads trusted local plugins in the test interpreter.
It checks registration against declared permissions with a temporary registry
and uses FakePluginContext. Production grants, revocation and event delivery
require separate Rust Host tests.

The local loader gives each load a unique module prefix and removes its
submodules on unload or initialization failure. The lock records both the
original loader digest and the local digest. The isolated worker's Admission
requires an explicit permission tuple and a fresh decision after rediscovery.
Registration returns a private registry. Its caller owns start, stop and unload.
