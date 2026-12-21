// Supplement a partial window tree with shallow, native navigation controls.
// Only expose tab presses and scrolling a document page into view. Neither
// operation requires global focus, a pointer event, or keyboard synthesis.
#import <Cocoa/Cocoa.h>
#import <ApplicationServices/ApplicationServices.h>
#include <node_api.h>

// attribute() and windowNumber() are shared with the file-panel resolver.
static NSArray *navChildren(id parent, CFIndex limit) {
  CFArrayRef children = NULL;
  AXUIElementRef node = (__bridge AXUIElementRef)parent;
  CFIndex count = 0;
  if (AXUIElementGetAttributeValueCount(node, kAXChildrenAttribute, &count) != kAXErrorSuccess || count <= 0)
    return @[];
  if (AXUIElementCopyAttributeValues(node, kAXChildrenAttribute, 0, MIN(limit, count), &children) != kAXErrorSuccess)
    return @[];
  return CFBridgingRelease(children) ?: @[];
}

static id navigationWindow(pid_t pid, CGWindowID wid) {
  if (pid <= 0 || !wid) return nil;
  id app = CFBridgingRelease(AXUIElementCreateApplication(pid));
  AXUIElementSetMessagingTimeout((__bridge AXUIElementRef)app, 0.12f);
  id target = nil;
  for (id window in attribute(app, @"AXWindows")) {
    if (windowNumber(window) != wid) continue;
    if (target || [attribute(window, @"AXMinimized") boolValue] || [attribute(window, @"AXModal") boolValue]
        || [attribute(window, @"AXSheets") count]) return nil;
    for (id item in navChildren(window, 48)) if ([attribute(item, @"AXRole") isEqual:@"AXSheet"]) return nil;
    target = window;
  }
  return target;
}

#import "verified-input.m"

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

