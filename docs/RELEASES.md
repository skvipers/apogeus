# Publishing Apogeus betas

Start from the public checkout that owns the change and check its remote, branch and diff. Use the same candidate revision for tests, the release tag and the published artifacts. Keep each published tag as a reproducible snapshot. A follow-up build gets a new tag. Push the tested commit and its tag to the owning repository, then create the GitHub prerelease for that tag. Verify the published download from the public release page.

## Server

The [server releases](https://github.com/skvipers/apogeus/releases) distribute the core and its system modules as tagged source. Match the core version in [pyproject.toml](../pyproject.toml) and [apogeus/__init__.py](../apogeus/__init__.py), update the [changelog](../CHANGELOG.md) for a new version, and use the server tag form `vX.Y.Z-beta.N`. Run the [server checks](../AGENTS.md#verification) from the candidate and rerun affected [feature scenarios](FEATURES.md). Describe open limitations at the level actually tested. Projects is still early.

Deploying to an existing supervised instance is a separate operation. When requested, run the following from the server checkout containing the tag.

```powershell
python tools/deploy.py --home <home> --tag <server-tag> --wait
```

The watchdog records the active release in `<home>/deploy.json`. The active server code lives in `<home>/releases/<tag>/`. The deployer tests the release, backs up instance data and waits for the watchdog's verdict. For an upgrade from the beta that bundled optional modules, follow the [module migration instructions](MODULES.md#upgrading-from-the-bundled-beta).

Before publishing, rehearse a server upgrade from the previous beta to a local candidate tag. The verifier creates a disposable Direct home, populates it through the previous release, runs the standard deployer and supervisor, then signs in with the original credential and compares settings, chat, memory, a project-linked note and attachment bytes. The conversation uses the echo provider. Run from a checkout with the bridge dependencies installed.

```powershell
python tools/verify_upgrade_data.py --previous <previous-server-tag> --candidate <local-candidate-tag>
```

## Windows and Android app

1. Build in [apogeus-app](https://github.com/skvipers/apogeus-app). Set `APOGEUS_CORE_ROOT` to the matching server checkout for the desktop executor. Run `.\tools\release.ps1 -Notes '<release notes>'`. The script increments `pubspec.yaml` once for both platforms, runs Flutter analysis and tests, signs the MSIX and APK, and writes `build/release-feed/`. Use `-NoBump` to build an already assigned version. [Signing and build instructions](https://github.com/skvipers/apogeus-app#building-the-release-feed-on-windows)
2. Tag the client commit containing that build number as `vX.Y.Z-beta.BUILD`. Attach the signed MSIX, signed APK, public `Apogeus-publisher.cer` and `latest.json` to the [app release](https://github.com/skvipers/apogeus-app/releases). Compare the published packages' filenames, sizes and SHA-256 hashes with `latest.json`. Keep signing keys, passwords and deployment-specific certificates outside the public release.
3. For an in-app rollout, put the packages and public publisher certificate in the target instance's `<home>/data/releases/`, then replace `latest.json` last. The bridge serves this directory at `/releases/`. Read `/releases/latest.json` from the client-facing server address, check both download URLs and the build number, then use **Settings → App → Updates**. Configure `release_origin` when serving behind a proxy. [Update setup](../README.md#updating)

## Optional modules

Work in [apogeus-modules](https://github.com/skvipers/apogeus-modules). Set the package version in `VERSION` and point `APOGEUS_CORE_ROOT` at a compatible server checkout with the bridge dependencies. Run `python -m unittest discover -s tests`, then `python tools/package_modules.py dist`. Tag the tested module commit in its own repository. Attach the five active modules' MIT ZIPs to the [module release](https://github.com/skvipers/apogeus-modules/releases). Music and Atmosphere are experimental source packages. Personal modules stay in their owner's checkout.

Verify a published ZIP by extracting it into a disposable `<home>/plugins/`, running the server check and exercising the module through a user-visible action. User settings and records live under `<home>/data/modules/<id>/`. Editable forks in `<home>/modules/<id>/` take precedence. [Installation and update instructions](https://github.com/skvipers/apogeus-modules#install-or-update)
