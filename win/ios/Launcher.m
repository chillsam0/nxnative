// UIKit launcher and in-game menu for the Windows build: replaces dm/ios/Sources/Launcher.swift,
// LauncherRow.swift, LauncherSettings.swift, GameMenu.swift, DmHostingController.swift and
// SaveSyncReport.swift so the iOS app compiles with LLVM clang alone (no Swift toolchain needed).
// Implements the exact C/Obj-C contracts called by front_ios.m and DmGamepad.m:
//   - bool dm_show_launcher(void *view_controller, void (*done)(void))
//   - void *dm_game_menu(void)   (DmGameMenu.h)
//   - void dm_prewarm_upload_schedule(void)   (front_ios.m)
#import <CommonCrypto/CommonDigest.h>
#import <UIKit/UIKit.h>
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>
#include <math.h>
#include <os/proc.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <zlib.h>
#import "CloudSaves.h"
#import "DmAchievementsUI.h"
#import "DmGameMenu.h"
#import "DmRotation.h"
#include "account_users.h"
#include "achievements.h"
#include "dm_lan_peers.h"
#include "save_sync.h"

extern int front_screen_max_fps(void);   // front_ios.m: 40 and 120 fps offered only on 120 Hz screens

@interface DmSetting : NSObject
@property (copy) NSString *env, *kind, *label, *note, *def, *section, *needs, *on, *off;
@property (copy) NSArray<NSArray<NSString *> *> *options;   // choice: [value, label]
@property (copy) NSArray<NSNumber *> *baseDocked, *baseHandheld;
@property double min, max, step;
@property BOOL hasMin, hasMax, hasStep;
@property BOOL disabled;
@end

@implementation DmSetting
- (NSString *)sectionTitle { return self.section.length ? self.section : @"Game"; }
- (NSString *)onValue { return self.on ?: @"1"; }
- (NSString *)offValue { return self.off ?: @"0"; }
- (BOOL)isDefault:(NSString *)v {
    if ([self.kind isEqualToString:@"range"]) return fabs(v.doubleValue - self.def.doubleValue) < 1e-6;
    return [v isEqualToString:self.def];
}
- (NSArray<NSArray<NSString *> *> *)offeredOptionsForCurrent:(NSString *)cur {
    if (!self.options) return @[];
    if (![self.env isEqualToString:@"DM_FPS_TARGET"] || front_screen_max_fps() >= 120) return self.options;
    NSMutableArray *out = [NSMutableArray array];
    for (NSArray<NSString *> *o in self.options) {
        if (!([o[0] isEqualToString:@"40"] || [o[0] isEqualToString:@"120"]) || [o[0] isEqualToString:cur]) [out addObject:o];
    }
    return out;
}
- (BOOL)accepts:(NSString *)v {
    if ([self.kind isEqualToString:@"choice"]) {
        for (NSArray<NSString *> *o in self.options) if ([o[0] isEqualToString:v]) return YES;
        return NO;
    }
    if ([self.kind isEqualToString:@"range"]) {
        double d;
        return [self validRangeValue:v out:&d];
    }
    if ([self.kind isEqualToString:@"toggle"]) return [v isEqualToString:self.onValue] || [v isEqualToString:self.offValue];
    return YES;
}
- (BOOL)validRangeValue:(NSString *)v out:(double *)outVal {
    if (!self.hasMin || !self.hasMax || !isfinite(self.min) || !isfinite(self.max) || self.min >= self.max) return NO;
    NSScanner *sc = [NSScanner scannerWithString:v]; double d;
    if (!([sc scanDouble:&d] && sc.isAtEnd && isfinite(d) && d >= self.min && d <= self.max)) return NO;
    if (outVal) *outVal = d;
    return YES;
}
@end

static NSString *json_str(NSDictionary *d, NSString *k) { id v = d[k]; return [v isKindOfClass:NSString.class] ? v : nil; }

static NSArray<DmSetting *> *load_settings(NSData *data) {
    id root = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    if (![root isKindOfClass:NSDictionary.class] || ![root[@"settings"] isKindOfClass:NSArray.class]) return nil;
    NSMutableArray *out = [NSMutableArray array];
    for (NSDictionary *d in root[@"settings"]) {
        if (![d isKindOfClass:NSDictionary.class]) return nil;
        DmSetting *s = [DmSetting new];
        s.env = json_str(d, @"env"); s.kind = json_str(d, @"kind"); s.label = json_str(d, @"label");
        s.note = json_str(d, @"note"); s.def = json_str(d, @"default");
        s.section = json_str(d, @"section"); s.needs = json_str(d, @"needs");
        s.on = json_str(d, @"on"); s.off = json_str(d, @"off");
        if (!s.env || !s.kind || !s.label || !s.note || !s.def) return nil;
        if ([d[@"options"] isKindOfClass:NSArray.class]) {
            NSMutableArray *opts = [NSMutableArray array];
            for (id o in d[@"options"]) {
                if (![o isKindOfClass:NSArray.class] || [o count] < 2 || ![o[0] isKindOfClass:NSString.class] || ![o[1] isKindOfClass:NSString.class]) return nil;
                [opts addObject:@[o[0], o[1]]];
            }
            s.options = opts;
        }
        if ([d[@"min"] isKindOfClass:NSNumber.class]) { s.min = [d[@"min"] doubleValue]; s.hasMin = YES; }
        if ([d[@"max"] isKindOfClass:NSNumber.class]) { s.max = [d[@"max"] doubleValue]; s.hasMax = YES; }
        if ([d[@"step"] isKindOfClass:NSNumber.class]) { s.step = [d[@"step"] doubleValue]; s.hasStep = YES; }
        if ([d[@"base"] isKindOfClass:NSDictionary.class]) {
            NSDictionary *bd = d[@"base"];
            if ([bd[@"docked"] isKindOfClass:NSArray.class]) s.baseDocked = bd[@"docked"];
            if ([bd[@"handheld"] isKindOfClass:NSArray.class]) s.baseHandheld = bd[@"handheld"];
        }
        s.disabled = [d[@"disabled"] isKindOfClass:NSNumber.class] && [d[@"disabled"] boolValue];
        [out addObject:s];
    }
    return out;
}

static int increased_memory_limit(void) {
    static int v = -1;
    if (v >= 0) return v;
    NSData *d = [NSData dataWithContentsOfFile:NSBundle.mainBundle.executablePath options:NSDataReadingMappedIfSafe error:nil];
    NSData *key = [@"com.apple.developer.kernel.increased-memory-limit</key>" dataUsingEncoding:NSUTF8StringEncoding];
    v = 0;
    if (d.length) {
        NSRange r = [d rangeOfData:key options:NSDataSearchBackwards range:NSMakeRange(0, d.length)];
        if (r.location != NSNotFound) {
            NSUInteger at = NSMaxRange(r), n = MIN((NSUInteger)64, d.length - at);
            NSString *after = [[NSString alloc] initWithData:[d subdataWithRange:NSMakeRange(at, n)] encoding:NSASCIIStringEncoding];
            v = [[after stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet] hasPrefix:@"<true/>"];
        }
    }
    fprintf(stderr, "launcher: Increased Memory Limit %s (the app's signature)\n", v ? "on" : "off");
    return v;
}

// ---- Prewarm inbox upload & GitHub manifest updater (mirrors PrewarmUpload.swift) ----
static NSString *const kPrewarmUploadSetting = @"prewarm.upload";
static NSString *const kPrewarmUploadReceipt = @"prewarm.uploadedDigest";
static NSString *const kPrewarmUploadLabel = @"Contribute prewarm lists automatically";
static NSString *const kPrewarmUploadDetail = @"Downloads the latest GitHub prewarm list and sends only added pso_user.tsv rows, the game title ID, and version to the nxnative inbox.";
static NSString *const kPrewarmFilteredHeader = @"# prewarm-filtered-v2";
static const NSUInteger kPrewarmUploadMaxBytes = 32u * 1024u * 1024u;

static NSString *const kPrewarmManifestLabel = @"Update prewarm list";
static NSString *const kPrewarmManifestDefaultDetail = @"Download the latest community prewarm list from GitHub.";
static NSString *const kPrewarmManifestETagKey = @"prewarm.manifest.etag";
static NSString *const kPrewarmManifestRowsKey = @"prewarm.manifest.rows";
static const NSUInteger kPrewarmManifestMaxCompressed = 32u * 1024u * 1024u;
static const NSUInteger kPrewarmManifestMaxInflated = 256u * 1024u * 1024u;

@interface DmPrewarmRedirectDelegate : NSObject <NSURLSessionTaskDelegate>
@property (copy) NSString *allowedHost;
@property (copy) NSString *requiredOrigHost;
@end

@implementation DmPrewarmRedirectDelegate
- (void)URLSession:(NSURLSession *)session task:(NSURLSessionTask *)task willPerformHTTPRedirection:(NSHTTPURLResponse *)response
        newRequest:(NSURLRequest *)request completionHandler:(void (^)(NSURLRequest *))completionHandler {
    if (self.requiredOrigHost && ![task.originalRequest.URL.host isEqualToString:self.requiredOrigHost]) {
        completionHandler(nil);
        return;
    }
    NSURL *url = request.URL;
    if (![request.HTTPMethod isEqualToString:@"GET"] || ![url.scheme isEqualToString:@"https"] || ![url.host isEqualToString:self.allowedHost]) {
        completionHandler(nil);
        return;
    }
    completionHandler([NSURLRequest requestWithURL:url]);
}
@end

static BOOL match_full_regex(NSString *s, NSString *pattern) {
    if (!s.length) return NO;
    NSRegularExpression *re = [NSRegularExpression regularExpressionWithPattern:pattern options:0 error:nil];
    return [re numberOfMatchesInString:s options:0 range:NSMakeRange(0, s.length)] == 1;
}

static NSString *prewarm_title_id(void) {
    id v = [NSBundle.mainBundle objectForInfoDictionaryKey:@"DMTitleID"];
    NSString *title = [v isKindOfClass:NSString.class] ? v : nil;
    return match_full_regex(title, @"^[0-9A-F]{16}$") ? title : nil;
}

static NSURL *prewarm_upload_destination(void) {
    id v = [NSBundle.mainBundle objectForInfoDictionaryKey:@"DMPrewarmUploadURL"];
    NSString *endpoint = [v isKindOfClass:NSString.class] ? v : nil;
    NSString *title = prewarm_title_id();
    id verObj = [NSBundle.mainBundle objectForInfoDictionaryKey:@"CFBundleShortVersionString"];
    NSString *version = [verObj isKindOfClass:NSString.class] ? verObj : nil;
    if (!endpoint.length || !title || !match_full_regex(version, @"^[A-Za-z0-9][A-Za-z0-9 ._+()-]{0,63}$")) return nil;
    NSURLComponents *uc = [NSURLComponents componentsWithString:endpoint];
    if (!uc || ![uc.scheme isEqualToString:@"https"] || ![uc.host isEqualToString:@"script.google.com"] ||
        !match_full_regex(uc.path, @"^/macros/s/[A-Za-z0-9_-]+/exec$") || uc.user != nil || uc.password != nil) return nil;
    uc.queryItems = @[
        [NSURLQueryItem queryItemWithName:@"title" value:title],
        [NSURLQueryItem queryItemWithName:@"version" value:version],
    ];
    uc.percentEncodedQuery = [uc.percentEncodedQuery stringByReplacingOccurrencesOfString:@"+" withString:@"%2B"];
    uc.fragment = nil;
    return uc.URL;
}

static NSURL *prewarm_upload_shader_map(void) {
    NSURL *res = NSBundle.mainBundle.resourceURL;
    if (!res) return nil;
    NSFileManager *fm = NSFileManager.defaultManager;
    if ([fm fileExistsAtPath:[res URLByAppendingPathComponent:@"dm/programs.txt"].path] ||
        [fm fileExistsAtPath:[res URLByAppendingPathComponent:@"dm/programs.tsv"].path]) return nil;
    NSURL *map = [res URLByAppendingPathComponent:@"dm/shader_map.tsv"];
    return [fm fileExistsAtPath:map.path] ? map : nil;
}

static BOOL prewarm_upload_available(void) {
    return prewarm_upload_destination() != nil && prewarm_upload_shader_map() != nil;
}

static BOOL prewarm_upload_enabled(void) {
    id obj = [NSUserDefaults.standardUserDefaults objectForKey:kPrewarmUploadSetting];
    return [obj isKindOfClass:NSNumber.class] ? [obj boolValue] : YES;
}

static dispatch_queue_t prewarm_upload_queue(void) {
    static dispatch_queue_t q;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ q = dispatch_queue_create("nxnative.prewarm-upload", DISPATCH_QUEUE_SERIAL); });
    return q;
}

static NSURLSession *prewarm_upload_session(void) {
    static NSURLSession *s;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        DmPrewarmRedirectDelegate *del = [DmPrewarmRedirectDelegate new];
        del.requiredOrigHost = @"script.google.com";
        del.allowedHost = @"script.googleusercontent.com";
        s = [NSURLSession sessionWithConfiguration:NSURLSessionConfiguration.ephemeralSessionConfiguration delegate:del delegateQueue:nil];
    });
    return s;
}

static NSURLSessionTask *g_prewarm_upload_task = nil;
static BOOL g_prewarm_upload_in_flight = NO;

static inline BOOL is_hex_lower(uint8_t b) { return (b >= '0' && b <= '9') || (b >= 'a' && b <= 'f'); }

static BOOL is_hex_run_bytes(const uint8_t *s, NSUInteger start, NSUInteger end) {
    if (end <= start || ((end - start) & 1) != 0 || (end - start) > 4096) return NO;
    for (NSUInteger i = start; i < end; i++) if (!is_hex_lower(s[i])) return NO;
    return YES;
}

static BOOL is_key16_bytes(const uint8_t *s, NSUInteger len, NSUInteger start) {
    if (start + 16 > len) return NO;
    for (NSUInteger i = start; i < start + 16; i++) if (!is_hex_lower(s[i])) return NO;
    return YES;
}

static BOOL is_lib_bytes(const uint8_t *s, NSUInteger start, NSUInteger end, BOOL allowSuffix) {
    NSUInteger len = end - start;
    if (len < 18 || !is_key16_bytes(s, end, start) || s[start + 16] != '_' || s[start + 17] != 'b') return NO;
    if (len == 18) return YES;
    if (!allowSuffix || len > 24) return NO;
    for (NSUInteger i = start + 18; i < end; i++) {
        uint8_t b = s[i];
        if (!((b >= '0' && b <= '9') || (b >= 'a' && b <= 'z'))) return NO;
    }
    return YES;
}

static int hex_nibble(uint8_t c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
}

static NSString *decode_prewarm_cstr(const uint8_t *bytes, int lo, int hi) {
    int end = hi;
    for (int i = lo; i < hi; i++) if (bytes[i] == 0) { end = i; break; }
    for (int i = end; i < hi; i++) if (bytes[i] != 0) return nil;
    return [[NSString alloc] initWithBytes:bytes + lo length:(NSUInteger)(end - lo) encoding:NSASCIIStringEncoding];
}

