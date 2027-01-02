// Private change detector for a single, already authorized background window.
// No display capture, audio, input, pixel export or implicit permission request.
#import <ScreenCaptureKit/ScreenCaptureKit.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <libproc.h>

static double feedClockMs(void) {
  return CMTimeGetSeconds(CMClockGetTime(CMClockGetHostTimeClock())) * 1000;
}

static uint64_t feedBirth(pid_t pid) {
  struct proc_bsdinfo p = {};
  if (proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &p, sizeof(p)) != sizeof(p) || !p.pbi_start_tvsec) return 0;
  return p.pbi_start_tvsec * 1000000ULL + p.pbi_start_tvusec;
}

API_AVAILABLE(macos(12.3))
@interface TCWindowFeed : NSObject <SCStreamOutput, SCStreamDelegate> {
  SCStream *_stream;
  uint64_t _birth;
  pid_t _pid;
  CGWindowID _wid;
  AXObserverRef _observer;
  uint8_t _luma[160*100];
  BOOL _baseline, _stopped, _invalid, _video, _structural, _semantic;
  NSUInteger _frames, _changes, _area;
  CGRect _box;
  double _expires, _frameMs, _changeMs;
}
- (BOOL)open:(pid_t)pid window:(CGWindowID)wid ttl:(double)ttl;
- (NSDictionary *)take:(double)ttl;
- (void)notice:(NSString *)name;
- (void)close;
@end

static void feedAX(AXObserverRef observer, AXUIElementRef element, CFStringRef notification, void *context) {
  if (@available(macOS 12.3, *)) {
    [(__bridge TCWindowFeed *)context notice:(__bridge NSString *)notification];
  }
}

