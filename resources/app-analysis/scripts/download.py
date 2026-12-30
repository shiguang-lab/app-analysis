#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Download original APK artifacts; all commands require an explicit output directory."""
import argparse
import base64
import datetime
import gzip
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid

from apk_utils import find_tool, json_get, opener, public_url, sha256, transfer, unpack_apks, write_json
from preflight import require_device_environment
from progress import emit


PURE_API = "https://api.pureapk.com/m/v3/cms/app_version"
PURE_HEADERS = {
    "x-cv": "3172501", "x-sv": "29", "x-abis": "arm64-v8a,armeabi-v7a,armeabi", "x-gp": "1",
    "Ual-Access-Businessid": "projecta",
    "Ual-Access-ProjectA": '{"pn":"com.apkpure.aegon","vn":"3.17.25.01","lm":"1"}',
    "User-Agent": "APKPure/3.17.25.01 (Aegon)",
}


def pure_candidate(op, package):
    url = PURE_API + "?" + urllib.parse.urlencode({"hl": "en", "package_name": package})
    with op.open(urllib.request.Request(url, headers=PURE_HEADERS), timeout=35) as r:
        raw = r.read()
    matches = re.findall(rb"https://download\.pureapk\.com/b/(?:APK|XAPK)/[A-Za-z0-9_=-]+\?[^\x00-\x20\x7f-\xff\"<>]+", raw)
    if not matches:
        raise ValueError("APKPure returned no candidate; not evidence that the app does not exist")
    # Historical protobuf extraction: ordering is only a candidate, not proof of Play's latest version.
    url = matches[0].decode("ascii")
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    encoded = q.get("_fn", [""])[0]
    filename = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode() if encoded else ""
    return url, filename


def aptoide_candidates(op, args):
    profile = f"maxSdk={args.sdk_level}&maxScreen=normal&maxGles=3.2&myCPU={args.abi}&myDensity={args.density}"
    query = {"package_name": args.package, "aab": "1", "q": base64.b64encode(profile.encode()).decode(),
             "language": args.locale, "nodes": "meta,versions"}
    url = "https://ws75.aptoide.com/api/7/app/get?" + urllib.parse.urlencode(query)
    doc = json_get(op, url)
    data = (doc.get("nodes", {}).get("meta", {}).get("data") or doc.get("data") or {})
    if data.get("package") != args.package or not data.get("file", {}).get("path"):
        raise ValueError("Aptoide returned no matching downloadable package for this device profile")
    files = [("base.apk", data["file"])]
    for split in (data.get("aab") or {}).get("splits", []):
        name = split["name"]
        if not name.endswith(".apk"):
            name += ".apk"
        if Path(name).name != name or "\\" in name:
            raise ValueError("Invalid split name from source")
        files.append((name, split))
    return data, files


# The protobuf helpers and play_headers/play_files are adapted from the local
# anonymous-download.py, itself adapted from AuroraOSS/gplayapi AnonymousDeliveryApi/PsRhSigner.
# Upstream: https://gitlab.com/AuroraOSS/gplayapi
def varint(n):
    n &= (1 << 64) - 1
    out = bytearray()
    while n > 127:
        out.append((n & 127) | 128)
        n >>= 7
    return bytes(out) + bytes([n])


def field(tag, value):
    if isinstance(value, int):
        return varint(tag * 8) + varint(value)
    if isinstance(value, str):
        value = value.encode()
    return varint(tag * 8 + 2) + varint(len(value)) + value


def fixed64(tag, value):
    return varint(tag * 8 + 1) + struct.pack("<Q", value & ((1 << 64) - 1))


def parse_proto(data):
    pos, out = 0, {}
    def vi():
        nonlocal pos
        value, shift = 0, 0
        while pos < len(data) and shift < 70:
            x = data[pos]
            pos += 1
            value |= (x & 127) << shift
            if x < 128:
                return value
            shift += 7
        raise ValueError("Invalid protobuf varint")
    while pos < len(data):
        key = vi()
        tag, typ = key >> 3, key & 7
        if not tag:
            raise ValueError("Invalid protobuf field")
        if typ == 0:
            value = vi()
        elif typ in (1, 2, 5):
            size = vi() if typ == 2 else (8 if typ == 1 else 4)
            if pos + size > len(data):
                raise ValueError("Truncated protobuf field")
            value = data[pos:pos + size]
            pos += size
        else:
            raise ValueError("Unsupported protobuf wire type")
        out.setdefault(tag, []).append(value)
    return out


