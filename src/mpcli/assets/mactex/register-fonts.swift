// CoreText font registration for TeX Live fonts, registered in place (never copied or linked:
// fontd skips symlinks). Modes:
//   list <prefix>          registered font file paths under prefix, one per line
//   unreadable <files...>  files CoreText cannot read (registering them would fail)
//   add <files...>         register for the current user (persistent)
//   drop <files...>        unregister
import CoreText
import Foundation

let args = CommandLine.arguments
guard args.count >= 2 else {
    FileHandle.standardError.write("usage: register-fonts.swift list PREFIX | unreadable|add|drop FILE...\n".data(using: .utf8)!)
    exit(2)
}
let mode = args[1]

if mode == "list" {
    guard args.count >= 3 else { exit(2) }
    let prefix = args[2].hasSuffix("/") ? args[2] : args[2] + "/"
    let collection = CTFontCollectionCreateFromAvailableFonts(nil)
    guard let descriptors = CTFontCollectionCreateMatchingFontDescriptors(collection) as? [CTFontDescriptor] else { exit(0) }
    var seen = Set<String>()
    for descriptor in descriptors {
        guard let url = CTFontDescriptorCopyAttribute(descriptor, kCTFontURLAttribute) as? URL else { continue }
        let path = url.path
        if path.hasPrefix(prefix), !seen.contains(path) {
            seen.insert(path)
            print(path)
        }
    }
    exit(0)
}

let paths = Array(args.dropFirst(2))
if paths.isEmpty { exit(0) }

if mode == "unreadable" {
    for path in paths {
        let descriptors = CTFontManagerCreateFontDescriptorsFromURL(URL(fileURLWithPath: path) as CFURL) as? [CTFontDescriptor] ?? []
        if descriptors.isEmpty { print(path) }
    }
    exit(0)
}

let urls = paths.map { URL(fileURLWithPath: $0) as CFURL } as CFArray
// 103/105/106: already registered / not registered / duplicate; these are not failures.
let benign: Set<Int> = [103, 105, 106]
var failures: [String] = []
let semaphore = DispatchSemaphore(value: 0)
let handler: (CFArray?, Bool) -> Bool = { errors, done in
    if let list = errors as? [NSError] {
        for error in list where !benign.contains(error.code) {
            failures.append("[\(error.code)] \(error.localizedDescription)")
        }
    }
    if done { semaphore.signal() }
    return true  // keep going: one bad font must not abort the batch
}

switch mode {
case "add":
    CTFontManagerRegisterFontURLs(urls, .user, true, handler)
case "drop":
    CTFontManagerUnregisterFontURLs(urls, .user, handler)
default:
    FileHandle.standardError.write("unknown mode: \(mode)\n".data(using: .utf8)!)
    exit(2)
}

if semaphore.wait(timeout: .now() + 300) == .timedOut {
    FileHandle.standardError.write("timeout: fontd did not finish within 300 seconds\n".data(using: .utf8)!)
    exit(1)
}
if !failures.isEmpty {
    for failure in failures.prefix(10) {
        FileHandle.standardError.write("  \(failure)\n".data(using: .utf8)!)
    }
    if failures.count > 10 {
        FileHandle.standardError.write("  ... \(failures.count - 10) more\n".data(using: .utf8)!)
    }
    exit(1)
}
exit(0)
