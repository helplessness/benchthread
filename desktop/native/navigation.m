// Supplement a partial window tree with shallow, native navigation controls.
// Only expose tab presses and scrolling a document page into view. Neither
// operation requires global focus, a pointer event, or keyboard synthesis.
#import <Cocoa/Cocoa.h>
#import <ApplicationServices/ApplicationServices.h>
#include <node_api.h>

// One IPC per related set, never shared between observations or with a
// subsequent action. Some accessibility providers only implement single reads.
static NSDictionary *navAttributes(id node, NSArray<NSString *> *keys) {
  CFArrayRef raw = NULL;
  AXError status = AXUIElementCopyMultipleAttributeValues((__bridge AXUIElementRef)node,
      (__bridge CFArrayRef)keys, 0, &raw);
  NSArray *values = CFBridgingRelease(raw);
  BOOL batch = status == kAXErrorSuccess && values.count == keys.count;
  NSMutableDictionary *result = [NSMutableDictionary dictionaryWithCapacity:keys.count];
  for (NSUInteger i = 0; i < keys.count; i++) {
    id value = batch ? values[i] : nil;
    // Even an "unsupported" entry may work on its own. Do not interpret a
    // batch error as a missing AXEnabled or an empty AXSheets collection.
    if (!value || value == NSNull.null ||
        (CFGetTypeID((__bridge CFTypeRef)value) == AXValueGetTypeID()
          && AXValueGetType((__bridge AXValueRef)value) == kAXValueAXErrorType))
      value = attribute(node, keys[i]);
    if (value) result[keys[i]] = value;
  }
  return result;
}

static NSArray *navChildrenWithCount(id parent, CFIndex limit, CFIndex *total) {
  CFArrayRef children = NULL;
  AXUIElementRef node = (__bridge AXUIElementRef)parent;
  CFIndex count = 0;
  if (total) *total = 0;
  if (AXUIElementGetAttributeValueCount(node, kAXChildrenAttribute, &count) != kAXErrorSuccess || count <= 0)
    return @[];
  if (total) *total = count;
  if (AXUIElementCopyAttributeValues(node, kAXChildrenAttribute, 0, MIN(limit, count), &children) != kAXErrorSuccess)
    return @[];
  return CFBridgingRelease(children) ?: @[];
}

static NSArray *navChildren(id parent, CFIndex limit) {
  return navChildrenWithCount(parent, limit, NULL);
}

static id navigationWindow(pid_t pid, CGWindowID wid) {
  if (pid <= 0 || !wid) return nil;
  id app = CFBridgingRelease(AXUIElementCreateApplication(pid));
  AXUIElementSetMessagingTimeout((__bridge AXUIElementRef)app, 0.12f);
  id target = nil;
  for (id window in attribute(app, @"AXWindows")) {
    if (windowNumber(window) != wid) continue;
    NSDictionary *flags = navAttributes(window, @[@"AXMinimized", @"AXModal", @"AXSheets"]);
    if (target || [flags[@"AXMinimized"] boolValue] || [flags[@"AXModal"] boolValue]
        || [flags[@"AXSheets"] count]) return nil;
    for (id item in navChildren(window, 48)) if ([attribute(item, @"AXRole") isEqual:@"AXSheet"]) return nil;
    target = window;
  }
  return target;
}

static NSMutableDictionary *pendingNavigation;
#import "verified-input.m"

// A read-only document identity and live page caption. Do not call navigation()
// here: that would consume an action receipt and rotate existing input tokens.
static NSDictionary *readPageStatus(pid_t pid, CGWindowID wid) {
  if (!AXIsProcessTrusted() || !CGPreflightScreenCaptureAccess() || !fieldBackground(pid)) return nil;
  NSRunningApplication *app = [NSRunningApplication runningApplicationWithProcessIdentifier:pid];
  if (![app.bundleIdentifier isEqual:@"com.apple.Preview"]) return nil;
  id window = navigationWindow(pid, wid);
  if (!window || ![attribute(window, @"AXRole") isEqual:@"AXWindow"]) return nil;
  NSString *document = attribute(window, @"AXDocument");
  NSString *caption = attribute(window, @"AXTitle");
  if (![document isKindOfClass:NSString.class] || !document.length ||
      ![caption isKindOfClass:NSString.class] || !caption.length || caption.length > 640) return nil;
  NSURL *url = [NSURL URLWithString:document];
  if (!url.isFileURL || ![url.pathExtension.lowercaseString isEqual:@"pdf"] ||
      ![navigationWindow(pid, wid) isEqual:window] || !fieldContext(window) ||
      ![attribute(window, @"AXDocument") isEqual:document] ||
      ![attribute(window, @"AXTitle") isEqual:caption] || !fieldBackground(pid)) return nil;
  NSString *key = fieldDigest(document);
  if (!key) return nil;
  // The path stays in this process. The opaque key is for comparisons in
  // the broker only, never part of a public observation or audit event.
  return @{@"caption":caption, @"documentKey":key};
}