static BOOL decode_prewarm_header(NSString *hex, NSString **vsOut, NSString **fsOut, uint8_t *vsStageOut, uint8_t *fsStageOut) {
    NSData *utf8 = [hex dataUsingEncoding:NSASCIIStringEncoding];
    if (!utf8 || utf8.length < 100) return NO;
    const uint8_t *u = utf8.bytes;
    uint8_t bytes[50];
    for (int i = 0; i < 50; i++) {
        int hi = hex_nibble(u[i * 2]), lo = hex_nibble(u[i * 2 + 1]);
        if (hi < 0 || lo < 0) return NO;
        bytes[i] = (uint8_t)((hi << 4) | lo);
    }
    NSString *vs = decode_prewarm_cstr(bytes, 0, 24), *fs = decode_prewarm_cstr(bytes, 24, 48);
    if (!vs || !fs) return NO;
    *vsOut = vs; *fsOut = fs; *vsStageOut = bytes[48]; *fsStageOut = bytes[49];
    return YES;
}

static NSString *strip_lib_suffix(NSString *lib, NSString *suffix) {
    if (lib.length != 16 + suffix.length || ![lib hasSuffix:suffix]) return nil;
    return [lib substringToIndex:16];
}

static NSDictionary<NSString *, NSString *> *load_shader_map_data(NSData *data) {
    NSString *text = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    if (!text) return nil;
    NSMutableDictionary<NSString *, NSString *> *shaders = [NSMutableDictionary dictionary];
    for (NSString *line in [text componentsSeparatedByString:@"\n"]) {
        if (!line.length || [line hasPrefix:@"#"] || [line hasPrefix:@"package\t"]) continue;
        NSArray<NSString *> *cols = [line componentsSeparatedByString:@"\t"];
        if (cols.count >= 4) shaders[cols[3]] = cols[2];
    }
    return shaders.count ? shaders : nil;
}

static BOOL prewarm_row_valid(NSString *line) {
    static NSRegularExpression *re;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        re = [NSRegularExpression regularExpressionWithPattern:
              @"^(?:S\\t[0-9a-f]{16}_b\\t[0-7]|C\\t[0-9a-f]{16}_b|G\\t[0-9a-f]{16}\\t[0-9a-f]{16}|(?:R\\t|M\\t(?:-|[0-9a-f]{16}_b)\\t)(?:[0-9a-f]{864}|[0-9a-f]{880}|[0-9a-f]{1008}|[0-9a-f]{1024}))$"
              options:0 error:nil];
    });
    NSUInteger ulen = [line lengthOfBytesUsingEncoding:NSUTF8StringEncoding];
    return ulen <= 1045 && [re numberOfMatchesInString:line options:0 range:NSMakeRange(0, line.length)] == 1;
}

static BOOL prewarm_row_matches_map(NSString *line, NSDictionary<NSString *, NSString *> *shaders) {
    NSArray<NSString *> *fields = [line componentsSeparatedByString:@"\t"];
    NSString *kind = fields.firstObject;
    if ([kind isEqualToString:@"C"]) {
        if (fields.count != 2) return NO;
        NSString *key = strip_lib_suffix(fields[1], @"_b");
        return key && [shaders[key] isEqualToString:@"compute"];
    }
    if ([kind isEqualToString:@"G"]) {
        return fields.count == 3 && [shaders[fields[1]] isEqualToString:@"vertex"] && [shaders[fields[2]] isEqualToString:@"geometry"];
    }
    if ([kind isEqualToString:@"R"]) {
        if (fields.count != 2) return NO;
        NSString *vs = nil, *fs = nil; uint8_t vsStage = 0, fsStage = 0;
        if (!decode_prewarm_header(fields[1], &vs, &fs, &vsStage, &fsStage)) return NO;
        NSString *vkey = strip_lib_suffix(vs, @"_bgv");
        if (vkey) {
            if (![shaders[vkey] isEqualToString:@"geometry"] || vsStage != 0) return NO;
        } else if ((vkey = strip_lib_suffix(vs, @"_b"))) {
            if (![shaders[vkey] isEqualToString:@"vertex"] || vsStage != 0) return NO;
        } else {
            return NO;
        }
        if (fs.length) {
            NSString *fkey = strip_lib_suffix(fs, @"_b");
            if (!fkey || ![shaders[fkey] isEqualToString:@"pixel"] || fsStage != 1) return NO;
        }
        return YES;
    }
    if ([kind isEqualToString:@"M"]) {
        if (fields.count != 3) return NO;
        if (![fields[1] isEqualToString:@"-"]) {
            NSString *tkey = strip_lib_suffix(fields[1], @"_b");
            if (!tkey || ![shaders[tkey] isEqualToString:@"task"]) return NO;
        }
        NSString *vs = nil, *fs = nil; uint8_t vsStage = 0, fsStage = 0;
        if (!decode_prewarm_header(fields[2], &vs, &fs, &vsStage, &fsStage)) return NO;
        NSString *mkey = strip_lib_suffix(vs, @"_b");
        if (!mkey || ![shaders[mkey] isEqualToString:@"mesh"] || (vsStage != 4 && vsStage != 7)) return NO;
        if (fs.length) {
            NSString *fkey = strip_lib_suffix(fs, @"_b");
            if (!fkey || ![shaders[fkey] isEqualToString:@"pixel"] || fsStage != 1) return NO;
        }
        return YES;
    }
    return NO;
}

static NSString *sha256_hex(NSData *data) {
    uint8_t digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(data.bytes, (CC_LONG)data.length, digest);
    NSMutableString *hex = [NSMutableString stringWithCapacity:CC_SHA256_DIGEST_LENGTH * 2];
    for (int i = 0; i < CC_SHA256_DIGEST_LENGTH; i++) [hex appendFormat:@"%02x", digest[i]];
    return hex;
}

static NSDictionary<NSString *, NSString *> *prewarm_load_receipt(NSUserDefaults *defaults) {
    NSData *raw = [defaults dataForKey:kPrewarmUploadReceipt];
    if (!raw) return nil;
    id obj = [NSJSONSerialization JSONObjectWithData:raw options:0 error:nil];
    if (![obj isKindOfClass:NSDictionary.class]) return nil;
    NSDictionary *d = (NSDictionary *)obj;
    for (NSString *k in @[@"destination", @"captureSHA", @"shaderMapSHA", @"filterVersion", @"payloadSHA"]) {
        if (![d[k] isKindOfClass:NSString.class]) return nil;
    }
    return d;
}

static void prewarm_save_receipt(NSDictionary<NSString *, NSString *> *value, NSUserDefaults *defaults) {
    NSData *encoded = [NSJSONSerialization dataWithJSONObject:value options:0 error:nil];
    if (encoded) [defaults setObject:encoded forKey:kPrewarmUploadReceipt];
}

static NSData *prewarm_read_capture_file(NSURL *file) {
    NSDictionary<NSURLResourceKey, id> *vals = [file resourceValuesForKeys:@[NSURLIsRegularFileKey, NSURLIsSymbolicLinkKey, NSURLFileSizeKey] error:nil];
    if (![vals[NSURLIsRegularFileKey] boolValue] || [vals[NSURLIsSymbolicLinkKey] boolValue]) return nil;
    NSNumber *sz = vals[NSURLFileSizeKey];
    if (!sz || sz.unsignedIntegerValue < 1 || sz.unsignedIntegerValue > kPrewarmUploadMaxBytes) return nil;
    NSData *raw = [NSData dataWithContentsOfURL:file];
    if (!raw || raw.length < 1 || raw.length > kPrewarmUploadMaxBytes) return nil;
    return raw;
}

static NSData *prewarm_upload_snapshot_data(NSData *rawCapture, NSData *shaderMapData) {
    if (!rawCapture || rawCapture.length < 1 || rawCapture.length > kPrewarmUploadMaxBytes) return nil;
    const uint8_t *bytes = rawCapture.bytes;
    NSInteger end = -1;
    for (NSInteger i = (NSInteger)rawCapture.length - 1; i >= 0; i--) if (bytes[i] == '\n') { end = i; break; }
    if (end <= 0) return nil;
    NSString *text = [[NSString alloc] initWithBytes:bytes length:(NSUInteger)end encoding:NSASCIIStringEncoding];
    if (!text) return nil;
    NSArray<NSString *> *lines = [text componentsSeparatedByString:@"\n"];
    for (NSString *ln in lines) if (!prewarm_row_valid(ln)) return nil;
    if (!shaderMapData) return [rawCapture subdataWithRange:NSMakeRange(0, (NSUInteger)end + 1)];
    NSDictionary<NSString *, NSString *> *shaders = load_shader_map_data(shaderMapData);
    if (!shaders) return nil;
    NSMutableArray<NSString *> *filtered = [NSMutableArray array];
    for (NSString *ln in lines) if (prewarm_row_matches_map(ln, shaders)) [filtered addObject:ln];
    if (!filtered.count) return nil;
    NSString *outStr = [NSString stringWithFormat:@"%@\n%@\n", kPrewarmFilteredHeader, [filtered componentsJoinedByString:@"\n"]];
    NSData *out = [outStr dataUsingEncoding:NSUTF8StringEncoding];
    if (!out || out.length > kPrewarmUploadMaxBytes) return nil;
    return out;
}

static NSURL *prewarm_manifest_source_url(void);
static NSURLSession *prewarm_manifest_session(void);
static NSInteger prewarm_manifest_scan_validated(NSData *gzData, void (^onRow)(const uint8_t *bytes, NSUInteger len));

typedef NS_ENUM(NSInteger, DmPrewarmDiffResult) {
    DmPrewarmDiffAdded = 0,
    DmPrewarmDiffUpToDate = 1,
    DmPrewarmDiffInvalidManifest = 2,
};

static NSData *prewarm_canonical_row_digest(const uint8_t *bytes, NSUInteger len) {
    NSUInteger end = len;
    // R/M hex keys zero-extend older shorter pso_skey structs (864/880/1008 -> 1024 hex chars).
    if (end > 2 && (bytes[0] == 'R' || bytes[0] == 'M')) {
        while (end > 2 && bytes[end - 1] == '0') end--;
    }
    uint8_t digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(bytes, (CC_LONG)end, digest);
    return [NSData dataWithBytes:digest length:CC_SHA256_DIGEST_LENGTH];
}

static DmPrewarmDiffResult prewarm_subtract_manifest(NSData *filteredData, NSData *manifestGz, NSData **addedOut) {
    NSString *text = [[NSString alloc] initWithData:filteredData encoding:NSASCIIStringEncoding];
    NSString *prefix = [kPrewarmFilteredHeader stringByAppendingString:@"\n"];
    if (!text || ![text hasPrefix:prefix] || ![text hasSuffix:@"\n"]) return DmPrewarmDiffUpToDate;
    NSString *body = [text substringWithRange:NSMakeRange(prefix.length, text.length - prefix.length - 1)];
    NSArray<NSString *> *rawLines = [body componentsSeparatedByString:@"\n"];
    NSMutableArray<NSString *> *candLines = [NSMutableArray arrayWithCapacity:rawLines.count];
    NSMutableArray<NSData *> *candDigests = [NSMutableArray arrayWithCapacity:rawLines.count];
    NSMutableSet<NSData *> *remaining = [NSMutableSet setWithCapacity:rawLines.count];
    for (NSString *ln in rawLines) {
        if (!ln.length) continue;
        const char *utf8 = ln.UTF8String;
        if (!utf8) continue;
        NSData *dig = prewarm_canonical_row_digest((const uint8_t *)utf8, strlen(utf8));
        if (![remaining containsObject:dig]) {
            [remaining addObject:dig];
            [candLines addObject:ln];
            [candDigests addObject:dig];
        }
    }
    if (!candLines.count) return DmPrewarmDiffUpToDate;
    if (manifestGz) {
        NSInteger scanned = prewarm_manifest_scan_validated(manifestGz, ^(const uint8_t *row, NSUInteger rlen) {
            if (rlen == 0) return;
            uint8_t b0 = row[0];
            if (b0 == 'R' || b0 == 'C' || b0 == 'M' || b0 == 'G') {
                [remaining removeObject:prewarm_canonical_row_digest(row, rlen)];
            }
        });
        if (scanned < 0) return DmPrewarmDiffInvalidManifest;
    }
    NSMutableArray<NSString *> *added = [NSMutableArray array];
    for (NSUInteger i = 0; i < candLines.count; i++) {
        if ([remaining containsObject:candDigests[i]]) [added addObject:candLines[i]];
    }
    if (!added.count) return DmPrewarmDiffUpToDate;
    NSString *outStr = [NSString stringWithFormat:@"%@\n%@\n", kPrewarmFilteredHeader, [added componentsJoinedByString:@"\n"]];
    if (addedOut) *addedOut = [outStr dataUsingEncoding:NSUTF8StringEncoding];
    return DmPrewarmDiffAdded;
}

