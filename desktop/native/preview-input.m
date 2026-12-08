#import "file-panel.m"

// A native window can lose focus when Computer Use activates another app.
// Sample button state only at that instant; no global input monitor is needed.
static napi_value mouseButtonDown(napi_env env, napi_callback_info info) {
  napi_value result;
  napi_get_boolean(env, [NSEvent pressedMouseButtons] != 0, &result);
  return result;
}

static napi_value initialize(napi_env env, napi_value exports) {
  napi_value pickerFunction;
  napi_create_function(env, "filePanel", NAPI_AUTO_LENGTH, filePanel, NULL, &pickerFunction);
  napi_set_named_property(env, exports, "filePanel", pickerFunction);
  napi_value buttonFunction;
  napi_create_function(env, "mouseButtonDown", NAPI_AUTO_LENGTH, mouseButtonDown, NULL, &buttonFunction);
  napi_set_named_property(env, exports, "mouseButtonDown", buttonFunction);
  return exports;
}
NAPI_MODULE(NODE_GYP_MODULE_NAME, initialize)
