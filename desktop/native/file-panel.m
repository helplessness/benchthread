// Resolve an Open panel from the exact owner's AX tree, including hosted views.
// No global focus lookup, coordinate fallback, keyboard events or file IO.
#import <Cocoa/Cocoa.h>
#import <ApplicationServices/ApplicationServices.h>
#include <node_api.h>
extern AXError _AXUIElementGetWindow(AXUIElementRef, CGWindowID *);

static id attribute(id node, NSString *key) {
  CFTypeRef value = NULL;
  AXUIElementCopyAttributeValue((__bridge AXUIElementRef)node, (__bridge CFStringRef)key, &value);
  return CFBridgingRelease(value);
}
static CGWindowID windowNumber(id node) {
  CGWindowID number = 0;
  return _AXUIElementGetWindow((__bridge AXUIElementRef)node, &number) == kAXErrorSuccess ? number : 0;
}
static NSArray *children(id node) {
  id nodes = attribute(node, @"AXChildren");
  return [nodes isKindOfClass:NSArray.class] ? nodes : @[];
}
static BOOL isPicker(id node) {
  return [attribute(node, @"AXIdentifier") isEqual:@"open-panel"] &&
    ( [attribute(node, @"AXRole") isEqual:@"AXSheet"] || [attribute(node, @"AXRole") isEqual:@"AXWindow"] );
}
static id picker(pid_t pid, CGWindowID requested) {
  if (pid <= 0 || !requested) return nil;
  id app = CFBridgingRelease(AXUIElementCreateApplication(pid));
  id match = nil;
  for (id window in attribute(app, @"AXWindows")) {
    for (id item in [@[window] arrayByAddingObjectsFromArray:children(window)]) {
      if (!isPicker(item) || (windowNumber(window) != requested && windowNumber(item) != requested)) continue;
      if (match && ![match isEqual:item]) return nil;
      match = item;
    }
  }
  return match;
}
// AXOpen can report an IPC error after the UI has already changed.
static BOOL containsChildOfURL(id panel, NSURL *url) {
  NSMutableArray *queue = [NSMutableArray arrayWithObject:panel];
  NSMutableSet *seen = [NSMutableSet set];
  for (NSUInteger i = 0; i < queue.count && i < 900; i++) {
    id item = queue[i];
    if ([seen containsObject:item]) continue;
    [seen addObject:item];
    id childURL = attribute(item, @"AXURL");
    if ([childURL isKindOfClass:NSURL.class] && [childURL isFileURL] &&
        [[[childURL URLByDeletingLastPathComponent] path] isEqual:url.path]) return YES;
    [queue addObjectsFromArray:children(item)];
  }
  return NO;
}

static NSArray *panelRows(id panel, pid_t pid, CGWindowID wid, NSMutableDictionary *current) {
  NSMutableArray *rows = [NSMutableArray array];
  NSMutableArray *queue = [NSMutableArray arrayWithObject:panel];
  NSMutableSet *seen = [NSMutableSet set];
  for (NSUInteger i=0; i<queue.count && i<900; i++) {
    id element = queue[i];
    if ([seen containsObject:element]) continue;
    [seen addObject:element];
    NSString *role = attribute(element, @"AXRole");
    // A nested modal sheet owns input while it is open.
    if (i && [role isEqual:@"AXSheet"]) { [rows removeAllObjects]; [current removeAllObjects]; break; }
    [queue addObjectsFromArray:children(element)];
    id url = attribute(element, @"AXURL");
    if (![url isKindOfClass:NSURL.class] || ![url isFileURL]) continue;
    CFArrayRef rawActions = NULL;
    AXUIElementCopyActionNames((__bridge AXUIElementRef)element,&rawActions);
    NSArray *actions = CFBridgingRelease(rawActions);
    if (![actions containsObject:@"AXOpen"]) continue;
    NSString *token = [@"picker:" stringByAppendingString:NSUUID.UUID.UUIDString];
    current[token] = @[@(pid),@(wid),panel,element,url];
    [rows addObject:@{@"role":@"AXRow",@"label":[url lastPathComponent],@"element_token":token}];
  }
  return rows;
}