static void prewarm_upload_send(NSURL *file, NSURL *destination, NSURL *shaderMap, NSURL *manifestURL) {
    if (g_prewarm_upload_in_flight || g_prewarm_upload_task || !prewarm_upload_enabled() || !manifestURL) return;
    NSData *rawCapture = prewarm_read_capture_file(file);
    NSData *rawMap = [NSData dataWithContentsOfURL:shaderMap];
    if (!rawCapture || !rawMap) return;
    NSString *destKey = destination.absoluteString;
    NSString *captureSHA = sha256_hex(rawCapture);
    NSString *shaderMapSHA = sha256_hex(rawMap);
    NSUserDefaults *defaults = NSUserDefaults.standardUserDefaults;
    NSDictionary<NSString *, NSString *> *stored = prewarm_load_receipt(defaults);
    if (stored &&
        [stored[@"destination"] isEqualToString:destKey] &&
        [stored[@"captureSHA"] isEqualToString:captureSHA] &&
        [stored[@"shaderMapSHA"] isEqualToString:shaderMapSHA] &&
        [stored[@"filterVersion"] isEqualToString:kPrewarmFilteredHeader]) {
        return;
    }
    NSData *filtered = prewarm_upload_snapshot_data(rawCapture, rawMap);
    if (!filtered || !filtered.length || filtered.length > kPrewarmUploadMaxBytes) return;
    if (!prewarm_upload_enabled()) return;

    NSMutableURLRequest *manifestReq = [NSMutableURLRequest requestWithURL:manifestURL cachePolicy:NSURLRequestReloadIgnoringLocalCacheData timeoutInterval:30];
    manifestReq.HTTPMethod = @"GET";
    g_prewarm_upload_in_flight = YES;
    NSURLSessionDataTask *mTask = [prewarm_manifest_session() dataTaskWithRequest:manifestReq completionHandler:^(NSData *mBody, NSURLResponse *mResp, NSError *mErr) {
        dispatch_async(prewarm_upload_queue(), ^{
            g_prewarm_upload_task = nil;
            NSHTTPURLResponse *mHttp = [mResp isKindOfClass:NSHTTPURLResponse.class] ? (NSHTTPURLResponse *)mResp : nil;
            if (mErr || !mHttp || !prewarm_upload_enabled()) {
                g_prewarm_upload_in_flight = NO;
                return;
            }
            NSData *manifestGz = nil;
            if (mHttp.statusCode == 200) {
                if (!mBody) { g_prewarm_upload_in_flight = NO; return; }
                manifestGz = mBody;
            } else if (mHttp.statusCode == 404) {
                manifestGz = nil;
            } else {
                g_prewarm_upload_in_flight = NO;
                return;
            }
            NSData *data = nil;
            DmPrewarmDiffResult diff = prewarm_subtract_manifest(filtered, manifestGz, &data);
            if (diff == DmPrewarmDiffInvalidManifest) {
                g_prewarm_upload_in_flight = NO;
                return;
            }
            if (diff == DmPrewarmDiffUpToDate) {
                prewarm_save_receipt(@{
                    @"destination": destKey,
                    @"captureSHA": captureSHA,
                    @"shaderMapSHA": shaderMapSHA,
                    @"filterVersion": kPrewarmFilteredHeader,
                    @"payloadSHA": @"",
                }, defaults);
                g_prewarm_upload_in_flight = NO;
                return;
            }
            if (!data || !data.length || data.length > kPrewarmUploadMaxBytes) {
                g_prewarm_upload_in_flight = NO;
                return;
            }
            NSString *digest = sha256_hex(data);
            NSDictionary<NSString *, NSString *> *nextReceipt = @{
                @"destination": destKey,
                @"captureSHA": captureSHA,
                @"shaderMapSHA": shaderMapSHA,
                @"filterVersion": kPrewarmFilteredHeader,
                @"payloadSHA": digest,
            };
            if (stored && [stored[@"destination"] isEqualToString:destKey] && [stored[@"payloadSHA"] isEqualToString:digest]) {
                prewarm_save_receipt(nextReceipt, defaults);
                g_prewarm_upload_in_flight = NO;
                return;
            }
            if (!prewarm_upload_enabled()) {
                g_prewarm_upload_in_flight = NO;
                return;
            }
            NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:destination cachePolicy:NSURLRequestUseProtocolCachePolicy timeoutInterval:60];
            req.HTTPMethod = @"POST";
            [req setValue:@"text/tab-separated-values" forHTTPHeaderField:@"Content-Type"];
            NSURLSessionUploadTask *next = [prewarm_upload_session() uploadTaskWithRequest:req fromData:data completionHandler:^(NSData *body, NSURLResponse *resp, NSError *err) {
                dispatch_async(prewarm_upload_queue(), ^{
                    g_prewarm_upload_in_flight = NO;
                    g_prewarm_upload_task = nil;
                    NSHTTPURLResponse *http = [resp isKindOfClass:NSHTTPURLResponse.class] ? (NSHTTPURLResponse *)resp : nil;
                    if (!err && http.statusCode == 200 && body) {
                        id obj = [NSJSONSerialization JSONObjectWithData:body options:0 error:nil];
                        if ([obj isKindOfClass:NSDictionary.class] && [obj[@"sha256"] isEqualToString:digest]) {
                            prewarm_save_receipt(nextReceipt, defaults);
                        }
                    }
                });
            }];
            g_prewarm_upload_task = next;
            [next resume];
        });
    }];
    g_prewarm_upload_task = mTask;
    [mTask resume];
}

void dm_prewarm_upload_schedule(void) {
    if (!prewarm_upload_enabled()) return;
    NSURL *dest = prewarm_upload_destination();
    NSURL *manifestURL = prewarm_manifest_source_url();
    NSURL *shaderMap = prewarm_upload_shader_map();
    const char *save = getenv("DM_SAVE");
    if (!dest || !manifestURL || !shaderMap || !save || !*save) return;
    NSURL *file = [[NSURL fileURLWithPath:@(save)].URLByDeletingLastPathComponent URLByAppendingPathComponent:@"pso_user.tsv"];
    const char *ovr = getenv("DM_PSO_USER");
    if (ovr && *ovr) {
        NSURL *ovrURL = [NSURL fileURLWithPath:@(ovr)].URLByStandardizingPath;
        if (![ovrURL isEqual:file.URLByStandardizingPath]) return;
    }
    dispatch_async(prewarm_upload_queue(), ^{ prewarm_upload_send(file, dest, shaderMap, manifestURL); });
}

static void prewarm_upload_set_enabled(BOOL val) {
    [NSUserDefaults.standardUserDefaults setBool:val forKey:kPrewarmUploadSetting];
    if (val) dm_prewarm_upload_schedule();
    else dispatch_async(prewarm_upload_queue(), ^{ [g_prewarm_upload_task cancel]; });
}

static NSURL *prewarm_manifest_source_url(void) {
    NSString *title = prewarm_title_id();
    if (!title) return nil;
    return [NSURL URLWithString:[NSString stringWithFormat:@"https://raw.githubusercontent.com/seedds/nxnative/main/dm/games/%@/pso_manifest.tsv.gz", title]];
}

static NSURL *prewarm_manifest_dest(void) {
    const char *save = getenv("DM_SAVE");
    if (!save || !*save) return nil;
    return [[NSURL fileURLWithPath:@(save)].URLByDeletingLastPathComponent URLByAppendingPathComponent:@"pso_manifest.tsv.gz"];
}

static BOOL prewarm_manifest_available(void) {
    if (!prewarm_manifest_source_url() || !prewarm_manifest_dest()) return NO;
    NSURL *res = NSBundle.mainBundle.resourceURL;
    if (!res) return NO;
    NSFileManager *fm = NSFileManager.defaultManager;
    if ([fm fileExistsAtPath:[res URLByAppendingPathComponent:@"dm/programs.txt"].path] ||
        [fm fileExistsAtPath:[res URLByAppendingPathComponent:@"dm/programs.tsv"].path]) return NO;
    if ([fm fileExistsAtPath:[res URLByAppendingPathComponent:@"dm/c1_full.tsv"].path]) return YES;
    NSArray<NSString *> *msl = [fm contentsOfDirectoryAtPath:[res URLByAppendingPathComponent:@"msl"].path error:nil];
    for (NSString *entry in msl) if ([entry hasPrefix:@"b-"]) return YES;
    return NO;
}

static NSString *format_int(NSInteger count) {
    static NSNumberFormatter *nf;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        nf = [NSNumberFormatter new];
        nf.numberStyle = NSNumberFormatterDecimalStyle;
    });
    return [nf stringFromNumber:@(count)] ?: [NSString stringWithFormat:@"%ld", (long)count];
}

static NSString *prewarm_manifest_installed_summary(void) {
    NSURL *dest = prewarm_manifest_dest();
    if (!dest || ![NSFileManager.defaultManager fileExistsAtPath:dest.path]) return nil;
    NSInteger count = [NSUserDefaults.standardUserDefaults integerForKey:kPrewarmManifestRowsKey];
    if (count > 0) return [NSString stringWithFormat:@"Downloaded list active (%@ pipelines).", format_int(count)];
    return @"Downloaded prewarm list active.";
}

static BOOL prewarm_manifest_validate_line(const uint8_t *s, NSUInteger start, NSUInteger end, NSInteger *pipelines) {
    NSUInteger len = end - start;
    if (len == 0) return YES;
    uint8_t b0 = s[start];
    if (b0 == '#') {
        return [[NSString alloc] initWithBytes:s + start length:len encoding:NSUTF8StringEncoding] != nil;
    }
    if (len < 3 || s[start + 1] != '\t') return NO;
    switch (b0) {
    case 'R':
        if (!is_hex_run_bytes(s, start + 2, end)) return NO;
        (*pipelines)++;
        return YES;
    case 'C':
        if (!is_lib_bytes(s, start + 2, end, NO)) return NO;
        (*pipelines)++;
        return YES;
    case 'M': {
        NSUInteger tab = start + 2;
        while (tab < end && s[tab] != '\t') tab++;
        if (tab >= end) return NO;
        BOOL validTask = (tab == start + 3 && s[start + 2] == '-') || is_lib_bytes(s, start + 2, tab, NO);
        if (!validTask || !is_hex_run_bytes(s, tab + 1, end)) return NO;
        (*pipelines)++;
        return YES;
    }
    case 'S':
        return len >= 5 && s[end - 2] == '\t' && s[end - 1] >= '0' && s[end - 1] <= '7' &&
               is_lib_bytes(s, start + 2, end - 2, YES);
    case 'G':
        return len == 35 && s[start + 18] == '\t' && is_key16_bytes(s, end, start + 2) && is_key16_bytes(s, end, start + 19);
    default:
        return NO;
    }
}

static NSInteger prewarm_manifest_scan_validated(NSData *gzData, void (^onRow)(const uint8_t *bytes, NSUInteger len)) {
    if (!gzData || gzData.length < 2 || gzData.length > kPrewarmManifestMaxCompressed || gzData.length > UINT32_MAX) return -1;
    const uint8_t *raw = gzData.bytes;
    if (raw[0] != 0x1f || raw[1] != 0x8b) return -1;
    z_stream zs;
    memset(&zs, 0, sizeof(zs));
    if (inflateInit2_(&zs, 15 + 32, ZLIB_VERSION, (int)sizeof(z_stream)) != Z_OK) return -1;
    zs.next_in = (Bytef *)raw;
    zs.avail_in = (uInt)gzData.length;
    uint8_t chunk[65536];
    NSMutableData *lineBuf = [NSMutableData dataWithCapacity:1200];
    NSUInteger totalInflated = 0;
    NSInteger pipelines = 0;
    BOOL ok = NO;
    for (;;) {
        zs.next_out = chunk;
        zs.avail_out = sizeof(chunk);
        int rc = inflate(&zs, Z_NO_FLUSH);
        NSUInteger have = sizeof(chunk) - zs.avail_out;
        if (have > 0) {
            if (totalInflated + have > kPrewarmManifestMaxInflated) break;
            totalInflated += have;
            NSUInteger pos = 0;
            BOOL chunkOk = YES;
            while (pos < have) {
                NSUInteger nl = pos;
                while (nl < have && chunk[nl] != '\n') nl++;
                if (nl < have) {
                    if (lineBuf.length == 0) {
                        if (!prewarm_manifest_validate_line(chunk, pos, nl, &pipelines)) { chunkOk = NO; break; }
                        if (onRow && nl > pos && chunk[pos] != '#') onRow(chunk + pos, nl - pos);
                    } else {
                        [lineBuf appendBytes:chunk + pos length:nl - pos];
                        const uint8_t *lb = lineBuf.bytes;
                        NSUInteger llen = lineBuf.length;
                        BOOL valid = prewarm_manifest_validate_line(lb, 0, llen, &pipelines);
                        if (valid && onRow && llen > 0 && lb[0] != '#') onRow(lb, llen);
                        lineBuf.length = 0;
                        if (!valid) { chunkOk = NO; break; }
                    }
                    pos = nl + 1;
                } else {
                    [lineBuf appendBytes:chunk + pos length:have - pos];
                    pos = have;
                }
            }
            if (!chunkOk) break;
        }
        if (rc == Z_STREAM_END) {
            if (zs.avail_in == 0) {
                if (lineBuf.length > 0) {
                    const uint8_t *lb = lineBuf.bytes;
                    NSUInteger llen = lineBuf.length;
                    if (!prewarm_manifest_validate_line(lb, 0, llen, &pipelines)) break;
                    if (onRow && llen > 0 && lb[0] != '#') onRow(lb, llen);
                }
                ok = YES;
                break;
            }
            if (zs.avail_in < 2 || zs.next_in[0] != 0x1f || zs.next_in[1] != 0x8b || inflateReset(&zs) != Z_OK) break;
            continue;
        }
        if (rc != Z_OK) break;
    }
    inflateEnd(&zs);
    return ok ? pipelines : -1;
}

static NSInteger prewarm_manifest_validate(NSData *gzData) {
    return prewarm_manifest_scan_validated(gzData, nil);
}

static NSURLSession *prewarm_manifest_session(void) {
    static NSURLSession *s;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        DmPrewarmRedirectDelegate *del = [DmPrewarmRedirectDelegate new];
        del.allowedHost = @"raw.githubusercontent.com";
        s = [NSURLSession sessionWithConfiguration:NSURLSessionConfiguration.ephemeralSessionConfiguration delegate:del delegateQueue:nil];
    });
    return s;
}

static void prewarm_manifest_update(void (^completion)(NSString *status)) {
    NSURL *url = prewarm_manifest_source_url(), *dest = prewarm_manifest_dest();
    if (!url || !dest) {
        dispatch_async(dispatch_get_main_queue(), ^{ completion(@"Update failed: Prewarm list location is unavailable."); });
        return;
    }
    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:url cachePolicy:NSURLRequestReloadIgnoringLocalCacheData timeoutInterval:30];
    req.HTTPMethod = @"GET";
    NSUserDefaults *ud = NSUserDefaults.standardUserDefaults;
    NSString *etag = [ud stringForKey:kPrewarmManifestETagKey];
    if ([NSFileManager.defaultManager fileExistsAtPath:dest.path] && etag.length) [req setValue:etag forHTTPHeaderField:@"If-None-Match"];
    [[prewarm_manifest_session() dataTaskWithRequest:req completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
        NSString *status;
        if (err) {
            status = [NSString stringWithFormat:@"Update failed: %@", err.localizedDescription];
        } else if ([resp isKindOfClass:NSHTTPURLResponse.class]) {
            NSHTTPURLResponse *http = (NSHTTPURLResponse *)resp;
            if (http.statusCode == 304) {
                NSInteger n = [ud integerForKey:kPrewarmManifestRowsKey];
                status = n > 0 ? [NSString stringWithFormat:@"Already up to date (%@ pipelines).", format_int(n)] : @"Already up to date.";
            } else if (http.statusCode == 404) {
                status = @"No online prewarm list for this game yet.";
            } else if (http.statusCode == 200) {
                NSInteger count = data ? prewarm_manifest_validate(data) : -1;
                if (count >= 0) {
                    NSError *werr = nil;
                    [NSFileManager.defaultManager createDirectoryAtURL:dest.URLByDeletingLastPathComponent withIntermediateDirectories:YES attributes:nil error:&werr];
                    if (!werr && [data writeToURL:dest options:NSDataWritingAtomic error:&werr]) {
                        NSString *newTag = [http valueForHTTPHeaderField:@"ETag"];
                        if (newTag.length) [ud setObject:newTag forKey:kPrewarmManifestETagKey];
                        else [ud removeObjectForKey:kPrewarmManifestETagKey];
                        [ud setInteger:count forKey:kPrewarmManifestRowsKey];
                        status = [NSString stringWithFormat:@"Updated (%@ pipelines). New pipelines prepare on next launch.", format_int(count)];
                    } else {
                        status = [NSString stringWithFormat:@"Update failed: Could not save prewarm list: %@", werr.localizedDescription ?: @"write error"];
                    }
                } else {
                    status = @"Update failed: Downloaded file is not a valid prewarm list.";
                }
            } else {
                status = [NSString stringWithFormat:@"Update failed: Server returned HTTP %ld.", (long)http.statusCode];
            }
        } else {
            status = @"Update failed: Unexpected server response.";
        }
        dispatch_async(dispatch_get_main_queue(), ^{ completion(status); });
    }] resume];
}

