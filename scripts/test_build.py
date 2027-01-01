import base64
import hashlib
import json
from pathlib import Path
import plistlib
import struct
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from build import (build_epoch, download, electron_version, extract_asar,
                   github_release_asset, install_cli_node, mac_app_contents,
                   metadata, normalize_mtimes, npm_package,
                   npm_sidecar_recovery, pack_unpacked_asar, patch_linux,
                   validate_runtime_version, write_debian_metadata, write_tar_gz)


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def archive(self, files, data=b""):
        header = json.dumps({"files": files}).encode()
        body = struct.pack("<II", len(header) + 4, len(header)) + header
        archive = self.root / "app.asar"
        archive.write_bytes(struct.pack("<II", 4, len(body)) + body + data)
        return archive

    def test_recover_omitted_npm_sidecars_only_with_exact_integrity(self):
        manifest = {"name": "node-addon-api", "version": "8.5.0", "main": "index.js"}
        normalized = json.dumps(manifest, indent=2).encode()
        license_data = b"license text"

        def sidecar_entry(data):
            return {
                "unpacked": True,
                "size": len(data),
                "integrity": {"algorithm": "SHA256", "hash": hashlib.sha256(data).hexdigest()},
            }

        archive = self.archive({"node_modules": {"files": {"node-addon-api": {"files": {
            "package.json": sidecar_entry(normalized),
            "LICENSE.md": sidecar_entry(license_data),
        }}}}})

        def mock_install(name, version, destination):
            self.assertEqual((name, version), ("node-addon-api", "8.5.0"))
            destination.mkdir(parents=True)
            (destination / "package.json").write_text(json.dumps({**manifest, "scripts": {"test": "x"}}))
            (destination / "LICENSE.md").write_bytes(license_data)

        output = self.root / "out"
        with patch("build.npm_package", side_effect=mock_install) as install:
            recover = npm_sidecar_recovery(self.root / "npm")
            extract_asar(archive, output, recover_sidecar=recover)
            install.assert_called_once()
            self.assertIsNone(recover("node_modules/unknown/index.js", sidecar_entry(b"data")))
            bad_index = sidecar_entry(b"license texT")
            self.assertIsNone(recover("node_modules/node-addon-api/LICENSE.md", bad_index))
            self.assertIsNone(recover("node_modules/node-addon-api/LICENSE.md", {"unpacked": True}))
            bad_archive = self.archive({"node_modules": {"files": {"node-addon-api": {"files": {
                "LICENSE.md": bad_index,
            }}}}})
            with self.assertRaisesRegex(FileNotFoundError, "Required ASAR sidecar is missing"):
                extract_asar(bad_archive, self.root / "bad", recover_sidecar=recover)
        base = output / "node_modules/node-addon-api"
        self.assertEqual((base / "package.json").read_bytes(), normalized)
        self.assertEqual((base / "LICENSE.md").read_bytes(), license_data)

    def test_cli_node_uses_pinned_checksum_and_falls_back_to_vendor_manifest(self):
        runtime = self.root / "node"
        runtime.mkdir()
        archive = self.root / "node.tar.xz"
        with (patch("build.download", return_value=archive) as download,
              patch("build.unpack_tar") as unpack):
            pinned = install_cli_node(runtime, "22.23.4", "x64")
        self.assertEqual(pinned["url"],
                         "https://nodejs.org/dist/v22.23.4/node-v22.23.4-linux-x64.tar.xz")
        self.assertEqual(pinned["sha256"],
                         "1805bcd35e6815559bd2eb97db438d3fdb0eb3a5e6a977b7c1badca76337e9ce")
        download.assert_called_once_with(pinned["url"], pinned["sha256"])
        unpack.assert_called_once_with(archive, runtime, strip=1)

    def test_unpinned_cli_node_reads_the_vendor_manifest(self):
        runtime = self.root / "node"
        runtime.mkdir()
        sums = "b" * 64 + "  node-v22.99.0-linux-x64.tar.xz\n"

        def fake_run(*args, **kwargs):
            self.assertIn("https://nodejs.org/dist/v22.99.0/SHASUMS256.txt", args)
            return SimpleNamespace(stdout=sums)

        customized = self.root / "node.tar.xz"
        with (patch("build.run", side_effect=fake_run),
              patch("build.download", return_value=customized) as download,
              patch("build.unpack_tar")):
            provenance = install_cli_node(runtime, "22.99.0", "x64")
        self.assertEqual(provenance["url"],
                         "https://nodejs.org/dist/v22.99.0/node-v22.99.0-linux-x64.tar.xz")
        self.assertEqual(provenance["sha256"], "b" * 64)
        download.assert_called_once_with(provenance["url"], "b" * 64)

    def test_unpinned_cli_node_rejects_a_version_missing_from_the_manifest(self):
        runtime = self.root / "node"
        runtime.mkdir()
        with (patch("build.run", return_value=SimpleNamespace(stdout="c" * 64 + "  other.tar.xz\n")),
              patch("build.download")):
            with self.assertRaisesRegex(ValueError, "Cannot verify Node"):
                install_cli_node(runtime, "22.99.0", "x64")
        self.assertTrue(runtime.is_dir())

    def test_framework_version_is_read_from_source(self):
        # A future source version must not inherit the packaging host's runtime.
        plist = self.root / "Frameworks/Electron Framework.framework/Versions/A/Resources/Info.plist"
        plist.parent.mkdir(parents=True)
        plist.write_bytes(plistlib.dumps({"CFBundleVersion": "42.3.7"}))
        self.assertEqual(electron_version(self.root), "42.3.7")

    def test_missing_framework_fails(self):
        with self.assertRaises(ValueError):
            electron_version(self.root)

    def test_packed_files_sidecars_and_executable_permissions(self):
        archive = self.archive({
            "main.js": {"offset": "0", "size": 5, "executable": True},
            "native.node": {"size": 3, "unpacked": True},
        }, b"hello")
        sidecar = self.root / "app.asar.unpacked"
        sidecar.mkdir()
        (sidecar / "native.node").write_bytes(b"ELF")
        output = self.root / "out"
        self.assertEqual(extract_asar(archive, output), [])
        self.assertEqual((output / "main.js").read_bytes(), b"hello")
        self.assertEqual((output / "native.node").read_bytes(), b"ELF")
        self.assertTrue((output / "main.js").stat().st_mode & 0o111)

    def test_absent_foreign_sidecar_is_reported_without_placeholder(self):
        archive = self.archive({"win32-x64": {"files": {"addon.node": {"unpacked": True, "size": 3}}}})
        output = self.root / "out"
        self.assertEqual(extract_asar(archive, output), ["win32-x64/addon.node"])
        self.assertFalse((output / "win32-x64/addon.node").exists())

    def test_unindexed_sidecars_survive_extraction_and_repacking(self):
        archive = self.archive({"main": {"files": {
            "index.js": {"offset": "0", "size": 5},
        }}}, b"hello")
        sidecar = self.root / "app.asar.unpacked"
        preload = sidecar / "main/preload"
        preload.mkdir(parents=True)
        for name in ("fork-preload.cjs", "background-worker.cjs"):
            (preload / name).write_text(f"// {name}")
        # An unindexed executable must retain its permissions as well.
        tool = sidecar / "helper"
        tool.write_bytes(b"ELF")
        tool.chmod(0o755)
        # A stale sidecar must not override a packed entry.
        (sidecar / "main/index.js").write_text("stale")
        output = self.root / "out"
        self.assertEqual(extract_asar(archive, output), [])
        self.assertEqual((output / "main/index.js").read_text(), "hello")
        self.assertTrue((output / "helper").stat().st_mode & 0o111)
        repacked = self.root / "out.asar"
        output.rename(self.root / "out.asar.unpacked")
        pack_unpacked_asar(self.root / "out.asar.unpacked", repacked)
        final = self.root / "final"
        extract_asar(repacked, final)
        for name in ("fork-preload.cjs", "background-worker.cjs"):
            self.assertEqual((final / "main/preload" / name).read_text(), f"// {name}")

    def test_unindexed_sidecar_links_stay_inside_application(self):
        archive = self.archive({})
        sidecar = self.root / "app.asar.unpacked"
        sidecar.mkdir()
        (sidecar / "worker.cjs").write_text("// worker")
        (sidecar / "alias.cjs").symlink_to("worker.cjs")
        output = self.root / "out"
        extract_asar(archive, output)
        self.assertTrue((output / "alias.cjs").is_symlink())
        self.assertEqual((output / "alias.cjs").resolve(), output / "worker.cjs")

    def test_unindexed_sidecar_link_cannot_escape_source(self):
        archive = self.archive({})
        sidecar = self.root / "app.asar.unpacked"
        sidecar.mkdir()
        (self.root / "outside.cjs").write_text("outside")
        (sidecar / "escape.cjs").symlink_to("../outside.cjs")
        with self.assertRaises(ValueError):
            extract_asar(archive, self.root / "out")

    def test_missing_application_sidecar_fails(self):
        archive = self.archive({"main.js": {"unpacked": True, "size": 3}})
        with self.assertRaises(FileNotFoundError):
            extract_asar(archive, self.root / "out")

    def test_absent_macos_framework_signature_is_reported_without_placeholder(self):
        relative = ("node_modules/@tencent/qimei-node/build/Release/QimeiSDKMac.xcframework/"
                    "macos-arm64_x86_64/QimeiSDKMac.framework/_CodeSignature/CodeRequirements-1")
        entry = {"unpacked": True, "size": 3}
        for name in reversed(relative.split("/")):
            entry = {"files": {name: entry}}
        archive = self.archive(entry["files"])
        output = self.root / "out"
        self.assertEqual(extract_asar(archive, output), [relative])
        self.assertFalse((output / relative).exists())

    def test_missing_framework_binary_still_fails(self):
        archive = self.archive({"QimeiSDKMac.framework": {"files": {
            "QimeiSDKMac": {"unpacked": True, "size": 3},
        }}})
        with self.assertRaises(FileNotFoundError):
            extract_asar(archive, self.root / "out")

    def test_archive_cannot_escape_destination(self):
        archive = self.archive({"..": {"files": {"escaped": {"offset": "0", "size": 1}}}}, b"x")
        with self.assertRaises(ValueError):
            extract_asar(archive, self.root / "out")
        self.assertFalse((self.root / "escaped").exists())

    def test_truncated_packed_file_fails(self):
        archive = self.archive({"main.js": {"offset": "0", "size": 10}}, b"x")
        with self.assertRaises(ValueError):
            extract_asar(archive, self.root / "out")

    def test_changed_im_guard_stops_build(self):
        main = self.root / "main"
        main.mkdir()
        (main / "daemon-bootstrap.js").write_text("function changedUpstream(){}")
        with self.assertRaises(ValueError):
            patch_linux(self.root)

    def test_im_patch_preserves_the_upstream_fallback_for_both_versions(self):
        main = self.root / "main"
        main.mkdir()
        target = main / "daemon-bootstrap.js"
        for fallback in ("createHeadlessImChannelsBackend", "createUnavailableImChannelsBackend"):
            with self.subTest(fallback=fallback):
                target.write_text("function createDesktopImChannelsBackend(e){"
                                  f"if(config()?.isOversea===!0)return {fallback}();"
                                  "return nativeBackend(e)}")
                patch_linux(self.root)
                self.assertEqual(target.read_text(), "function createDesktopImChannelsBackend(e){"
                                 f"if(process.platform===`linux`||config()?.isOversea===!0)return {fallback}();"
                                 "return nativeBackend(e)}")

    def test_im_patch_513_layout_preserves_existing_guard(self):
        main = self.root / "main"
        main.mkdir()
        target = main / "daemon-wb-net-routing.js"
        original = ("function createDesktopImChannelsBackend(e,t){"
                    "if(n.f()||x.D()?.isOversea===!0)return createUnavailableImChannelsBackend();"
                    "return nativeBackend(e,t)}")
        target.write_text(original)
        patch_linux(self.root)
        self.assertEqual(target.read_text(), original.replace("if(n.f()", "if(process.platform===`linux`||n.f()"))

    def test_im_patch_refuses_ambiguous_targets_before_writing(self):
        main = self.root / "main"
        main.mkdir()
        code = ("function createDesktopImChannelsBackend(e){"
                "if(config()?.isOversea===!0)return createUnavailableImChannelsBackend();"
                "return nativeBackend(e)}")
        targets = [main / name for name in ("daemon-bootstrap.js", "daemon-wb-net-routing.js")]
        for target in targets:
            target.write_text(code)
        with self.assertRaisesRegex(ValueError, "startup guard changed"):
            patch_linux(self.root)
        for target in targets:
            self.assertEqual(target.read_text(), code)

    def test_vendor_runtime_requires_matching_electron_base(self):
        validate_runtime_version("37.10.3", "37.10.3-24")
        with self.assertRaises(ValueError):
            validate_runtime_version("38.0.0", "37.10.3-24")

    def test_unpacked_asar_roundtrip(self):
        app = self.root / "app.asar.unpacked"
        (app / "main").mkdir(parents=True)
        (app / "main/index.js").write_text("module.exports = 42")
        binary = app / "tool"
        binary.write_bytes(b"ELF")
        binary.chmod(0o755)
        archive = self.root / "app.asar"
        pack_unpacked_asar(app, archive)
        output = self.root / "out"
        self.assertEqual(extract_asar(archive, output), [])
        self.assertEqual((output / "main/index.js").read_text(), "module.exports = 42")
        self.assertTrue((output / "tool").stat().st_mode & 0o111)

    def test_china_metadata_is_reserved_for_linux_runtime_donor(self):
        response = {
            "version": "5.11.8.45417984",
            "url": "https://download.codebuddy.cn/workbuddy/saas/linux-x64-deb/"
                  "WorkBuddy-linux-x64-deb-5.11.8.45417984-2cb2a2cb.deb",
            "sha256hash": "b" * 64,
        }
        with patch("build.run", return_value=SimpleNamespace(stdout=json.dumps(response))) as run:
            result = metadata("workbuddy-linux-x64-deb", edition="china")
        self.assertEqual(run.call_args.args[-1],
                         "https://copilot.tencent.com/v2/update?platform=workbuddy-linux-x64-deb")
        self.assertEqual(result["packageVersion"], "5.11.8.45417984-2cb2a2cb")

    def test_debian_metadata_satisfies_policy(self):
        package = self.root / "deb"
        (package / "opt/WorkBuddy").mkdir(parents=True)
        sandbox = package / "opt/WorkBuddy/chrome-sandbox"
        sandbox.write_text("sandbox")
        sandbox.chmod(0o755)
        (package / "usr/share/applications").mkdir(parents=True)
        desktop = package / "usr/share/applications/workbuddy.desktop"
        desktop.write_text("[Desktop Entry]\nName=WorkBuddy\n")
        desktop.chmod(0o664)  # as copied out of the working tree
        write_debian_metadata(package, "1.2.3-4", "1.2.3", "37.0.0", "amd64")

        control = (package / "DEBIAN/control").read_text()
        for field in ("Package: workbuddy", "Version: 1.2.3-4", "Architecture: amd64",
                      "Section: utils", "Priority: optional"):
            self.assertIn(field, control)
        for library in ("libatspi2.0-0", "libudev1", "libnotify4", "libsecret-1-0"):
            self.assertIn(library, control)
        # Retain Tencent's declared runtime dependencies because the port reuses
        # its Linux Electron/Chromium binaries; not all runtime loads appear in
        # DT_NEEDED entries.
        for library in ("libxss1", "libxtst6", "libuuid1"):
            self.assertIn(library, control)

        docs = package / "usr/share/doc/workbuddy"
        self.assertTrue((docs / "copyright").is_file(), "Debian policy 12.5 needs a copyright file")
        self.assertTrue((docs / "changelog.Debian.gz").is_file())

        sums = (package / "DEBIAN/md5sums").read_text().splitlines()
        self.assertIn("usr/share/applications/workbuddy.desktop", " ".join(sums))
        self.assertFalse([line for line in sums if line.endswith(" control")],
                         "md5sums must not cover the control files")

        self.assertEqual(sandbox.stat().st_mode & 0o7777, 0o4755)
        self.assertEqual(desktop.stat().st_mode & 0o777, 0o644)
        for name in ("postinst", "postrm"):
            script = package / "DEBIAN" / name
            self.assertTrue(script.stat().st_mode & 0o111, f"{name} must be executable")
            subprocess.run(["sh", "-n", str(script)], check=True)

    def test_debian_metadata_uses_declared_epoch_deterministically(self):
        changelogs = []
        for index in range(2):
            package = self.root / f"deb{index}"
            (package / "opt/WorkBuddy").mkdir(parents=True)
            sandbox = package / "opt/WorkBuddy/chrome-sandbox"
            sandbox.write_text("sandbox")
            sandbox.chmod(0o755)
            (package / "usr/share/applications").mkdir(parents=True)
            desktop = package / "usr/share/applications/workbuddy.desktop"
            desktop.write_text("[Desktop Entry]\nName=WorkBuddy\n")
            write_debian_metadata(package, "1.2.3-4", "1.2.3", "37.0.0", "amd64",
                                  epoch=1700000000)
            data = (package / "usr/share/doc/workbuddy/changelog.Debian.gz").read_bytes()
            changelogs.append(data)
            self.assertIn(b"+0000", __import__("gzip").decompress(data))
            expected = 1700000000
            self.assertEqual((package / "opt/WorkBuddy/chrome-sandbox").stat().st_mtime, expected)
            self.assertEqual((package / "DEBIAN/control").stat().st_mtime, expected)
        self.assertEqual(changelogs[0], changelogs[1])

    def test_tar_gz_is_reproducible_for_same_epoch(self):
        source = self.root / "tree"
        source.mkdir()
        (source / "a.txt").write_text("alpha")
        sub = source / "sub"
        sub.mkdir()
        (sub / "b.bin").write_bytes(b"beta")
        first = self.root / "first.tar.gz"
        second = self.root / "second.tar.gz"
        write_tar_gz(first, self.root, 1700000000, member="tree")
        normalize_mtimes(source, 1700000000)
        write_tar_gz(second, self.root, 1700000000, member="tree")
        self.assertEqual(hashlib.sha256(first.read_bytes()).hexdigest(),
                         hashlib.sha256(second.read_bytes()).hexdigest())

    def test_build_epoch_prefers_override_and_falls_back_to_metadata(self):
        with patch.dict("os.environ", {"SOURCE_DATE_EPOCH": "42"}, clear=False):
            self.assertEqual(build_epoch({"timestamp": 7}), 42)
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(build_epoch({"timestamp": 7}), 7)
            self.assertEqual(build_epoch({}), 0)
        with patch.dict("os.environ", {"SOURCE_DATE_EPOCH": "not-a-number"}, clear=False):
            with self.assertRaises(ValueError):
                build_epoch({})

    def test_download_removes_partial_after_checksum_failure(self):
        cache = self.root / "cache"

        def fake_run(*args, **kwargs):
            Path(args[args.index("--output") + 1]).write_bytes(b"wrong")
            return SimpleNamespace(stdout="")

        with patch("build.CACHE", cache), patch("build.run", side_effect=fake_run):
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                download("https://example.test/asset.tar.gz", "a" * 64)

        self.assertEqual(list(cache.iterdir()), [])

    def test_download_replaces_bad_cached_file_and_uses_unique_partial(self):
        cache = self.root / "cache"
        payload = b"verified archive"
        checksum = hashlib.sha256(payload).hexdigest()
        cached = cache / f"sha256-{checksum}" / "asset.tar.gz"
        cached.parent.mkdir(parents=True)
        cached.write_bytes(b"stale")
        partial_paths = []

        def fake_run(*args, **kwargs):
            partial = Path(args[args.index("--output") + 1])
            partial_paths.append(partial)
            partial.write_bytes(payload)
            return SimpleNamespace(stdout="")

        with patch("build.CACHE", cache), patch("build.run", side_effect=fake_run):
            result = download("https://example.test/asset.tar.gz", checksum)

        self.assertEqual(result, cached)
        self.assertEqual(result.read_bytes(), payload)
        self.assertNotEqual(partial_paths[0], cached.with_name("asset.tar.gz.partial"))
        self.assertEqual(list(cache.rglob("*.partial")), [])

    def test_download_cache_hit_is_content_addressed_and_skips_network(self):
        cache = self.root / "cache"
        payload = b"verified archive"
        checksum = hashlib.sha256(payload).hexdigest()
        directory = cache / f"sha256-{checksum}"
        directory.mkdir(parents=True)
        (directory / "asset.tar.gz").write_bytes(payload)

        with patch("build.CACHE", cache), patch("build.run") as run_mock:
            result = download("https://example.test/asset.tar.gz", checksum)

        self.assertEqual(result, directory / "asset.tar.gz")
        run_mock.assert_not_called()

    def test_github_release_asset_rejects_missing_digest(self):
        filename = "native.tar.gz"
        release = {"assets": [{
            "name": filename,
            "browser_download_url": (
                f"https://github.com/WiseLibs/better-sqlite3/releases/download/v1.2.3/{filename}"),
            "digest": None,
        }]}
        with patch("build.run", return_value=SimpleNamespace(stdout=json.dumps(release))), \
                patch("build.download") as download_mock:
            with self.assertRaisesRegex(ValueError, "no SHA-256 digest"):
                github_release_asset("WiseLibs/better-sqlite3", "v1.2.3", filename)
        download_mock.assert_not_called()

    def test_github_release_asset_uses_published_sha256(self):
        filename = "better-sqlite3-v1.2.3-electron-v136-linux-x64.tar.gz"
        url = f"https://github.com/WiseLibs/better-sqlite3/releases/download/v1.2.3/{filename}"
        release = {"assets": [{
            "name": filename,
            "browser_download_url": url,
            "digest": "sha256:" + "a" * 64,
        }]}
        archive = self.root / filename
        with patch("build.run", return_value=SimpleNamespace(stdout=json.dumps(release))), \
                patch("build.download", return_value=archive) as download_mock:
            result = github_release_asset("WiseLibs/better-sqlite3", "v1.2.3", filename)

        self.assertEqual(result, archive)
        download_mock.assert_called_once_with(url, "a" * 64)

    def test_international_app_bundle_name_is_discovered(self):
        contents = self.root / "WorkBuddy AI.app/Contents"
        contents.mkdir(parents=True)
        self.assertEqual(mac_app_contents(self.root), contents)

    def test_international_metadata_rejects_china_download_host(self):
        response = {
            "version": "5.12.3.45607466",
            "url": "https://download.codebuddy.cn/workbuddy/saas/darwin-x64/"
                  "WorkBuddy-darwin-x64-5.12.3.45607466-0c00400a.zip",
            "sha256hash": "a" * 64,
        }
        with patch("build.run", return_value=SimpleNamespace(stdout=json.dumps(response))):
            with self.assertRaisesRegex(ValueError, "Unexpected upstream metadata"):
                metadata("workbuddy-darwin-x64")

    def test_international_metadata_accepts_allowed_static_host(self):
        response = {
            "version": "5.13.4.47406245",
            "url": "https://download.workbuddystatic-intl.com/workbuddy/saas/darwin-x64/"
                   "WorkBuddy-darwin-x64-5.13.4.47406245-82cc282b.zip",
            "sha256hash": "a" * 64,
        }
        with patch("build.run", return_value=SimpleNamespace(stdout=json.dumps(response))):
            result = metadata("workbuddy-darwin-x64")
        self.assertEqual(result["packageVersion"], "5.13.4.47406245-82cc282b")

    def test_metadata_rejects_unknown_download_host(self):
        response = {
            "version": "5.13.4.47406245",
            "url": "https://download.example.test/workbuddy/saas/darwin-x64/"
                   "WorkBuddy-darwin-x64-5.13.4.47406245-82cc282b.zip",
            "sha256hash": "a" * 64,
        }
        with patch("build.run", return_value=SimpleNamespace(stdout=json.dumps(response))):
            with self.assertRaisesRegex(ValueError, "Unexpected upstream metadata"):
                metadata("workbuddy-darwin-x64")

    def test_international_metadata_uses_global_update_and_download_hosts(self):
        response = {
            "version": "5.12.3.45607466",
            "url": "https://download.codebuddy.ai/workbuddy/saas/darwin-x64/"
                  "WorkBuddy-darwin-x64-5.12.3.45607466-0c00400a.zip",
            "sha256hash": "a" * 64,
        }
        with patch("build.run", return_value=SimpleNamespace(stdout=json.dumps(response))) as run:
            result = metadata("workbuddy-darwin-x64")
        self.assertEqual(run.call_args.args[-1],
                         "https://www.workbuddy.ai/v2/update?platform=workbuddy-darwin-x64")
        self.assertEqual(result["packageVersion"], "5.12.3.45607466-0c00400a")

    def test_multiple_app_bundles_are_rejected(self):
        for name in ("WorkBuddy.app", "WorkBuddy AI.app"):
            (self.root / name / "Contents").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "Expected one macOS app bundle"):
            mac_app_contents(self.root)

    def test_npm_package_replaces_bad_cached_archive_in_one_run(self):
        cache = self.root / "cache"
        payload = b"verified npm archive"
        checksum = hashlib.sha512(payload).hexdigest()
        archive = cache / f"sha512-{checksum}" / "koffi.tgz"
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b"corrupt cached archive")
        integrity = base64.b64encode(hashlib.sha512(payload).digest()).decode()
        metadata = {"dist": {
            "tarball": "https://registry.npmjs.org/koffi/-/koffi.tgz",
            "integrity": "sha512-" + integrity,
        }}
        downloads = 0

        def fake_run(*args, **kwargs):
            nonlocal downloads
            if "--output" in args:
                downloads += 1
                Path(args[args.index("--output") + 1]).write_bytes(payload)
                return SimpleNamespace(stdout="")
            return SimpleNamespace(stdout=json.dumps(metadata))

        def fake_unpack(source, output, strip):
            output.mkdir(parents=True)

        destination = self.root / "node_modules/koffi"
        with patch("build.CACHE", cache), patch("build.run", side_effect=fake_run), \
                patch("build.unpack_tar", side_effect=fake_unpack):
            npm_package("koffi", "2.0.0", destination)

        self.assertEqual(downloads, 1)
        self.assertEqual(archive.read_bytes(), payload)
        self.assertTrue(destination.is_dir())

    def test_npm_package_removes_replaced_platform_module(self):
        destination = self.root / "node_modules/koffi"
        destination.mkdir(parents=True)
        (destination / "old.node").write_bytes(b"macOS module")
        archive = self.root / "koffi.tgz"
        archive.write_bytes(b"verified archive")
        integrity = base64.b64encode(hashlib.sha512(archive.read_bytes()).digest()).decode()
        metadata = {"dist": {
            "tarball": "https://registry.npmjs.org/koffi/-/koffi.tgz",
            "integrity": "sha512-" + integrity,
        }}

        def fake_unpack(source, output, strip):
            output.mkdir()
            (output / "linux.node").write_bytes(b"Linux module")

        with patch("build.run", return_value=SimpleNamespace(stdout=json.dumps(metadata))), \
                patch("build.download", return_value=archive), \
                patch("build.unpack_tar", side_effect=fake_unpack):
            npm_package("koffi", "2.0.0", destination)

        self.assertTrue((destination / "linux.node").exists())
        self.assertFalse((destination / "old.node").exists())
        self.assertFalse((destination.parent / "koffi.stale").exists())

    def test_postinst_preserves_port_launcher_and_restores_vendor_removed_launcher(self):
        package = self.root / "deb"
        (package / "opt/WorkBuddy").mkdir(parents=True)
        sandbox = package / "opt/WorkBuddy/chrome-sandbox"
        sandbox.write_text("sandbox")
        sandbox.chmod(0o755)
        launcher_target = package / "opt/WorkBuddy/launch-workbuddy"
        launcher_target.write_text("#!/bin/sh\nexit 0\n")
        launcher_target.chmod(0o755)
        command = package / "usr/bin/workbuddy"
        command.parent.mkdir(parents=True)
        command.write_text('#!/bin/sh\nexec /opt/WorkBuddy/launch-workbuddy "$@"\n')
        command.chmod(0o755)
        write_debian_metadata(package, "1.2.3-4", "1.2.3", "37.0.0", "amd64")

        # Run the generated hook with all filesystem paths jailed to this
        # test's temporary directory.
        postinst = package / "DEBIAN/postinst"
        isolated_postinst = self.root / "postinst-isolated"
        isolated_postinst.write_text(
            postinst.read_text()
            .replace("/usr/bin/workbuddy", str(command))
            .replace("/opt/WorkBuddy/launch-workbuddy", str(launcher_target)))
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        for name in ("rm", "chmod"):
            (fake_bin / name).symlink_to(Path("/usr/bin") / name)
        for name in ("update-desktop-database", "gtk-update-icon-cache"):
            stub = fake_bin / name
            stub.write_text("#!/bin/sh\nexit 0\n")
            stub.chmod(0o755)

        original_command = command.read_text()
        subprocess.run(["/bin/sh", str(isolated_postinst), "configure", "1.2.2"],
                       check=True, env={"PATH": str(fake_bin)})
        self.assertEqual(command.read_text(), original_command)

        # Tencent's old postrm removes /usr/bin/workbuddy after unpacking the
        # new payload; configure must restore the package-owned wrapper.
        command.unlink()
        subprocess.run(["/bin/sh", str(isolated_postinst), "configure", "1.2.2"],
                       check=True, env={"PATH": str(fake_bin)})

        self.assertEqual(command.read_text(),
                         '#!/bin/sh\nexec ' + str(launcher_target) + ' "$@"\n')
        self.assertTrue(command.stat().st_mode & 0o111)


if __name__ == "__main__":
    unittest.main()
