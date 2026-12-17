#import <Cocoa/Cocoa.h>

// A separate non-activating window for native feedback tests. Never opens files.
@interface TestBoard : NSObject <NSApplicationDelegate>
@property(strong) NSWindow *window;
@property NSInteger count;
@end
@implementation TestBoard
- (void)applicationDidFinishLaunching:(NSNotification *)note {
    self.window = [[NSWindow alloc] initWithContentRect:NSMakeRect(80, 100, 340, 140)
        styleMask:NSWindowStyleMaskTitled backing:NSBackingStoreBuffered defer:NO];
    self.window.title = @"TCode Feedback Fixture";
    NSButton *button = [NSButton buttonWithTitle:@"Action 0" target:self action:@selector(advance:)];
    button.frame = NSMakeRect(68, 48, 204, 44);
    [self.window.contentView addSubview:button];
    [self.window orderFrontRegardless];
    printf("ready\n"); fflush(stdout);
}
- (void)advance:(NSButton *)sender {
    sender.title = [NSString stringWithFormat:@"Action %ld", (long)++self.count];
    printf("click %ld\n", (long)self.count); fflush(stdout);
}
@end
int main(void) {
    @autoreleasepool {
        NSApplication *app = NSApplication.sharedApplication;
        TestBoard *delegate = [[TestBoard alloc] init];
        app.delegate = delegate;
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        [app run];
    }
    return 0;
}