// ---- Local Horizon account users (mirrors LauncherUsers.swift / account_users.h) ----
static NSString *const kAccountUserPrefKey = @"account.user";
static const int kAccountMaxUsers = 8;

static NSString *account_fixed_env(void) {
    const char *raw = getenv("DM_USER");
    return (raw && *raw) ? @(raw) : nil;
}

static NSString *account_nickname(int slot) {
    char buf[64] = "";
    dm_account_nickname(slot, buf, sizeof buf);
    return @(buf);
}

static NSString *account_custom_nickname(int slot) {
    char buf[64] = "";
    dm_account_custom_nickname(slot, buf, sizeof buf);
    return @(buf);
}

static int account_effective_slot(void) {
    unsigned mask = dm_account_users_reload();
    if (!mask) return 0;
    const char *env = getenv("DM_USER");
    if (env) {
        int slot = dm_account_parse_user_env(env);
        return (slot >= 0 && slot < kAccountMaxUsers && (mask & (1u << slot))) ? slot : 0;
    }
    NSString *saved = [NSUserDefaults.standardUserDefaults stringForKey:kAccountUserPrefKey];
    if (saved.length) {
        int slot = dm_account_parse_user_env(saved.UTF8String);
        return (slot >= 0 && slot < kAccountMaxUsers && (mask & (1u << slot))) ? slot : 0;
    }
    return 0;
}

static void account_select_slot(int slot) {
    if (slot <= 0) [NSUserDefaults.standardUserDefaults removeObjectForKey:kAccountUserPrefKey];
    else [NSUserDefaults.standardUserDefaults setObject:[NSString stringWithFormat:@"%d", slot + 1] forKey:kAccountUserPrefKey];
}

static int account_apply_to_env(void) {
    int slot = account_effective_slot();
    if (!getenv("DM_USER") && slot > 0) {
        NSString *val = [NSString stringWithFormat:@"%d", slot + 1];
        setenv("DM_USER", val.UTF8String, 0);
        fprintf(stderr, "launcher: user %d (%s)\n", slot + 1, account_nickname(slot).UTF8String);
    }
    return slot;
}

static NSString *account_save_dir(int slot) {
    const char *save = getenv("DM_SAVE");
    if (!save || !*save) return nil;
    char buf[1024] = "";
    if (dm_account_save_dir(buf, sizeof buf, save, slot) != 0) return nil;
    return @(buf);
}

// ---- LauncherModel ----
static NSArray<NSString *> *pad_pref_keys(void) {
    return @[@"DmMenuPosition", @"DmPadSwapFace", @"DmPadShow", @"DmPadScale", @"DmPadOpacity"];
}

@interface DmLauncherModel : NSObject
@property (strong) NSArray<DmSetting *> *settings;
@property (strong) NSArray<NSString *> *sections;
@property (strong) NSSet<NSString *> *fixed;
@property (strong) NSSet<NSString *> *fromLaunch;
@property BOOL ignoreSaved;
@property BOOL padPrefsChanged;
@property BOOL clearPadPrefsOnApply;
@property (strong) NSMutableDictionary<NSString *, NSString *> *values;
@end

static DmLauncherModel *g_menu_model = nil;

static void lan_play_enable(void) {
    dm_lan_apply_saved_peers();
    dm_lan_discovery_start();
}

static void lan_play_follow(DmLauncherModel *m) {
    BOOL on = [m.values[@"DM_NETWORK"] isEqualToString:@"lan"];
    if (on) {
        if (![m.fixed containsObject:@"DM_NETWORK"]) setenv("DM_NETWORK", "lan", 1);
        lan_play_enable();
    } else {
        if (![m.fixed containsObject:@"DM_NETWORK"]) setenv("DM_NETWORK", "off", 1);
        dm_lan_discovery_stop();
    }
}

static void lan_play_finish(void) {
    const char *v = getenv("DM_NETWORK");
    if (v && !strcmp(v, "lan")) lan_play_enable();
}

@implementation DmLauncherModel
- (instancetype)initWith:(NSArray<DmSetting *> *)settings {
    if (!(self = [super init])) return nil;
    _settings = settings;
    _values = [NSMutableDictionary dictionary];
    NSMutableArray *secs = [NSMutableArray array];
    for (DmSetting *s in settings) if (![secs containsObject:s.sectionTitle]) [secs addObject:s.sectionTitle];
    _sections = secs;
    NSDictionary<NSString *, NSString *> *env = NSProcessInfo.processInfo.environment;
    NSMutableSet *fl = [NSMutableSet set];
    for (NSString *k in [(env[@"DM_ENV_LAUNCH_KEYS"] ?: @"") componentsSeparatedByString:@" "]) if (k.length) [fl addObject:k];
    NSMutableSet *fx = [fl mutableCopy];
    for (NSString *k in [(env[@"DM_ENV_FILE_KEYS"] ?: @"") componentsSeparatedByString:@" "]) if (k.length) [fx addObject:k];
    _fromLaunch = fl;
    _fixed = fx;
    _ignoreSaved = [env[@"DM_SAVED_CHOICES"] isEqualToString:@"0"];
    if (_ignoreSaved) fprintf(stderr, "launcher: saved choices ignored (DM_SAVED_CHOICES=0)\n");
    NSUserDefaults *ud = NSUserDefaults.standardUserDefaults;
    BOOL hasMenuBtn = NO;
    for (DmSetting *s in settings) if ([s.env isEqualToString:@"DM_MENU_BUTTON"]) { hasMenuBtn = YES; break; }
    if (!_ignoreSaved && hasMenuBtn) {
        for (NSString *pk in pad_pref_keys()) {
            if ([ud objectForKey:pk] != nil) { _padPrefsChanged = YES; break; }
        }
    }
    for (DmSetting *s in settings) {
        NSString *envv = env[s.env];
        if ([fx containsObject:s.env] && envv) { _values[s.env] = envv; continue; }
        if (!_ignoreSaved) {
            id raw = [ud objectForKey:[@"launcher." stringByAppendingString:s.env]];
            NSString *saved = [raw isKindOfClass:NSString.class] ? (NSString *)raw : nil;
            _values[s.env] = (saved && [s accepts:saved]) ? saved : s.def;
        } else {
            _values[s.env] = s.def;
        }
    }
    return self;
}
- (BOOL)visible:(DmSetting *)s {
    if (!s.needs.length) return YES;
    NSRange eq = [s.needs rangeOfString:@"="];
    if (eq.location == NSNotFound) return YES;
    NSString *key = [s.needs substringToIndex:eq.location];
    NSString *want = [s.needs substringFromIndex:eq.location + 1];
    NSString *cur = self.values[key];
    return cur ? [cur isEqualToString:want] : YES;
}
- (NSArray<DmSetting *> *)inSection:(NSString *)sec {
    return [self.settings filteredArrayUsingPredicate:[NSPredicate predicateWithBlock:^BOOL(DmSetting *s, NSDictionary *b) {
        return [s.sectionTitle isEqualToString:sec] && [self visible:s];
    }]];
}
- (NSString *)value:(DmSetting *)s { return self.values[s.env] ?: s.def; }
- (BOOL)locked:(DmSetting *)s { return s.disabled || [self.fixed containsObject:s.env]; }
- (NSString *)note:(DmSetting *)s {
    if (s.disabled || ![self.fixed containsObject:s.env]) return s.note;
    NSString *src = [self.fromLaunch containsObject:s.env] ? @"Set by the launch environment" : @"Set by an env file";
    return [NSString stringWithFormat:@"%@%@", s.note.length ? [s.note stringByAppendingString:@" · "] : @"", src];
}
- (double)rangeValue:(DmSetting *)s {
    NSString *v = [self value:s]; NSScanner *sc = [NSScanner scannerWithString:v]; double d;
    return ([sc scanDouble:&d] && sc.isAtEnd) ? d : (s.hasMax ? s.max : 1);
}
- (NSString *)rangeLabel:(DmSetting *)s value:(double)v {
    if (!isfinite(v)) return [NSString stringWithFormat:@"%g", v];
    long pct = lround(v * 100.0);
    NSString *p = [NSString stringWithFormat:@"%ld %%", pct];
    BOOL handheld = [(self.values[@"DM_OPMODE"] ?: @"1") isEqualToString:@"0"];
    NSArray<NSNumber *> *sz = handheld ? s.baseHandheld : s.baseDocked;
    if (sz.count == 2) {
        long w = lround(sz[0].doubleValue * v), h = lround(sz[1].doubleValue * v);
        return [NSString stringWithFormat:@"%@ (%ld × %ld)", p, w, h];
    }
    return p;
}
- (NSString *)percentage:(DmSetting *)s { return [self rangeLabel:s value:[self rangeValue:s]]; }
- (NSString *)choiceLabel:(DmSetting *)s {
    NSString *cur = [self value:s];
    for (NSArray *o in [s offeredOptionsForCurrent:cur]) if ([o[0] isEqualToString:cur]) return o[1];
    return cur;
}
- (BOOL)changed {
    if (self.padPrefsChanged) return YES;
    for (DmSetting *s in self.settings) if (!s.disabled && ![self.fixed containsObject:s.env] && ![s isDefault:[self value:s]]) return YES;
    return NO;
}
- (void)choose:(DmSetting *)s value:(NSString *)v {
    if ([self locked:s]) return;
    self.values[s.env] = v;
    if (!self.ignoreSaved) {
        NSString *key = [@"launcher." stringByAppendingString:s.env];
        if ([s isDefault:v]) [NSUserDefaults.standardUserDefaults removeObjectForKey:key];
        else [NSUserDefaults.standardUserDefaults setObject:v forKey:key];
    }
    setenv(s.env.UTF8String, v.UTF8String, 1);
}
- (void)reset {
    NSUserDefaults *ud = NSUserDefaults.standardUserDefaults;
    for (DmSetting *s in self.settings) {
        if (!self.ignoreSaved) [ud removeObjectForKey:[@"launcher." stringByAppendingString:s.env]];
        if (![self.fixed containsObject:s.env]) self.values[s.env] = s.def;
    }
    if (self.padPrefsChanged) { self.padPrefsChanged = NO; self.clearPadPrefsOnApply = YES; }
    if (self.values[@"DM_ROTATION"]) dm_rotation_set(self.values[@"DM_ROTATION"].UTF8String);
    lan_play_follow(self);
    fprintf(stderr, "launcher: settings reset to the game's defaults\n");
}
- (void)apply {
    NSUserDefaults *ud = NSUserDefaults.standardUserDefaults;
    if (!self.ignoreSaved && self.clearPadPrefsOnApply) {
        for (NSString *pk in pad_pref_keys()) [ud removeObjectForKey:pk];
        self.clearPadPrefsOnApply = NO;
    }
    for (DmSetting *s in self.settings) {
        NSString *v = [self value:s], *key = [@"launcher." stringByAppendingString:s.env];
        if (s.disabled) continue;
        if ([self.fixed containsObject:s.env]) {
            fprintf(stderr, "launcher: %s kept at %s (%s)\n", s.env.UTF8String, v.UTF8String,
                    [self.fromLaunch containsObject:s.env] ? "launch environment" : "env file");
            continue;
        }
        BOOL def = [s isDefault:v];
        if (!self.ignoreSaved) {
            if (def) [ud removeObjectForKey:key]; else [ud setObject:v forKey:key];
        }
        setenv(s.env.UTF8String, v.UTF8String, 1);
        fprintf(stderr, "launcher: %s=%s%s\n", s.env.UTF8String, v.UTF8String, def ? "" : " (changed)");
    }
}
- (void)applySaved {
    for (DmSetting *s in self.settings) {
        if (s.disabled || [self.fixed containsObject:s.env]) continue;
        NSString *v = [self value:s];
        setenv(s.env.UTF8String, v.UTF8String, 1);
    }
    if (self.values[@"DM_ROTATION"]) dm_rotation_set(self.values[@"DM_ROTATION"].UTF8String);
}
@end

