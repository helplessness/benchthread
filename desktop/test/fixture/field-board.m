#import <Cocoa/Cocoa.h>

// Dedicated off-focus fixture. It has no document, network or global event path.
@interface FieldBoard : NSObject <NSApplicationDelegate>
@property(strong) NSWindow *window;
@property(strong) NSTextField *entry;
@end
@implementation FieldBoard
- (void)applicationDidFinishLaunching:(NSNotification *)note {
    self.window = [[NSWindow alloc] initWithContentRect:NSMakeRect(90, 100, 350, 180)
        styleMask:NSWindowStyleMaskTitled backing:NSBackingStoreBuffered defer:NO];
    self.window.title = @"TCode Field Fixture";
    self.window.ignoresMouseEvents = YES;
    self.window.alphaValue = 0.025;
    self.entry = [NSTextField textFieldWithString:@"原值"];
    NSSearchField *search = [[NSSearchField alloc] init];
    NSSecureTextField *secure = [[NSSecureTextField alloc] init];
    NSTextField *locked = [NSTextField textFieldWithString:@"只读"];
    locked.enabled = NO;
    NSArray *items = @[self.entry, search, secure, locked];
    NSArray *names = @[@"备注", @"站内搜索", @"密码", @"不可编辑"];
    for (NSUInteger i = 0; i < items.count; i++) {
        NSTextField *field = items[i];
        field.frame = NSMakeRect(30, 135 - i * 40, 280, 25);
        field.placeholderString = names[i];
        field.accessibilityLabel = names[i];
        field.accessibilityIdentifier = [NSString stringWithFormat:@"field-%lu", (unsigned long)i];
        [self.window.contentView addSubview:field];
    }
    [self.window orderBack:nil];
    NSFileHandle.fileHandleWithStandardInput.readabilityHandler = ^(NSFileHandle *pipe) {
        NSData *data = pipe.availableData;
        if (!data.length) { pipe.readabilityHandler = nil; return; }
        NSString *command = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
        dispatch_async(dispatch_get_main_queue(), ^{
            if ([command hasPrefix:@"edit"]) self.entry.stringValue = @"界面已修改";
            if ([command hasPrefix:@"disable"]) self.entry.enabled = NO;
            if ([command hasPrefix:@"rename"]) self.window.title = @"TCode Field Changed";
            printf("%s\n", self.entry.stringValue.UTF8String); fflush(stdout);
        });
    };
    printf("%ld\n", (long)self.window.windowNumber); fflush(stdout);
}
- (void)applicationDidBecomeActive:(NSNotification *)note { fprintf(stderr, "Unexpected activation\n"); exit(2); }
@end

int main(void) {
    @autoreleasepool {
        NSApplication *app = NSApplication.sharedApplication;
        FieldBoard *delegate = [[FieldBoard alloc] init];
        app.delegate = delegate;
        [app setActivationPolicy:NSApplicationActivationPolicyProhibited];
        [app run];
    }
    return 0;
}
