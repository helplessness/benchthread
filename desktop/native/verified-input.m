// This file is included by navigation.m. Bind only native, named controls in
// the same bounded traversal. Never emit key events, change AX focus, save the
// pasteboard, or retain original field text between observation and dispatch.
#import <CommonCrypto/CommonDigest.h>

static NSMutableDictionary *fieldBindings;
static NSString *fieldDigest(NSString *text) {
  NSData *bytes = [text dataUsingEncoding:NSUTF8StringEncoding];
  if (!bytes) return nil;
  unsigned char hash[CC_SHA256_DIGEST_LENGTH];
  CC_SHA256(bytes.bytes, (CC_LONG)bytes.length, hash);
  return [[NSData dataWithBytes:hash length:sizeof(hash)] base64EncodedStringWithOptions:0];
}

static NSDictionary *fieldFrameFromValues(id position, id size) {
  CGPoint p; CGSize s;
  if (!position || !size || CFGetTypeID((__bridge CFTypeRef)position) != AXValueGetTypeID()
      || CFGetTypeID((__bridge CFTypeRef)size) != AXValueGetTypeID()
      || !AXValueGetValue((__bridge AXValueRef)position, kAXValueCGPointType, &p)
      || !AXValueGetValue((__bridge AXValueRef)size, kAXValueCGSizeType, &s)
      || s.width < 1 || s.height < 1 || !isfinite(p.x+p.y+s.width+s.height)) return nil;
  return @{@"x":@(p.x), @"y":@(p.y), @"w":@(s.width), @"h":@(s.height)};
}

static NSDictionary *fieldFrame(id item) {
  return fieldFrameFromValues(attribute(item, @"AXPosition"), attribute(item, @"AXSize"));
}

static BOOL fieldRole(NSString *role) {
  return [role isEqual:@"AXTextField"] || [role isEqual:@"AXSearchField"] || [role isEqual:@"AXTextArea"];
}

static BOOL fieldBackground(pid_t pid) {
  NSRunningApplication *app = [NSRunningApplication runningApplicationWithProcessIdentifier:pid];
  NSRunningApplication *front = NSWorkspace.sharedWorkspace.frontmostApplication;
  NSDictionary *session = CFBridgingRelease(CGSessionCopyCurrentDictionary());
  return session && ![session[@"CGSSessionScreenIsLocked"] boolValue] && app && !app.active && !app.terminated &&
    front && front.processIdentifier != pid && ![front.bundleIdentifier isEqualToString:@"com.apple.loginwindow"];
}

// Consult this application's AX focus only. Preserve a genuine "no focus"
// result but reject IPC failure, a different window, a menu or a sheet. No
// focus setters, AX value reads or system-wide keyboard events here.
static NSArray *fieldContext(id window) {
  pid_t pid = 0;
  if (AXUIElementGetPid((__bridge AXUIElementRef)window, &pid) != kAXErrorSuccess || pid <= 0) return nil;
  id app = CFBridgingRelease(AXUIElementCreateApplication(pid));
  AXUIElementRef process = (__bridge AXUIElementRef)app;
  AXUIElementSetMessagingTimeout(process, 0.08f);
  NSMutableArray *context = [NSMutableArray array];
  for (NSString *key in @[@"AXFocusedWindow", @"AXFocusedUIElement"]) {
    CFTypeRef raw = NULL;
    AXError code = AXUIElementCopyAttributeValue(process, (__bridge CFStringRef)key, &raw);
    id item = CFBridgingRelease(raw);
    if (code == kAXErrorNoValue) { [context addObject:NSNull.null]; continue; }
    if (code != kAXErrorSuccess || !item || CFGetTypeID((__bridge CFTypeRef)item) != AXUIElementGetTypeID()) return nil;
    if (![item isEqual:window]) {
      if (!context.count || ![attribute(item, @"AXWindow") isEqual:window]) return nil;
      id node = item;
      for (int depth = 0; depth < 24 && node && ![node isEqual:window]; depth++) {
        NSString *role = attribute(node, @"AXRole");
        if (!role || [@[@"AXSheet",@"AXDialog",@"AXMenu",@"AXMenuItem",@"AXPopover",@"AXAlert"] containsObject:role])
          return nil;
        node = attribute(node, @"AXParent");
      }
      if (![node isEqual:window]) return nil;
    }
    [context addObject:item];
  }
  return context;
}

static NSDictionary *fieldIdentity(id item, id window, NSArray *context) {
  NSString *role = attribute(item, @"AXRole");
  NSString *subrole = attribute(item, @"AXSubrole") ?: @"";
  if (!fieldRole(role) || ![@[@"", @"AXSearchField", @"AXStandardTextField"] containsObject:subrole]
      || [attribute(item, @"AXProtectedContent") boolValue] || [attribute(item, @"AXHidden") boolValue]
      || ![attribute(item, @"AXEnabled") boolValue] || ![attribute(item, @"AXWindow") isEqual:window]) return nil;
  Boolean editable = false;
  if (AXUIElementIsAttributeSettable((__bridge AXUIElementRef)item, kAXValueAttribute, &editable) != kAXErrorSuccess
      || !editable) return nil;
  NSDictionary *frame = fieldFrame(item);
  id parent = attribute(item, @"AXParent");
  if (!frame || !parent || !context) return nil;
  NSMutableArray *names = [NSMutableArray array];
  for (NSString *key in @[@"AXDescription", @"AXTitle", @"AXPlaceholderValue", @"AXIdentifier"]) {
    id text = attribute(item, key);
    if (![text isKindOfClass:NSString.class] || ![text length]) continue;
    if ([text length] > 180 || [text rangeOfString:@"password|passcode|one.time.code|验证码|密码|口令"
        options:NSCaseInsensitiveSearch | NSRegularExpressionSearch].location != NSNotFound) return nil;
    [names addObject:text];
  }
  if (!names.count) return nil;
  return @{@"role":role, @"subrole":subrole, @"parent":parent, @"frame":frame, @"names":names, @"context":context,
           @"title":attribute(window, @"AXTitle") ?: NSNull.null};
}

