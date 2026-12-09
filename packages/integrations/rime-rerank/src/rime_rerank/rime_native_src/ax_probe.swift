import AppKit
import ApplicationServices
import Foundation

let maxContextChars = 96

func axCopy<T>(_ element: AXUIElement, _ attribute: String) -> T? {
    var value: CFTypeRef?
    let status = AXUIElementCopyAttributeValue(element, attribute as CFString, &value)
    if status != .success { return nil }
    return value as? T
}

func axRange(_ element: AXUIElement, _ attribute: String) -> CFRange? {
    var value: CFTypeRef?
    let status = AXUIElementCopyAttributeValue(element, attribute as CFString, &value)
    if status != .success || value == nil { return nil }
    let axValue = value as! AXValue
    var range = CFRange(location: 0, length: 0)
    if AXValueGetValue(axValue, .cfRange, &range) {
        return range
    }
    return nil
}

func axRangedString(_ element: AXUIElement, range: CFRange) -> String? {
    var rangeCopy = range
    guard let axValue = AXValueCreate(.cfRange, &rangeCopy) else { return nil }
    var value: CFTypeRef?
    let status = AXUIElementCopyParameterizedAttributeValue(
        element,
        kAXStringForRangeParameterizedAttribute as CFString,
        axValue,
        &value
    )
    if status != .success { return nil }
    return value as? String
}

func describeFrontmost() -> [String: Any] {
    var report: [String: Any] = [:]
    guard AXIsProcessTrusted() else {
        report["error"] = "accessibility_not_trusted"
        return report
    }

    guard let app = NSWorkspace.shared.frontmostApplication else {
        report["error"] = "no_frontmost_app"
        return report
    }

    let bundleId = app.bundleIdentifier ?? ""
    report["app_name"] = app.localizedName ?? ""
    report["bundle_id"] = bundleId

    let appElement = AXUIElementCreateApplication(app.processIdentifier)

    guard let focused: AXUIElement = axCopy(appElement, kAXFocusedUIElementAttribute) else {
        report["error"] = "no_focused_element"
        return report
    }

    let role: String = axCopy(focused, kAXRoleAttribute) ?? ""
    let subrole: String = axCopy(focused, kAXSubroleAttribute) ?? ""
    report["focused_role"] = role
    report["focused_subrole"] = subrole

    // Role-based Dispatcher
    var contextBefore = ""
    var contextAfter = ""
    var strategy = "none"

    // 1. Electron & Web apps (VS Code, Chrome, etc)
    // Often AXSelectedTextAttribute yields the exact selected text, but getting surrounding text is hard because
    // selection range might refer to DOM nodes, not string indices.
    // We try value-based first. If value is missing or range is invalid, we fallback.

    let fullValue: String? = axCopy(focused, kAXValueAttribute)
    if let full = fullValue {
        report["value_length"] = full.utf16.count
    }

    let selectedRange = axRange(focused, kAXSelectedTextRangeAttribute)
    if let range = selectedRange {
        report["selected_range_location"] = range.location
        report["selected_range_length"] = range.length
    }

    let isTerminal = bundleId == "com.apple.Terminal" || bundleId == "com.googlecode.iterm2"
    let isCode = bundleId == "com.microsoft.VSCode" || bundleId == "com.apple.dt.Xcode"

    if isTerminal || isCode || role == "AXGroup" || role == "AXUnknown" || role == "AXScrollArea" {
        // These apps return screen-buffers or junk in AXValue. We do NOT use their AXValue as context.
        strategy = "bypassed_by_role"
    } else if let range = selectedRange {
        // Standard value-based path
        strategy = "value_based"
        let beforeLoc = max(0, range.location - maxContextChars)
        let beforeLen = range.location - beforeLoc
        if beforeLen > 0 {
            if let text = axRangedString(focused, range: CFRange(location: beforeLoc, length: beforeLen)) {
                contextBefore = text
                strategy = "ax_string_for_range"
            } else if let full = fullValue {
                let utf16 = Array(full.utf16)
                let start = max(0, range.location - maxContextChars)
                let slice = Array(utf16[start..<min(range.location, utf16.count)])
                contextBefore = String(utf16CodeUnits: slice, count: slice.count)
                strategy = "value_fallback"
            }
        }

        let afterStart = range.location + range.length
        if let text = axRangedString(focused, range: CFRange(location: afterStart, length: maxContextChars)) {
            contextAfter = text
            strategy = "ax_string_for_range"
        } else if let full = fullValue, afterStart < full.utf16.count {
            let utf16 = Array(full.utf16)
            let end = min(full.utf16.count, afterStart + maxContextChars)
            let slice = Array(utf16[afterStart..<end])
            contextAfter = String(utf16CodeUnits: slice, count: slice.count)
            strategy = "value_fallback"
        }
    } else {
        strategy = "no_range"
    }

    report["context_before"] = contextBefore
    report["context_after"] = contextAfter
    report["dispatch_strategy"] = strategy
    return report
}

let report = describeFrontmost()
if let data = try? JSONSerialization.data(withJSONObject: report, options: [.prettyPrinted, .sortedKeys]),
   let text = String(data: data, encoding: .utf8) {
    print(text)
} else {
    print("{\"error\":\"failed_to_serialize\"}")
}
