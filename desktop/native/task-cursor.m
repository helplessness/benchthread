// A local, non-activating annotation. No HID posting, cursor warping, focus
// restoration or page script. Only a visible point on the exact window can
// host an annotation, never the app in front of a covered target.
@interface TCActionPanel : NSPanel
@end
@implementation TCActionPanel
- (BOOL)canBecomeKeyWindow { return NO; }
- (BOOL)canBecomeMainWindow { return NO; }
@end

@interface TCActionTip : NSView
@property(nonatomic, strong) NSColor *tint;
@property(nonatomic, copy) NSString *number;
@end
@implementation TCActionTip
- (BOOL)isFlipped { return YES; }
- (void)drawRect:(NSRect)rect {
  NSBezierPath *tip = [NSBezierPath bezierPath];
  [tip moveToPoint:NSMakePoint(2, 2)];
  [tip lineToPoint:NSMakePoint(21, 10)];
  [tip lineToPoint:NSMakePoint(13, 13)];
  [tip lineToPoint:NSMakePoint(10, 21)];
  [tip closePath];
  NSBezierPath *badge = [NSBezierPath bezierPathWithRoundedRect:NSMakeRect(14, 14, 25, 18) xRadius:8 yRadius:8];
  for (NSBezierPath *shape in @[tip, badge]) {
    shape.lineJoinStyle = NSLineJoinStyleRound;
    shape.lineWidth = 3;
    [NSColor.whiteColor setStroke]; [shape stroke];
    [_tint setFill]; [shape fill];
  }
  NSDictionary *style = @{ NSForegroundColorAttributeName:NSColor.whiteColor,
    NSFontAttributeName:[NSFont monospacedDigitSystemFontOfSize:11 weight:NSFontWeightBold] };
  NSSize size = [_number sizeWithAttributes:style];
  [_number drawAtPoint:NSMakePoint(26.5 - size.width / 2, 23 - size.height / 2) withAttributes:style];
}
@end

static NSMutableDictionary<NSNumber *, TCActionPanel *> *cursorPanels;
static BOOL visibleTip(int pid, uint32_t wid, double x, double y, CGPoint *point) {
  NSArray *windows = CFBridgingRelease(CGWindowListCopyWindowInfo(
      kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements, kCGNullWindowID));
  NSMutableArray *cover = [NSMutableArray array];
  for (NSDictionary *entry in windows) {
    CGRect rect;
    if (!CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)entry[(id)kCGWindowBounds], &rect)) continue;
    if ([entry[(id)kCGWindowNumber] unsignedIntValue] == wid) {
      if ([entry[(id)kCGWindowOwnerPID] intValue] != pid || CGRectIsEmpty(rect)) return NO;
      *point = CGPointMake(rect.origin.x + x * rect.size.width, rect.origin.y + y * rect.size.height);
      for (NSValue *box in cover) if (CGRectContainsPoint(box.rectValue, *point)) return NO;
      return YES;
    }
    if ([entry[(id)kCGWindowLayer] intValue] == 0 && [entry[(id)kCGWindowAlpha] doubleValue] > 0)
      [cover addObject:[NSValue valueWithRect:rect]];
  }
  return NO;
}

static napi_value taskCursor(napi_env env, napi_callback_info info) {
  @autoreleasepool {
    size_t argc = 6;
    napi_value args[6], none, shown;
    napi_get_boolean(env, false, &none);
    int32_t slot = 0, pid = 0; uint32_t wid = 0, rgb = 0;
    double x, y;
    if (![NSThread isMainThread] || napi_get_cb_info(env, info, &argc, args, NULL, NULL) != napi_ok
        || !argc || napi_get_value_int32(env, args[0], &slot) != napi_ok || slot < 1 || slot > 32) return none;
    TCActionPanel *panel = cursorPanels[@(slot)];
    CGPoint point;
    if (argc != 6 || napi_get_value_int32(env, args[1], &pid) != napi_ok || pid < 1
        || napi_get_value_uint32(env, args[2], &wid) != napi_ok || !wid
        || napi_get_value_double(env, args[3], &x) != napi_ok || !(x >= 0 && x < 1)
        || napi_get_value_double(env, args[4], &y) != napi_ok || !(y >= 0 && y < 1)
        || napi_get_value_uint32(env, args[5], &rgb) != napi_ok
        || !visibleTip(pid, wid, x, y, &point)) {
      [panel orderOut:nil];
      [cursorPanels removeObjectForKey:@(slot)];
      return none;
    }
    if (!panel) {
      if (!cursorPanels) cursorPanels = [NSMutableDictionary dictionary];
      panel = [[TCActionPanel alloc] initWithContentRect:NSMakeRect(0, 0, 42, 35)
          styleMask:NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel
          backing:NSBackingStoreBuffered defer:NO];
      panel.opaque = NO;
      panel.backgroundColor = NSColor.clearColor;
      panel.hasShadow = NO;
      panel.hidesOnDeactivate = NO;
      panel.ignoresMouseEvents = YES;
      panel.excludedFromWindowsMenu = YES;
      panel.sharingType = NSWindowSharingNone;
      panel.collectionBehavior = NSWindowCollectionBehaviorTransient | NSWindowCollectionBehaviorIgnoresCycle;
      panel.level = NSFloatingWindowLevel;
      TCActionTip *tip = [[TCActionTip alloc] initWithFrame:NSMakeRect(0, 0, 42, 35)];
      tip.tint = [NSColor colorWithSRGBRed:(rgb >> 16 & 255) / 255.0 green:(rgb >> 8 & 255) / 255.0
                                      blue:(rgb & 255) / 255.0 alpha:1];
      tip.number = [@(slot) stringValue];
      panel.contentView = tip;
      cursorPanels[@(slot)] = panel;
    }
    [panel setFrameTopLeftPoint:NSMakePoint(point.x - 2, NSMaxY(NSScreen.screens.firstObject.frame) - point.y + 2)];
    [panel orderFrontRegardless];
    napi_get_boolean(env, panel.visible && !panel.keyWindow && panel.ignoresMouseEvents, &shown);
    return shown;
  }
}