static id fieldSelection(id item) {
  id raw = attribute(item, @"AXSelectedTextRange");
  if (!raw) return NSNull.null; // whole-value replacement never needs focus
  CFRange range;
  if (CFGetTypeID((__bridge CFTypeRef)raw) != AXValueGetTypeID() ||
      !AXValueGetValue((__bridge AXValueRef)raw, kAXValueCFRangeType, &range)) return nil;
  return @[@(range.location), @(range.length)];
}

static NSString *fieldValue(id item) {
  id value = attribute(item, @"AXValue");
  return [value isKindOfClass:NSString.class] && [value length] <= 100000 ? value : nil;
}

static void bindField(id item, id window, NSArray *context, NSMutableDictionary *entries, NSMutableArray *rows) {
  NSDictionary *identity = fieldIdentity(item, window, context);
  if (!identity) return;
  NSString *value = fieldValue(item);
  id selection = fieldSelection(item);
  NSString *digest = value ? fieldDigest(value) : nil;
  if (!selection || !digest) return;
  NSString *token = [@"field:" stringByAppendingString:NSUUID.UUID.UUIDString];
  entries[token] = @{@"window":window, @"item":item, @"identity":identity, @"hash":digest,
                     @"selection":selection, @"at":@(NSProcessInfo.processInfo.systemUptime)};
  [rows addObject:@{@"token":token, @"frame":identity[@"frame"], @"names":identity[@"names"],
                    @"role":identity[@"role"], @"empty":@(!value.length), @"hash":digest}];
}

// The reference is single-use, even on ambiguous delivery. The host also
// enforces task, grant, generation, process lifetime, window and observation.
static NSString *replaceField(pid_t pid, CGWindowID wid, NSString *token, NSString *replacement) {
  NSString *key = [NSString stringWithFormat:@"%d:%u", pid, wid];
  [pendingNavigation removeObjectForKey:key];
  NSDictionary *binding = fieldBindings[key][token];
  [fieldBindings removeObjectForKey:key];
  if (!binding || NSProcessInfo.processInfo.systemUptime - [binding[@"at"] doubleValue] > 120
      || !fieldBackground(pid) || !fieldDigest(replacement)) return @"stale";
  id item = binding[@"item"], window = navigationWindow(pid, wid);
  if (!window || ![window isEqual:binding[@"window"]]
      || ![fieldIdentity(item, window, fieldContext(window)) isEqual:binding[@"identity"]]
      || ![fieldSelection(item) isEqual:binding[@"selection"]]) return @"stale";
  NSString *current = fieldValue(item);
  if (!current || ![fieldDigest(current) isEqual:binding[@"hash"]] || !fieldBackground(pid)
      || ![fieldContext(window) isEqual:binding[@"identity"][@"context"]]) return @"stale";
  if (![current isEqualToString:replacement]) {
    // AX can return an IPC error after an edit took effect. Never resubmit it.
    AXUIElementSetAttributeValue((__bridge AXUIElementRef)item, kAXValueAttribute, (__bridge CFTypeRef)replacement);
  }
  if (!fieldBackground(pid) || ![navigationWindow(pid, wid) isEqual:window]
      || ![fieldIdentity(item, window, fieldContext(window)) isEqual:binding[@"identity"]]
      || ![fieldValue(item) isEqualToString:replacement]) return @"unknown";
  return @"confirmed";
}

static napi_value verifiedInput(napi_env env, napi_callback_info info) {
  @autoreleasepool {
    size_t argc = 4, length = 0, written = 0;
    napi_value args[4], result;
    int32_t pid = 0; uint32_t wid = 0;
    char token[48] = {0};
    NSString *state = @"stale";
    if (napi_get_cb_info(env, info, &argc, args, NULL, NULL) == napi_ok && argc == 4
        && napi_get_value_int32(env, args[0], &pid) == napi_ok && pid > 0
        && napi_get_value_uint32(env, args[1], &wid) == napi_ok && wid
        && napi_get_value_string_utf8(env, args[2], token, sizeof(token), &written) == napi_ok && written == 42
        && napi_get_value_string_utf16(env, args[3], NULL, 0, &length) == napi_ok && length <= 100000) {
      NSMutableData *storage = [NSMutableData dataWithLength:(length+1)*sizeof(unichar)];
      if (napi_get_value_string_utf16(env, args[3], storage.mutableBytes, length+1, &written) == napi_ok
          && written == length) {
        NSString *text = [[NSString alloc] initWithCharacters:storage.bytes length:length];
        state = replaceField(pid, wid, [NSString stringWithUTF8String:token], text);
      }
    }
    napi_create_string_utf8(env, state.UTF8String, NAPI_AUTO_LENGTH, &result);
    return result;
  }
}
