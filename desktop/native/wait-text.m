#import <Foundation/Foundation.h>
#import <Vision/Vision.h>

// Input is the already authorized target-window frame, never a desktop capture.
int main(void) {
  @autoreleasepool {
    NSData *image = [[NSFileHandle fileHandleWithStandardInput] readDataToEndOfFile];
    if (!image.length || image.length > 16 * 1024 * 1024) return 1;
    VNRecognizeTextRequest *request = [VNRecognizeTextRequest new];
    request.recognitionLanguages = @[@"zh-Hans", @"en-US"];
    VNImageRequestHandler *handler = [[VNImageRequestHandler alloc] initWithData:image options:@{}];
    if (![handler performRequests:@[request] error:NULL]) return 1;
    NSMutableArray *lines = [NSMutableArray array];
    for (VNRecognizedTextObservation *item in request.results) {
      VNRecognizedText *candidate = [item topCandidates:1].firstObject;
      if (!candidate.string.length) continue;
      CGRect b = item.boundingBox;
      [lines addObject:@{@"text":candidate.string, @"x":@(CGRectGetMinX(b)),
                         @"y":@(1-CGRectGetMaxY(b)), @"w":@(CGRectGetWidth(b)), @"h":@(CGRectGetHeight(b))}];
    }
    NSData *json = [NSJSONSerialization dataWithJSONObject:lines options:0 error:NULL];
    if (!json) return 1;
    [[NSFileHandle fileHandleWithStandardOutput] writeData:json];
  }
  return 0;
}
