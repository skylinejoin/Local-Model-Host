# License and provenance

This release candidate uses the newly written Game-First prototype and its tests. It does not distribute the historical Breeze Host or GPU Arbiter source, model weights, games, or personal configuration. The original supervision code has unresolved provenance and is intentionally excluded. This is a source-provenance statement, not a legal guarantee.

The repository owner has selected the MIT license for this newly written release, to the extent of the rights they hold; see [LICENSE](LICENSE). This does not grant rights in the historical code or third-party materials. Project concept and requirements by skylinejoin. psutil is installed separately, not bundled, and retains its own license. Microsoft and NVIDIA system interfaces are referenced, not bundled.

The optional NVIDIA CUPTI dependency is independently installed under NVIDIA's proprietary package license. No NVIDIA wheel, DLL, headers, or third-party vendor SDK binary is included in this repository or source release. The optional dependency is not needed for the default dry-run path.