// ---- In-game menu (DmGameMenu.h, replaces GameMenu.swift) ----
// Front ends supply DM_GAME_MENU_TEXT in this order: 0 moreSettings, 1 controllerLayout, 2 tap, 3 fixedSetting, 4 screenshot, 5 touchControls.
static NSString *game_menu_text(NSInteger idx, NSString *english) {
    const char *raw = getenv("DM_GAME_MENU_TEXT");
    if (!raw || !*raw) return english;
    NSString *payload = [[NSString stringWithUTF8String:raw] stringByReplacingOccurrencesOfString:@"\\n" withString:@"\n"];
    NSArray<NSString *> *lines = [payload componentsSeparatedByString:@"\n"];
    if (idx < 0 || idx >= (NSInteger)lines.count) return english;
    NSString *text = [lines[idx] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    return text.length ? text : english;
}

static UIMenuElement *game_menu_row(DmLauncherModel *m, DmSetting *s) {
    NSString *now = [m value:s];
    BOOL fixed = [m.fixed containsObject:s.env];
    UIMenuElementAttributes attrs = fixed ? UIMenuElementAttributesDisabled : 0;
    NSString *fixedText = game_menu_text(3, @"Set in env.txt");
    if ([s.kind isEqualToString:@"toggle"]) {
        BOOL isOn = [now isEqualToString:s.onValue];
        UIAction *a = [UIAction actionWithTitle:s.label image:nil identifier:nil handler:^(UIAction *act) {
            NSString *next = isOn ? s.offValue : s.onValue;
            [m choose:s value:next];
            dm_setting_live(s.env.UTF8String, next.UTF8String);
        }];
        a.attributes = attrs;
        a.state = isOn ? UIMenuElementStateOn : UIMenuElementStateOff;
        if (fixed) a.subtitle = fixedText;
        return a;
    }
    NSArray<NSArray<NSString *> *> *opts = [s offeredOptionsForCurrent:now];
    NSString *curLabel = now;
    for (NSArray<NSString *> *o in opts) if ([o[0] isEqualToString:now]) { curLabel = o[1]; break; }
    NSMutableArray<UIAction *> *actions = [NSMutableArray array];
    for (NSArray<NSString *> *o in opts) {
        UIAction *a = [UIAction actionWithTitle:o[1] image:nil identifier:nil handler:^(UIAction *act) {
            [m choose:s value:o[0]];
            dm_setting_live(s.env.UTF8String, o[0].UTF8String);
        }];
        a.attributes = attrs;
        a.state = [o[0] isEqualToString:now] ? UIMenuElementStateOn : UIMenuElementStateOff;
        [actions addObject:a];
    }
    UIMenu *sub = [UIMenu menuWithTitle:s.label image:nil identifier:nil options:UIMenuOptionsSingleSelection children:actions];
    if (fixed) sub.subtitle = [NSString stringWithFormat:@"%@ · %@", curLabel, fixedText];
    return sub;
}

static UIMenu *touch_controls_menu(void) {
    int curScale = dm_pad_scale();
    NSMutableArray<UIAction *> *scales = [NSMutableArray array];
    const int scaleOpts[] = {80, 100, 120};
    for (int i = 0; i < 3; i++) {
        int pct = scaleOpts[i];
        UIAction *a = [UIAction actionWithTitle:[NSString stringWithFormat:@"%d%%", pct] image:nil identifier:nil handler:^(UIAction *act) {
            dm_pad_scale_set(pct);
        }];
        a.state = (curScale == pct) ? UIMenuElementStateOn : UIMenuElementStateOff;
        [scales addObject:a];
    }
    UIMenu *size = [UIMenu menuWithTitle:@"Size" image:nil identifier:nil options:UIMenuOptionsSingleSelection children:scales];

    int curOpacity = dm_pad_opacity();
    NSMutableArray<UIAction *> *opacities = [NSMutableArray array];
    const int opacityOpts[] = {25, 50, 75, 100};
    for (int i = 0; i < 4; i++) {
        int pct = opacityOpts[i];
        UIAction *a = [UIAction actionWithTitle:[NSString stringWithFormat:@"%d%%", pct] image:nil identifier:nil handler:^(UIAction *act) {
            dm_pad_opacity_set(pct);
        }];
        a.state = (curOpacity == pct) ? UIMenuElementStateOn : UIMenuElementStateOff;
        [opacities addObject:a];
    }
    UIMenu *opacity = [UIMenu menuWithTitle:@"Opacity" image:nil identifier:nil options:UIMenuOptionsSingleSelection children:opacities];

    bool swapOn = dm_pad_swap_face();
    UIAction *swap = [UIAction actionWithTitle:@"Swap A/B and X/Y" image:nil identifier:nil handler:^(UIAction *act) {
        dm_pad_swap_face_set(!swapOn);
    }];
    swap.state = swapOn ? UIMenuElementStateOn : UIMenuElementStateOff;

    NSArray<NSString *> *ctrlTitles = @[@"Left stick", @"D-pad", @"Right stick", @"L3 / R3"];
    NSMutableArray<UIMenuElement *> *toggles = [NSMutableArray arrayWithObject:swap];
    for (int cid = 0; cid < 4; cid++) {
        bool shown = dm_pad_control_shown(cid);
        UIAction *a = [UIAction actionWithTitle:ctrlTitles[cid] image:nil identifier:nil handler:^(UIAction *act) {
            dm_pad_control_set(cid, !shown);
        }];
        a.state = shown ? UIMenuElementStateOn : UIMenuElementStateOff;
        [toggles addObject:a];
    }

    NSMutableArray<UIMenuElement *> *groups = [NSMutableArray arrayWithObjects:
        [UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:@[size, opacity]],
        [UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:toggles],
        nil];
    if (dm_pad_custom_changed()) {
        UIAction *reset = [UIAction actionWithTitle:@"Reset" image:nil identifier:nil handler:^(UIAction *act) {
            dm_pad_custom_reset();
        }];
        reset.attributes = UIMenuElementAttributesDestructive;
        [groups addObject:[UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:@[reset]]];
    }
    return [UIMenu menuWithTitle:game_menu_text(5, @"Touch controls") image:nil identifier:nil options:0 children:groups];
}

static UIMenuElement *game_menu_range(DmLauncherModel *m, DmSetting *s) {
    if (!s.hasMin || !s.hasMax || !isfinite(s.min) || !isfinite(s.max) || s.min >= s.max) return nil;
    double step = (s.hasStep && isfinite(s.step) && s.step > 0) ? s.step : 0.05;
    NSString *now = [m value:s];
    if ([m.fixed containsObject:s.env]) {
        double val = 0;
        NSString *lbl = [s validRangeValue:now out:&val] ? [m rangeLabel:s value:val] : now;
        UIAction *a = [UIAction actionWithTitle:s.label image:nil identifier:nil handler:^(UIAction *act) {}];
        a.attributes = UIMenuElementAttributesDisabled;
        a.subtitle = [NSString stringWithFormat:@"%@ · %@", lbl, game_menu_text(3, @"Set in env.txt")];
        return a;
    }
    double span = (s.max - s.min) / step;
    if (!isfinite(span)) return nil;
    long steps = lround(span);
    if (steps < 1 || steps > 100) return nil;
    double curNum = NAN;
    [s validRangeValue:now out:&curNum];
    NSMutableArray<UIAction *> *actions = [NSMutableArray arrayWithCapacity:(NSUInteger)(steps + 1)];
    for (long i = 0; i <= steps; i++) {
        double raw = fmin(s.max, s.min + (double)i * step);
        double n = fabs(raw) < 1e-9 ? 0.0 : raw;
        NSString *valStr = [NSString stringWithFormat:@"%.2f", n];
        UIAction *a = [UIAction actionWithTitle:[m rangeLabel:s value:n] image:nil identifier:nil handler:^(UIAction *act) {
            [m choose:s value:valStr];
            dm_setting_live(s.env.UTF8String, valStr.UTF8String);
        }];
        a.state = (isfinite(curNum) && fabs(curNum - n) < 1e-6) ? UIMenuElementStateOn : UIMenuElementStateOff;
        [actions addObject:a];
    }
    return [UIMenu menuWithTitle:s.label image:nil identifier:nil options:UIMenuOptionsSingleSelection children:actions];
}

static NSArray<UIMenuElement *> *game_menu_items(void) {
    NSMutableArray<UIMenuElement *> *controls = [NSMutableArray array];
    if (dm_pad_tap_offered()) {
        bool tapOn = dm_pad_tap();
        UIAction *tap = [UIAction actionWithTitle:game_menu_text(2, @"Tap") image:nil identifier:nil handler:^(UIAction *act) {
            dm_pad_tap_set(!tapOn);
        }];
        tap.state = tapOn ? UIMenuElementStateOn : UIMenuElementStateOff;
        [controls addObject:tap];
    }
    if (dm_pad_custom_offered()) [controls addObject:touch_controls_menu()];
    NSMutableArray<UIMenuElement *> *items = [NSMutableArray array];
    BOOL placed = NO;
    DmLauncherModel *m = g_menu_model;
    if (m) {
        for (NSString *sec in m.sections) {
            NSMutableArray<UIMenuElement *> *rows = [NSMutableArray array];
            if ([sec isEqualToString:@"Controls"]) { [rows addObjectsFromArray:controls]; placed = YES; }
            for (DmSetting *s in [m inSection:sec]) {
                if (s.disabled || !dm_setting_live(s.env.UTF8String, NULL)) continue;
                if ([s.kind isEqualToString:@"choice"] || [s.kind isEqualToString:@"toggle"]) {
                    [rows addObject:game_menu_row(m, s)];
                } else if ([s.kind isEqualToString:@"range"]) {
                    UIMenuElement *rng = game_menu_range(m, s);
                    if (rng) [rows addObject:rng];
                }
            }
            if (rows.count) [items addObject:[UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:rows]];
        }
    }
    if (!placed && controls.count) [items insertObject:[UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:controls] atIndex:0];
    if (prewarm_upload_available()) {
        BOOL enabled = prewarm_upload_enabled();
        UIAction *upload = [UIAction actionWithTitle:kPrewarmUploadLabel image:nil identifier:nil handler:^(UIAction *act) {
            prewarm_upload_set_enabled(!prewarm_upload_enabled());
        }];
        upload.state = enabled ? UIMenuElementStateOn : UIMenuElementStateOff;
        upload.subtitle = kPrewarmUploadDetail;
        [items addObject:[UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:@[upload]]];
    }
    UIAction *shot = [UIAction actionWithTitle:game_menu_text(4, @"Take Screenshot")
                                         image:[UIImage systemImageNamed:@"camera"]
                                    identifier:nil
                                       handler:^(UIAction *act) { front_screenshot_take(); }];
    [items insertObject:[UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:@[shot]] atIndex:0];
    int achTotal = dm_ach_count();
    if (achTotal > 0) {
        int achDone = dm_ach_unlocked_count();
        UIAction *achAct = [UIAction actionWithTitle:@"Achievements"
                                               image:[UIImage systemImageNamed:@"trophy.fill"]
                                          identifier:nil
                                             handler:^(UIAction *act) { (void)act; dm_achievements_show(); }];
        achAct.subtitle = [NSString stringWithFormat:@"%d / %d unlocked", achDone, achTotal];
        [items insertObject:[UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:@[achAct]] atIndex:0];
    }
    return items;
}

void *dm_game_menu(void) {
    NSString *title = g_menu_model ? game_menu_text(0, @"More settings on the start screen") : @"";
    UIDeferredMenuElement *deferred = [UIDeferredMenuElement elementWithUncachedProvider:^(void (^completion)(NSArray<UIMenuElement *> *)) {
        completion(game_menu_items());
    }];
    UIMenu *menu = [UIMenu menuWithTitle:title children:@[deferred]];
    return (__bridge_retained void *)menu;
}

// ---- UI helpers ----
static UILabel *body_label(NSString *text) {
    UILabel *l = [UILabel new]; l.text = text; l.font = [UIFont preferredFontForTextStyle:UIFontTextStyleBody];
    l.textColor = UIColor.labelColor; l.numberOfLines = 0; l.translatesAutoresizingMaskIntoConstraints = NO;
    return l;
}

static UILabel *value_label(NSString *text) {
    UILabel *l = [UILabel new]; l.text = text; l.textColor = UIColor.secondaryLabelColor; l.textAlignment = NSTextAlignmentRight;
    l.font = [UIFont monospacedDigitSystemFontOfSize:[UIFont preferredFontForTextStyle:UIFontTextStyleBody].pointSize weight:UIFontWeightRegular];
    l.translatesAutoresizingMaskIntoConstraints = NO;
    [l setContentHuggingPriority:UILayoutPriorityRequired forAxis:UILayoutConstraintAxisHorizontal];
    [l setContentCompressionResistancePriority:UILayoutPriorityRequired forAxis:UILayoutConstraintAxisHorizontal];
    return l;
}

static UIStackView *label_stack(NSString *title, NSString *note, BOOL locked) {
    UIStackView *st = [UIStackView new]; st.axis = UILayoutConstraintAxisVertical; st.spacing = 4; st.translatesAutoresizingMaskIntoConstraints = NO;
    UILabel *l = body_label(title); if (locked) l.textColor = UIColor.tertiaryLabelColor; [st addArrangedSubview:l];
    if (note.length) {
        UILabel *n = body_label(note); n.font = [UIFont preferredFontForTextStyle:UIFontTextStyleFootnote];
        n.textColor = UIColor.secondaryLabelColor; [st addArrangedSubview:n];
    }
    return st;
}

static NSString *const kLanPeersRowMarker = @"__DM_LAN_PEERS__";

// ---- Settings table view controller ----
@interface DmSettingsVC : UITableViewController <UIDocumentPickerDelegate, UITextFieldDelegate>
@property (strong) DmLauncherModel *m;
@property (strong) NSTimer *timer;
@property (strong) UILabel *memory;
@property (copy) NSString *cloudFolder;
@property BOOL cloudStale;
@property (copy) NSString *prewarmStatus;
@property BOOL prewarmUpdating;
@property (copy) NSString *lanPeersText;
@end

@implementation DmSettingsVC
- (void)refreshCloud {
    BOOL stale = NO;
    self.cloudFolder = dm_cloud_saves_path(&stale) ?: @"";
    self.cloudStale = stale;
}
- (void)loadLanPeersText {
    BOOL locked = [self.m.fixed containsObject:@"DM_LAN_PEERS"];
    const char *envv = getenv("DM_LAN_PEERS");
    if (locked || self.m.ignoreSaved) {
        self.lanPeersText = (envv && *envv) ? @(envv) : @"";
    } else {
        id raw = [NSUserDefaults.standardUserDefaults objectForKey:@"launcher.DM_LAN_PEERS"];
        self.lanPeersText = [raw isKindOfClass:NSString.class] ? (NSString *)raw : @"";
    }
}
- (NSArray *)itemsInSection:(NSInteger)sec {
    NSMutableArray *rows = [NSMutableArray array];
    for (DmSetting *s in [self.m inSection:self.m.sections[sec]]) {
        [rows addObject:s];
        if ([s.env isEqualToString:@"DM_NETWORK"] && [self.m.values[@"DM_NETWORK"] isEqualToString:@"lan"]) {
            [rows addObject:kLanPeersRowMarker];
        }
    }
    return rows;
}
- (void)viewDidLoad {
    [super viewDidLoad];
    [self refreshCloud];
    [self loadLanPeersText];
    self.prewarmStatus = prewarm_manifest_installed_summary() ?: kPrewarmManifestDefaultDetail;
    self.tableView.backgroundColor = UIColor.clearColor;
    self.tableView.keyboardDismissMode = UIScrollViewKeyboardDismissModeInteractive;
    self.tableView.rowHeight = UITableViewAutomaticDimension; self.tableView.estimatedRowHeight = 56;
    __weak DmSettingsVC *w = self;
    self.timer = [NSTimer scheduledTimerWithTimeInterval:2 repeats:YES block:^(NSTimer *t) {
        w.memory.text = [NSByteCountFormatter stringFromByteCount:(long long)os_proc_available_memory() countStyle:NSByteCountFormatterCountStyleMemory];
    }];
}
- (void)dealloc { [self.timer invalidate]; }
- (BOOL)hasPrewarm { return prewarm_manifest_available() || prewarm_upload_available(); }
- (NSInteger)userSection { return self.m.sections.count; }
- (NSInteger)cloudSection { return self.m.sections.count + 1; }
- (NSInteger)prewarmSection { return self.hasPrewarm ? (NSInteger)self.m.sections.count + 2 : -1; }
- (NSInteger)resetSection { return self.m.sections.count + (self.hasPrewarm ? 3 : 2); }
- (NSInteger)memSection { return self.m.sections.count + (self.hasPrewarm ? 4 : 3); }
- (NSInteger)numberOfSectionsInTableView:(UITableView *)tv { return self.m.sections.count + (self.hasPrewarm ? 5 : 4); }
- (NSInteger)tableView:(UITableView *)tv numberOfRowsInSection:(NSInteger)sec {
    if (sec < (NSInteger)self.m.sections.count) return (NSInteger)[self itemsInSection:sec].count;
    if (sec == self.userSection) return 1;
    if (sec == self.cloudSection) return self.cloudFolder.length ? 2 : 1;
    if (sec == self.prewarmSection) return (prewarm_manifest_available() ? 1 : 0) + (prewarm_upload_available() ? 1 : 0);
    if (sec == self.resetSection) return 1;
    return 2;
}
- (NSString *)tableView:(UITableView *)tv titleForHeaderInSection:(NSInteger)sec {
    if (sec < (NSInteger)self.m.sections.count) return [self itemsInSection:sec].count ? self.m.sections[sec] : nil;
    if (sec == self.userSection) return @"User";
    if (sec == self.cloudSection) return @"Cloud saves";
    return nil;
}
- (NSString *)tableView:(UITableView *)tv titleForFooterInSection:(NSInteger)sec {
    if (sec == self.userSection) {
        NSString *fixed = account_fixed_env();
        if (fixed) return [NSString stringWithFormat:@"Locked to DM_USER=%@ by environment or env.txt.", fixed];
        return @"Each user keeps separate local and iCloud saves.";
    }
    if (sec == self.cloudSection) {
        if (self.cloudStale) return @"The saved folder bookmark expired (e.g. after re-signing). Pick your iCloud Drive folder again to resume syncing.";
        return @"Pick a folder in iCloud Drive to sync saves across devices.";
    }
    if (sec == self.resetSection) return @"Brings back all settings this game was tested with.";
    if (sec == self.memSection && !increased_memory_limit())
        return @"Increased Memory Limit is off: iOS gives this app less memory, and a big game can close when an area loads.";
    return nil;
}

- (void)promptAddUser {
    unsigned mask = dm_account_users_reload();
    int nextNum = kAccountMaxUsers;
    for (int i = 1; i < kAccountMaxUsers; i++) {
        if (!(mask & (1u << i))) { nextNum = i + 1; break; }
    }
    UIAlertController *ac = [UIAlertController alertControllerWithTitle:@"Add User"
        message:[NSString stringWithFormat:@"Optional nickname (up to 32 UTF-8 bytes). Leave blank for Player %d.", nextNum]
        preferredStyle:UIAlertControllerStyleAlert];
    [ac addTextFieldWithConfigurationHandler:^(UITextField *tf) {
        tf.placeholder = [NSString stringWithFormat:@"Player %d", nextNum];
        tf.autocapitalizationType = UITextAutocapitalizationTypeWords;
    }];
    __weak DmSettingsVC *w = self;
    [ac addAction:[UIAlertAction actionWithTitle:@"Add" style:UIAlertActionStyleDefault handler:^(UIAlertAction *act) {
        DmSettingsVC *me = w; if (!me) return;
        NSString *trimmed = [ac.textFields.firstObject.text stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet] ?: @"";
        if (trimmed.length && !dm_account_nick_valid(trimmed.UTF8String)) {
            [me showUserError:@"Invalid name" message:@"Names must be 1 to 32 UTF-8 bytes without control characters."];
            return;
        }
        int slot = dm_account_add_user(trimmed.length ? trimmed.UTF8String : NULL);
        if (slot < 0) {
            [me showUserError:@"Could not add user" message:@"The user could not be saved."];
            return;
        }
        account_select_slot(slot);
        [me.tableView reloadSections:[NSIndexSet indexSetWithIndex:me.userSection] withRowAnimation:UITableViewRowAnimationNone];
    }]];
    [ac addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
    [self presentViewController:ac animated:YES completion:nil];
}

- (void)promptRenameUser:(int)slot {
    NSString *defName = slot == 0 ? @"Player" : [NSString stringWithFormat:@"Player %d", slot + 1];
    NSMutableString *msg = [NSMutableString stringWithFormat:@"Up to 32 UTF-8 bytes. Leave blank for %@.", defName];
    if (slot == 0) {
        const char *nick = getenv("DM_NICK");
        if (nick && *nick) [msg appendString:@" DM_NICK in the environment currently overrides User 1."];
    }
    UIAlertController *ac = [UIAlertController alertControllerWithTitle:[NSString stringWithFormat:@"Rename User %d", slot + 1]
        message:msg
        preferredStyle:UIAlertControllerStyleAlert];
    [ac addTextFieldWithConfigurationHandler:^(UITextField *tf) {
        tf.text = account_custom_nickname(slot);
        tf.placeholder = defName;
        tf.autocapitalizationType = UITextAutocapitalizationTypeWords;
    }];
    __weak DmSettingsVC *w = self;
    [ac addAction:[UIAlertAction actionWithTitle:@"Save" style:UIAlertActionStyleDefault handler:^(UIAlertAction *act) {
        DmSettingsVC *me = w; if (!me) return;
        NSString *trimmed = [ac.textFields.firstObject.text stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet] ?: @"";
        if (trimmed.length && !dm_account_nick_valid(trimmed.UTF8String)) {
            [me showUserError:@"Invalid name" message:@"Names must be 1 to 32 UTF-8 bytes without control characters."];
            return;
        }
        if (dm_account_set_nickname(slot, trimmed.length ? trimmed.UTF8String : NULL) != 0) {
            [me showUserError:@"Could not rename user" message:@"The name could not be saved."];
            return;
        }
        [me.tableView reloadSections:[NSIndexSet indexSetWithIndex:me.userSection] withRowAnimation:UITableViewRowAnimationNone];
    }]];
    [ac addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
    [self presentViewController:ac animated:YES completion:nil];
}

- (void)showUserError:(NSString *)title message:(NSString *)msg {
    UIAlertController *ac = [UIAlertController alertControllerWithTitle:title message:msg preferredStyle:UIAlertControllerStyleAlert];
    [ac addAction:[UIAlertAction actionWithTitle:@"OK" style:UIAlertActionStyleDefault handler:nil]];
    [self presentViewController:ac animated:YES completion:nil];
}

- (UIMenu *)userPickerMenu {
    unsigned mask = dm_account_users_reload();
    int cur = account_effective_slot();
    NSMutableArray<UIAction *> *picks = [NSMutableArray array];
    int count = 0;
    __weak DmSettingsVC *w = self;
    for (int slot = 0; slot < kAccountMaxUsers; slot++) {
        if (!(mask & (1u << slot))) continue;
        count++;
        NSString *title = [NSString stringWithFormat:@"%d. %@", slot + 1, account_nickname(slot)];
        UIAction *a = [UIAction actionWithTitle:title image:nil identifier:nil handler:^(UIAction *act) {
            DmSettingsVC *me = w; if (!me) return;
            account_select_slot(slot);
            [me.tableView reloadSections:[NSIndexSet indexSetWithIndex:me.userSection] withRowAnimation:UITableViewRowAnimationNone];
        }];
        a.state = (slot == cur) ? UIMenuElementStateOn : UIMenuElementStateOff;
        [picks addObject:a];
    }
    NSMutableArray<UIMenuElement *> *groups = [NSMutableArray arrayWithObject:
        [UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:picks]];
    NSMutableArray<UIAction *> *manage = [NSMutableArray array];
    [manage addObject:[UIAction actionWithTitle:@"Rename Current User…" image:[UIImage systemImageNamed:@"pencil"] identifier:nil handler:^(UIAction *act) {
        [w promptRenameUser:cur];
    }]];
    if (count < kAccountMaxUsers && mask != 0) {
        [manage addObject:[UIAction actionWithTitle:@"Add User…" image:[UIImage systemImageNamed:@"person.badge.plus"] identifier:nil handler:^(UIAction *act) {
            [w promptAddUser];
        }]];
    }
    [groups addObject:[UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:manage]];
    return [UIMenu menuWithTitle:@"" image:nil identifier:nil options:0 children:groups];
}

- (UITableViewCell *)tableView:(UITableView *)tv cellForRowAtIndexPath:(NSIndexPath *)ip {
    UITableViewCell *c = [[UITableViewCell alloc] initWithStyle:UITableViewCellStyleDefault reuseIdentifier:nil];
    c.selectionStyle = UITableViewCellSelectionStyleNone;
    UIView *v = c.contentView; UILayoutGuide *g = v.layoutMarginsGuide;

    if (ip.section == self.userSection) {
        BOOL locked = account_fixed_env() != nil;
        int cur = account_effective_slot();
        UIStackView *lab = label_stack(@"Active user", nil, locked);
        UIButtonConfiguration *cfg = [UIButtonConfiguration plainButtonConfiguration];
        cfg.title = account_nickname(cur);
        cfg.baseForegroundColor = UIColor.secondaryLabelColor;
        cfg.image = [UIImage systemImageNamed:@"chevron.up.chevron.down" withConfiguration:[UIImageSymbolConfiguration configurationWithPointSize:12 weight:UIImageSymbolWeightSemibold]];
        cfg.imagePlacement = NSDirectionalRectEdgeTrailing; cfg.imagePadding = 5; cfg.contentInsets = NSDirectionalEdgeInsetsMake(6, 6, 6, 0);
        cfg.titleTextAttributesTransformer = ^NSDictionary *(NSDictionary *a) {
            NSMutableDictionary *mm = [a mutableCopy]; mm[NSFontAttributeName] = [UIFont preferredFontForTextStyle:UIFontTextStyleBody]; return mm;
        };
        UIButton *b = [UIButton buttonWithConfiguration:cfg primaryAction:nil];
        b.showsMenuAsPrimaryAction = YES; b.changesSelectionAsPrimaryAction = NO; b.enabled = !locked;
        b.menu = [self userPickerMenu];
        b.translatesAutoresizingMaskIntoConstraints = NO;
        [b setContentCompressionResistancePriority:UILayoutPriorityRequired forAxis:UILayoutConstraintAxisHorizontal];
        [v addSubview:lab]; [v addSubview:b];
        [NSLayoutConstraint activateConstraints:@[
            [lab.leadingAnchor constraintEqualToAnchor:g.leadingAnchor], [lab.topAnchor constraintEqualToAnchor:g.topAnchor],
            [lab.bottomAnchor constraintEqualToAnchor:g.bottomAnchor],
            [b.leadingAnchor constraintGreaterThanOrEqualToAnchor:lab.trailingAnchor constant:12],
            [b.trailingAnchor constraintEqualToAnchor:g.trailingAnchor], [b.centerYAnchor constraintEqualToAnchor:v.centerYAnchor],
            [v.heightAnchor constraintGreaterThanOrEqualToConstant:48]]];
        return c;
    }

    if (ip.section == self.cloudSection) {
        c.selectionStyle = UITableViewCellSelectionStyleDefault;
        if (ip.row == 0) {
            UIListContentConfiguration *cfg = [UIListContentConfiguration valueCellConfiguration];
            cfg.text = self.cloudFolder.length ? @"Folder" : @"Choose iCloud folder…";
            cfg.secondaryText = self.cloudFolder.length ? self.cloudFolder.lastPathComponent : (self.cloudStale ? @"Pick again" : @"Off");
            if (!self.cloudFolder.length) cfg.textProperties.color = self.view.tintColor;
            c.contentConfiguration = cfg;
        } else {
            UIListContentConfiguration *cfg = [UIListContentConfiguration cellConfiguration];
            cfg.text = @"Turn off cloud saves";
            cfg.textProperties.color = UIColor.systemRedColor;
            c.contentConfiguration = cfg;
        }
        return c;
    }
    if (ip.section == self.prewarmSection) {
        BOOL hasManifest = prewarm_manifest_available();
        if (hasManifest && ip.row == 0) {
            UIButtonConfiguration *cfg = [UIButtonConfiguration plainButtonConfiguration];
            cfg.title = kPrewarmManifestLabel;
            cfg.contentInsets = NSDirectionalEdgeInsetsZero;
            __weak DmSettingsVC *w = self;
            UIButton *b = [UIButton buttonWithConfiguration:cfg primaryAction:[UIAction actionWithHandler:^(UIAction *a) {
                DmSettingsVC *me = w; if (!me || me.prewarmUpdating) return;
                me.prewarmUpdating = YES;
                me.prewarmStatus = @"Checking GitHub…";
                [me.tableView reloadSections:[NSIndexSet indexSetWithIndex:me.prewarmSection] withRowAnimation:UITableViewRowAnimationNone];
                prewarm_manifest_update(^(NSString *status) {
                    DmSettingsVC *me2 = w; if (!me2) return;
                    me2.prewarmUpdating = NO;
                    me2.prewarmStatus = status;
                    [me2.tableView reloadSections:[NSIndexSet indexSetWithIndex:me2.prewarmSection] withRowAnimation:UITableViewRowAnimationNone];
                });
            }]];
            b.enabled = !self.prewarmUpdating;
            b.contentHorizontalAlignment = UIControlContentHorizontalAlignmentLeading;
            b.translatesAutoresizingMaskIntoConstraints = NO;
            UILabel *sub = body_label(self.prewarmStatus ?: kPrewarmManifestDefaultDetail);
            sub.font = [UIFont preferredFontForTextStyle:UIFontTextStyleFootnote];
            sub.textColor = UIColor.secondaryLabelColor;
            UIStackView *st = [UIStackView new];
            st.axis = UILayoutConstraintAxisVertical; st.spacing = 4; st.translatesAutoresizingMaskIntoConstraints = NO;
            [st addArrangedSubview:b]; [st addArrangedSubview:sub];
            if (self.prewarmUpdating) {
                UIActivityIndicatorView *sp = [[UIActivityIndicatorView alloc] initWithActivityIndicatorStyle:UIActivityIndicatorViewStyleMedium];
                sp.translatesAutoresizingMaskIntoConstraints = NO;
                [sp startAnimating];
                [v addSubview:st]; [v addSubview:sp];
                [NSLayoutConstraint activateConstraints:@[
                    [st.leadingAnchor constraintEqualToAnchor:g.leadingAnchor], [st.topAnchor constraintEqualToAnchor:g.topAnchor], [st.bottomAnchor constraintEqualToAnchor:g.bottomAnchor],
                    [sp.leadingAnchor constraintGreaterThanOrEqualToAnchor:st.trailingAnchor constant:12],
                    [sp.trailingAnchor constraintEqualToAnchor:g.trailingAnchor], [sp.centerYAnchor constraintEqualToAnchor:v.centerYAnchor],
                    [v.heightAnchor constraintGreaterThanOrEqualToConstant:48]]];
            } else {
                [v addSubview:st];
                [NSLayoutConstraint activateConstraints:@[
                    [st.leadingAnchor constraintEqualToAnchor:g.leadingAnchor], [st.trailingAnchor constraintEqualToAnchor:g.trailingAnchor],
                    [st.topAnchor constraintEqualToAnchor:g.topAnchor], [st.bottomAnchor constraintEqualToAnchor:g.bottomAnchor],
                    [v.heightAnchor constraintGreaterThanOrEqualToConstant:48]]];
            }
            return c;
        }
        UIStackView *lab = label_stack(kPrewarmUploadLabel, kPrewarmUploadDetail, NO);
        UISwitch *sw = [UISwitch new];
        sw.on = prewarm_upload_enabled();
        sw.translatesAutoresizingMaskIntoConstraints = NO;
        [sw setContentCompressionResistancePriority:UILayoutPriorityRequired forAxis:UILayoutConstraintAxisHorizontal];
        [sw addTarget:self action:@selector(prewarmUploadToggled:) forControlEvents:UIControlEventValueChanged];
        [v addSubview:lab]; [v addSubview:sw];
        [NSLayoutConstraint activateConstraints:@[
            [lab.leadingAnchor constraintEqualToAnchor:g.leadingAnchor], [lab.topAnchor constraintEqualToAnchor:g.topAnchor],
            [lab.bottomAnchor constraintEqualToAnchor:g.bottomAnchor],
            [sw.leadingAnchor constraintGreaterThanOrEqualToAnchor:lab.trailingAnchor constant:12],
            [sw.trailingAnchor constraintEqualToAnchor:g.trailingAnchor], [sw.centerYAnchor constraintEqualToAnchor:v.centerYAnchor],
            [v.heightAnchor constraintGreaterThanOrEqualToConstant:48]]];
        return c;
    }
    if (ip.section == self.resetSection) {
        UIButtonConfiguration *cfg = [UIButtonConfiguration plainButtonConfiguration];
        cfg.title = @"Reset to tested defaults"; cfg.contentInsets = NSDirectionalEdgeInsetsZero;
        __weak DmSettingsVC *w = self;
        UIButton *b = [UIButton buttonWithConfiguration:cfg primaryAction:[UIAction actionWithHandler:^(UIAction *a) { [w.m reset]; [w.tableView reloadData]; }]];
        b.enabled = self.m.changed; b.contentHorizontalAlignment = UIControlContentHorizontalAlignmentLeading;
        b.translatesAutoresizingMaskIntoConstraints = NO; [v addSubview:b];
        [NSLayoutConstraint activateConstraints:@[
            [b.leadingAnchor constraintEqualToAnchor:g.leadingAnchor], [b.trailingAnchor constraintEqualToAnchor:g.trailingAnchor],
            [b.centerYAnchor constraintEqualToAnchor:v.centerYAnchor], [v.heightAnchor constraintGreaterThanOrEqualToConstant:48]]];
        return c;
    }
    if (ip.section == self.memSection && ip.row == 1) {
        UILabel *l = body_label(@"Increased Memory Limit");
        int on = increased_memory_limit();
        UILabel *st = value_label(on ? @"● On" : @"● Off"); st.textColor = on ? UIColor.systemGreenColor : UIColor.systemOrangeColor;
        [v addSubview:l]; [v addSubview:st];
        [NSLayoutConstraint activateConstraints:@[
            [l.leadingAnchor constraintEqualToAnchor:g.leadingAnchor], [l.centerYAnchor constraintEqualToAnchor:v.centerYAnchor],
            [st.trailingAnchor constraintEqualToAnchor:g.trailingAnchor], [st.centerYAnchor constraintEqualToAnchor:v.centerYAnchor],
            [v.heightAnchor constraintGreaterThanOrEqualToConstant:48]]];
        return c;
    }
    if (ip.section == self.memSection) {
        UILabel *l = body_label(@"Memory available");
        self.memory = value_label([NSByteCountFormatter stringFromByteCount:(long long)os_proc_available_memory() countStyle:NSByteCountFormatterCountStyleMemory]);
        [v addSubview:l]; [v addSubview:self.memory];
        [NSLayoutConstraint activateConstraints:@[
            [l.leadingAnchor constraintEqualToAnchor:g.leadingAnchor], [l.centerYAnchor constraintEqualToAnchor:v.centerYAnchor],
            [self.memory.trailingAnchor constraintEqualToAnchor:g.trailingAnchor], [self.memory.centerYAnchor constraintEqualToAnchor:v.centerYAnchor],
            [v.heightAnchor constraintGreaterThanOrEqualToConstant:48]]];
        return c;
    }

    id rowItem = [self itemsInSection:ip.section][ip.row];
    if ([rowItem isEqual:kLanPeersRowMarker]) {
        BOOL locked = [self.m.fixed containsObject:@"DM_LAN_PEERS"];
        UIStackView *lab = label_stack(@"Players on this network",
            @"Addresses of the other players, separated by commas, when they do not appear on their own. Each must be on this Wi-Fi or Ethernet.",
            locked);
        UITextField *tf = [UITextField new];
        tf.translatesAutoresizingMaskIntoConstraints = NO;
        tf.borderStyle = UITextBorderStyleRoundedRect;
        tf.placeholder = @"192.168.0.101, 192.168.0.102";
        tf.text = self.lanPeersText ?: @"";
        tf.enabled = !locked;
        tf.autocorrectionType = UITextAutocorrectionTypeNo;
        tf.autocapitalizationType = UITextAutocapitalizationTypeNone;
        tf.keyboardType = UIKeyboardTypeNumbersAndPunctuation;
        tf.returnKeyType = UIReturnKeyDone;
        tf.clearButtonMode = UITextFieldViewModeWhileEditing;
        tf.delegate = self;
        [tf addTarget:self action:@selector(lanPeersChanged:) forControlEvents:UIControlEventEditingChanged];
        [v addSubview:lab]; [v addSubview:tf];
        [NSLayoutConstraint activateConstraints:@[
            [lab.leadingAnchor constraintEqualToAnchor:g.leadingAnchor], [lab.trailingAnchor constraintEqualToAnchor:g.trailingAnchor],
            [lab.topAnchor constraintEqualToAnchor:g.topAnchor],
            [tf.topAnchor constraintEqualToAnchor:lab.bottomAnchor constant:8],
            [tf.leadingAnchor constraintEqualToAnchor:g.leadingAnchor], [tf.trailingAnchor constraintEqualToAnchor:g.trailingAnchor],
            [tf.bottomAnchor constraintEqualToAnchor:g.bottomAnchor],
            [v.heightAnchor constraintGreaterThanOrEqualToConstant:48]]];
        return c;
    }

    DmSetting *s = (DmSetting *)rowItem;
    BOOL locked = [self.m locked:s];
    NSInteger tag = [self.m.settings indexOfObject:s];
    UIStackView *lab = label_stack(s.label, [self.m note:s], locked);
    NSMutableArray *cs = [NSMutableArray array];
    if ([s.kind isEqualToString:@"range"]) {
        double validVal = 0;
        if (![s validRangeValue:[self.m value:s] out:&validVal]) {
            UILabel *raw = value_label([self.m value:s]);
            [v addSubview:lab]; [v addSubview:raw];
            [cs addObjectsFromArray:@[
                [lab.leadingAnchor constraintEqualToAnchor:g.leadingAnchor], [lab.topAnchor constraintEqualToAnchor:g.topAnchor],
                [lab.bottomAnchor constraintEqualToAnchor:g.bottomAnchor],
                [raw.leadingAnchor constraintGreaterThanOrEqualToAnchor:lab.trailingAnchor constant:12],
                [raw.trailingAnchor constraintEqualToAnchor:g.trailingAnchor], [raw.centerYAnchor constraintEqualToAnchor:v.centerYAnchor]]];
        } else {
            UILabel *pct = value_label([self.m percentage:s]); pct.tag = 1000 + tag;
            UISlider *sl = [UISlider new]; sl.translatesAutoresizingMaskIntoConstraints = NO;
            sl.minimumValue = s.min; sl.maximumValue = s.max; sl.value = validVal;
            sl.enabled = !locked; sl.accessibilityLabel = s.label; sl.accessibilityValue = pct.text; sl.tag = tag;
            [sl addTarget:self action:@selector(slid:) forControlEvents:UIControlEventValueChanged];
            [sl addTarget:self action:@selector(slidEnd:) forControlEvents:UIControlEventTouchUpInside | UIControlEventTouchUpOutside];
            [v addSubview:lab]; [v addSubview:pct]; [v addSubview:sl];
            [cs addObjectsFromArray:@[
                [lab.leadingAnchor constraintEqualToAnchor:g.leadingAnchor], [lab.topAnchor constraintEqualToAnchor:g.topAnchor],
                [pct.leadingAnchor constraintGreaterThanOrEqualToAnchor:lab.trailingAnchor constant:12],
                [pct.trailingAnchor constraintEqualToAnchor:g.trailingAnchor], [pct.firstBaselineAnchor constraintEqualToAnchor:lab.firstBaselineAnchor],
                [sl.topAnchor constraintEqualToAnchor:lab.bottomAnchor constant:8], [sl.leadingAnchor constraintEqualToAnchor:g.leadingAnchor],
                [sl.trailingAnchor constraintEqualToAnchor:g.trailingAnchor], [sl.bottomAnchor constraintEqualToAnchor:g.bottomAnchor]]];
        }
    } else {
        UIView *ctl;
        if ([s.kind isEqualToString:@"choice"]) {
            UIButtonConfiguration *cfg = [UIButtonConfiguration plainButtonConfiguration];
            cfg.title = [self.m choiceLabel:s]; cfg.baseForegroundColor = UIColor.secondaryLabelColor;
            cfg.image = [UIImage systemImageNamed:@"chevron.up.chevron.down" withConfiguration:[UIImageSymbolConfiguration configurationWithPointSize:12 weight:UIImageSymbolWeightSemibold]];
            cfg.imagePlacement = NSDirectionalRectEdgeTrailing; cfg.imagePadding = 5; cfg.contentInsets = NSDirectionalEdgeInsetsMake(6, 6, 6, 0);
            cfg.titleTextAttributesTransformer = ^NSDictionary *(NSDictionary *a) {
                NSMutableDictionary *mm = [a mutableCopy]; mm[NSFontAttributeName] = [UIFont preferredFontForTextStyle:UIFontTextStyleBody]; return mm;
            };
            UIButton *b = [UIButton buttonWithConfiguration:cfg primaryAction:nil];
            b.showsMenuAsPrimaryAction = YES; b.changesSelectionAsPrimaryAction = NO; b.enabled = !locked;
            b.menu = [self menuFor:s button:b];
            ctl = b;
        } else {
            UISwitch *sw = [UISwitch new]; sw.on = [[self.m value:s] isEqualToString:s.onValue]; sw.enabled = !locked; sw.tag = tag;
            [sw addTarget:self action:@selector(toggled:) forControlEvents:UIControlEventValueChanged];
            ctl = sw;
        }
        ctl.translatesAutoresizingMaskIntoConstraints = NO;
        [ctl setContentCompressionResistancePriority:UILayoutPriorityRequired forAxis:UILayoutConstraintAxisHorizontal];
        [v addSubview:lab]; [v addSubview:ctl];
        [cs addObjectsFromArray:@[
            [lab.leadingAnchor constraintEqualToAnchor:g.leadingAnchor], [lab.topAnchor constraintEqualToAnchor:g.topAnchor],
            [lab.bottomAnchor constraintEqualToAnchor:g.bottomAnchor],
            [ctl.leadingAnchor constraintGreaterThanOrEqualToAnchor:lab.trailingAnchor constant:12],
            [ctl.trailingAnchor constraintEqualToAnchor:g.trailingAnchor], [ctl.centerYAnchor constraintEqualToAnchor:v.centerYAnchor]]];
    }
    [cs addObject:[v.heightAnchor constraintGreaterThanOrEqualToConstant:48]];
    [NSLayoutConstraint activateConstraints:cs];
    return c;
}

- (void)tableView:(UITableView *)tv didSelectRowAtIndexPath:(NSIndexPath *)ip {
    [tv deselectRowAtIndexPath:ip animated:YES];
    if (ip.section != self.cloudSection) return;
    if (ip.row == 0) {
        UIDocumentPickerViewController *pk = [[UIDocumentPickerViewController alloc] initForOpeningContentTypes:@[UTTypeFolder]];
        pk.delegate = self; pk.allowsMultipleSelection = NO;
        [self presentViewController:pk animated:YES completion:nil];
    } else {
        dm_clear_cloud_saves();
        [self refreshCloud];
        [self.tableView reloadSections:[NSIndexSet indexSetWithIndex:self.cloudSection] withRowAnimation:UITableViewRowAnimationNone];
    }
}

- (void)documentPicker:(UIDocumentPickerViewController *)controller didPickDocumentsAtURLs:(NSArray<NSURL *> *)urls {
    NSURL *url = urls.firstObject;
    if (url) dm_store_cloud_saves(url);
    [self refreshCloud];
    [self.tableView reloadSections:[NSIndexSet indexSetWithIndex:self.cloudSection] withRowAnimation:UITableViewRowAnimationNone];
}

- (BOOL)hasDependentSettings:(NSString *)env {
    if ([env isEqualToString:@"DM_NETWORK"]) return YES;
    NSString *prefix = [env stringByAppendingString:@"="];
    for (DmSetting *other in self.m.settings) if ([other.needs hasPrefix:prefix]) return YES;
    return NO;
}
- (UIMenu *)menuFor:(DmSetting *)s button:(UIButton *)b {
    NSMutableArray *items = [NSMutableArray array];
    NSString *cur = [self.m value:s];
    __weak DmSettingsVC *w = self; __weak UIButton *wb = b;
    for (NSArray *o in [s offeredOptionsForCurrent:cur]) {
        UIAction *a = [UIAction actionWithTitle:o[1] image:nil identifier:nil handler:^(UIAction *act) {
            DmSettingsVC *me = w; if (!me) return;
            me.m.values[s.env] = o[0];
            if ([s.env isEqualToString:@"DM_ROTATION"]) dm_rotation_set(((NSString *)o[0]).UTF8String);
            if ([s.env isEqualToString:@"DM_NETWORK"]) lan_play_follow(me.m);
            if ([me hasDependentSettings:s.env]) {
                [me.tableView reloadData];
                return;
            }
            UIButtonConfiguration *cfg = wb.configuration; cfg.title = o[1]; wb.configuration = cfg;
            wb.menu = [me menuFor:s button:wb];
            [me refreshReset];
        }];
        a.state = [o[0] isEqualToString:cur] ? UIMenuElementStateOn : UIMenuElementStateOff;
        [items addObject:a];
    }
    return [UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsSingleSelection children:items];
}
- (void)refreshReset { [self.tableView reloadRowsAtIndexPaths:@[[NSIndexPath indexPathForRow:0 inSection:self.resetSection]] withRowAnimation:UITableViewRowAnimationNone]; }
- (void)slid:(UISlider *)sl {
    DmSetting *s = self.m.settings[sl.tag];
    double step = s.hasStep ? s.step : 0.05, lo = s.hasMin ? s.min : 0;
    double v = step > 0 ? lo + round((sl.value - lo) / step) * step : sl.value;
    self.m.values[s.env] = [NSString stringWithFormat:@"%.2f", v];
    UILabel *pct = [sl.superview viewWithTag:1000 + sl.tag];
    pct.text = [self.m percentage:s]; sl.accessibilityValue = pct.text;
}
- (void)slidEnd:(UISlider *)sl { [self refreshReset]; }
- (void)toggled:(UISwitch *)sw {
    DmSetting *s = self.m.settings[sw.tag];
    self.m.values[s.env] = sw.on ? s.onValue : s.offValue;
    if ([self hasDependentSettings:s.env]) [self.tableView reloadData];
    else [self refreshReset];
}
- (void)lanPeersChanged:(UITextField *)tf {
    if ([self.m.fixed containsObject:@"DM_LAN_PEERS"]) return;
    NSString *val = tf.text ?: @"";
    self.lanPeersText = val;
    if (!self.m.ignoreSaved) [NSUserDefaults.standardUserDefaults setObject:val forKey:@"launcher.DM_LAN_PEERS"];
    if (!val.length) unsetenv("DM_LAN_PEERS");
    else setenv("DM_LAN_PEERS", val.UTF8String, 1);
    dm_lan_apply_saved_peers();
}
- (BOOL)textFieldShouldReturn:(UITextField *)tf { [tf resignFirstResponder]; return YES; }
- (void)prewarmUploadToggled:(UISwitch *)sw { prewarm_upload_set_enabled(sw.on); }
@end

// ---- Main launcher view controller ----
@interface DmLauncherVC : UIViewController
@property (strong) DmLauncherModel *m;
@property (copy) void (^play)(void);
@property (strong) UIButton *playButton;
@property BOOL checkingSync;
@end

@implementation DmLauncherVC
static id bundle_info(NSString *k) { return [NSBundle.mainBundle objectForInfoDictionaryKey:k]; }
static UIImage *app_icon(void) {
    UIImage *i = [UIImage imageNamed:@"AppIcon"]; if (i) return i;
    NSDictionary *icons = bundle_info(@"CFBundleIcons");
    NSArray *files = [icons isKindOfClass:NSDictionary.class] ? icons[@"CFBundlePrimaryIcon"][@"CFBundleIconFiles"] : nil;
    for (NSString *f in [files reverseObjectEnumerator]) { UIImage *im = [f isKindOfClass:NSString.class] ? [UIImage imageNamed:f] : nil; if (im) return im; }
    return [UIImage imageNamed:@"AppIcon60x60"];
}
- (void)viewDidAppear:(BOOL)animated {
    [super viewDidAppear:animated];
    lan_play_follow(self.m);
    NSString *rot = self.m.values[@"DM_ROTATION"];
    if (rot) dm_rotation_set(rot.UTF8String);
}
- (void)startWithChoice:(NSString *)choice {
    account_apply_to_env();
    if (choice.length) {
        setenv("DM_SAVE_SYNC_CHOICE", choice.UTF8String, 1);
        fprintf(stderr, "launcher: DM_SAVE_SYNC_CHOICE=%s\n", choice.UTF8String);
    }
    if (self.play) self.play();
}
- (void)checkCloudAndPlay {
    if (self.checkingSync) return;
    dm_cloud_saves_env();
    int slot = account_effective_slot();
    NSString *saveStr = account_save_dir(slot);
    const char *syncDir = getenv("DM_SAVE_SYNC"), *title = dm_save_title();
    if (!saveStr.length || !syncDir || !*syncDir || !strcmp(syncDir, "0") || !title || !*title) { [self startWithChoice:nil]; return; }
    self.checkingSync = YES;
    self.playButton.enabled = NO;
    NSString *syncStr = @(syncDir), *titleStr = @(title);
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        char buf[1024] = "";
        int rc = save_sync_report_user(saveStr.UTF8String, titleStr.UTF8String, syncStr.UTF8String, slot, 60000, buf, sizeof buf);
        NSString *line = rc == 0 ? @(buf) : nil;
        dispatch_async(dispatch_get_main_queue(), ^{
            self.checkingSync = NO;
            self.playButton.enabled = YES;
            if (!line) { [self startWithChoice:nil]; return; }
            NSMutableDictionary<NSString *, NSString *> *f = [NSMutableDictionary dictionary];
            for (NSString *pair in [line componentsSeparatedByCharactersInSet:NSCharacterSet.whitespaceCharacterSet]) {
                NSRange eq = [pair rangeOfString:@"="];
                if (eq.location != NSNotFound) f[[pair substringToIndex:eq.location]] = [pair substringFromIndex:eq.location + 1];
            }
            if (![f[@"sync"] isEqualToString:@"1"]) { [self startWithChoice:nil]; return; }
            int cloud = [f[@"cloud"] intValue];
            BOOL conflict = [f[@"conflict"] isEqualToString:@"1"];
            NSString *chash = ([f[@"chash"] isEqualToString:@"-"] || !f[@"chash"].length) ? @"" : f[@"chash"];
            NSString *here = UIDevice.currentDevice.userInterfaceIdiom == UIUserInterfaceIdiomPad ? @"iPad" : @"iPhone";
            if (cloud < 0) {
                UIAlertController *ac = [UIAlertController alertControllerWithTitle:@"The cloud save didn't come"
                    message:[NSString stringWithFormat:@"iCloud didn't deliver this game's save in time. Play this %@'s save without syncing?", here]
                    preferredStyle:UIAlertControllerStyleAlert];
                [ac addAction:[UIAlertAction actionWithTitle:[NSString stringWithFormat:@"Play This %@'s Save", here] style:UIAlertActionStyleDefault handler:^(UIAlertAction *a) { [self startWithChoice:@"offline"]; }]];
                [ac addAction:[UIAlertAction actionWithTitle:@"Try Again" style:UIAlertActionStyleDefault handler:^(UIAlertAction *a) { [self checkCloudAndPlay]; }]];
                [ac addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
                [self presentViewController:ac animated:YES completion:nil];
                return;
            }
            if (conflict && cloud == 0) {
                UIAlertController *ac = [UIAlertController alertControllerWithTitle:@"No cloud save found"
                    message:[NSString stringWithFormat:@"This %@ synced a save here before, but iCloud shows none now. Sending replaces any save iCloud has not shown yet.", here]
                    preferredStyle:UIAlertControllerStyleAlert];
                [ac addAction:[UIAlertAction actionWithTitle:[NSString stringWithFormat:@"Send This %@'s Save", here] style:UIAlertActionStyleDestructive handler:^(UIAlertAction *a) { [self startWithChoice:@"local:none"]; }]];
                [ac addAction:[UIAlertAction actionWithTitle:@"Play Without Sending" style:UIAlertActionStyleDefault handler:^(UIAlertAction *a) { [self startWithChoice:@"offline"]; }]];
                [ac addAction:[UIAlertAction actionWithTitle:@"Try Again" style:UIAlertActionStyleDefault handler:^(UIAlertAction *a) { [self checkCloudAndPlay]; }]];
                [ac addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
                [self presentViewController:ac animated:YES completion:nil];
                return;
            }
            if (conflict) {
                UIAlertController *ac = [UIAlertController alertControllerWithTitle:@"Which save do you want to play?"
                    message:[NSString stringWithFormat:@"Both this %@'s save and the one in iCloud changed since they were last the same.", here]
                    preferredStyle:UIAlertControllerStyleAlert];
                [ac addAction:[UIAlertAction actionWithTitle:[NSString stringWithFormat:@"Use This %@'s Save", here] style:UIAlertActionStyleDefault handler:^(UIAlertAction *a) { [self startWithChoice:[@"local:" stringByAppendingString:chash.length ? chash : @"none"]]; }]];
                [ac addAction:[UIAlertAction actionWithTitle:@"Use iCloud Save" style:UIAlertActionStyleDefault handler:^(UIAlertAction *a) { [self startWithChoice:[@"cloud:" stringByAppendingString:chash]]; }]];
                [ac addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
                [self presentViewController:ac animated:YES completion:nil];
                return;
            }
            [self startWithChoice:@"ask"];
        });
    });
}
- (void)viewDidLoad {
    [super viewDidLoad];
    self.overrideUserInterfaceStyle = UIUserInterfaceStyleDark;
    self.view.backgroundColor = UIColor.systemGroupedBackgroundColor;
    UIStackView *card = [UIStackView new]; card.axis = UILayoutConstraintAxisVertical; card.alignment = UIStackViewAlignmentCenter; card.spacing = 16;
    UIImage *icon = app_icon();
    if (icon) {
        UIImageView *iv = [[UIImageView alloc] initWithImage:icon]; iv.layer.cornerRadius = 22; iv.layer.cornerCurve = kCACornerCurveContinuous; iv.clipsToBounds = YES;
        iv.isAccessibilityElement = NO; [iv.widthAnchor constraintEqualToConstant:96].active = YES; [iv.heightAnchor constraintEqualToConstant:96].active = YES;
        [card addArrangedSubview:iv];
    }
    UILabel *name = [UILabel new]; name.text = [bundle_info(@"CFBundleDisplayName") isKindOfClass:NSString.class] ? bundle_info(@"CFBundleDisplayName") : @"Game";
    UIFontDescriptor *fd = [[UIFont preferredFontForTextStyle:UIFontTextStyleTitle1].fontDescriptor fontDescriptorWithSymbolicTraits:UIFontDescriptorTraitBold];
    name.font = [UIFont fontWithDescriptor:fd size:0]; name.numberOfLines = 0; name.textAlignment = NSTextAlignmentCenter; [card addArrangedSubview:name];
    UILabel *ver = [UILabel new]; ver.text = [NSString stringWithFormat:@"Version %@", bundle_info(@"CFBundleShortVersionString") ?: @""];
    ver.font = [UIFont preferredFontForTextStyle:UIFontTextStyleCallout]; ver.textColor = UIColor.secondaryLabelColor; [card addArrangedSubview:ver];
    UIButtonConfiguration *cfg = nil;
    SEL glass = NSSelectorFromString(@"prominentGlassButtonConfiguration");
    if ([UIButtonConfiguration respondsToSelector:glass]) cfg = ((UIButtonConfiguration *(*)(id, SEL))[UIButtonConfiguration methodForSelector:glass])(UIButtonConfiguration.class, glass);
    if (!cfg) cfg = [UIButtonConfiguration filledButtonConfiguration];
    cfg.buttonSize = UIButtonConfigurationSizeLarge; cfg.cornerStyle = UIButtonConfigurationCornerStyleCapsule;
    UIFontDescriptor *pd = [[UIFont preferredFontForTextStyle:UIFontTextStyleTitle3].fontDescriptor fontDescriptorWithSymbolicTraits:UIFontDescriptorTraitBold];
    cfg.attributedTitle = [[NSAttributedString alloc] initWithString:@"Play" attributes:@{NSFontAttributeName: [UIFont fontWithDescriptor:pd size:0]}];
    __weak DmLauncherVC *w = self;
    UIButton *b = [UIButton buttonWithConfiguration:cfg primaryAction:[UIAction actionWithHandler:^(UIAction *a) { [w checkCloudAndPlay]; }]];
    self.playButton = b;
    [b.widthAnchor constraintEqualToConstant:220].active = YES; [card addArrangedSubview:b];
    card.translatesAutoresizingMaskIntoConstraints = NO; [self.view addSubview:card];

    DmSettingsVC *list = [[DmSettingsVC alloc] initWithStyle:UITableViewStyleInsetGrouped]; list.m = self.m;
    [self addChildViewController:list]; list.view.translatesAutoresizingMaskIntoConstraints = NO; [self.view addSubview:list.view]; [list didMoveToParentViewController:self];
    UIView *v = self.view; UILayoutGuide *safe = v.safeAreaLayoutGuide;
    UILayoutGuide *left = [UILayoutGuide new]; [v addLayoutGuide:left];
    [NSLayoutConstraint activateConstraints:@[
        [list.view.topAnchor constraintEqualToAnchor:v.topAnchor], [list.view.bottomAnchor constraintEqualToAnchor:v.bottomAnchor],
        [list.view.trailingAnchor constraintEqualToAnchor:safe.trailingAnchor], [list.view.widthAnchor constraintEqualToAnchor:safe.widthAnchor multiplier:2.0 / 3.0],
        [left.leadingAnchor constraintEqualToAnchor:safe.leadingAnchor], [left.trailingAnchor constraintEqualToAnchor:list.view.leadingAnchor],
        [card.centerXAnchor constraintEqualToAnchor:left.centerXAnchor], [card.centerYAnchor constraintEqualToAnchor:v.centerYAnchor],
        [card.widthAnchor constraintLessThanOrEqualToAnchor:left.widthAnchor constant:-32]]];
}
- (UIInterfaceOrientationMask)supportedInterfaceOrientations { return dm_rotation_vc_mask(); }
- (BOOL)prefersStatusBarHidden { return YES; }
- (BOOL)prefersHomeIndicatorAutoHidden { return YES; }
@end

static void make_capture_folders(void) {
    static const char *const keys[] = {"DM_GLSLC_CAPTURE", "DM_VK_CAPTURE", "DM_GL_CAPTURE"};
    for (int i = 0; i < 3; i++) {
        const char *k = keys[i], *d = getenv(k);
        if (d && *d) {
            [NSFileManager.defaultManager createDirectoryAtPath:@(d) withIntermediateDirectories:YES attributes:nil error:nil];
            fprintf(stderr, "capture: %s -> Documents/%s\n", k, d);
        }
    }
}

bool dm_show_launcher(void *view_controller, void (*done)(void)) {
    make_capture_folders();
    const char *appDm = getenv("DM_APP_DM");
    NSString *dir = (appDm && *appDm) ? @(appDm) : [NSBundle.mainBundle.resourcePath stringByAppendingPathComponent:@"dm"];
    NSString *path = [dir stringByAppendingPathComponent:@"launcher.json"];
    NSData *data = [NSData dataWithContentsOfFile:path];
    if (!data) return false;
    NSArray<DmSetting *> *settings = load_settings(data);
    if (!settings.count) { fprintf(stderr, "[RED] launcher: dm/launcher.json cannot be read; starting the game\n"); return false; }
    DmLauncherModel *model = [[DmLauncherModel alloc] initWith:settings];
    g_menu_model = model;
    const char *off = getenv("DM_LAUNCHER");
    if (off && !strcmp(off, "0")) { fprintf(stderr, "launcher: off (DM_LAUNCHER=0)\n"); account_apply_to_env(); [model applySaved]; return false; }
    UIViewController *parent = (__bridge UIViewController *)view_controller;
    DmLauncherVC *vc = [DmLauncherVC new]; vc.m = model; vc.modalPresentationStyle = UIModalPresentationFullScreen;
    __weak DmLauncherVC *wvc = vc; __block BOOL started = NO;
    vc.play = ^{
        if (started || !wvc) return;
        started = YES;
        [model apply];
        lan_play_finish();
        [wvc dismissViewControllerAnimated:NO completion:^{ done(); }];
    };
    [parent presentViewController:vc animated:NO completion:nil];
    fprintf(stderr, "launcher: %lu settings shown\n", (unsigned long)settings.count);
    return true;
}
