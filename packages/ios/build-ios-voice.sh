#!/usr/bin/env bash
# Build helper for the VoiceCopilot iOS app (free 7-day personal-team signing is enough).
#
# Subcommands:
#   doctor | status  Lint Info.plist and the project, report Xcode and XcodeGen availability (default).
#   configure        Write App/Config/Local.xcconfig from VOICE_* variables or flags.
#   open             Open the project in Xcode.
#   xcodegen         Regenerate VoiceCopilot.xcodeproj from App/project.yml.
#   build            Build for generic iOS with full Xcode; signs when a team is configured.
#   install          Signed build, then install on a device: install --device <udid> [flags].
#   catalyst-check   Compile the Swift package and the app entry for Mac Catalyst (Command Line Tools only).
#
# Personal values come from the environment or flags, never from this file:
#   VOICE_DEVELOPMENT_TEAM / --team        Apple development team ID
#   VOICE_BUNDLE_ID_PREFIX / --bundle-id-prefix   reverse-DNS prefix; the bundle ID is <prefix>.voicecopilot
#   VOICE_BUNDLE_ID / --bundle-id          full bundle identifier (overrides the prefix)
#   VOICE_DEFAULT_SERVER_URL / --server-url    address prefilled on first launch
#   VOICE_UI_LANGUAGE / --ui-language          UI language override (en or zh-Hans; empty follows the device)
#   --device <udid>                        target device for install (see `xcrun devicectl list devices`)
#   VOICE_CATALYST_SDK                     macOS SDK path for catalyst-check (default: xcrun --show-sdk-path)
#   VOICE_DRY_RUN=1                        print state-changing and device commands as `+ <argv>` instead of running them
set -euo pipefail