static napi_value pageStatus(napi_env env, napi_callback_info info) {
  return windowProbe(env, info, readPageStatus);
}

// A fresh WindowServer check for one known background window on the visible
// desktop. Never infer Space membership from cached geometry or an AX title.
// Off-screen, hidden, unnamed or untrusted surfaces need the driver's check.
static NSDictionary *readNavigationSurface(pid_t pid, CGWindowID wid) {
  if (!AXIsProcessTrusted() || !CGPreflightScreenCaptureAccess() || !fieldBackground(pid)) return nil;
  NSArray *windows = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionIncludingWindow, wid));
  if (windows.count != 1) return nil;
  NSDictionary *w = windows.firstObject;
  NSString *title = w[(id)kCGWindowName];
  NSDictionary *bounds = w[(id)kCGWindowBounds];
  CGRect r;
  if ([w[(id)kCGWindowNumber] unsignedIntValue] != wid || [w[(id)kCGWindowOwnerPID] intValue] != pid ||
      ![w[(id)kCGWindowLayer] isEqual:@0] || ![w[(id)kCGWindowIsOnscreen] boolValue] ||
      [w[(id)kCGWindowAlpha] doubleValue] <= 0 || ![title isKindOfClass:NSString.class] || !title.length ||
      !bounds || !CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)bounds, &r) ||
      CGRectIsEmpty(r) || !isfinite(r.origin.x+r.origin.y+r.size.width+r.size.height)) return nil;
  return @{@"window_id":@(wid), @"pid":@(pid), @"title":title, @"on_current_space":@YES,
    @"is_on_screen":@YES, @"is_minimized":@NO, @"bounds":@{@"x":@(r.origin.x), @"y":@(r.origin.y),
    @"width":@(r.size.width), @"height":@(r.size.height)}};
}

static napi_value navigationSurface(napi_env env, napi_callback_info info) {
  return windowProbe(env, info, readNavigationSurface);
}

static BOOL hasNavAction(id node, NSString *action) {
  CFArrayRef raw = NULL;
  if (AXUIElementCopyActionNames((__bridge AXUIElementRef)node, &raw) != kAXErrorSuccess) return NO;
  NSArray *actions = CFBridgingRelease(raw);
  return [actions containsObject:action];
}

// Keep only the last bounded set per exact window. The host also checks the
// owning task, process start time, window, epoch, observation and permission.
static NSMutableDictionary *navBindings;
// One read can attest the post-action window. Never keep an actionable
// binding here, or infer success from delivery alone.
static NSMutableDictionary *navReceipts;
static char navigationReadbackMode;