static NSMutableDictionary *references;
static NSMutableDictionary *pendingPanels;
// Accepts pid, window number and optionally an opaque ref from the previous read.
static napi_value filePanel(napi_env env, napi_callback_info info) {
  @autoreleasepool {
    size_t argc = 3;
    napi_value args[3], result;
    void *mode = NULL;
    if (napi_get_cb_info(env, info, &argc, args, NULL, &mode) != napi_ok ||
        (mode && argc != 2) || argc > 3) return NULL;
    int32_t pid = 0; uint32_t wid = 0;
    if (argc < 2 || napi_get_value_int32(env,args[0],&pid) != napi_ok ||
        napi_get_value_uint32(env,args[1],&wid) != napi_ok || pid <= 0 || !wid) return NULL;
    NSString *key = [NSString stringWithFormat:@"%d:%u", pid, wid];
    if (!pendingPanels) pendingPanels = [NSMutableDictionary dictionary];
    [pendingPanels removeObjectForKey:key];
    NSMutableDictionary *current = [NSMutableDictionary dictionary];
    if (argc == 2) {
      NSObject *ticket = [NSObject new];
      pendingPanels[key] = ticket;
      NSArray *prior = references.allValues.firstObject;
      if (prior && [prior[0] intValue] == pid && [prior[1] unsignedIntValue] == wid) references = nil;
      __block BOOL found = NO;
      return readWindowJSON(env, mode == &asyncReadOnly, ^{
        id panel = picker(pid, wid);
        found = panel != nil;
        NSArray *rows = panel ? panelRows(panel, pid, wid, current) : @[];
        return @{@"state":found ? @"observed" : @"unavailable", @"witness":@"", @"elements":rows};
      }, ^BOOL(BOOL ok) {
        if (pendingPanels[key] != ticket) return NO;
        [pendingPanels removeObjectForKey:key];
        if (ok && found) references = current;
        return ok;
      });
    }

    // Re-scan and verify the exact object synchronously before AXOpen.
    id panel = picker(pid, wid);
    NSString *state = @"unavailable";
    NSString *witness = @"";
    if (panel) {
      char buffer[80] = {0}; size_t len;
      NSString *wanted = nil;
      if (napi_get_value_string_utf8(env,args[2],buffer,sizeof(buffer),&len) == napi_ok)
        wanted = [NSString stringWithUTF8String:buffer];
      NSArray *binding = wanted ? references[wanted] : nil;
      state = @"stale";
      if (binding) panelRows(panel, pid, wid, current);
      if (binding && [current.allValues containsObject:binding] &&
                 [picker(pid,wid) isEqual:panel] && [attribute(binding[3],@"AXEnabled") boolValue]) {
        [references removeAllObjects];
        id owner = attribute(panel, @"AXParent");
        NSURL *url = binding[4];
        BOOL directory = [url hasDirectoryPath];
        BOOL alreadyExpanded = directory && containsChildOfURL(panel, url);
        AXError error = AXUIElementPerformAction((__bridge AXUIElementRef)binding[3],CFSTR("AXOpen"));
        if (directory && !alreadyExpanded && [picker(pid,wid) isEqual:panel] && containsChildOfURL(panel,url)) {
          witness = @"directory_contents_visible";
        } else if (!directory && [attribute(owner, @"AXRole") isEqual:@"AXWindow"]) {
          id siblings = attribute(owner, @"AXChildren");
          if ([siblings isKindOfClass:NSArray.class] && ![siblings containsObject:panel])
            witness = @"file_panel_closed";
        }
        // An ambiguous native return after dispatch requires readback, never replay.
        state = witness.length ? @"observed_change" : error == kAXErrorSuccess ? @"delivered" : @"awaiting_readback";
      }
    }
    NSData *json = [NSJSONSerialization dataWithJSONObject:@{@"state":state,@"witness":witness,@"elements":@[]} options:0 error:nil];
    napi_create_string_utf8(env,json.bytes,json.length,&result);
    return result;
  }
}