PACKAGE_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$PACKAGE_DIR/App"
PROJECT="$APP_DIR/VoiceCopilot.xcodeproj"
LOCAL_XCCONFIG="$APP_DIR/Config/Local.xcconfig"
SCHEME="VoiceCopilot"
DEFAULT_XCODE="/Applications/Xcode.app/Contents/Developer"
COMMAND="${1:-doctor}"
if [[ $# -gt 0 ]]; then shift; fi

TEAM_ID="${VOICE_DEVELOPMENT_TEAM:-}"
BUNDLE_ID_PREFIX="${VOICE_BUNDLE_ID_PREFIX:-}"
BUNDLE_ID="${VOICE_BUNDLE_ID:-}"
SERVER_URL="${VOICE_DEFAULT_SERVER_URL:-}"
UI_LANGUAGE="${VOICE_UI_LANGUAGE:-}"
DEVICE_ID=""
DRY_RUN=0
[[ "${VOICE_DRY_RUN:-}" == "1" ]] && DRY_RUN=1
CATALYST_SCRATCH=""
DEVELOPER_DIR_FOUND=""
BUILD_ARGS=()

cleanup() {
    if [[ -n "$CATALYST_SCRATCH" ]]; then
        rm -rf -- "$CATALYST_SCRATCH"
    fi
}
trap cleanup EXIT

die() {
    echo "error: $*" >&2
    exit 1
}

# Run a state-changing or device command, or print it as `+ <argv>` under VOICE_DRY_RUN=1.
run() {
    if [[ $DRY_RUN -eq 1 ]]; then
        printf '+'
        printf ' %q' "$@"
        printf '\n'
        return 0
    fi
    "$@"
}

parse_flags() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --team) [[ $# -ge 2 ]] || die "--team needs a value"; TEAM_ID="$2"; shift 2 ;;
            --bundle-id-prefix) [[ $# -ge 2 ]] || die "--bundle-id-prefix needs a value"; BUNDLE_ID_PREFIX="$2"; shift 2 ;;
            --bundle-id) [[ $# -ge 2 ]] || die "--bundle-id needs a value"; BUNDLE_ID="$2"; shift 2 ;;
            --server-url) [[ $# -ge 2 ]] || die "--server-url needs a value"; SERVER_URL="$2"; shift 2 ;;
            --ui-language) [[ $# -ge 2 ]] || die "--ui-language needs a value"; UI_LANGUAGE="$2"; shift 2 ;;
            --device) [[ $# -ge 2 ]] || die "--device needs a value"; DEVICE_ID="$2"; shift 2 ;;
            *) echo "error: unknown argument: $1" >&2; exit 2 ;;
        esac
    done
    if [[ -n "$DEVICE_ID" && "$COMMAND" != "install" ]]; then
        die "--device is only valid for install"
    fi
}

check_files() {
    plutil -lint "$APP_DIR/Info.plist" >/dev/null || die "App/Info.plist is not a valid property list"
    plutil -lint "$PROJECT/project.pbxproj" >/dev/null || die "project.pbxproj is not a valid property list"
    /usr/libexec/PlistBuddy -c "Print :UIBackgroundModes:0" "$APP_DIR/Info.plist" | grep -qx audio \
        || die "Info.plist must declare UIBackgroundModes = audio"
    echo "OK Info.plist and project.pbxproj are valid; UIBackgroundModes = audio"
}

find_full_xcode() {
    local developer_dir
    developer_dir="$(xcode-select -p 2>/dev/null)" || developer_dir=""
    if [[ "$developer_dir" == *".app/Contents/Developer" && -x "$developer_dir/usr/bin/xcodebuild" ]]; then
        echo "$developer_dir"
        return 0
    fi
    if [[ -x "$DEFAULT_XCODE/usr/bin/xcodebuild" ]]; then
        echo "$DEFAULT_XCODE"
        return 0
    fi
    return 1
}

# Set DEVELOPER_DIR_FOUND; without Xcode a real run fails, a dry run shows the default location.
require_full_xcode() {
    if DEVELOPER_DIR_FOUND="$(find_full_xcode)"; then
        return 0
    fi
    if [[ $DRY_RUN -eq 1 ]]; then
        echo "note: full Xcode not found; showing commands for $DEFAULT_XCODE" >&2
        DEVELOPER_DIR_FOUND="$DEFAULT_XCODE"
        return 0
    fi
    die "full Xcode with the iOS SDK is required for device builds; install Xcode from the App Store (or run '$0 catalyst-check')"
}

# True when a signing team is set by flag, environment or Local.xcconfig.
has_signing_team() {
    [[ -n "$TEAM_ID" ]] && return 0
    [[ -f "$LOCAL_XCCONFIG" ]] && grep -q '^DEVELOPMENT_TEAM *= *[^ ]' "$LOCAL_XCCONFIG"
}

# In xcconfig files `//` starts a comment; `$()` expands to nothing and keeps the URL intact.
xcconfig_value() {
    printf '%s' "$1" | sed 's#//#/$()/#g'
}

local_xcconfig_text() {
    echo "// Generated by build-ios-voice.sh configure; untracked machine-specific settings."
    [[ -n "$TEAM_ID" ]] && echo "DEVELOPMENT_TEAM = $TEAM_ID"
    [[ -n "$BUNDLE_ID_PREFIX" ]] && echo "VOICE_BUNDLE_ID_PREFIX = $BUNDLE_ID_PREFIX"
    [[ -n "$BUNDLE_ID" ]] && echo "VOICE_BUNDLE_ID = $BUNDLE_ID"
    [[ -n "$SERVER_URL" ]] && echo "VOICE_DEFAULT_SERVER_URL = $(xcconfig_value "$SERVER_URL")"
    [[ -n "$UI_LANGUAGE" ]] && echo "VOICE_UI_LANGUAGE = $UI_LANGUAGE"
    true
}

write_local_xcconfig() {
    if [[ $DRY_RUN -eq 1 ]]; then
        printf '+ write %q\n' "$LOCAL_XCCONFIG"
        local_xcconfig_text | sed 's/^/    /'
        return 0
    fi
    local tmp
    tmp="$(mktemp "$APP_DIR/Config/.Local.xcconfig.XXXXXX")"
    local_xcconfig_text >"$tmp"
    chmod 0644 "$tmp"
    mv -f "$tmp" "$LOCAL_XCCONFIG"
    echo "Wrote $LOCAL_XCCONFIG"
}

# Fill BUILD_ARGS with the project, scheme, generic iOS destination, signing mode and VOICE_* overrides.
prepare_build_args() {
    BUILD_ARGS=(-project "$PROJECT" -scheme "$SCHEME" -configuration Debug -destination "generic/platform=iOS")
    if has_signing_team; then
        BUILD_ARGS+=(-allowProvisioningUpdates)
    else
        BUILD_ARGS+=(CODE_SIGNING_ALLOWED=NO)
    fi
    [[ -n "$TEAM_ID" ]] && BUILD_ARGS+=("DEVELOPMENT_TEAM=$TEAM_ID")
    [[ -n "$BUNDLE_ID_PREFIX" ]] && BUILD_ARGS+=("VOICE_BUNDLE_ID_PREFIX=$BUNDLE_ID_PREFIX")
    [[ -n "$BUNDLE_ID" ]] && BUILD_ARGS+=("VOICE_BUNDLE_ID=$BUNDLE_ID")
    [[ -n "$SERVER_URL" ]] && BUILD_ARGS+=("VOICE_DEFAULT_SERVER_URL=$SERVER_URL")
    [[ -n "$UI_LANGUAGE" ]] && BUILD_ARGS+=("VOICE_UI_LANGUAGE=$UI_LANGUAGE")
    true
}

# Path of the built .app from `xcodebuild -showBuildSettings -json` (TARGET_BUILD_DIR/WRAPPER_NAME).
built_app_path() {
    local settings target_dir wrapper
    settings="$(mktemp "${TMPDIR:-/tmp}/voice-build-settings.XXXXXX")"
    if ! env "DEVELOPER_DIR=$DEVELOPER_DIR_FOUND" xcodebuild "${BUILD_ARGS[@]}" -showBuildSettings -json >"$settings"; then
        rm -f -- "$settings"
        die "xcodebuild -showBuildSettings failed"
    fi
    target_dir="$(plutil -extract 0.buildSettings.TARGET_BUILD_DIR raw -o - "$settings")" || target_dir=""
    wrapper="$(plutil -extract 0.buildSettings.WRAPPER_NAME raw -o - "$settings")" || wrapper=""
    rm -f -- "$settings"
    [[ -n "$target_dir" && -n "$wrapper" ]] || die "build settings lack TARGET_BUILD_DIR or WRAPPER_NAME"
    [[ -d "$target_dir/$wrapper" ]] || die "built app not found at $target_dir/$wrapper"
    echo "$target_dir/$wrapper"
}

catalyst_check() {
    local sdk status modules build_dir
    sdk="${VOICE_CATALYST_SDK:-$(xcrun --sdk macosx --show-sdk-path)}"
    [[ -d "$sdk/System/iOSSupport" ]] || die "SDK has no Mac Catalyst support: $sdk"
    if [[ $DRY_RUN -eq 1 ]]; then
        build_dir="<scratch>/build"
    else
        CATALYST_SCRATCH="$(mktemp -d "${TMPDIR:-/tmp}/voice-catalyst.XXXXXX")"
        build_dir="$CATALYST_SCRATCH/build"
    fi
    local catalyst_flags=(
        -Xswiftc -F -Xswiftc "$sdk/System/iOSSupport/System/Library/Frameworks"
        -Xswiftc -I -Xswiftc "$sdk/System/iOSSupport/usr/lib/swift"
        -Xswiftc -L -Xswiftc "$sdk/System/iOSSupport/usr/lib/swift"
    )
    echo "Building the Swift package for Mac Catalyst with $sdk"
    status=0
    run swift build --package-path "$PACKAGE_DIR" --scratch-path "$build_dir" \
        --triple arm64-apple-ios17.0-macabi --sdk "$sdk" "${catalyst_flags[@]}" || status=$?
    [[ $status -eq 0 ]] || die "Mac Catalyst package build failed (exit $status); an SDK without SwiftUI macro plugins may need VOICE_CATALYST_SDK pointing at an older SDK"
    if [[ $DRY_RUN -eq 1 ]]; then
        modules="$build_dir/Products/Debug-maccatalyst/VoiceUI.swiftmodule"
    else
        modules="$(find "$build_dir" -name VoiceUI.swiftmodule -path '*Products*' -print -quit)"
        [[ -n "$modules" ]] || die "VoiceUI.swiftmodule not found in the Catalyst build"
    fi
    run xcrun swiftc -typecheck -parse-as-library -swift-version 6 -target arm64-apple-ios17.0-macabi -sdk "$sdk" \
        -F "$sdk/System/iOSSupport/System/Library/Frameworks" -I "$sdk/System/iOSSupport/usr/lib/swift" \
        -I "$(dirname "$modules")" "$APP_DIR"/Sources/*.swift
    [[ $DRY_RUN -eq 1 ]] || echo "OK package and app entry compile for Mac Catalyst (iOS code paths, AVAudioSession, MediaPlayer, SwiftUI)"
}

case "$COMMAND" in
    doctor | status)
        parse_flags "$@"
        check_files
        echo "Swift sources: $(find "$PACKAGE_DIR/Sources" "$APP_DIR/Sources" -name '*.swift' | wc -l | tr -d ' ')"
        if [[ -f "$LOCAL_XCCONFIG" ]]; then
            echo "OK local signing settings: $LOCAL_XCCONFIG"
        else
            echo "No Local.xcconfig yet; run: $0 configure --team <TEAM_ID> --bundle-id-prefix <reverse-dns>"
        fi
        if command -v xcodegen >/dev/null 2>&1; then
            echo "OK xcodegen: $(command -v xcodegen)"
        fi
        if developer_dir="$(find_full_xcode)"; then
            echo "OK full Xcode: $developer_dir"
            DEVELOPER_DIR="$developer_dir" xcodebuild -version
        else
            echo "Full Xcode not found (Command Line Tools only)."
            echo "  1. Install Xcode from the App Store (a free Apple ID can sign for 7 days)."
            echo "  2. sudo xcode-select -s $DEFAULT_XCODE"
            echo "  3. $0 configure --team <TEAM_ID> --bundle-id-prefix <reverse-dns>"
            echo "  4. $0 install --device <udid>  (or $0 open and press Run), then trust the developer"
            echo "     certificate in Settings > General > VPN & Device Management."
            echo "  5. Run the built-in 60-minute lock-screen soak test before daily use."
            echo "Without Xcode, '$0 catalyst-check' compiles every iOS code path for Mac Catalyst."
        fi
        ;;
    configure)
        parse_flags "$@"
        [[ -n "$TEAM_ID$BUNDLE_ID_PREFIX$BUNDLE_ID$SERVER_URL$UI_LANGUAGE" ]] \
            || die "nothing to configure; set VOICE_DEVELOPMENT_TEAM, VOICE_BUNDLE_ID_PREFIX, VOICE_BUNDLE_ID or VOICE_DEFAULT_SERVER_URL"
        write_local_xcconfig
        ;;
    open)
        parse_flags "$@"
        check_files
        run open "$PROJECT"
        ;;
    xcodegen)
        parse_flags "$@"
        command -v xcodegen >/dev/null 2>&1 || [[ $DRY_RUN -eq 1 ]] || die "xcodegen is not installed (brew install xcodegen)"
        run xcodegen generate --spec "$APP_DIR/project.yml" --project "$APP_DIR"
        check_files
        ;;
    build)
        parse_flags "$@"
        check_files
        require_full_xcode
        prepare_build_args
        run env "DEVELOPER_DIR=$DEVELOPER_DIR_FOUND" xcodebuild "${BUILD_ARGS[@]}" build
        ;;
    install)
        parse_flags "$@"
        [[ -n "$DEVICE_ID" ]] || die "install needs --device <udid> (list devices with: xcrun devicectl list devices)"
        has_signing_team || die "install needs a signing team: --team, VOICE_DEVELOPMENT_TEAM or DEVELOPMENT_TEAM in Local.xcconfig"
        check_files
        require_full_xcode
        prepare_build_args
        run env "DEVELOPER_DIR=$DEVELOPER_DIR_FOUND" xcodebuild "${BUILD_ARGS[@]}" build
        if [[ $DRY_RUN -eq 1 ]]; then
            run env "DEVELOPER_DIR=$DEVELOPER_DIR_FOUND" xcodebuild "${BUILD_ARGS[@]}" -showBuildSettings -json
            app_path="<TARGET_BUILD_DIR>/<WRAPPER_NAME>"
        else
            app_path="$(built_app_path)"
        fi
        run env "DEVELOPER_DIR=$DEVELOPER_DIR_FOUND" xcrun devicectl device install app --device "$DEVICE_ID" "$app_path"
        ;;
    catalyst-check)
        parse_flags "$@"
        check_files
        catalyst_check
        ;;
    help | -h | --help)
        sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
        ;;
    *)
        echo "error: unknown subcommand: $COMMAND (doctor|status|configure|open|xcodegen|build|install|catalyst-check)" >&2
        exit 2
        ;;
esac
