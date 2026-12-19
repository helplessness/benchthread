// Read only the role and bounds of the authorized window's focused field.
// No system-wide focus lookup, AXValue text, window title, or focus change.
// Other protected fields are also checked in the driver's window snapshot.
static NSDictionary *privacyBounds(pid_t pid, CGWindowID wid) {
  if (!AXIsProcessTrusted() || pid <= 0 || !wid) return nil;
  id window = navigationWindow(pid, wid);
  NSDictionary *frame = window ? fieldFrame(window) : nil;
  if (!frame) return nil;
  id app = CFBridgingRelease(AXUIElementCreateApplication(pid));
  AXUIElementRef process = (__bridge AXUIElementRef)app;
  AXUIElementSetMessagingTimeout(process, 0.08f);
  CFTypeRef focus = NULL;
  AXError status = AXUIElementCopyAttributeValue(process, kAXFocusedUIElementAttribute, &focus);
  id item = CFBridgingRelease(focus);
  if (status != kAXErrorNoValue && (status != kAXErrorSuccess || !item)) return nil;
  NSMutableArray *rects = [NSMutableArray array];
  if (item) {
    if (CFGetTypeID((__bridge CFTypeRef)item) != AXUIElementGetTypeID()) return nil;
    id role = attribute(item, @"AXRole");
    if (![role isKindOfClass:NSString.class] || ![role length] || [role isEqual:@"AXWebArea"]) return nil;
    if (fieldRole(role) || [role isEqual:@"AXSecureTextField"] || [role isEqual:@"AXComboBox"]) {
      CFTypeRef sub = NULL;
      AXError err = AXUIElementCopyAttributeValue((__bridge AXUIElementRef)item, kAXSubroleAttribute, &sub);
      id subrole = CFBridgingRelease(sub);
      if (err != kAXErrorSuccess && err != kAXErrorNoValue && err != kAXErrorAttributeUnsupported) return nil;
      if ([role isEqual:@"AXSecureTextField"] || [subrole isEqual:@"AXSecureTextField"]) {
        if (windowNumber(attribute(item, @"AXWindow") ?: item) != wid) return nil;
        NSDictionary *bounds = fieldFrame(item);
        if (!bounds) return nil;
        [rects addObject:@{@"x":@([bounds[@"x"] doubleValue]-[frame[@"x"] doubleValue]),
                           @"y":@([bounds[@"y"] doubleValue]-[frame[@"y"] doubleValue]),
                           @"w":bounds[@"w"], @"h":bounds[@"h"]}];
      }
    }
  }
  return @{@"x":frame[@"x"], @"y":frame[@"y"], @"width":frame[@"w"], @"height":frame[@"h"], @"rects":rects};
}

static napi_value capturePrivacy(napi_env env, napi_callback_info info) {
  @autoreleasepool {
    napi_value args[2], result;
    size_t argc = 2;
    int32_t pid = 0;
    uint32_t wid = 0;
    napi_get_null(env, &result);
    if (napi_get_cb_info(env, info, &argc, args, NULL, NULL) != napi_ok || argc != 2 ||
        napi_get_value_int32(env, args[0], &pid) != napi_ok ||
        napi_get_value_uint32(env, args[1], &wid) != napi_ok) return result;
    NSDictionary *bounds = privacyBounds(pid, wid);
    if (bounds) {
      NSData *json = [NSJSONSerialization dataWithJSONObject:bounds options:NSJSONWritingSortedKeys error:nil];
      if (json) napi_create_string_utf8(env, json.bytes, json.length, &result);
    }
    return result;
  }
}
