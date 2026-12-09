// pbimage: lend one PNG image to the general pasteboard and restore the previous contents
// as soon as a reader has taken it (or after a timeout).
//
// The image is declared through NSPasteboardItemDataProvider without data, so AppKit calls
// back exactly when another process reads it. That callback is the read signal; no timing
// guess is involved. Every item and type of the previous pasteboard is snapshotted and
// restored losslessly.
//
// Usage: pbimage <png-file>
// stdout protocol, one event per line:
//   PARKED    image declared on the pasteboard; the caller may now send the paste key
//   READ      a reader requested the data
//   RESTORED  previous pasteboard contents restored after a read
//   TIMEOUT   nobody read the image in time; previous contents restored

import AppKit
import Foundation

let timeoutSeconds = 15.0
let graceSeconds = 0.4

func emit(_ line: String) {
    print(line)
    fflush(stdout)
}

guard CommandLine.arguments.count > 1,
      let payload = FileManager.default.contents(atPath: CommandLine.arguments[1]) else {
    FileHandle.standardError.write("usage: pbimage <image-file>\n".data(using: .utf8)!)
    exit(2)
}

let pasteboard = NSPasteboard.general

struct Snapshot { var items: [[String: Data]] }

func snapshot() -> Snapshot {
    var out: [[String: Data]] = []
    for item in pasteboard.pasteboardItems ?? [] {
        var entry: [String: Data] = [:]
        for type in item.types {
            if let value = item.data(forType: type) { entry[type.rawValue] = value }
        }
        if !entry.isEmpty { out.append(entry) }
    }
    return Snapshot(items: out)
}

func restore(_ saved: Snapshot) {
    pasteboard.clearContents()
    guard !saved.items.isEmpty else { return }
    let items = saved.items.map { entry -> NSPasteboardItem in
        let item = NSPasteboardItem()
        for (key, value) in entry { item.setData(value, forType: NSPasteboard.PasteboardType(key)) }
        return item
    }
    pasteboard.writeObjects(items)
}

let saved = snapshot()
var finished = false

func finish(_ tag: String) {
    if finished { return }
    finished = true
    restore(saved)
    emit(tag)
    DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) { exit(0) }
}

final class Provider: NSObject, NSPasteboardItemDataProvider {
    let data: Data
    init(_ data: Data) { self.data = data }

    func pasteboard(_ pasteboard: NSPasteboard?, item: NSPasteboardItem,
                    provideDataForType type: NSPasteboard.PasteboardType) {
        item.setData(data, forType: type)
        emit("READ")
        // A reader may request further types right after the first one.
        DispatchQueue.main.asyncAfter(deadline: .now() + graceSeconds) { finish("RESTORED") }
    }
}

let item = NSPasteboardItem()
item.setDataProvider(Provider(payload), forTypes: [.png])
pasteboard.clearContents()
pasteboard.writeObjects([item])
emit("PARKED")

DispatchQueue.main.asyncAfter(deadline: .now() + timeoutSeconds) { finish("TIMEOUT") }
RunLoop.main.run()
