// OkularLauncher: open PDFs in Okular from Finder and from editors' `file.pdf#src:line file.tex`.
// - One Okular instance per document: an already open document is raised, not reopened.
// - `#src:` jumps restart that instance (anchors are only accepted on the command line)
//   and restore the previous window frame when Accessibility access is granted.
// - The private print-bin directory is prepended to PATH so Okular's lpr resolves to
//   the bundled Ghostscript bridge.
// OKULAR_BIN is injected at build time (-DOKULAR_BIN=...).
#import <AppKit/AppKit.h>
#import <Foundation/Foundation.h>
#import <ApplicationServices/ApplicationServices.h>

#ifndef OKULAR_BIN
#define OKULAR_BIN "/Applications/okular.app/Contents/MacOS/okular"
#endif

typedef struct { CGRect bounds; } WindowState;

// Scan windows on every Space so full-screen or other-desktop windows are found.
WindowState getWindowState(pid_t pid) {
    WindowState state = {CGRectZero};
    CFArrayRef windowList = CGWindowListCopyWindowInfo(kCGWindowListOptionAll | kCGWindowListExcludeDesktopElements, kCGNullWindowID);
    if (windowList) {
        for (NSDictionary *info in (__bridge NSArray *)windowList) {
            if ((pid_t)[info[(id)kCGWindowOwnerPID] intValue] == pid && [info[(id)kCGWindowLayer] intValue] == 0) {
                CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)info[(id)kCGWindowBounds], &state.bounds);
                break;
            }
        }
        CFRelease(windowList);
    }
    return state;
}

static NSString *okularBinary(void) {
    return @OKULAR_BIN;
}

static void configureOkularTask(NSTask *task) {
    NSMutableDictionary *environment = [[[NSProcessInfo processInfo] environment] mutableCopy];
    NSString *printBin = [[[NSBundle mainBundle] resourcePath] stringByAppendingPathComponent:@"print-bin"];
    NSString *path = environment[@"PATH"];
    if (path.length == 0) path = @"/usr/bin:/bin";
    environment[@"PATH"] = [NSString stringWithFormat:@"%@:%@", printBin, path];
    // Okular asks KWallet over the session bus before loading a document; with no bus
    // Qt blocks forever. An explicitly invalid address makes that call fail fast.
    environment[@"DBUS_SESSION_BUS_ADDRESS"] = @"disabled:";
    environment[@"LANG"] = @"en_US.UTF-8";
    environment[@"LC_ALL"] = @"en_US.UTF-8";
    [task setEnvironment:environment];
}

// Run an executable with explicit arguments (no shell) and return its stdout.
static NSString *runArgv(NSString *launchPath, NSArray<NSString *> *arguments) {
    NSTask *task = [[NSTask alloc] init];
    NSPipe *pipe = [NSPipe pipe];
    [task setLaunchPath:launchPath];
    [task setArguments:arguments];
    [task setStandardOutput:pipe];
    [task setStandardError:[NSFileHandle fileHandleWithNullDevice]];
    @try {
        [task launch];
    } @catch (NSException *exception) {
        return @"";
    }
    NSData *data = [[pipe fileHandleForReading] readDataToEndOfFile];
    [task waitUntilExit];
    return [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding] ?: @"";
}

// The Okular process that holds this document: filter by executable path first (never by
// keyword), then by open file (lsof) or, for command-line launches, by argument.
static pid_t findOkularPidForFile(NSString *pdfPath) {
    NSMutableSet *holders = [NSMutableSet set];
    for (NSString *line in [runArgv(@"/usr/sbin/lsof", @[@"-t", @"--", pdfPath]) componentsSeparatedByString:@"\n"]) {
        NSString *trimmed = [line stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceCharacterSet]];
        if (trimmed.length) [holders addObject:@([trimmed intValue])];
    }
    for (NSString *line in [runArgv(@"/bin/ps", @[@"-ax", @"-o", @"pid=,comm="]) componentsSeparatedByString:@"\n"]) {
        NSString *trimmed = [line stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceCharacterSet]];
        NSRange space = [trimmed rangeOfString:@" "];
        if (space.location == NSNotFound) continue;
        NSString *command = [[trimmed substringFromIndex:space.location + 1]
                             stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceCharacterSet]];
        if (![command isEqualToString:okularBinary()]) continue;
        pid_t pid = (pid_t)[[trimmed substringToIndex:space.location] intValue];
        if ([holders containsObject:@(pid)]) return pid;
        NSString *args = runArgv(@"/bin/ps", @[@"-p", [NSString stringWithFormat:@"%d", pid], @"-o", @"args="]);
        if ([[args precomposedStringWithCanonicalMapping] containsString:pdfPath]) return pid;
    }
    return 0;
}