static NSDictionary *readNavigation(pid_t pid, CGWindowID wid, NSArray *receipt,
                                    NSMutableDictionary *entries, NSMutableDictionary *inputs) {
  NSDictionary *feedback = nil;
  NSString *state = @"stale";
  NSMutableArray *rows = [NSMutableArray array];
  NSMutableArray *fields = [NSMutableArray array];
  id window = navigationWindow(pid, wid);
  BOOL completeGroup = NO;
  NSRunningApplication *application = [NSRunningApplication runningApplicationWithProcessIdentifier:pid];
  BOOL background = application && !application.active && !application.terminated;
  id windowTitle = window ? attribute(window, @"AXTitle") : nil;
  if (window) {
    NSMutableArray *queue = [NSMutableArray arrayWithObject:window];
    NSMutableSet *seen = [NSMutableSet set];
    NSString *nonce = NSUUID.UUID.UUIDString;
    NSUInteger groups = 0;
    NSArray *inputContext = nil;
    BOOL readContext = NO;
    BOOL obstructed = NO;
    CFIndex groupSize = 0;
    NSTimeInterval end = NSProcessInfo.processInfo.systemUptime + 0.25;
    for (NSUInteger i = 0; i < queue.count && i < 64 && rows.count < 40; i++) {
      if (NSProcessInfo.processInfo.systemUptime >= end) break;
      id parent = queue[i];
      if ([seen containsObject:parent]) continue;
      [seen addObject:parent];
      NSString *role = attribute(parent, @"AXRole");
      if (receipt && (!role || [@[@"AXSheet", @"AXDialog", @"AXAlert", @"AXPopover", @"AXMenu"] containsObject:role]))
        obstructed = YES;
      if (fieldRole(role)) {
        // A navigation receipt can only return page or tab bindings.
        if (!inputs) continue;
        if (background && !readContext) {
          inputContext = fieldContext(window);
          readContext = YES;
        }
        if (inputContext && fields.count < 12) bindField(parent, window, inputContext, inputs, fields);
        continue;
      }
      BOOL tabs = [role isEqual:@"AXTabGroup"];
      BOOL pages = [role isEqual:@"AXGroup"] && [attribute(parent, @"AXSubrole") isEqual:@"AXSharedDocumentContainer"];
      if (!tabs && !pages) {
        if ([role isEqual:@"AXSheet"]) {
          [rows removeAllObjects]; [entries removeAllObjects];
          [fields removeAllObjects]; [inputs removeAllObjects]; break;
        }
        if ((i == 0 || [role isEqual:@"AXScrollArea"] || [role isEqual:@"AXSplitGroup"] ||
            [role isEqual:@"AXGroup"] || [role isEqual:@"AXToolbar"]) && queue.count < 80)
          [queue addObjectsFromArray:navChildren(parent, MIN(32, 80 - queue.count))];
        continue;
      }
      groups++;
      NSArray *items = navChildrenWithCount(parent, 40, &groupSize);
      // Remember the selection that the user granted us a view of. A new
      // selection or document title invalidates a pending background step.
      id selected = nil;
      if (tabs) for (id child in items) {
        if ([attribute(child, @"AXValue") boolValue]) { selected = child; break; }
      }
      NSString *action = tabs ? @"AXPress" : @"AXScrollToVisible";
      NSString *expectedRole = tabs ? @"AXRadioButton" : @"AXPage";
      for (NSUInteger j = 0; j < items.count && rows.count < 40; j++) {
        if (NSProcessInfo.processInfo.systemUptime >= end) break;
        id item = items[j];
        if (![attribute(item, @"AXRole") isEqual:expectedRole] || !hasNavAction(item, action)) continue;
        NSDictionary *tab = tabs ? navAttributes(item, @[@"AXEnabled", @"AXTitle", @"AXPosition", @"AXSize", @"AXValue"]) : nil;
        id enabled = tab[@"AXEnabled"];
        // Some apps expose no AXEnabled for a tab. A read-only AXPage can
        // be scrolled into view even when the page content isn't editable.
        if (tabs && enabled && ![enabled boolValue]) continue;
        NSString *label = tabs ? tab[@"AXTitle"] : [NSString stringWithFormat:@"第 %lu 页", (unsigned long)j + 1];
        if (![label isKindOfClass:NSString.class] || !label.length || label.length > 180) continue;
        NSString *token = [NSString stringWithFormat:@"nav:%@:%lu", nonce, (unsigned long)rows.count];
        entries[token] = @[window, parent, item, expectedRole, label, action, @(j),
                           windowTitle ?: NSNull.null, selected ?: NSNull.null, @(background)];
        NSMutableDictionary *row = [@{@"role":expectedRole, @"label":label,
            @"element_token":token, @"actions":@[action]} mutableCopy];
        if (tabs && enabled) row[@"enabled"] = @YES;
        if (tabs) {
          NSDictionary *frame = fieldFrameFromValues(tab[@"AXPosition"], tab[@"AXSize"]);
          if (frame) row[@"frame"] = frame;
          row[@"selected"] = @([tab[@"AXValue"] boolValue]);
          if ([row[@"selected"] boolValue] != [item isEqual:selected]) obstructed = YES;
        }
        [rows addObject:row];
      }
      // Check for a changed group after the walk instead of counting twice
      // back-to-back before any of the tabs or pages have been inspected.
      if (receipt) {
        CFIndex currentSize = 0;
        if (AXUIElementGetAttributeValueCount((__bridge AXUIElementRef)parent, kAXChildrenAttribute, &currentSize)
            != kAXErrorSuccess || currentSize != groupSize) obstructed = YES;
      }
    }
    // This is coverage of the navigation group alone, never of the window.
    completeGroup = groups == 1 && groupSize > 1 && groupSize == (CFIndex)rows.count
                    && background && windowTitle && !application.active;
    // No pixels or cached selection. Recheck the exact window and its
    // title after reading the group, including the current PDF page.
    if (receipt && completeGroup && !obstructed && [receipt[0] isEqual:window]
        && [windowTitle isKindOfClass:NSString.class] && [windowTitle length] > 0
        && [navigationWindow(pid, wid) isEqual:window]) {
      NSDictionary *context = navAttributes(window, @[@"AXRole", @"AXTitle", @"AXDocument"]);
      if ([context[@"AXRole"] isEqual:@"AXWindow"] && [context[@"AXTitle"] isEqual:windowTitle]
          && [(context[@"AXDocument"] ?: NSNull.null) isEqual:receipt[2]] && fieldBackground(pid))
        feedback = @{@"token":receipt[1], @"caption":windowTitle};
    }
    if (inputs.count && !fieldBackground(pid)) {
      [inputs removeAllObjects];
      [fields removeAllObjects];
    }
    state = @"observed";
  }
  NSMutableDictionary *output = [@{@"state":state, @"elements":rows, @"fields":fields,
                                   @"complete_group":@(completeGroup)} mutableCopy];
  if (feedback) output[@"feedback"] = feedback;
  return output;
}

