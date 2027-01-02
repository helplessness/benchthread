#import "window-read.m"
#import "notification-access.m"
#import "file-panel.m"
#import "navigation.m"
#import "capture-privacy.m"
#import "task-cursor.m"
#import "window-feed.m"
#include <libproc.h>

// Read one process, including its kernel start time at microsecond resolution.
// Bind the bundle lookup between two probes to reject PID reuse mid-check.
static napi_value runningProcess(napi_env env, napi_callback_info info) {
  napi_value argv[1], none, result, value;
  size_t argc = 1;
  int32_t pid;
  napi_get_null(env, &none);
  if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc != 1
      || napi_get_value_int32(env, argv[0], &pid) != napi_ok || pid <= 0) return none;
  @autoreleasepool {
    struct proc_bsdinfo first = {}, second = {};
    if (proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &first, sizeof(first)) != sizeof(first)) return none;
    NSRunningApplication *app = [NSRunningApplication runningApplicationWithProcessIdentifier:pid];
    NSString *bundle = app.bundleIdentifier;
    if (!bundle.length || app.terminated || app.processIdentifier != pid
        || proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &second, sizeof(second)) != sizeof(second)
        || !first.pbi_start_tvsec || first.pbi_start_tvsec != second.pbi_start_tvsec
        || first.pbi_start_tvusec != second.pbi_start_tvusec) return none;
    NSString *start = [NSString stringWithFormat:@"mac:%llu:%llu", first.pbi_start_tvsec, first.pbi_start_tvusec];
    napi_create_object(env, &result);
    napi_create_string_utf8(env, bundle.UTF8String, NAPI_AUTO_LENGTH, &value);
    napi_set_named_property(env, result, "bundle_id", value);
    napi_create_string_utf8(env, start.UTF8String, NAPI_AUTO_LENGTH, &value);
    napi_set_named_property(env, result, "process_start_identity", value);
    napi_create_int32(env, pid, &value);
    napi_set_named_property(env, result, "pid", value);
    napi_get_boolean(env, app.active, &value);
    napi_set_named_property(env, result, "active", value);
  }
  return result;
}

// Only host-side discovery uses this list. No window titles or on-disk paths.
static napi_value runningApplications(napi_env env, napi_callback_info info) {
  napi_value result, row, value, argv[1];
  size_t argc = 1;
  char match[512] = {};
  if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) == napi_ok && argc == 1)
    napi_get_value_string_utf8(env, argv[0], match, sizeof(match), NULL);
  napi_create_array(env, &result);
  uint32_t index = 0;
  @autoreleasepool {
    NSString *query = [NSString stringWithUTF8String:match];
    for (NSRunningApplication *app in NSWorkspace.sharedWorkspace.runningApplications) {
      if (app.terminated || app.processIdentifier <= 0) continue;
      napi_create_object(env, &row);
      napi_create_string_utf8(env, (app.bundleIdentifier ?: @"").UTF8String, NAPI_AUTO_LENGTH, &value);
      napi_set_named_property(env, row, "bundle_id", value);
      napi_create_string_utf8(env, (app.localizedName ?: @"").UTF8String, NAPI_AUTO_LENGTH, &value);
      napi_set_named_property(env, row, "name", value);
      // Match the exact, non-localized package name without loading code or
      // exposing an installation path. A renamed .app alone is insufficient.
      if (query.length && app.activationPolicy == NSApplicationActivationPolicyRegular) {
        NSURL *url = app.bundleURL;
        NSString *name = url.lastPathComponent.stringByDeletingPathExtension;
        if (url.isFileURL && [url.pathExtension isEqualToString:@"app"] &&
            name.length && [name caseInsensitiveCompare:query] == NSOrderedSame) {
          NSBundle *bundle = [NSBundle bundleWithURL:url];
          if ([bundle.bundleIdentifier isEqual:app.bundleIdentifier] &&
              [name isEqual:bundle.infoDictionary[@"CFBundleName"]]) {
            napi_create_string_utf8(env, name.UTF8String, NAPI_AUTO_LENGTH, &value);
            napi_set_named_property(env, row, "bundle_name", value);
          }
        }
      }
      napi_create_int32(env, app.processIdentifier, &value);
      napi_set_named_property(env, row, "pid", value);
      napi_get_boolean(env, app.finishedLaunching && app.activationPolicy == NSApplicationActivationPolicyRegular, &value);
      napi_set_named_property(env, row, "ready", value);
      napi_get_boolean(env, app.active, &value);
      napi_set_named_property(env, row, "active", value);
      napi_set_element(env, result, index++, row);
    }
  }
  return result;
}

