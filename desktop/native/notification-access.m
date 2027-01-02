// Called only from the desktop main process. Reads cannot prompt, including
// startup and background delivery. Reuse the existing off-main JSON bridge.
#import <UserNotifications/UserNotifications.h>

static NSDictionary *tcNotificationStatus(void) {
  if (@available(macOS 10.14, *)) {
    __block NSString *state = @"unknown";
    dispatch_semaphore_t done = dispatch_semaphore_create(0);
    [UNUserNotificationCenter.currentNotificationCenter getNotificationSettingsWithCompletionHandler:^(UNNotificationSettings *settings) {
      switch (settings.authorizationStatus) {
        case UNAuthorizationStatusNotDetermined: state = @"not_determined"; break;
        case UNAuthorizationStatusDenied: state = @"denied"; break;
        case UNAuthorizationStatusProvisional: state = @"quiet"; break;
        case UNAuthorizationStatusAuthorized:
          state = settings.alertSetting == UNNotificationSettingEnabled ? @"allowed" : @"quiet";
          break;
        default: break;
      }
      dispatch_semaphore_signal(done);
    }];
    if (dispatch_semaphore_wait(done, dispatch_time(DISPATCH_TIME_NOW, 5 * NSEC_PER_SEC))) return nil;
    return @{@"state": state};
  }
  return nil;
}

static napi_value notificationAccess(napi_env env, napi_callback_info info) {
  size_t count = 1;
  napi_value arg;
  bool request = false;
  if (napi_get_cb_info(env, info, &count, &arg, NULL, NULL) != napi_ok ||
      count != 1 || napi_get_value_bool(env, arg, &request) != napi_ok) {
    napi_throw_type_error(env, NULL, "Expected a boolean");
    return NULL;
  }
  return readWindowJSON(env, YES, ^NSDictionary *{
    NSDictionary *current = tcNotificationStatus();
    if (!request || ![current[@"state"] isEqualToString:@"not_determined"]) return current;
    if (@available(macOS 10.14, *)) {
      dispatch_semaphore_t done = dispatch_semaphore_create(0);
      [UNUserNotificationCenter.currentNotificationCenter requestAuthorizationWithOptions:UNAuthorizationOptionAlert
        completionHandler:^(BOOL granted, NSError *error) { dispatch_semaphore_signal(done); }];
      if (!dispatch_semaphore_wait(done, dispatch_time(DISPATCH_TIME_NOW, 120 * NSEC_PER_SEC))) {
        return tcNotificationStatus();
      }
    }
    return nil;
  }, nil);
}