@implementation TCWindowFeed
- (void)notice:(NSString *)name {
  @synchronized (self) {
    if (_stopped) return;
    if ([name isEqual:@"AXUIElementDestroyed"] || [name isEqual:@"AXWindowMiniaturized"]) _invalid = YES;
    if ([@[@"AXSheetCreated", @"AXDrawerCreated", @"AXResized", @"AXMoved",
           @"AXMenuOpened", @"AXMenuClosed", @"AXFocusedWindowChanged", @"AXMainWindowChanged"]
         containsObject:name])
      _structural = YES;
    _semantic = YES;
  }
}
- (BOOL)live {
  return !_stopped && !_invalid && _expires > NSProcessInfo.processInfo.systemUptime && feedBirth(_pid) == _birth;
}
// Stop sampling even if the Electron event loop stalls. AX run-loop objects
// are torn down on the main thread. The next host poll drops the handle.
- (void)checkLease {
  SCStream *expired = nil;
  @synchronized (self) {
    if (_stopped) return;
    double remaining = _expires - NSProcessInfo.processInfo.systemUptime;
    if (!_invalid && remaining > 0) {
      dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(remaining * NSEC_PER_SEC)),
                     dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{ [self checkLease]; });
      return;
    }
    _invalid = YES;
    expired = _stream; _stream = nil;
    memset(_luma,0,sizeof(_luma));
  }
  [expired stopCaptureWithCompletionHandler:nil];
  dispatch_async(dispatch_get_main_queue(), ^{ [self close]; });
}
- (void)connect:(SCWindow *)window {
  @synchronized (self) {
    if (![self live]) return;
    if (!window || window.windowID != _wid || window.owningApplication.processID != _pid
        || window.frame.size.width < 1 || window.frame.size.height < 1) return;
    SCContentFilter *filter = [[SCContentFilter alloc] initWithDesktopIndependentWindow:window];
    SCStreamConfiguration *cfg = [SCStreamConfiguration new];
    cfg.width = 160; cfg.height = 100;
    cfg.minimumFrameInterval = CMTimeMake(1, 12);
    cfg.pixelFormat = kCVPixelFormatType_32BGRA;
    cfg.queueDepth = 3; cfg.showsCursor = NO; cfg.scalesToFit = YES;
    if (@available(macOS 14.0, *)) cfg.ignoreShadowsSingleWindow = YES;
    if (@available(macOS 14.2, *)) cfg.includeChildWindows = NO;
    SCStream *stream = [[SCStream alloc] initWithFilter:filter configuration:cfg delegate:self];
    dispatch_queue_t q = dispatch_queue_create("com.tcode.computer.motion", DISPATCH_QUEUE_SERIAL);
    if (![stream addStreamOutput:self type:SCStreamOutputTypeScreen sampleHandlerQueue:q error:nil]) return;
    _stream = stream;
    [stream startCaptureWithCompletionHandler:^(NSError *error) {
      @synchronized (self) {
        if (error) self->_video = NO;
        if (![self live] && !error) [stream stopCaptureWithCompletionHandler:nil];
      }
    }];
  }
}
- (BOOL)open:(pid_t)pid window:(CGWindowID)wid ttl:(double)ttl {
  _pid = pid; _wid = wid; _birth = feedBirth(pid); _box = CGRectNull;
  _expires = NSProcessInfo.processInfo.systemUptime + ttl;
  if (!_birth || !AXIsProcessTrusted() || !CGPreflightScreenCaptureAccess()) return NO;
  id win = navigationWindow(pid, wid);
  if (!win || !fieldBackground(pid)) return NO;
  if (AXObserverCreate(pid, feedAX, &_observer) == kAXErrorSuccess) {
    for (NSString *name in @[@"AXTitleChanged", @"AXSelectedChildrenChanged", @"AXSheetCreated",
                             @"AXDrawerCreated", @"AXMenuOpened", @"AXMenuClosed", @"AXResized", @"AXMoved",
                             @"AXUIElementDestroyed", @"AXWindowMiniaturized"]) {
      AXObserverAddNotification(_observer, (__bridge AXUIElementRef)win, (__bridge CFStringRef)name, (__bridge void *)self);
    }
    // A menu can disappear before the next AX read. Application-level
    // transitions invalidate outstanding input for this process only.
    AXUIElementRef app = AXUIElementCreateApplication(pid);
    for (NSString *name in @[@"AXFocusedWindowChanged", @"AXMainWindowChanged", @"AXMenuOpened", @"AXMenuClosed"]) {
      AXObserverAddNotification(_observer, app, (__bridge CFStringRef)name, (__bridge void *)self);
    }
    CFRelease(app);
    CFRunLoopAddSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(_observer), kCFRunLoopCommonModes);
  }
  [self checkLease];
  [SCShareableContent getShareableContentExcludingDesktopWindows:YES onScreenWindowsOnly:NO
      completionHandler:^(SCShareableContent *content, NSError *error) {
    if (error) return; // AX-only when the stream cannot start.
    SCWindow *match = nil;
    for (SCWindow *w in content.windows) {
      if (w.windowID == wid && w.owningApplication.processID == pid) { match = w; break; }
    }
    [self connect:match];
  }];
  return YES;
}
- (void)stream:(SCStream *)stream didStopWithError:(NSError *)error {
  @synchronized (self) {
    if (_stream == stream) {
      if (_video) _structural = YES;
      _stream = nil; _video = NO;
    }
  }
}
- (void)stream:(SCStream *)stream didOutputSampleBuffer:(CMSampleBufferRef)sample ofType:(SCStreamOutputType)type {
  if (type != SCStreamOutputTypeScreen || !CMSampleBufferIsValid(sample)) return;
  NSArray *meta = (__bridge NSArray *)CMSampleBufferGetSampleAttachmentsArray(sample, false);
  NSNumber *status = meta.firstObject[SCStreamFrameInfoStatus];
  if (!status || status.integerValue == SCFrameStatusIdle) return;
  if (status.integerValue != SCFrameStatusComplete) {
    if (status.integerValue != SCFrameStatusStarted) {
      @synchronized (self) { if (_video) _structural = YES; _video = NO; }
    }
    return;
  }
  CVPixelBufferRef pb = CMSampleBufferGetImageBuffer(sample);
  // Compare capture and fence times in the same host clock, never wall time
  // or the later delivery time of a queued sample.
  NSNumber *shown = meta.firstObject[SCStreamFrameInfoDisplayTime];
  CMTime time = shown.unsignedLongLongValue ? CMClockMakeHostTimeFromSystemUnits(shown.unsignedLongLongValue)
                                           : CMSampleBufferGetPresentationTimeStamp(sample);
  double stamp = CMTimeGetSeconds(time) * 1000;
  if (!pb || CVPixelBufferGetPixelFormatType(pb) != kCVPixelFormatType_32BGRA ||
      CVPixelBufferGetWidth(pb) != 160 || CVPixelBufferGetHeight(pb) != 100) return;
  @synchronized (self) {
    if (![self live] || stream != _stream) return;
    if (!isfinite(stamp) || stamp <= 0 || stamp > feedClockMs() || stamp <= _frameMs) return;
    if (CVPixelBufferLockBaseAddress(pb, kCVPixelBufferLock_ReadOnly) != kCVReturnSuccess) return;
    const uint8_t *bytes = CVPixelBufferGetBaseAddress(pb);
    size_t stride = CVPixelBufferGetBytesPerRow(pb);
    int l = 160, r = -1, t = 100, b = -1, count = 0;
    if (bytes && stride >= 640) for (int y=0;y<100;y++) {
      const uint8_t *p = bytes + y*stride;
      for (int x=0;x<160;x++,p+=4) {
        uint8_t *old = &_luma[y*160+x];
        int value = (29*p[0]+150*p[1]+77*p[2]) >> 8;
        if (!_baseline || abs(value-*old)>6) {
          *old = (uint8_t)value;
          if (_baseline) { count++; l=MIN(l,x); r=MAX(r,x); t=MIN(t,y); b=MAX(b,y); }
        }
      }
    }
    CVPixelBufferUnlockBaseAddress(pb, kCVPixelBufferLock_ReadOnly);
    if (!bytes || stride < 640) return;
    _video = _baseline = YES; _frames++;
    _frameMs = stamp;
    if (count >= 3) {
      _changeMs = stamp;
      _changes++;
      _area = MAX(_area,(NSUInteger)count);
      _box = CGRectUnion(_box, CGRectMake(l,t,r-l+1,b-t+1));
    }
  }
}
- (NSDictionary *)take:(double)ttl {
  @synchronized (self) {
    if (![self live]) return nil;
    _expires = NSProcessInfo.processInfo.systemUptime + ttl;
    NSArray *box = CGRectIsNull(_box) ? @[] : @[@(CGRectGetMinX(_box)/160), @(CGRectGetMinY(_box)/100),
                                               @(CGRectGetMaxX(_box)/160), @(CGRectGetMaxY(_box)/100)];
    NSDictionary *row = @{@"frames":@(_frames),@"changes":@(_changes),@"video":@(_video),
      @"frameMs":@(_frameMs), @"changeMs":@(_changeMs), @"hostMs":@(feedClockMs()),
      @"ax":@(_semantic),@"structural":@(_structural),@"pixels":@(_area),@"rect":box};
    _structural = _semantic = NO; _area = 0; _box = CGRectNull;
    return row;
  }
}
- (void)close {
  SCStream *stream;
  @synchronized (self) {
    _stopped = YES;
    memset(_luma,0,sizeof(_luma));
    stream = _stream; _stream = nil;
  }
  if (_observer) {
    CFRunLoopRemoveSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(_observer), kCFRunLoopCommonModes);
    CFRelease(_observer); _observer = NULL;
  }
  [stream stopCaptureWithCompletionHandler:nil];
}
@end