static NSTask *launchOkular(NSString *argument) {
    // Okular ignores documents passed through LaunchServices; pass them as arguments.
    NSTask *task = [[NSTask alloc] init];
    configureOkularTask(task);
    [task setLaunchPath:okularBinary()];
    [task setArguments:@[argument]];
    [task setStandardOutput:[NSFileHandle fileHandleWithNullDevice]];
    [task setStandardError:[NSFileHandle fileHandleWithNullDevice]];
    [task launch];
    return task;
}

void processRequest(NSString *fullArg) {
    NSString *pdfPath = [[[fullArg componentsSeparatedByString:@"#"] firstObject] precomposedStringWithCanonicalMapping];
    BOOL isJumpRequest = [fullArg containsString:@"#src:"];
    pid_t oldPid = findOkularPidForFile(pdfPath);

    void (^finishAndExit)(void) = ^{
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.5 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
            [NSApp terminate:nil];
        });
    };

    if (oldPid > 0 && !isJumpRequest) {
        // Already open: raise its window (Accessibility moves it across Spaces when granted).
        [[NSRunningApplication runningApplicationWithProcessIdentifier:oldPid]
            activateWithOptions:NSApplicationActivateAllWindows];
        AXUIElementRef appRef = AXUIElementCreateApplication(oldPid);
        CFArrayRef windowList = NULL;
        if (AXUIElementCopyAttributeValue(appRef, kAXWindowsAttribute, (CFTypeRef *)&windowList) == kAXErrorSuccess && windowList) {
            if (CFArrayGetCount(windowList) > 0) {
                AXUIElementPerformAction((AXUIElementRef)CFArrayGetValueAtIndex(windowList, 0), kAXRaiseAction);
            }
            CFRelease(windowList);
        }
        CFRelease(appRef);
        finishAndExit();
        return;
    }
    if (oldPid > 0) {
        // Source jump: restart this document's instance with the anchor, keeping its frame.
        WindowState state = getWindowState(oldPid);
        kill(oldPid, SIGKILL);
        [NSThread sleepForTimeInterval:0.1];
        NSTask *task = launchOkular(fullArg);
        if (!CGRectIsEmpty(state.bounds)) {
            pid_t newPid = task.processIdentifier;
            dispatch_async(dispatch_get_global_queue(DISPATCH_QUEUE_PRIORITY_HIGH, 0), ^{
                AXUIElementRef appRef = AXUIElementCreateApplication(newPid);
                for (int i = 0; i < 200; i++) {
                    CFArrayRef winList = NULL;
                    if (AXUIElementCopyAttributeValue(appRef, kAXWindowsAttribute, (CFTypeRef *)&winList) == kAXErrorSuccess && winList) {
                        if (CFArrayGetCount(winList) > 0) {
                            AXUIElementRef windowRef = (AXUIElementRef)CFArrayGetValueAtIndex(winList, 0);
                            AXValueRef sizeRef = AXValueCreate(kAXValueTypeCGSize, &state.bounds.size);
                            AXUIElementSetAttributeValue(windowRef, kAXSizeAttribute, sizeRef);
                            AXValueRef posRef = AXValueCreate(kAXValueTypeCGPoint, &state.bounds.origin);
                            AXUIElementSetAttributeValue(windowRef, kAXPositionAttribute, posRef);
                            CFRelease(sizeRef); CFRelease(posRef); CFRelease(winList);
                            break;
                        }
                        CFRelease(winList);
                    }
                    [NSThread sleepForTimeInterval:0.01];
                }
                CFRelease(appRef);
            });
        }
        finishAndExit();
        return;
    }
    launchOkular(fullArg);
    finishAndExit();
}

@interface AppDelegate : NSObject <NSApplicationDelegate>
@end

@implementation AppDelegate
// Both entry points are required: Finder and LaunchServices use openURLs: on current macOS.
- (BOOL)application:(NSApplication *)sender openFile:(NSString *)filename {
    processRequest(filename);
    return YES;
}
- (void)application:(NSApplication *)sender openURLs:(NSArray<NSURL *> *)urls {
    for (NSURL *url in urls) {
        if (url.isFileURL) processRequest(url.path);
    }
}
@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc >= 2) {
            // Editor mode: keep the run loop alive so asynchronous AX work can finish.
            processRequest([NSString stringWithUTF8String:argv[1]]);
            [[NSRunLoop currentRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:1.5]];
            return 0;
        }
        NSApplication *app = [NSApplication sharedApplication];
        AppDelegate *delegate = [[AppDelegate alloc] init];
        [app setDelegate:delegate];
        [app run];
    }
    return 0;
}
