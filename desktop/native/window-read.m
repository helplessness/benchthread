// Only a two-argument read may be queued. The worker owns its AX traversal
// and serialization. Node handles, one-use receipts and token registries stay
// on the calling thread, including when a superseded job finishes late.
#import <Cocoa/Cocoa.h>
#include <node_api.h>

typedef NSDictionary *(^WindowScan)(void);
typedef BOOL (^WindowPublish)(BOOL success);

@interface TCWindowRead : NSObject {
@public
  WindowScan scan;
  WindowPublish publish;
  NSData *json;
  napi_async_work work;
  napi_deferred deferred;
}
@end
@implementation TCWindowRead
@end

static void scanWindow(napi_env unused, void *context) {
  @autoreleasepool {
    TCWindowRead *job = (__bridge TCWindowRead *)context;
    @try {
      NSDictionary *row = job->scan();
      if (row) job->json = [NSJSONSerialization dataWithJSONObject:row options:NSJSONWritingSortedKeys error:NULL];
    } @catch (NSException *exception) {
      job->json = nil;
    }
  }
}

static napi_value publishWindow(napi_env env, TCWindowRead *job, BOOL ok) {
  napi_value result;
  ok = ok && job->json && napi_create_string_utf8(env, job->json.bytes, job->json.length, &result) == napi_ok;
  if (job->publish && !job->publish(ok)) ok = NO;
  if (!ok) napi_get_null(env, &result);
  return result;
}

static void completeWindowRead(napi_env env, napi_status status, void *context) {
  @autoreleasepool {
    TCWindowRead *job = CFBridgingRelease(context);
    napi_value value = publishWindow(env, job, status == napi_ok);
    if (job->work) napi_delete_async_work(env, job->work);
    napi_resolve_deferred(env, job->deferred, value);
  }
}

static napi_value readWindowJSON(napi_env env, BOOL async, WindowScan scan, WindowPublish publish) {
  TCWindowRead *job = [TCWindowRead new];
  job->scan = [scan copy];
  job->publish = [publish copy];
  if (!async) {
    scanWindow(NULL, (__bridge void *)job);
    return publishWindow(env, job, YES);
  }
  napi_value promise, name;
  if (napi_create_promise(env, &job->deferred, &promise) != napi_ok) {
    if (publish) publish(NO);
    return NULL;
  }
  void *context = (__bridge_retained void *)job;
  if (napi_create_string_utf8(env, "TCodeWindowRead", NAPI_AUTO_LENGTH, &name) == napi_ok &&
      napi_create_async_work(env, NULL, name, scanWindow, completeWindowRead, context, &job->work) == napi_ok &&
      napi_queue_async_work(env, job->work) == napi_ok) return promise;
  // Never retry on the event loop when submission fails.
  completeWindowRead(env, napi_generic_failure, context);
  return promise;
}

static char asyncReadOnly;
static void exportWindowRead(napi_env env, napi_value exports, const char *name, napi_callback callback) {
  napi_value function;
  napi_create_function(env, name, NAPI_AUTO_LENGTH, callback, &asyncReadOnly, &function);
  napi_set_named_property(env, exports, name, function);
}

static napi_value windowProbe(napi_env env, napi_callback_info info, NSDictionary *(*read)(pid_t, CGWindowID)) {
  @autoreleasepool {
    napi_value args[3], missing;
    size_t argc = 3;
    void *mode = NULL;
    int32_t pid = 0;
    uint32_t wid = 0;
    napi_get_null(env, &missing);
    if (napi_get_cb_info(env, info, &argc, args, NULL, &mode) != napi_ok || argc != 2 ||
        napi_get_value_int32(env, args[0], &pid) != napi_ok || pid <= 0 ||
        napi_get_value_uint32(env, args[1], &wid) != napi_ok || !wid) return missing;
    return readWindowJSON(env, mode == &asyncReadOnly, ^{ return read(pid, wid); }, nil);
  }
}