// A helper launched *after* lock may never receive the lock-screen event.
// Treat an explicit lock flag as an additional veto only. Absence of the
// flag is not evidence of permission, window ownership or AX availability.
static napi_value screenLocked(napi_env env, napi_callback_info info) {
  @autoreleasepool {
    NSDictionary *session = CFBridgingRelease(CGSessionCopyCurrentDictionary());
    napi_value result;
    napi_get_boolean(env, [session[@"CGSSessionScreenIsLocked"] boolValue], &result);
    return result;
  }
}

// A native window can lose focus when Computer Use activates another app.
// Sample button state only at that instant; no global input monitor is needed.
static napi_value mouseButtonDown(napi_env env, napi_callback_info info) {
  napi_value result;
  napi_get_boolean(env, [NSEvent pressedMouseButtons] != 0, &result);
  return result;
}

static napi_value initialize(napi_env env, napi_value exports) {
  exportWindowRead(env, exports, "navigationAsync", navigation);
  napi_value readback;
  napi_create_function(env, "navigationReadbackAsync", NAPI_AUTO_LENGTH, navigation, &navigationReadbackMode, &readback);
  napi_set_named_property(env, exports, "navigationReadbackAsync", readback);
  exportWindowRead(env, exports, "navigationSurfaceAsync", navigationSurface);
  exportWindowRead(env, exports, "pageStatusAsync", pageStatus);
  exportWindowRead(env, exports, "capturePrivacyAsync", capturePrivacy);
  exportWindowRead(env, exports, "filePanelAsync", filePanel);
  napi_value surface;
  napi_create_function(env, "navigationSurface", NAPI_AUTO_LENGTH, navigationSurface, NULL, &surface);
  napi_set_named_property(env, exports, "navigationSurface", surface);
  napi_value statusFunction;
  napi_create_function(env, "pageStatus", NAPI_AUTO_LENGTH, pageStatus, NULL, &statusFunction);
  napi_set_named_property(env, exports, "pageStatus", statusFunction);
  napi_value feedFunction;
  napi_create_function(env, "windowFeed", NAPI_AUTO_LENGTH, windowFeed, NULL, &feedFunction);
  napi_set_named_property(env, exports, "windowFeed", feedFunction);
  napi_value cursorFunction;
  napi_create_function(env, "taskCursor", NAPI_AUTO_LENGTH, taskCursor, NULL, &cursorFunction);
  napi_set_named_property(env, exports, "taskCursor", cursorFunction);
  napi_value notificationFunction;
  napi_create_function(env, "notificationAccess", NAPI_AUTO_LENGTH, notificationAccess, NULL, &notificationFunction);
  napi_set_named_property(env, exports, "notificationAccess", notificationFunction);
  napi_value privacyFunction;
  napi_create_function(env, "capturePrivacy", NAPI_AUTO_LENGTH, capturePrivacy, NULL, &privacyFunction);
  napi_set_named_property(env, exports, "capturePrivacy", privacyFunction);
  napi_value listFunction;
  napi_create_function(env, "runningApplications", NAPI_AUTO_LENGTH, runningApplications, NULL, &listFunction);
  napi_set_named_property(env, exports, "runningApplications", listFunction);
  napi_value processFunction;
  napi_create_function(env, "runningProcess", NAPI_AUTO_LENGTH, runningProcess, NULL, &processFunction);
  napi_set_named_property(env, exports, "runningProcess", processFunction);
  napi_value pickerFunction;
  napi_create_function(env, "filePanel", NAPI_AUTO_LENGTH, filePanel, NULL, &pickerFunction);
  napi_set_named_property(env, exports, "filePanel", pickerFunction);
  napi_value navigationFunction;
  napi_create_function(env, "navigation", NAPI_AUTO_LENGTH, navigation, NULL, &navigationFunction);
  napi_set_named_property(env, exports, "navigation", navigationFunction);
  napi_value inputFunction;
  napi_create_function(env, "verifiedInput", NAPI_AUTO_LENGTH, verifiedInput, NULL, &inputFunction);
  napi_set_named_property(env, exports, "verifiedInput", inputFunction);
  napi_value lockFunction;
  napi_create_function(env, "screenLocked", NAPI_AUTO_LENGTH, screenLocked, NULL, &lockFunction);
  napi_set_named_property(env, exports, "screenLocked", lockFunction);
  napi_value buttonFunction;
  napi_create_function(env, "mouseButtonDown", NAPI_AUTO_LENGTH, mouseButtonDown, NULL, &buttonFunction);
  napi_set_named_property(env, exports, "mouseButtonDown", buttonFunction);
  return exports;
}
NAPI_MODULE(NODE_GYP_MODULE_NAME, initialize)
