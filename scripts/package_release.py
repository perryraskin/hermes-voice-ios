"""Package or verify a device update that preserves CarPlay and Apple Watch."""

import argparse
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile


PROJECT = Path(__file__).resolve().parents[1]
APP_ID = "com.perryraskin.hermes.voice"
WATCH_ID = f"{APP_ID}.watchkitapp"
COMPLICATION_ID = f"{WATCH_ID}.talkface75c3"
WEATHERKIT_ENTITLEMENT = "com.apple.developer.weatherkit"
CARPLAY_ENTITLEMENT = "com.apple.developer.carplay-voice-based-conversation"
CARPLAY_ROLE = "CPTemplateApplicationSceneSessionRoleApplication"


def bundle_info(bundle, expected_id):
    if not bundle.is_dir():
        raise ValueError(f"Missing bundle: {bundle.name}")
    info = plistlib.loads((bundle / "Info.plist").read_bytes())
    if info.get("CFBundleIdentifier") != expected_id:
        raise ValueError(f"{bundle.name} must use the existing bundle ID {expected_id}")
    return info


def verify_ipa(ipa):
    with tempfile.TemporaryDirectory(prefix="hermes-verify-") as temp:
        subprocess.run(["ditto", "-x", "-k", ipa, temp], check=True)
        app = Path(temp) / "Payload" / "HermesVoice.app"
        info = bundle_info(app, APP_ID)
        entitlements = plistlib.loads(subprocess.check_output(
            ["codesign", "-d", "--entitlements", "-", "--xml", app],
            stderr=subprocess.DEVNULL,
        ))
        if entitlements.get(CARPLAY_ENTITLEMENT) is not True:
            raise ValueError("The signed iPhone app is missing the CarPlay entitlement")
        if entitlements.get(WEATHERKIT_ENTITLEMENT) is not True:
            raise ValueError("The signed iPhone app is missing the WeatherKit entitlement")

        profile = plistlib.loads(subprocess.check_output(
            ["security", "cms", "-D", "-i", app / "embedded.mobileprovision"],
        ))
        if profile.get("Entitlements", {}).get(CARPLAY_ENTITLEMENT) is not True:
            raise ValueError("The iPhone provisioning profile does not allow CarPlay")
        if profile.get("Entitlements", {}).get(WEATHERKIT_ENTITLEMENT) is not True:
            raise ValueError("The iPhone provisioning profile does not allow WeatherKit")

        manifest = info.get("UIApplicationSceneManifest", {})
        scenes = manifest.get("UISceneConfigurations", {}).get(CARPLAY_ROLE, [])
        if not any(
            scene.get("UISceneClassName") == "CPTemplateApplicationScene"
            and scene.get("UISceneDelegateClassName") == "HermesVoice.CarPlayScene"
            for scene in scenes
        ):
            raise ValueError("The signed iPhone app is missing its CarPlay scene")

        watch = app / "Watch" / "HermesWatch.app"
        watch_info = bundle_info(watch, WATCH_ID)
        if watch_info.get("WKCompanionAppBundleIdentifier") != APP_ID:
            raise ValueError("The Watch app must be paired with the Hermes iPhone app")
        bundle_info(
            watch / "PlugIns" / "HermesWatchComplication.appex", COMPLICATION_ID,
        )
        subprocess.run(["codesign", "--verify", "--deep", "--strict", app], check=True)
        print(f"Verified Hermes Voice build {info['CFBundleVersion']} with CarPlay, WeatherKit and Apple Watch")


def build_release(output):
    if output.exists():
        raise ValueError(f"Choose a new output path: {output}")
    with tempfile.TemporaryDirectory(prefix="hermes-release-") as temp:
        subprocess.run(["xcodegen", "generate"], cwd=PROJECT, check=True)
        subprocess.run(
            [
                "coot", "build", "-scheme", "HermesVoice", "-configuration",
                "Release", "-bundle-id", APP_ID, "-output", temp,
            ],
            cwd=PROJECT,
            check=True,
        )
        ipa = Path(temp) / "HermesVoice.ipa"
        verify_ipa(ipa)
        with ipa.open("rb") as source, output.open("xb") as destination:
            shutil.copyfileobj(source, destination)
    print(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build", help="Build and save a verified Release IPA").add_argument(
        "ipa", type=Path,
    )
    commands.add_parser("verify", help="Verify an existing signed IPA").add_argument(
        "ipa", type=Path,
    )
    args = parser.parse_args()
    try:
        if args.command == "build":
            build_release(args.ipa)
        else:
            verify_ipa(args.ipa)
    except (OSError, ValueError, plistlib.InvalidFileException, subprocess.CalledProcessError) as error:
        print(f"Hermes Voice release check failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