static napi_value navigation(napi_env env, napi_callback_info info) {
  @autoreleasepool {
    size_t argc = 3;
    napi_value args[3], result;
    napi_get_cb_info(env, info, &argc, args, NULL, NULL);
    int32_t pid = 0; uint32_t wid = 0;
    if (argc < 2 || napi_get_value_int32(env, args[0], &pid) != napi_ok ||
        napi_get_value_uint32(env, args[1], &wid) != napi_ok) return NULL;
    if (!navBindings) navBindings = [NSMutableDictionary dictionary];
    if (!navReceipts) navReceipts = [NSMutableDictionary dictionary];
    if (!fieldBindings) fieldBindings = [NSMutableDictionary dictionary];
    NSString *key = [NSString stringWithFormat:@"%d:%u", pid, wid];
    NSArray *receipt = navReceipts[key];
    [navReceipts removeObjectForKey:key];
    NSDictionary *feedback = nil;
    NSString *state = @"stale";
    NSMutableArray *rows = [NSMutableArray array];
    NSMutableArray *fields = [NSMutableArray array];
    NSMutableDictionary *inputs = [NSMutableDictionary dictionary];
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
    id window = navigationWindow(pid, wid);
    BOOL completeGroup = NO;
    NSRunningApplication *application = [NSRunningApplication runningApplicationWithProcessIdentifier:pid];
    BOOL background = application && !application.active && !application.terminated;
    id windowTitle = window ? attribute(window, @"AXTitle") : nil;
    if (window && argc == 2) {
      NSMutableArray *queue = [NSMutableArray arrayWithObject:window];
      NSMutableSet *seen = [NSMutableSet set];
      NSMutableDictionary *entries = [NSMutableDictionary dictionary];
      NSString *nonce = NSUUID.UUID.UUIDString;
      NSUInteger groups = 0;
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
          if (background && fields.count < 12) bindField(parent, window, inputs, fields);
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
        if (AXUIElementGetAttributeValueCount((__bridge AXUIElementRef)parent, kAXChildrenAttribute, &groupSize)
            != kAXErrorSuccess) groupSize = 0;
        NSArray *items = navChildren(parent, 40);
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
          id enabled = attribute(item, @"AXEnabled");
          // Some apps expose no AXEnabled for a tab. A read-only AXPage can
          // be scrolled into view even when the page content isn't editable.
          if (tabs && enabled && ![enabled boolValue]) continue;
          NSString *label = tabs ? attribute(item, @"AXTitle") : [NSString stringWithFormat:@"第 %lu 页", (unsigned long)j + 1];
          if (![label isKindOfClass:NSString.class] || !label.length || label.length > 180) continue;
          NSString *token = [NSString stringWithFormat:@"nav:%@:%lu", nonce, (unsigned long)rows.count];
          entries[token] = @[window, parent, item, expectedRole, label, action, @(j),
                             windowTitle ?: NSNull.null, selected ?: NSNull.null, @(background)];
          NSMutableDictionary *row = [@{@"role":expectedRole, @"label":label,
              @"element_token":token, @"actions":@[action]} mutableCopy];
          if (tabs && enabled) row[@"enabled"] = @YES;
          if (tabs) {
            NSDictionary *frame = fieldFrame(item);
            if (frame) row[@"frame"] = frame;
          }
          if (tabs) row[@"selected"] = @([attribute(item, @"AXValue") boolValue]);
          [rows addObject:row];
        }
      }
      // This is coverage of the navigation group alone, never of the window.
      completeGroup = groups == 1 && groupSize > 1 && groupSize == (CFIndex)rows.count
                      && background && windowTitle && !application.active;
      // No pixels or cached selection. Recheck the exact window and its
      // title after reading the group, including the current PDF page.
      if (receipt && completeGroup && !obstructed && [receipt[0] isEqual:window]
          && [windowTitle isKindOfClass:NSString.class] && [windowTitle length] > 0
          && [navigationWindow(pid, wid) isEqual:window]
          && [attribute(window, @"AXRole") isEqual:@"AXWindow"]
          && [attribute(window, @"AXTitle") isEqual:windowTitle]
          && [(attribute(window, @"AXDocument") ?: NSNull.null) isEqual:receipt[2]]
          && fieldBackground(pid)) {
        feedback = @{@"token":receipt[1], @"caption":windowTitle};
      }
      if (navBindings.count >= 8) [navBindings removeObjectForKey:navBindings.allKeys.firstObject];
      if (entries.count) navBindings[key] = entries;
      if (fieldBindings.count >= 8) [fieldBindings removeObjectForKey:fieldBindings.allKeys.firstObject];
      if (inputs.count && fieldBackground(pid)) fieldBindings[key] = inputs;
      else [fields removeAllObjects];
      state = @"observed";
    } else if (window && binding && [window isEqual:binding[0]]) {
      id parent = binding[1], item = binding[2];
      BOOL page = [binding[3] isEqual:@"AXPage"];
      NSArray *items = navChildren(parent, 40);
      NSUInteger index = [binding[6] unsignedIntegerValue];
      id enabled = attribute(item, @"AXEnabled");
      id document = attribute(window, @"AXDocument") ?: NSNull.null;
      if ((![binding[9] boolValue] || background)
          && (binding[7] == NSNull.null || [windowTitle isEqual:binding[7]])
          && (binding[8] == NSNull.null || [attribute(binding[8], @"AXValue") boolValue])
          && index < items.count && [items[index] isEqual:item] && [attribute(item, @"AXParent") isEqual:parent]
          && [attribute(item, @"AXWindow") isEqual:window] && [attribute(item, @"AXRole") isEqual:binding[3]]
          && (page ? [attribute(parent, @"AXSubrole") isEqual:@"AXSharedDocumentContainer"]
                   : ([attribute(parent, @"AXRole") isEqual:@"AXTabGroup"] && [attribute(item, @"AXTitle") isEqual:binding[4]]))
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
    NSMutableDictionary *output = [@{@"state":state, @"elements":rows, @"fields":fields,
                                     @"complete_group":@(completeGroup)} mutableCopy];
    if (feedback) output[@"feedback"] = feedback;
    NSData *json = [NSJSONSerialization dataWithJSONObject:output options:0 error:nil];
    napi_create_string_utf8(env, json.bytes, json.length, &result);
    return result;
  }
}
