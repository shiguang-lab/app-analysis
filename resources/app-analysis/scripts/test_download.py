"""Local regression checks: python3 -m unittest discover -s scripts -p 'test_*.py'."""
import argparse
import contextlib
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import stat
import struct
import tempfile
import threading
import unittest
from unittest import mock
import zipfile

import apk_utils
import download
import export_device
import preflight


def apk_bytes():
    f = io.BytesIO()
    with zipfile.ZipFile(f, "w") as z:
        z.writestr("AndroidManifest.xml", b"fixture: transport validation only")
        z.writestr("classes.dex", b"fixture")
    return f.getvalue()


APK = apk_bytes()


class Handler(http.server.BaseHTTPRequestHandler):
    ranges = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/proxies":
            body = json.dumps({"proxies": {"route": {"type": "Selector", "now": "original", "all": ["original", "菲律宾 fixture"]},
                                           "菲律宾 fixture": {"type": "ss"}}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = b"<html>captcha</html>" if self.path == "/html" else APK
        start = 0
        ranged = self.headers.get("Range")
        if ranged:
            start = int(ranged.removeprefix("bytes=").rstrip("-"))
            self.ranges.append(start)
        self.send_response(206 if ranged else 200)
        self.send_header("Content-Length", str(len(body) - start))
        if ranged:
            self.send_header("Content-Range", f"bytes {start}-{len(body)-1}/{len(body)}")
        self.end_headers()
        self.wfile.write(body[start:])


class TransferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dest = Path(self.tmp.name) / "base.apk"
        self.op = apk_utils.opener("direct")

    def test_source_digest_and_exact_size(self):
        result = apk_utils.transfer(self.op, self.url + "/apk?secret=hidden", self.dest,
                                    expected_size=len(APK), digest=hashlib.sha256(APK).hexdigest())
        self.assertTrue(result["source_checksum_verified"])
        self.assertNotIn("secret", result["source_url"])
        self.assertEqual(self.dest.read_bytes(), APK)

    def test_wrong_digest_rejects_file(self):
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            apk_utils.transfer(self.op, self.url + "/apk", self.dest, digest="0" * 64)
        self.assertFalse(self.dest.exists())

    def test_wrong_size_rejects_file(self):
        with self.assertRaisesRegex(ValueError, "Size mismatch"):
            apk_utils.transfer(self.op, self.url + "/apk", self.dest, expected_size=len(APK) + 1)
        self.assertFalse(self.dest.exists())

    def test_captcha_html_is_not_an_apk(self):
        with self.assertRaises(zipfile.BadZipFile):
            apk_utils.transfer(self.op, self.url + "/html", self.dest)
        self.assertFalse(self.dest.exists())

    def test_resume_requires_matching_source_identity(self):
        digest = hashlib.sha256(APK).hexdigest()
        part = self.dest.with_name("base.apk.part")
        part.write_bytes(APK[:30])
        apk_utils.write_json(self.dest.with_name("base.apk.part.json"), {"size": len(APK), "md5": None, "sha256": digest})
        Handler.ranges.clear()
        apk_utils.transfer(self.op, self.url + "/apk", self.dest, expected_size=len(APK), digest=digest)
        self.assertEqual(Handler.ranges, [30])
        self.assertEqual(self.dest.read_bytes(), APK)

    def test_unknown_identity_never_appends_stale_bytes(self):
        self.dest.with_name("base.apk.part").write_bytes(b"old version")
        Handler.ranges.clear()
        apk_utils.transfer(self.op, self.url + "/apk", self.dest)
        self.assertEqual(Handler.ranges, [])
        self.assertEqual(self.dest.read_bytes(), APK)

    def test_node_inventory_is_read_only_and_secret_is_not_reported(self):
        output = io.StringIO()
        with mock.patch("sys.argv", ["preflight.py", "--controller", self.url, "--country", "PH", "--secret-env", "TEST_NODE_SECRET"]), \
             mock.patch.object(preflight.platform, "system", return_value="Linux"), \
             mock.patch.object(preflight, "find_tool", return_value=None), \
             mock.patch.object(preflight, "device_check", return_value={"device_gate": {"status": "passed", "errors": [], "online_device_count": 1, "configured_avd_count": 0}}), \
             mock.patch.dict("os.environ", {"TEST_NODE_SECRET": "private-controller-fixture"}, clear=True), \
             contextlib.redirect_stderr(io.StringIO()), \
             contextlib.redirect_stdout(output):
            self.assertEqual(preflight.main(), 0)
        result = json.loads(output.getvalue())
        self.assertFalse(result["network_changed"])
        self.assertTrue(result["vpn_nodes"][1]["matches_country_name"])
        self.assertNotIn("private-controller-fixture", output.getvalue())


class ArchiveAndMetadataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def archive(self, names):
        source = self.root / "sample.apks"
        with zipfile.ZipFile(source, "w") as z:
            for name in names:
                z.writestr(name, APK)
        return source

    def test_all_nested_apks_extracted(self):
        files = apk_utils.unpack_apks(self.archive(["base.apk", "config.arm64_v8a.apk", "config.es.apk"]), self.root / "apks")
        self.assertEqual(len(files), 3)
        self.assertTrue(all(p.read_bytes() == APK for p in files))

    def test_path_traversal_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unsafe archive"):
            apk_utils.unpack_apks(self.archive(["../outside.apk"]), self.root / "apks")
        self.assertFalse((self.root / "outside.apk").exists())

    def test_basename_collision_rejected(self):
        with self.assertRaises(FileExistsError):
            apk_utils.unpack_apks(self.archive(["one/base.apk", "two/base.apk"]), self.root / "apks")

    def test_aptoide_includes_all_splits(self):
        args = argparse.Namespace(sdk_level=35, abi="arm64-v8a", density=480, locale="es_MX", package="com.example.app")
        data = {"package": args.package, "file": {"path": "https://example.test/base.apk"},
                "aab": {"splits": [{"name": "config.arm64_v8a", "path": "https://example.test/arm.apk"},
                                   {"name": "config.es", "path": "https://example.test/es.apk"}]}}
        with mock.patch.object(download, "json_get", return_value={"nodes": {"meta": {"data": data}}}):
            _, files = download.aptoide_candidates(None, args)
        self.assertEqual([x[0] for x in files], ["base.apk", "config.arm64_v8a.apk", "config.es.apk"])

    def test_aptoide_wrong_package_rejected(self):
        args = argparse.Namespace(sdk_level=35, abi="arm64-v8a", density=480, locale="es_MX", package="com.example.app")
        with mock.patch.object(download, "json_get", return_value={"data": {"package": "com.other.app", "file": {"path": "x"}}}):
            with self.assertRaisesRegex(ValueError, "no matching"):
                download.aptoide_candidates(None, args)

    def test_truncated_protocol_does_not_produce_files(self):
        with self.assertRaisesRegex(ValueError, "Truncated"):
            download.parse_proto(b"\x0a\x10abc")

    def test_delivery_protocol_includes_base_and_split(self):
        inner = download.field(3, "https://example.test/base.apk") + download.field(15,
            download.field(1, "config.arm64_v8a") + download.field(5, "https://example.test/arm.apk"))
        response = download.field(1, download.field(21, download.field(1, 1) + download.field(2, inner)))
        profile = {k: "fixture" for k in ["Build.ID", "Build.VERSION.RELEASE", "Build.DEVICE", "Build.HARDWARE", "Build.MODEL", "Build.BRAND", "Build.PRODUCT", "Build.FINGERPRINT", "Vending.versionString"]}
        profile["Build.VERSION.SDK_INT"] = "35"
        profile_path = self.root / "profile.json"
        apk_utils.write_json(profile_path, profile)
        id_path = self.root / "id.txt"
        id_path.write_text("123")
        args = argparse.Namespace(device_profile=str(profile_path), device_id_file=str(id_path), country="PH", language="en-PH", package="com.example.app", version_code=1)
        op = mock.Mock()
        op.open.return_value = io.BytesIO(response)
        files, _ = download.play_files(op, args)
        self.assertEqual([f[0] for f in files], ["base.apk", "split_config.arm64_v8a.apk"])

    def test_device_export_pulls_every_path_with_explicit_serial(self):
        calls = []
        digest = hashlib.sha256(APK).hexdigest()
        paths = ["/data/app/fixture/base.apk", "/data/app/fixture/split_config.arm64_v8a.apk"]
        def fake_adb(adb, serial, *args):
            self.assertEqual(serial, "chosen-device")
            calls.append(args)
            if args[:3] == ("shell", "pm", "path"):
                return "\n".join("package:" + p for p in paths)
            if args[:3] == ("shell", "toybox", "sha256sum"):
                return digest + "  " + args[3] + "\n"
            if args[0] == "pull":
                Path(args[2]).write_bytes(APK)
                return ""
            raise AssertionError("Unexpected device action: " + str(args))
        out = self.root / "export"
        with mock.patch("sys.argv", ["export_device.py", "--serial", "chosen-device", "--package", "com.example.app", "--out", str(out)]), \
             mock.patch.object(export_device, "find_tool", return_value="fixture-adb"), \
             mock.patch.object(export_device, "require_device_environment", return_value={"status": "passed"}), \
             mock.patch.object(export_device, "adb_run", side_effect=fake_adb), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(export_device.main(), 0)
        data = json.loads((out / "download.json").read_text())
        self.assertEqual(len(data["files"]), 2)
        self.assertEqual(sum(c[0] == "pull" for c in calls), 2)
        self.assertTrue(all(f["source_checksum_verified"] for f in data["files"]))

    def test_device_export_hash_mismatch_does_not_finish(self):
        def fake_adb(adb, serial, *args):
            if args[:3] == ("shell", "pm", "path"):
                return "package:/data/app/fixture/base.apk"
            if args[:3] == ("shell", "toybox", "sha256sum"):
                return "0" * 64 + "  /data/app/fixture/base.apk\n"
            if args[0] == "pull":
                Path(args[2]).write_bytes(APK)
                return ""
            raise AssertionError(str(args))
        out = self.root / "failed-export"
        with mock.patch("sys.argv", ["export_device.py", "--serial", "chosen-device", "--package", "com.example.app", "--out", str(out)]), \
             mock.patch.object(export_device, "find_tool", return_value="fixture-adb"), \
             mock.patch.object(export_device, "require_device_environment", return_value={"status": "passed"}), \
             mock.patch.object(export_device, "adb_run", side_effect=fake_adb), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(export_device.main(), 1)
        self.assertEqual(json.loads((out / "download.json").read_text())["status"], "failed")
        self.assertFalse((out / "apks/base.apk").exists())


class AnonymousPlayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        profile = {k: "fixture" for k in ["Build.ID", "Build.VERSION.RELEASE", "Build.DEVICE", "Build.HARDWARE", "Build.MODEL", "Build.BRAND", "Build.PRODUCT", "Build.FINGERPRINT", "Vending.versionString"]}
        profile["Build.VERSION.SDK_INT"] = "35"
        (self.root / "profile.json").write_text(json.dumps(profile))
        (self.root / "id.txt").write_text("123")
        self.args = argparse.Namespace(package="com.example.app", country="PH", language="en-PH",
            device_profile=str(self.root / "profile.json"), device_id_file=str(self.root / "id.txt"))

    def response(self, package="com.example.app", code=123):
        f = download.field
        version = f(1, code) + f(2, "1.2.3") + f(3, 1)
        metadata = f(1, f(1, package)) + f(3, f(2, version))
        return f(11, f(2, metadata))

    def test_anonymous_details_uses_getitems_and_matching_package(self):
        op = mock.Mock()
        op.open.return_value = io.BytesIO(self.response("com.other.app", 999) + self.response())
        result = download.play_details(op, self.args)
        self.assertEqual(result["source_version_code"], 123)
        req = op.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://play.googleapis.com/fdfe/getItems")
        self.assertEqual(req.get_method(), "POST")
        self.assertNotIn("Authorization", req.headers)
        self.assertIn("X-ps-rh", req.headers)
        self.assertIn(b"com.example.app", req.data)

    def test_missing_target_is_not_treated_as_delivery_failure(self):
        op = mock.Mock()
        op.open.return_value = io.BytesIO(self.response("com.other.app"))
        with self.assertRaisesRegex(ValueError, "getItems returned no matching package"):
            download.play_details(op, self.args)

    def test_missing_version_is_not_guessed(self):
        op = mock.Mock()
        op.open.return_value = io.BytesIO(self.response(code=0))
        with self.assertRaisesRegex(ValueError, "DeviceConfigurationProto"):
            download.play_details(op, self.args)

    def test_delivery_denied_reports_status_and_device_config_hint(self):
        response = download.field(1, download.field(21, download.field(1, 2)))
        op = mock.Mock()
        op.open.return_value = io.BytesIO(response)
        self.args.version_code = 207
        with self.assertRaisesRegex(ValueError, r"status=2.*DeviceConfigurationProto \(field 18\)"):
            download.play_files(op, self.args)

    def test_cli_without_version_resolves_before_delivery(self):
        seen = []
        def details(op, args):
            seen.append("getItems")
            return {"source_version_code": 123, "source_version": "1.2.3"}
        def delivery(op, args):
            self.assertEqual(args.version_code, 123)
            seen.append("delivery")
            return [("base.apk", b"https://example.test/base.apk", b"")], {}
        out = self.root / "out"
        argv = ["download.py", "play", "--package", self.args.package, "--out", str(out),
            "--country", "PH", "--language", "en-PH", "--device-profile", self.args.device_profile,
            "--device-id-file", self.args.device_id_file]
        with mock.patch("sys.argv", argv), \
             mock.patch.object(download, "require_device_environment", return_value={}), \
             mock.patch.object(download, "play_details", side_effect=details), \
             mock.patch.object(download, "play_files", side_effect=delivery), \
             mock.patch.object(download, "transfer", return_value={}), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(download.main(), 0)
        self.assertEqual(seen, ["getItems", "delivery"])
        report = json.loads((out / "download.json").read_text())
        self.assertEqual(report["source_version_code"], 123)
        self.assertIsNone(report["requested_version_code"])
        self.assertEqual(report["declared_files"], ["base.apk"])

    def test_explicit_version_is_preserved_before_delivery(self):
        out = self.root / "explicit"
        def delivery(op, args):
            record = json.loads((out / "download.json").read_text())
            self.assertEqual(record["requested_version_code"], 123)
            self.assertEqual(args.version_code, 123)
            return [("base.apk", b"https://example.test/base.apk", b"")], {}
        argv = ["download.py", "play", "--package", self.args.package, "--out", str(out),
                "--version-code", "123", "--country", "PH", "--language", "en-PH",
                "--device-profile", self.args.device_profile, "--device-id-file", self.args.device_id_file]
        with mock.patch("sys.argv", argv), mock.patch.object(download, "require_device_environment", return_value={}), \
             mock.patch.object(download, "play_files", side_effect=delivery), \
             mock.patch.object(download, "play_details", side_effect=AssertionError("Exact version must not be replaced")), \
             mock.patch.object(download, "transfer", return_value={}), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(download.main(), 0)
        self.assertEqual(json.loads((out / "download.json").read_text())["requested_version_code"], 123)


class CheckinAndDeviceConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.profile = {
            "Build.VERSION.SDK_INT": "34",
            "Build.VERSION.RELEASE": "14",
            "Build.ID": "UE1A.230829.050",
            "Build.DEVICE": "emu64a",
            "Build.HARDWARE": "ranchu",
            "Build.MODEL": "sdk_gphone64_arm64",
            "Build.BRAND": "google",
            "Build.MANUFACTURER": "Google",
            "Build.PRODUCT": "sdk_gphone64_arm64",
            "Build.BOOTLOADER": "unknown",
            "Build.RADIO": "1.0.0",
            "Build.FINGERPRINT": "google/sdk_gphone64_arm64/emu64a:14/UE1A.230829.050/123456:user/release-keys",
            "Build.TIME": 1700000000,
            "Vending.versionString": "42.1.21-31",
            "Vending.version": 84212130,
            "GSF.version": 243615037,
            "Platforms": ["arm64-v8a"],
            "Features": ["android.hardware.wifi", "android.hardware.camera"],
            "SharedLibraries": ["android.ext.shared", "org.apache.http.legacy"],
            "Locales": ["es_MX"],
            "Screen.Width": 1280,
            "Screen.Height": 2856,
            "Screen.Density": 480,
            "Screen.Layout": 2,
            "TouchScreen": 3,
            "Keyboard": 1,
            "Navigation": 1,
            "HasHardKeyboard": False,
            "HasFiveWayNavigation": False,
            "GL.Version": 196609,
            "GL.Extensions": ["GL_OES_EGL_image", "GL_EXT_debug_marker"],
            "TimeZone": "America/Mexico_City",
        }

    def test_checkin_request_carries_device_configuration_proto_field_18(self):
        payload = download.build_checkin_request(self.profile, locale="es-MX", timezone="America/Mexico_City")
        req = download.parse_proto(payload)
        self.assertEqual(req[2], [0])
        self.assertEqual(req[6], [b"es_MX"])
        self.assertEqual(req[12], [b"America/Mexico_City"])
        self.assertEqual(req[14], [3])
        self.assertIn(18, req)

        checkin = download.parse_proto(req[4][0])
        build = download.parse_proto(checkin[1][0])
        self.assertEqual(build[1], [self.profile["Build.FINGERPRINT"].encode()])
        self.assertEqual(build[2], [b"ranchu"])
        self.assertEqual(build[9], [b"emu64a"])
        self.assertEqual(build[10], [34])
        self.assertEqual(build[11], [b"sdk_gphone64_arm64"])
        self.assertEqual(build[12], [b"Google"])
        self.assertEqual(build[13], [b"sdk_gphone64_arm64"])
        self.assertEqual(checkin[12], [1])

        cfg = download.parse_proto(req[18][0])
        self.assertEqual(cfg[1], [3])
        self.assertEqual(cfg[2], [1])
        self.assertEqual(cfg[3], [1])
        self.assertEqual(cfg[4], [2])
        self.assertEqual(cfg[5], [0])
        self.assertEqual(cfg[6], [0])
        self.assertEqual(cfg[7], [480])
        self.assertEqual(cfg[8], [196609])
        self.assertEqual(cfg[9], [b"android.ext.shared", b"org.apache.http.legacy"])
        self.assertEqual(cfg[10], [b"android.hardware.wifi", b"android.hardware.camera"])
        self.assertEqual(cfg[11], [b"arm64-v8a"])
        self.assertEqual(cfg[12], [1280])
        self.assertEqual(cfg[13], [2856])
        self.assertEqual(cfg[14], [b"es_MX"])
        self.assertEqual(cfg[15], [b"GL_OES_EGL_image", b"GL_EXT_debug_marker"])

    def test_device_configuration_proto_rejects_incomplete_profile(self):
        for key, bad_val in [("Screen.Width", 0), ("Platforms", []), ("Features", [])]:
            broken = dict(self.profile)
            broken[key] = bad_val
            with self.assertRaises(ValueError):
                download.build_device_config_proto(broken)

    def test_checkin_response_decodes_field_7_as_fixed64_little_endian(self):
        expected_id = 0x8F123456789ABCDE  # High bit set (> 2**63)
        expected_token = 0x1122334455667788
        raw = (
            download.field(1, 1)
            + download.field(6, 1)
            + download.fixed64(7, expected_id)
            + download.fixed64(8, expected_token)
        )
        parsed = download.parse_checkin_response(raw)
        self.assertEqual(parsed["android_id"], expected_id)
        self.assertEqual(parsed["security_token"], expected_token)
        self.assertTrue(parsed["market_ok"])
        self.assertTrue(parsed["stats_ok"])
        self.assertNotEqual(parsed["android_id"], struct.unpack(">Q", struct.pack("<Q", expected_id))[0])

    def test_checkin_response_rejects_missing_or_invalid_field_7(self):
        with self.assertRaisesRegex(ValueError, "fixed64 android_id"):
            download.parse_checkin_response(download.field(1, 1))
        with self.assertRaisesRegex(ValueError, "fixed64 android_id"):
            download.parse_checkin_response(download.field(7, 12345))  # varint instead of fixed64
        with self.assertRaisesRegex(ValueError, "invalid android_id"):
            download.parse_checkin_response(download.fixed64(7, 0))

    def test_collect_device_profile_reads_adb_properties(self):
        getprop_out = "\n".join([
            "[ro.build.version.sdk]: [34]",
            "[ro.build.version.release]: [14]",
            "[ro.build.id]: [UE1A.230829.050]",
            "[ro.product.device]: [emu64a]",
            "[ro.hardware]: [ranchu]",
            "[ro.product.model]: [sdk_gphone64_arm64]",
            "[ro.product.brand]: [google]",
            "[ro.product.manufacturer]: [Google]",
            "[ro.product.name]: [sdk_gphone64_arm64]",
            "[ro.build.fingerprint]: [google/sdk_gphone64_arm64/emu64a:14/UE1A.230829.050/1:user/release-keys]",
            "[ro.product.cpu.abilist]: [arm64-v8a,armeabi-v7a]",
            "[ro.opengles.version]: [196609]",
            "[persist.sys.timezone]: [America/Mexico_City]",
            "[ro.product.locale]: [es-MX]",
        ])
        def fake_adb(adb, serial, *args):
            self.assertEqual(serial, "emulator-5554")
            cmd = " ".join(args)
            if cmd == "shell getprop":
                return getprop_out
            if cmd == "shell dumpsys package com.android.vending":
                return "    versionCode=84212130 minSdk=23\n    versionName=42.1.21-31\n"
            if cmd == "shell dumpsys package com.google.android.gms":
                return "    versionCode=243615037 minSdk=23\n"
            if cmd == "shell wm size":
                return "Physical size: 1080x2400\nOverride size: 1280x2856\n"
            if cmd == "shell wm density":
                return "Physical density: 420\nOverride density: 480\n"
            if cmd == "shell pm list features":
                return "feature:reqGlEsVersion=0x30001\nfeature:android.hardware.wifi\nfeature:android.hardware.wifi\nfeature:android.hardware.camera=1\n"
            if cmd == "shell pm list libraries":
                return "library:android.ext.shared\nlibrary:org.apache.http.legacy\n"
            if cmd == "shell dumpsys SurfaceFlinger":
                return "GLES: Google, Android Emulator, OpenGL ES 3.1\nGL_OES_EGL_image GL_EXT_debug_marker\n"
            raise AssertionError(f"Unexpected adb command: {args}")

        with mock.patch.object(download, "adb_run", side_effect=fake_adb):
            prof = download.collect_device_profile("adb", "emulator-5554")
        self.assertEqual(prof["Screen.Width"], 1280)
        self.assertEqual(prof["Screen.Height"], 2856)
        self.assertEqual(prof["Screen.Density"], 480)
        self.assertEqual(prof["Platforms"], ["arm64-v8a", "armeabi-v7a"])
        self.assertEqual(prof["Features"], ["android.hardware.wifi", "android.hardware.camera"])
        self.assertEqual(prof["SharedLibraries"], ["android.ext.shared", "org.apache.http.legacy"])
        self.assertEqual(prof["GL.Version"], 196609)
        self.assertEqual(prof["GL.Extensions"], ["GL_OES_EGL_image", "GL_EXT_debug_marker"])
        self.assertEqual(prof["Vending.versionString"], "42.1.21-31")
        self.assertEqual(prof["GSF.version"], 243615037)

    def test_cli_checkin_writes_private_files_and_does_not_leak_id(self):
        private_dir = self.root / "private-new"
        profile_path = private_dir / "profile.json"
        id_path = private_dir / "device-id.txt"
        assigned_id = 0x3A2B1C0D9E8F7766
        secret_token = 0x9988776655443322
        raw_resp = download.field(1, 1) + download.field(6, 1) + download.fixed64(7, assigned_id) + download.fixed64(8, secret_token)
        seen_requests = []
        class FakeOp:
            def open(self, req, timeout=35):
                seen_requests.append(req)
                return io.BytesIO(raw_resp)

        stdout = io.StringIO()
        argv = [
            "download.py", "checkin", "--serial", "emulator-5554",
            "--country", "MX", "--language", "es-MX",
            "--device-profile", str(profile_path), "--device-id-file", str(id_path),
        ]
        with mock.patch("sys.argv", argv), \
             mock.patch.object(download, "require_device_environment", return_value={"status": "passed"}), \
             mock.patch.object(download, "find_tool", return_value="fixture-adb"), \
             mock.patch.object(download, "collect_device_profile", return_value=self.profile), \
             mock.patch.object(download, "opener", return_value=FakeOp()), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(download.main(), 0)

        self.assertEqual(len(seen_requests), 1)
        self.assertEqual(seen_requests[0].full_url, download.CHECKIN_URL)
        self.assertIn(18, download.parse_proto(seen_requests[0].data))
        self.assertEqual(id_path.read_text().strip(), str(assigned_id))
        self.assertEqual(json.loads(profile_path.read_text())["GL.Version"], 196609)
        self.assertEqual(stat.S_IMODE(private_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(profile_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(id_path.stat().st_mode), 0o600)
        out_text = stdout.getvalue()
        self.assertNotIn(str(assigned_id), out_text)
        self.assertNotIn(str(secret_token), out_text)
        summary = json.loads(out_text)
        self.assertEqual(summary["status"], "registered")
        self.assertTrue(summary["device_config_included"])
        self.assertEqual(summary["android_id_field_encoding"], "fixed64_<Q")

    def test_checkin_refuses_writing_inside_resource_root(self):
        inside = Path(download.__file__).resolve().parents[1] / "should-not-exist.txt"
        with self.assertRaisesRegex(ValueError, "skill resource directory"):
            download.ensure_outside_resource_root(inside)
        self.assertFalse(inside.exists())


if __name__ == "__main__":
    unittest.main()