def compressed(data):
    return base64.urlsafe_b64encode(gzip.compress(data, mtime=0)).decode().rstrip("=")


def play_headers(profile, device_id, country, language):
    millis = int(time.time() * 1000)
    timestamp = field(1, millis // 1000) + field(2, (millis % 1000) * 1000000)
    times = field(6, field(1, field(1, timestamp)) + field(2, timestamp))
    entry = field(1, country) + field(2, timestamp)
    locality = field(2, 1) + field(3, 2) + field(4, "") + field(8, entry) + field(9, entry) + field(11, 0)
    android = (field(1, int(profile["Build.VERSION.SDK_INT"])) + field(2, profile["Build.ID"])
               + field(3, profile["Build.VERSION.RELEASE"]) + field(4, 82201710))
    device = field(1, android) + field(2, b"") + field(3, 1)
    agent = b"".join(field(i, profile[k]) for i, k in [(1, "Build.DEVICE"), (2, "Build.HARDWARE"), (3, "Build.MODEL")])
    agent += (field(4, "Finsky/" + profile["Vending.versionString"]) + field(5, profile["Build.PRODUCT"])
              + field(6, device_id) + field(7, profile["Build.FINGERPRINT"].replace("\\:", ":")))
    head = (field(1, field(1, compressed(times))) + field(11, field(1, compressed(locality)))
            + field(12, field(1, 5)) + field(14, "") + field(20, device) + field(21, agent)
            + field(27, field(1, str(uuid.uuid4())) + field(2, 2)))
    ua = (f"Dalvik/2.1.0 (Linux; U; Android {profile['Build.VERSION.SDK_INT']}; "
          f"{profile['Build.BRAND']} {profile['Build.MODEL']} Build/{profile['Build.ID']})")
    return {"User-Agent": ua, "accept-language": language, "x-dfe-userlanguages": language, "x-ps-rh": compressed(head)}


def play_request_headers(args):
    profile = json.loads(Path(args.device_profile).read_text())
    # A registered anonymous device ID is an input, not a fabricated/random ID.
    device_id = int(Path(args.device_id_file).read_text().strip())
    return play_headers(profile, device_id, args.country.upper(), args.language)


def play_details(op, args):
    # AuroraOSS/gplayapi ItemsAppApi + v2/Item.proto, commit
    # 2f03e8babee8adf791d4f3a3b17c268a704be76c. /details requires an account;
    # /getItems supports the registered device-only X-PS-RH lane.
    headers = play_request_headers(args)
    bits = b"\xfe" + b"\xff" * 15 + b"\x01"  # Fields 1..128, BitSet byte order.
    headers["x-dfe-item-field-mask"] = base64.b64encode(field(3, bits) + field(4, bits)).decode().rstrip("=")
    headers["Content-Type"] = "application/x-protobuf"
    body = field(2, field(1, field(1, field(1, args.package))))
    request = urllib.request.Request("https://play.googleapis.com/fdfe/getItems", data=body, headers=headers)
    with op.open(request, timeout=35) as r:
        response = parse_proto(r.read())
    for item in response.get(11, []):
        metadata = parse_proto(parse_proto(item).get(2, [b""])[0])
        package = parse_proto(metadata.get(1, [b""])[0]).get(1, [b""])[0].decode()
        if package != args.package:
            continue
        generic = parse_proto(metadata.get(3, [b""])[0])
        version = parse_proto(generic.get(2, [b""])[0])
        code = version.get(1, [0])[0]
        if not isinstance(code, int) or code <= 0:
            raise ValueError(
                "Anonymous getItems returned no positive versionCode for the target package; "
                "for device-variant apps ('Varía con el dispositivo' / 'Varies with device'), "
                "verify the registered GSF ID was checked in with DeviceConfigurationProto (field 18)"
            )
        return {"source_version_code": code, "source_version": version.get(2, [b""])[0].decode(),
                "metadata_endpoint": request.full_url}
    raise ValueError("Anonymous getItems returned no matching package; check profile, locale and protocol")


def play_files(op, args):
    headers = play_request_headers(args)
    url = "https://play.googleapis.com/fdfe/delivery?" + urllib.parse.urlencode({"doc": args.package, "vc": args.version_code, "ot": 1})
    with op.open(urllib.request.Request(url, headers=headers), timeout=35) as r:
        raw = r.read()
    outer = parse_proto(raw)
    payload = parse_proto(outer.get(1, [b""])[0])
    delivery = parse_proto(payload.get(21, [b""])[0])
    status = delivery.get(1, [0])[0]
    if status != 1:
        raise ValueError(
            f"Anonymous Play delivery denied (status={status}); "
            "first check whether the checkin GSF ID included DeviceConfigurationProto (field 18), "
            "then verify region, profile and protocol before retrying"
        )
    data = parse_proto(delivery.get(2, [b""])[0])
    files = []
    if data.get(3):
        files.append(("base.apk", data[3][0], data.get(19, [b""])[0]))
    for raw_split in data.get(15, []):
        split = parse_proto(raw_split)
        if split.get(5):
            name = "split_" + split[1][0].decode() + ".apk"
            if Path(name).name != name or "\\" in name:
                raise ValueError("Invalid Play split name")
            files.append((name, split[5][0], split.get(9, [b""])[0]))
    if not files or files[0][0] != "base.apk":
        raise ValueError("No base APK in delivery response")
    return files, {"User-Agent": headers["User-Agent"]}


CHECKIN_URL = "https://android.clients.google.com/checkin"
REQUIRED_PLAY_PROFILE_KEYS = (
    "Build.VERSION.SDK_INT", "Build.ID", "Build.VERSION.RELEASE", "Build.DEVICE",
    "Build.HARDWARE", "Build.MODEL", "Build.BRAND", "Build.PRODUCT",
    "Build.FINGERPRINT", "Vending.versionString",
)


def adb_run(adb, serial, *args):
    r = subprocess.run([adb, "-s", serial, *args], capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise ValueError("adb operation failed: " + r.stderr.strip()[:500])
    return r.stdout


def parse_getprop(output):
    props = {}
    for line in output.splitlines():
        m = re.match(r"^\[([^\]]+)\]: \[(.*)\]$", line.strip())
        if m:
            props[m.group(1)] = m.group(2)
    return props


def parse_wm_size(output):
    override = re.search(r"Override size:\s*(\d+)x(\d+)", output)
    match = override or re.search(r"Physical size:\s*(\d+)x(\d+)", output)
    if not match:
        raise ValueError("Could not parse screen size from wm size")
    return int(match.group(1)), int(match.group(2))


def parse_wm_density(output, fallback=None):
    override = re.search(r"Override density:\s*(\d+)", output)
    match = override or re.search(r"Physical density:\s*(\d+)", output)
    if match:
        return int(match.group(1))
    if fallback and str(fallback).strip().isdigit() and int(fallback) > 0:
        return int(fallback)
    raise ValueError("Could not parse screen density from wm density or ro.sf.lcd_density")


def parse_pm_list(output, prefix):
    items = []
    seen = set()
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith(prefix):
            continue
        value = line[len(prefix):].strip()
        if prefix == "feature:":
            if value.startswith("reqGlEsVersion="):
                continue
            value = value.split("=", 1)[0].strip()
        if value and value not in seen:
            seen.add(value)
            items.append(value)
    return items


def parse_vending_info(output):
    name_match = re.search(r"\bversionName=([^\s]+)", output)
    code_match = re.search(r"\bversionCode=(\d+)", output)
    if not name_match:
        raise ValueError("Could not parse com.android.vending versionName; ensure Play Store is installed on the device")
    info = {"versionString": name_match.group(1)}
    if code_match:
        info["version"] = int(code_match.group(1))
    return info


def parse_gl_extensions(output):
    for line in output.splitlines():
        if line.startswith("GLES:"):
            # SurfaceFlinger often outputs "GLES: vendor, renderer, version" on line 1
            # and extensions on the next line; handle single-line GL_ prefixed lists too.
            continue
        if "GL_" in line and not line.startswith("GLES:"):
            exts = [tok.strip() for tok in line.split() if tok.startswith("GL_")]
            if exts:
                return exts
    return []


def compute_screen_layout(width, height, density):
    sw_dp = min(width, height) * 160.0 / max(density, 1)
    if sw_dp < 320:
        return 1  # SCREENLAYOUT_SIZE_SMALL
    if sw_dp < 480:
        return 2  # SCREENLAYOUT_SIZE_NORMAL
    if sw_dp < 720:
        return 3  # SCREENLAYOUT_SIZE_LARGE
    return 4  # SCREENLAYOUT_SIZE_XLARGE


def collect_device_profile(adb, serial):
    props = parse_getprop(adb_run(adb, serial, "shell", "getprop"))
    vending = parse_vending_info(adb_run(adb, serial, "shell", "dumpsys", "package", "com.android.vending"))
    width, height = parse_wm_size(adb_run(adb, serial, "shell", "wm", "size"))
    density = parse_wm_density(adb_run(adb, serial, "shell", "wm", "density"), props.get("ro.sf.lcd_density"))
    features = parse_pm_list(adb_run(adb, serial, "shell", "pm", "list", "features"), "feature:")
    libraries = parse_pm_list(adb_run(adb, serial, "shell", "pm", "list", "libraries"), "library:")
    if not features:
        raise ValueError("pm list features returned empty output")
    abilist = props.get("ro.product.cpu.abilist") or props.get("ro.product.cpu.abi") or ""
    platforms = [p.strip() for p in abilist.split(",") if p.strip()]
    if not platforms:
        raise ValueError("Could not read CPU ABI list from ro.product.cpu.abilist / ro.product.cpu.abi")
    try:
        gl_version = int(props.get("ro.opengles.version", "196608"))
    except ValueError:
        gl_version = 196608
    try:
        build_time = int(props.get("ro.build.date.utc", "0"))
    except ValueError:
        build_time = 0
    raw_locale = props.get("persist.sys.locale") or props.get("ro.product.locale") or "en-US"
    norm_locale = raw_locale.replace("-", "_")
    gl_extensions = []
    try:
        gl_extensions = parse_gl_extensions(adb_run(adb, serial, "shell", "dumpsys", "SurfaceFlinger"))
    except ValueError:
        gl_extensions = []
    gms_version = None
    try:
        gms_out = adb_run(adb, serial, "shell", "dumpsys", "package", "com.google.android.gms")
        gms_match = re.search(r"\bversionCode=(\d+)", gms_out)
        if gms_match:
            gms_version = int(gms_match.group(1))
    except ValueError:
        gms_version = None

    def pick(*keys, default=""):
        for key in keys:
            val = props.get(key)
            if val:
                return val
        return default

    profile = {
        "Build.VERSION.SDK_INT": pick("ro.build.version.sdk"),
        "Build.VERSION.RELEASE": pick("ro.build.version.release"),
        "Build.ID": pick("ro.build.id"),
        "Build.DEVICE": pick("ro.product.device", "ro.product.vendor.device"),
        "Build.HARDWARE": pick("ro.hardware", "ro.boot.hardware"),
        "Build.MODEL": pick("ro.product.model", "ro.product.vendor.model"),
        "Build.BRAND": pick("ro.product.brand", "ro.product.vendor.brand"),
        "Build.MANUFACTURER": pick("ro.product.manufacturer", "ro.product.vendor.manufacturer"),
        "Build.PRODUCT": pick("ro.product.name", "ro.product.vendor.name"),
        "Build.BOOTLOADER": pick("ro.bootloader", default="unknown"),
        "Build.RADIO": pick("gsm.version.baseband", default=""),
        "Build.FINGERPRINT": pick("ro.build.fingerprint", "ro.system.build.fingerprint"),
        "Build.TIME": build_time,
        "Vending.versionString": vending["versionString"],
        "Platforms": platforms,
        "Features": features,
        "SharedLibraries": libraries,
        "Locales": [norm_locale],
        "Screen.Width": width,
        "Screen.Height": height,
        "Screen.Density": density,
        "Screen.Layout": compute_screen_layout(width, height, density),
        "TouchScreen": 3,
        "Keyboard": 1,
        "Navigation": 1,
        "HasHardKeyboard": False,
        "HasFiveWayNavigation": False,
        "GL.Version": gl_version,
        "GL.Extensions": gl_extensions,
        "TimeZone": pick("persist.sys.timezone", default="UTC"),
        "CellOperator": pick("gsm.operator.numeric", default=""),
        "SimOperator": pick("gsm.sim.operator.numeric", default=""),
    }
    if "version" in vending:
        profile["Vending.version"] = vending["version"]
    if gms_version is not None:
        profile["GSF.version"] = gms_version
    missing = [k for k in REQUIRED_PLAY_PROFILE_KEYS if not str(profile.get(k, "")).strip()]
    if missing:
        raise ValueError("Device profile missing required fields: " + ", ".join(missing))
    return profile


def build_device_config_proto(profile):
    width = int(profile.get("Screen.Width") or 0)
    height = int(profile.get("Screen.Height") or 0)
    density = int(profile.get("Screen.Density") or 0)
    platforms = [str(x).strip() for x in (profile.get("Platforms") or []) if str(x).strip()]
    features = [str(x).strip() for x in (profile.get("Features") or []) if str(x).strip()]
    libraries = [str(x).strip() for x in (profile.get("SharedLibraries") or []) if str(x).strip()]
    locales = [str(x).strip() for x in (profile.get("Locales") or []) if str(x).strip()]
    gl_extensions = [str(x).strip() for x in (profile.get("GL.Extensions") or []) if str(x).strip()]
    if width <= 0 or height <= 0 or density <= 0:
        raise ValueError("DeviceConfigurationProto requires positive Screen.Width, Screen.Height and Screen.Density")
    if not platforms:
        raise ValueError("DeviceConfigurationProto requires non-empty Platforms (CPU ABI list)")
    if not features:
        raise ValueError("DeviceConfigurationProto requires non-empty Features (pm list features)")
    parts = [
        field(1, int(profile.get("TouchScreen", 3))),
        field(2, int(profile.get("Keyboard", 1))),
        field(3, int(profile.get("Navigation", 1))),
        field(4, int(profile.get("Screen.Layout", compute_screen_layout(width, height, density)))),
        field(5, bool(profile.get("HasHardKeyboard", False))),
        field(6, bool(profile.get("HasFiveWayNavigation", False))),
        field(7, density),
        field(8, int(profile.get("GL.Version", 196608))),
    ]
    for lib in libraries:
        parts.append(field(9, lib))
    for feat in features:
        parts.append(field(10, feat))
    for abi in platforms:
        parts.append(field(11, abi))
    parts.append(field(12, width))
    parts.append(field(13, height))
    for loc in locales:
        parts.append(field(14, loc))
    for ext in gl_extensions:
        parts.append(field(15, ext))
    return b"".join(parts)


def build_checkin_request(profile, locale=None, timezone=None, now_sec=None):
    missing = [k for k in REQUIRED_PLAY_PROFILE_KEYS if not str(profile.get(k, "")).strip()]
    if missing:
        raise ValueError("Device profile missing required fields: " + ", ".join(missing))
    fingerprint = str(profile["Build.FINGERPRINT"]).replace("\\:", ":")
    build_time = int(profile.get("Build.TIME") or 0) or (int(time.time()) if now_sec is None else int(now_sec))
    build = b"".join([
        field(1, fingerprint),
        field(2, str(profile["Build.HARDWARE"])),
        field(3, str(profile.get("Build.BRAND", ""))),
        field(4, str(profile.get("Build.RADIO", ""))),
        field(5, str(profile.get("Build.BOOTLOADER", "unknown"))),
        field(6, "android-google"),
        field(7, build_time),
        field(8, int(profile.get("GSF.version", 203615037))),
        field(9, str(profile["Build.DEVICE"])),
        field(10, int(profile["Build.VERSION.SDK_INT"])),
        field(11, str(profile["Build.MODEL"])),
        field(12, str(profile.get("Build.MANUFACTURER") or profile["Build.BRAND"])),
        field(13, str(profile["Build.PRODUCT"])),
        field(14, False),
    ])
    checkin_parts = [field(1, build), field(2, 0)]
    if profile.get("CellOperator"):
        checkin_parts.append(field(6, str(profile["CellOperator"])))
    if profile.get("SimOperator"):
        checkin_parts.append(field(7, str(profile["SimOperator"])))
    checkin_parts.extend([field(8, "mobile-notroaming"), field(9, 0), field(12, 1)])
    checkin_proto = b"".join(checkin_parts)
    locales = profile.get("Locales") or []
    eff_locale = (locale or (locales[0] if locales else "en_US")).replace("-", "_")
    eff_tz = timezone or profile.get("TimeZone") or "UTC"
    device_config = build_device_config_proto(profile)
    return b"".join([
        field(2, 0),
        field(4, checkin_proto),
        field(6, eff_locale),
        field(12, eff_tz),
        field(14, 3),
        field(18, device_config),
        field(20, 0),
    ])


def parse_checkin_response(raw):
    response = parse_proto(raw)
    raw_id = response.get(7, [None])[0]
    if not isinstance(raw_id, bytes) or len(raw_id) != 8:
        raise ValueError("Checkin response missing fixed64 android_id (field 7)")
    android_id = struct.unpack("<Q", raw_id)[0]
    if android_id <= 0:
        raise ValueError("Checkin response returned invalid android_id (<= 0)")
    raw_token = response.get(8, [None])[0]
    security_token = struct.unpack("<Q", raw_token)[0] if isinstance(raw_token, bytes) and len(raw_token) == 8 else None
    return {
        "android_id": android_id,
        "security_token": security_token,
        "market_ok": bool(response.get(6, [0])[0]),
        "stats_ok": bool(response.get(1, [0])[0]),
    }


def play_checkin(op, profile, locale=None, timezone=None):
    payload = build_checkin_request(profile, locale=locale, timezone=timezone)
    ua = f"Android-Checkin/2.0 ({profile['Build.DEVICE']} {profile['Build.ID']})"
    headers = {"Content-Type": "application/x-protobuffer", "User-Agent": ua}
    request = urllib.request.Request(CHECKIN_URL, data=payload, headers=headers, method="POST")
    with op.open(request, timeout=35) as r:
        return parse_checkin_response(r.read())


def ensure_outside_resource_root(path):
    target = Path(path).expanduser().resolve()
    resource_root = Path(__file__).resolve().parents[1]
    try:
        target.relative_to(resource_root)
    except ValueError:
        return target
    raise ValueError("Private device profile/id files must not be written inside the skill resource directory")


def write_private_text(path, content, force=False):
    target = ensure_outside_resource_root(path)
    parent = target.parent
    missing_parents = []
    cur = parent
    while not cur.exists():
        missing_parents.append(cur)
        if cur == cur.parent:
            break
        cur = cur.parent
    if missing_parents:
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        for created in missing_parents:
            try:
                os.chmod(created, 0o700)
            except OSError:
                pass
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if force else os.O_EXCL)
    fd = os.open(str(target), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    finally:
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    return target


def run_checkin(args):
    if not args.serial and not args.device_profile:
        raise ValueError("Provide --serial to collect from a real device/AVD, or --device-profile to reuse an existing profile")
    if args.collect_only and not args.serial:
        raise ValueError("--collect-only requires --serial")
    if not args.collect_only and not args.device_id_file:
        raise ValueError("--device-id-file is required unless --collect-only is set")
    if args.serial:
        profile_path = ensure_outside_resource_root(args.device_profile)
        if profile_path.exists() and not args.force:
            raise ValueError(f"Profile output already exists (use --force to overwrite): {profile_path}")
    if not args.collect_only:
        id_path = ensure_outside_resource_root(args.device_id_file)
        if id_path.exists() and not args.force:
            raise ValueError(f"Device ID output already exists (use --force to overwrite): {id_path}")
    try:
        environment = require_device_environment(args.sdk)
    except ValueError as exc:
        emit("环境检查", "failed", str(exc))
        print(json.dumps({"status": "environment_failed", "error": str(exc), "downstream_allowed": False}, ensure_ascii=False))
        return 4
    if args.serial:
        adb = find_tool("adb", args.sdk)
        if not adb:
            raise ValueError("adb is missing; inspect existing SDK before installing platform-tools")
        emit("获取安装包", "running", f"只读采集设备 {args.serial} 的 Build 与 DeviceConfigurationProto 配置。")
        profile = collect_device_profile(adb, args.serial)
        write_private_text(args.device_profile, json.dumps(profile, ensure_ascii=False, indent=2) + "\n", force=args.force)
    else:
        profile_path = Path(args.device_profile).expanduser().resolve()
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        # Validate DeviceConfigurationProto completeness before sending network request.
        build_device_config_proto(profile)
    summary = {
        "device_profile": str(Path(args.device_profile).expanduser().resolve()),
        "device_config_included": True,
        "features_count": len(profile.get("Features") or []),
        "libraries_count": len(profile.get("SharedLibraries") or []),
        "platforms": profile.get("Platforms") or [],
        "screen": f"{profile.get('Screen.Width')}x{profile.get('Screen.Height')}@{profile.get('Screen.Density')}",
        "gl_es_version": profile.get("GL.Version"),
        "device_gate": environment,
    }
    if args.collect_only:
        summary["status"] = "profile_collected"
        emit("获取安装包", "succeeded", "真实设备配置已写入私密文件（0600）。")
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    locale = args.language.replace("-", "_") if args.language else (f"en_{args.country.upper()}" if args.country else None)
    op = opener(args.proxy)
    emit("获取安装包", "running", "携带完整 DeviceConfigurationProto (field 18) 向 Google checkin 注册匿名 GSF ID。")
    result = play_checkin(op, profile, locale=locale, timezone=args.timezone)
    write_private_text(args.device_id_file, f"{result['android_id']}\n", force=args.force)
    summary.update({
        "status": "registered",
        "device_id_file": str(Path(args.device_id_file).expanduser().resolve()),
        "market_ok": result["market_ok"],
        "stats_ok": result["stats_ok"],
        "android_id_field_encoding": "fixed64_<Q",
    })
    emit("获取安装包", "succeeded", "匿名 GSF ID 已按 fixed64 (<Q) 解析并写入私密文件（0600）。")
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="source", required=True)
    checkin_parser = sub.add_parser("checkin", help="Collect real device config and legally register anonymous GSF ID with DeviceConfigurationProto (field 18)")
    checkin_parser.add_argument("--serial", help="Explicit ADB serial for read-only collection from a real device/AVD")
    checkin_parser.add_argument("--device-profile", required=True, help="Private JSON path to write (with --serial) or read (without --serial)")
    checkin_parser.add_argument("--device-id-file", help="Private output path for registered anonymous GSF android_id (0600)")
    checkin_parser.add_argument("--collect-only", action="store_true", help="Only collect and save device_profile without calling checkin")
    checkin_parser.add_argument("--country", help="Optional ISO country code (used if --language is omitted)")
    checkin_parser.add_argument("--language", help="Optional locale/language tag, e.g. es-MX")
    checkin_parser.add_argument("--timezone", help="Optional timezone override, e.g. America/Mexico_City")
    checkin_parser.add_argument("--proxy", help="HTTP proxy URL, 'direct', or omit to use environment/system settings")
    checkin_parser.add_argument("--sdk", help="Existing Android SDK root for the required device check")
    checkin_parser.add_argument("--force", action="store_true", help="Allow overwriting existing private output files")
    for source in ("apkpure", "aptoide", "play", "url"):
        s = sub.add_parser(source)
        s.add_argument("--package", required=True)
        s.add_argument("--out", required=True, help="New directory for this source attempt")
        s.add_argument("--proxy", help="HTTP proxy URL, 'direct', or omit to use environment/system settings")
        s.add_argument("--sdk", help="Existing Android SDK root for the required device check")
        s.add_argument("--version-code", type=int, help="Required versionCode, recorded for identity verification; Play queries this version")
        if source == "aptoide":
            s.add_argument("--sdk-level", type=int, default=35)
            s.add_argument("--abi", default="arm64-v8a")
            s.add_argument("--density", type=int, default=480)
            s.add_argument("--locale", default="en_US")
        if source == "play":
            s.add_argument("--device-profile", required=True)
            s.add_argument("--device-id-file", required=True)
            s.add_argument("--country", required=True, help="ISO country code, e.g. PH")
            s.add_argument("--language", required=True, help="Language/region, e.g. en-PH")
        if source == "url":
            s.add_argument("--url", required=True)
            s.add_argument("--filename", required=True, help="APK/APKS/XAPK/ZIP basename")
            s.add_argument("--size", type=int)
            s.add_argument("--sha256")
            s.add_argument("--md5")
    args = p.parse_args()
    if args.source == "checkin":
        try:
            return run_checkin(args)
        except Exception as exc:
            error = f"HTTP {exc.code}" if hasattr(exc, "code") else re.sub(r"https?://[^\s]+", "<url>", str(exc))
            emit("获取安装包 · 匿名注册", "failed", error)
            print(json.dumps({"status": "failed", "error": error}, ensure_ascii=False))
            return 1
    if not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", args.package):
        p.error("Invalid Android package name")
    try:
        environment = require_device_environment(args.sdk)
    except ValueError as exc:
        emit("环境检查", "failed", str(exc))
        print(json.dumps({"status": "environment_failed", "error": str(exc), "downstream_allowed": False}, ensure_ascii=False))
        return 4
    out = Path(args.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=False)
    op = opener(args.proxy)
    report = {"source": args.source, "requested_package": args.package,
              "requested_version_code": args.version_code,
              "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
              "status": "attempting", "files": [], "installed": False, "launched": False,
              "device_gate": environment}
    report_path = out / "download.json"
    write_json(report_path, report)
    emit("获取安装包", "running", f"通过 {args.source} 获取 {args.package}。")
    try:
        if args.source == "aptoide":
            data, files = aptoide_candidates(op, args)
            report.update(source_version=data["file"].get("vername"), source_version_code=data["file"].get("vercode"),
                          source_certificate_sha1=(data["file"].get("signature") or {}).get("sha1"),
                          declared_files=[name for name, _ in files])
            for index, (name, meta) in enumerate(files, 1):
                emit("获取安装包", "running", f"{args.source}：下载 {index}/{len(files)}，{name}。")
                rec = transfer(op, meta["path"], out / "apks" / name,
                               expected_size=meta.get("filesize") or meta.get("size"), md5=meta.get("md5sum"))
                rec["file"] = "apks/" + name
                report["files"].append(rec)
                write_json(report_path, report)
        elif args.source == "play":
            if args.version_code is None:
                emit("获取安装包", "running", "通过匿名 getItems 查询目标 versionCode。")
                report.update(play_details(op, args))
                args.version_code = report["source_version_code"]
                write_json(report_path, report)
            report["delivery_endpoint"] = "https://play.googleapis.com/fdfe/delivery"
            files, headers = play_files(op, args)
            report.update(source_version_code=args.version_code, declared_files=[name for name, _, _ in files], country=args.country.upper())
            for index, (name, url, digest) in enumerate(files, 1):
                emit("获取安装包", "running", f"Google Play：下载 {index}/{len(files)}，{name}。")
                expected = base64.urlsafe_b64decode(digest + b"=" * (-len(digest) % 4)).hex() if digest else None
                rec = transfer(op, url.decode(), out / "apks" / name, digest=expected, headers=headers)
                rec["file"] = "apks/" + name
                report["files"].append(rec)
                write_json(report_path, report)
        else:
            if args.source == "apkpure":
                url, original_name = pure_candidate(op, args.package)
                filename = args.package + (".xapk" if "/XAPK/" in url else ".apk")
                report["source_filename"] = original_name
                options = {"headers": {"User-Agent": PURE_HEADERS["User-Agent"]}}
            else:
                url, filename = args.url, args.filename
                options = {"expected_size": args.size, "md5": args.md5, "digest": args.sha256}
            if Path(filename).name != filename or "\\" in filename or not filename.lower().endswith((".apk", ".apks", ".xapk", ".zip")):
                raise ValueError("Expected an APK archive basename")
            raw = out / "raw" / filename
            emit("获取安装包", "running", f"下载原始文件 {filename}，完成后提取 APK 清单。")
            rec = transfer(op, url, raw, **options)
            rec["file"] = "raw/" + filename
            report["files"].append(rec)
            apks = unpack_apks(raw, out / "apks")
            report["extracted_files"] = [{"file": str(x.relative_to(out)), "bytes": x.stat().st_size, "sha256": sha256(x)} for x in apks]
        report["status"] = "downloaded_pending_identity_and_signature_verification"
        write_json(report_path, report)
        emit("获取安装包", "succeeded", "原始文件已保存；等待第 4 步身份、分包和签名校验。")
        print(json.dumps({"status": report["status"], "report": str(report_path)}, ensure_ascii=False))
        return 0
    except Exception as exc:
        report.update(status="failed", error_type=type(exc).__name__)
        # Do not echo signed links, proxy credentials or raw server payloads in logs.
        report["error"] = (f"HTTP {exc.code}" if hasattr(exc, "code") else
                           re.sub(r"https?://[^\s]+", "<url>", str(exc)))
        write_json(report_path, report)
        emit("获取安装包 · 渠道尝试", "failed", report["error"] + "；由主流程决定是否换源。")
        print(json.dumps({"status": "failed", "report": str(report_path), "error": report["error"]}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