// Only the Electron host owns these handles. JS polls coalesced metadata,
// never native callbacks, AX references, pixel buffers or raw screen data.
static NSMutableDictionary *tcFeeds;
static napi_value windowFeed(napi_env env, napi_callback_info info) {
  @autoreleasepool {
    napi_value args[3], out;
    size_t argc=3;
    int32_t handle=0, wid=0, ttl=0;
    napi_get_null(env, &out);
    if (![NSThread isMainThread] || napi_get_cb_info(env,info,&argc,args,NULL,NULL)!=napi_ok || !argc ||
        napi_get_value_int32(env,args[0],&handle)!=napi_ok || handle<=0) return out;
    if (@available(macOS 12.3, *)) {
      if (argc==1) {
        [tcFeeds[@(handle)] close];
        [tcFeeds removeObjectForKey:@(handle)];
        return out;
      }
      if (napi_get_value_int32(env,args[argc-1],&ttl)!=napi_ok || ttl<=0) return out;
      double seconds = MIN(2000,ttl)/1000.0;
      if (argc==3) {
        if (napi_get_value_int32(env,args[1],&wid)!=napi_ok || wid<=0 || tcFeeds.count>=8) return out;
        TCWindowFeed *feed = [TCWindowFeed new];
        if (![feed open:handle window:(CGWindowID)wid ttl:seconds]) return out;
        if (!tcFeeds) tcFeeds=[NSMutableDictionary dictionary];
        static int32_t next=0;
        do { next = next == INT32_MAX ? 1 : next+1; } while (tcFeeds[@(next)]);
        tcFeeds[@(next)] = feed;
        napi_create_int32(env,next,&out);
      } else {
        NSDictionary *row=[tcFeeds[@(handle)] take:seconds];
        if (row) {
          NSData *json=[NSJSONSerialization dataWithJSONObject:row options:0 error:nil];
          if (json) napi_create_string_utf8(env,json.bytes,json.length,&out);
        }
      }
    }
    return out;
  }
}
