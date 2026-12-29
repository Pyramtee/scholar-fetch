# Ubuntu arm64 profiles

`v2-arm64.json` mirrors the `v2.json` profile schema and adds the top-level
`"architecture": "arm64"` marker. It is intended for Ubuntu 22.04 (Jammy)
arm64, matching the package versions used by the existing amd64 profile.

`browser-libs-arm64.json` mirrors `browser-libs.json`. Its entries use Ubuntu
Launchpad's public arm64 packages, not the amd64 packages.

## Pinned artifacts

The following SHA-256 values were calculated from the downloaded public
artifacts on 2026-12-29. The ScholarTool binary was inspected as an ELF file
but was not executed.

| Package | Version | SHA-256 |
| --- | --- | --- |
| ScholarTool arm64 | upstream binary | `8f2379228c0b9649f6c58617ecfcc431e85363b8a864e1a2bde82f2b5692836e` |
| `libslirp0` | `4.6.1-1build1` | `1a641559834e44093931169b4cc14d4631c8d4440f7136e46ee0d0a387383498` |
| `slirp4netns` | `1.0.1-2` | `1ca7183291682218ce4b8538d2ff3079b4a33f3f1b1f01fede087ff21b6ccd67` |
| `libatk1.0-0` | `2.36.0-3build1` | `c666ec66a5ef79274d14528332aaac5be4aeb5e543d8d0f31b9ad86e64db6dad` |
| `libatk-bridge2.0-0` | `2.38.0-3` | `85a170ffcc68a3bc16acb7e520de3e6a8eeaedc3e98e7c32254b502fee03ffbf` |
| `libxcomposite1` | `0.4.5-1build2` | `35b036c97fee61df4981d9e3e08a26e3110a41b30992bd5e11b0cf04c1e16b47` |
| `libxdamage1` | `1.1.5-2build2` | `8075485c8a60869c7490834beb3a40ee2f448b94cab00b1dca08e8103d5c5514` |
| `libxfixes3` | `6.0.0-1` | `6de064af315c0aa15d299e390583fce689d58e3e463b57c0fd35804c86c52d4a` |
| `libxrandr2` | `1.5.2-1build1` | `6edc5451bbdfad37714c33eab557bbace9e0f796ed817b37d56c0b9d091da516` |
| `libgbm1` | `22.0.1-1ubuntu2` | `65fe8b9c135002a20b4530188bac8bbbca5711924222f57af0ffaf13a392cebf` |
| `libxkbcommon0` | `1.4.0-1` | `451be798e301077cde9d34afe00886e6c77699b1734985c2191a7a4ba783911d` |
| `libasound2` | `1.2.6.1-1ubuntu1` | `5fd6e1c76664399be6233ca39c1f0db30cad36577f5466064ff8a95cdd0b28fb` |
| `libatspi2.0-0` | `2.44.0-3` | `aa0a5a64d6afde3b22053d80a4c450121d18bb2b0b94a41af3584d81081c51f2` |
| `libwayland-server0` | `1.20.0-1` | `c7e3c7007ba511ba5429a56eeda06abd1da0b1a21ac0af564d28f04cc472f054` |
| `libxi6` | `1.8-1build1` | `c39433b0046ed2a7151eb772b3fb4c6588ecd454328a40b3688574d0d52c9512` |
| `libxrender1` | `0.9.10-1build4` | `e9a67645ce73ac119f5ebbf95ea42de5a39dddc03f57bfbacb28d82419d3e6b1` |

All `.deb` URLs above are official Launchpad URLs. Their package metadata was
checked with `dpkg-deb -f` and reports `Architecture: arm64`.

## System packages

No requested direct dependency was left unpinned. The profile therefore does
not need placeholder hashes or a system-package marker.

The host still needs the normal sandbox/runtime utilities and the transitive
libraries required by the installed Chromium build. These are system
dependencies, not artifacts in the profile. On a typical Ubuntu arm64 host,
install at least:

```sh
sudo apt-get update
sudo apt-get install -y \
  bubblewrap dpkg curl ca-certificates \
  libc6 libcairo2 libcups2 libdbus-1-3 libdrm2 libexpat1 \
  libglib2.0-0 libnspr4 libnss3 libpango-1.0-0 \
  libx11-6 libxau6 libxcb1 libxdmcp6 libxext6 libxshmfence1 \
  libxss1 libxtst6 zlib1g
```

This list is not a substitute for checking the selected Chromium binary with
`ldd`; browser builds can require additional system libraries. The main agent
is responsible for selecting this profile and arranging the sandbox mounts for
system libraries and the pinned helper packages.