static napi_value navigation(napi_env env, napi_callback_info info) {
  @autoreleasepool {
    size_t argc = 3;
    napi_value args[3], result;
    void *mode = NULL;
    if (napi_get_cb_info(env, info, &argc, args, NULL, &mode) != napi_ok ||
        (mode && argc != 2) || argc > 3) return NULL;
    int32_t pid = 0; uint32_t wid = 0;
    if (argc < 2 || napi_get_value_int32(env, args[0], &pid) != napi_ok ||
        napi_get_value_uint32(env, args[1], &wid) != napi_ok || pid <= 0 || !wid) return NULL;
    if (!navBindings) navBindings = [NSMutableDictionary dictionary];
    if (!navReceipts) navReceipts = [NSMutableDictionary dictionary];
    if (!fieldBindings) fieldBindings = [NSMutableDictionary dictionary];
    NSString *key = [NSString stringWithFormat:@"%d:%u", pid, wid];
    if (!pendingNavigation) pendingNavigation = [NSMutableDictionary dictionary];
    [pendingNavigation removeObjectForKey:key];
    NSArray *receipt = navReceipts[key];
    [navReceipts removeObjectForKey:key];
    NSArray *binding = nil;
    NSString *requested = nil;
    if (argc == 3) {
      char token[96] = {0}; size_t length = 0;
      if (napi_get_value_string_utf8(env, args[2], token, sizeof(token), &length) == napi_ok) {
        requested = [NSString stringWithUTF8String:token];
        if (requested) binding = navBindings[key][requested];
      }
    }
    [navBindings removeObjectForKey:key];
    [fieldBindings removeObjectForKey:key];
    if (argc == 2) {
      NSObject *ticket = [NSObject new];
      pendingNavigation[key] = ticket;
      NSMutableDictionary *entries = [NSMutableDictionary dictionary];
      NSMutableDictionary *inputs = [NSMutableDictionary dictionary];
      BOOL bracket = mode == &navigationReadbackMode;
      __block BOOL enumerate = NO;
      return readWindowJSON(env, mode != NULL, ^NSDictionary *{
        if (!bracket) return readNavigation(pid, wid, receipt, entries, inputs);
        // A single worker visits the window before and after AX. Never hold
        // the event loop between checks, or rely on a cached surface.
        NSTimeInterval start = NSProcessInfo.processInfo.systemUptime;
        NSDictionary *first = readNavigationSurface(pid, wid);
        if (!first) {
          enumerate = YES;
          return @{@"enumerate":@YES};
        }
        NSTimeInterval begin = NSProcessInfo.processInfo.systemUptime;
        NSDictionary *group = readNavigation(pid, wid, receipt, entries, nil);
        NSTimeInterval end = NSProcessInfo.processInfo.systemUptime;
        NSDictionary *last = readNavigationSurface(pid, wid);
        if (!last || ![first isEqual:last]) return nil;
        return @{@"first":first, @"last":last, @"group":group,
                 @"ax_ms":@((end-begin)*1000),
                 @"surface_ms":@((begin-start+NSProcessInfo.processInfo.systemUptime-end)*1000)};
      }, ^BOOL(BOOL ok) {
        if (pendingNavigation[key] != ticket) return NO;
        [pendingNavigation removeObjectForKey:key];
        if (!ok) return NO;
        if (enumerate) {
          // No AX read took place. The driver must establish Space membership
          // before the original, still single-use receipt may be consumed.
          if (receipt && navReceipts.count < 8) navReceipts[key] = receipt;
          return YES;
        }
        if ((bracket || inputs.count) && !fieldBackground(pid)) return NO;
        if (entries.count) {
          if (navBindings.count >= 8) [navBindings removeObjectForKey:navBindings.allKeys.firstObject];
          navBindings[key] = entries;
        }
        if (inputs.count) {
          if (fieldBindings.count >= 8) [fieldBindings removeObjectForKey:fieldBindings.allKeys.firstObject];
          fieldBindings[key] = inputs;
        }
        return YES;
      });
    }
    // Input dispatch stays inline, immediately after the caller's final gate.
    NSString *state = @"stale";
    id window = navigationWindow(pid, wid);
    NSRunningApplication *application = [NSRunningApplication runningApplicationWithProcessIdentifier:pid];
    BOOL background = application && !application.active && !application.terminated;
    if (window && binding && [window isEqual:binding[0]]) {
      id parent = binding[1], item = binding[2];
      BOOL page = [binding[3] isEqual:@"AXPage"];
      NSArray *items = navChildren(parent, 40);
      NSUInteger index = [binding[6] unsignedIntegerValue];
      NSDictionary *context = navAttributes(window, @[@"AXTitle", @"AXDocument"]);
      id document = context[@"AXDocument"] ?: NSNull.null;
      NSDictionary *control = navAttributes(item, page ? @[@"AXParent", @"AXWindow", @"AXRole"]
                              : @[@"AXParent", @"AXWindow", @"AXRole", @"AXTitle", @"AXEnabled"]);
      id enabled = control[@"AXEnabled"];
      if ((![binding[9] boolValue] || background)
          && (binding[7] == NSNull.null || [context[@"AXTitle"] isEqual:binding[7]])
          && (binding[8] == NSNull.null || [attribute(binding[8], @"AXValue") boolValue])
          && index < items.count && [items[index] isEqual:item] && [control[@"AXParent"] isEqual:parent]
          && [control[@"AXWindow"] isEqual:window] && [control[@"AXRole"] isEqual:binding[3]]
          && (page ? [attribute(parent, @"AXSubrole") isEqual:@"AXSharedDocumentContainer"]
                   : ([attribute(parent, @"AXRole") isEqual:@"AXTabGroup"] && [control[@"AXTitle"] isEqual:binding[4]]))
          && (page || !enabled || [enabled boolValue]) && hasNavAction(item, binding[5])
          && [navigationWindow(pid, wid) isEqual:window] && (![binding[9] boolValue] || fieldBackground(pid))) {
        AXError status = AXUIElementPerformAction((__bridge AXUIElementRef)item, (__bridge CFStringRef)binding[5]);
        state = status == kAXErrorSuccess ? @"delivered" : @"unknown";
        if (status == kAXErrorSuccess && [binding[9] boolValue]) {
          if (navReceipts.count >= 8) [navReceipts removeObjectForKey:navReceipts.allKeys.firstObject];
          navReceipts[key] = @[window, requested, document];
        }
      }
    }
    NSDictionary *output = @{@"state":state, @"elements":@[], @"fields":@[], @"complete_group":@NO};
    NSData *json = [NSJSONSerialization dataWithJSONObject:output options:0 error:nil];
    napi_create_string_utf8(env, json.bytes, json.length, &result);
    return result;
  }
}
