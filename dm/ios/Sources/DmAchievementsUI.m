// Native iOS achievements toast banner and landscape-first modal viewer (DmAchievementsUI.h, achievements.h).
// Features:
//   - Full safeAreaLayoutGuide support (Dynamic Island / notch on left, right, or top never clips UI)
//   - Landscape split layout (sidebar + 2-column icon grid) & adaptive portrait layout on iPad
//   - Real bundled/user achievement icons (color unlocked + grayscale locked, graceful trophy fallback)
//   - Steam-style rarity tiers from real global player % (Ultra Rare <10%, Gold <40%, Silver <70%, Bronze >=70%)
//   - Clickable achievement cards opening a detailed modal card with global % bar & timestamps
//   - Per-achievement Reveal/Hide spoiler toggle + global Show Hidden / Hide Spoilers toggle
// Compiles cleanly under LLVM clang on Windows and Xcode without Swift.
#import <UIKit/UIKit.h>
#import <AVFoundation/AVFoundation.h>
#import <QuartzCore/QuartzCore.h>
#include <math.h>
#include <stdint.h>
#import "DmAchievementsUI.h"
#include "achievements.h"

// ---------- Rarity tiers (Steam-style global player %) ----------

typedef NS_ENUM(NSInteger, DmAchTier) {
    DmAchTierNone = 0,
    DmAchTierBronze,
    DmAchTierSilver,
    DmAchTierGold,
    DmAchTierUltraRare,
};

static DmAchTier ach_tier_for_pct(float pct) {
    if (pct <= 0.0f) return DmAchTierNone;
    if (pct < 10.0f) return DmAchTierUltraRare;
    if (pct < 40.0f) return DmAchTierGold;
    if (pct < 70.0f) return DmAchTierSilver;
    return DmAchTierBronze;
}

static NSString *ach_tier_name(DmAchTier t) {
    switch (t) {
        case DmAchTierUltraRare: return @"Ultra Rare";
        case DmAchTierGold:      return @"Gold";
        case DmAchTierSilver:    return @"Silver";
        case DmAchTierBronze:    return @"Bronze";
        default:                 return @"Standard";
    }
}

static UIColor *ach_tier_accent(DmAchTier t) {
    switch (t) {
        case DmAchTierUltraRare: return [UIColor colorWithRed:1.00 green:0.86 blue:0.32 alpha:1.0];
        case DmAchTierGold:      return [UIColor colorWithRed:0.98 green:0.77 blue:0.24 alpha:1.0];
        case DmAchTierSilver:    return [UIColor colorWithRed:0.80 green:0.85 blue:0.92 alpha:1.0];
        case DmAchTierBronze:    return [UIColor colorWithRed:0.91 green:0.59 blue:0.34 alpha:1.0];
        default:                 return [UIColor colorWithWhite:0.75 alpha:1.0];
    }
}

static UIColor *ach_tier_bg(DmAchTier t) {
    switch (t) {
        case DmAchTierUltraRare: return [UIColor colorWithRed:1.00 green:0.84 blue:0.28 alpha:0.22];
        case DmAchTierGold:      return [UIColor colorWithRed:0.98 green:0.76 blue:0.22 alpha:0.18];
        case DmAchTierSilver:    return [UIColor colorWithRed:0.78 green:0.84 blue:0.92 alpha:0.16];
        case DmAchTierBronze:    return [UIColor colorWithRed:0.90 green:0.56 blue:0.30 alpha:0.17];
        default:                 return [UIColor colorWithWhite:1.0 alpha:0.10];
    }
}

static UIColor *ach_tier_border(DmAchTier t) {
    switch (t) {
        case DmAchTierUltraRare: return [UIColor colorWithRed:1.00 green:0.88 blue:0.42 alpha:0.85];
        case DmAchTierGold:      return [UIColor colorWithRed:0.98 green:0.78 blue:0.28 alpha:0.65];
        case DmAchTierSilver:    return [UIColor colorWithRed:0.82 green:0.87 blue:0.94 alpha:0.55];
        case DmAchTierBronze:    return [UIColor colorWithRed:0.90 green:0.58 blue:0.34 alpha:0.50];
        default:                 return [UIColor colorWithWhite:1.0 alpha:0.22];
    }
}

// ---------- Icon loader (bundled + user Documents/achievements/icons, cached) ----------

static NSCache<NSString *, UIImage *> *ach_icon_cache(void) {
    static NSCache *c;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ c = [NSCache new]; c.countLimit = 256; });
    return c;
}

static UIImage *ach_grayscale_image(UIImage *src) {
    if (!src) return nil;
    CGImageRef cg = src.CGImage;
    if (!cg) return src;
    size_t w = CGImageGetWidth(cg), h = CGImageGetHeight(cg);
    CGColorSpaceRef cs = CGColorSpaceCreateDeviceGray();
    CGContextRef ctx = CGBitmapContextCreate(NULL, w, h, 8, w, cs, kCGImageAlphaNone);
    CGColorSpaceRelease(cs);
    if (!ctx) return src;
    CGContextDrawImage(ctx, CGRectMake(0, 0, w, h), cg);
    CGImageRef outCg = CGBitmapContextCreateImage(ctx);
    CGContextRelease(ctx);
    if (!outCg) return src;
    UIImage *res = [UIImage imageWithCGImage:outCg scale:src.scale orientation:src.imageOrientation];
    CGImageRelease(outCg);
    return res;
}

static UIImage *ach_load_icon_from_dir(NSString *dir, NSString *aid, BOOL locked) {
    if (!dir.length || !aid.length) return nil;
    NSFileManager *fm = NSFileManager.defaultManager;
    NSArray<NSString *> *names = locked
        ? @[ [NSString stringWithFormat:@"%@_locked.png", aid],
             [NSString stringWithFormat:@"%@_locked.jpg", aid],
             [NSString stringWithFormat:@"%@.png", aid],
             [NSString stringWithFormat:@"%@.jpg", aid] ]
        : @[ [NSString stringWithFormat:@"%@.png", aid],
             [NSString stringWithFormat:@"%@.jpg", aid] ];
    for (NSString *fn in names) {
        NSString *p = [dir stringByAppendingPathComponent:fn];
        if ([fm fileExistsAtPath:p]) {
            UIImage *img = [UIImage imageWithContentsOfFile:p];
            if (img) {
                if (locked && ![fn containsString:@"_locked."]) return ach_grayscale_image(img);
                return img;
            }
        }
    }
    return nil;
}

static UIImage *ach_load_icon(NSString *aid, BOOL locked) {
    if (!aid.length) return nil;
    NSString *key = [NSString stringWithFormat:@"%@:%d", aid, locked ? 1 : 0];
    UIImage *cached = [ach_icon_cache() objectForKey:key];
    if (cached) return cached;

    const char *udir = dm_ach_user_icons_dir();
    const char *bdir = dm_ach_icons_dir();
    UIImage *img = nil;
    if (udir && *udir) img = ach_load_icon_from_dir([NSString stringWithUTF8String:udir], aid, locked);
    if (!img && bdir && *bdir) img = ach_load_icon_from_dir([NSString stringWithUTF8String:bdir], aid, locked);
    if (img) [ach_icon_cache() setObject:img forKey:key];
    return img;
}

// ---------- Synthesized achievement chime (in-memory WAV, zero external assets) ----------

static NSData *ach_chime_wav(void) {
    static NSData *wav;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        const uint32_t sr = 44100;
        const double dur = 0.55;
        const uint32_t n = (uint32_t)(sr * dur);
        const uint32_t data_bytes = n * 2;
        NSMutableData *d = [NSMutableData dataWithLength:44 + data_bytes];
        uint8_t *b = d.mutableBytes;
        memcpy(b, "RIFF", 4);
        uint32_t riff_sz = 36 + data_bytes; memcpy(b + 4, &riff_sz, 4);
        memcpy(b + 8, "WAVEfmt ", 8);
        uint32_t fmt_sz = 16; memcpy(b + 16, &fmt_sz, 4);
        uint16_t pcm = 1, ch = 1, align = 2, bps = 16;
        uint32_t br = sr * 2;
        memcpy(b + 20, &pcm, 2); memcpy(b + 22, &ch, 2);
        memcpy(b + 24, &sr, 4);  memcpy(b + 28, &br, 4);
        memcpy(b + 32, &align, 2); memcpy(b + 34, &bps, 2);
        memcpy(b + 36, "data", 4); memcpy(b + 40, &data_bytes, 4);

        int16_t *s = (int16_t *)(b + 44);
        const double notes[3][3] = {
            { 0.00, 659.255, 0.34 },
            { 0.08, 987.767, 0.34 },
            { 0.16, 1318.51, 0.42 },
        };
        for (uint32_t i = 0; i < n; i++) {
            double t = (double)i / sr;
            double v = 0.0;
            for (int k = 0; k < 3; k++) {
                double dt = t - notes[k][0];
                if (dt < 0.0) continue;
                double env = (dt < 0.006 ? dt / 0.006 : 1.0) * exp(-dt * 7.5);
                double f = notes[k][1];
                v += notes[k][2] * env * (0.75 * sin(2.0 * M_PI * f * dt) + 0.25 * sin(4.0 * M_PI * f * dt));
            }
            if (v > 0.95) v = 0.95;
            if (v < -0.95) v = -0.95;
            s[i] = (int16_t)(v * 14000.0);
        }
        wav = [d copy];
    });
    return wav;
}

static AVAudioPlayer *g_chime_player;

static void ach_play_chime(void) {
    NSData *wav = ach_chime_wav();
    if (!wav.length) return;
    NSError *err = nil;
    g_chime_player = [[AVAudioPlayer alloc] initWithData:wav error:&err];
    if (g_chime_player && !err) {
        g_chime_player.volume = 0.65f;
        [g_chime_player play];
    }
}

// ---------- Active window / VC helpers ----------

static UIWindow *ach_active_window(void) {
    UIWindow *fallback = nil;
    for (UIScene *scene in UIApplication.sharedApplication.connectedScenes) {
        if (![scene isKindOfClass:UIWindowScene.class]) continue;
        UIWindowScene *ws = (UIWindowScene *)scene;
        if (ws.activationState != UISceneActivationStateForegroundActive && fallback) continue;
        for (UIWindow *w in ws.windows) {
            if (w.isHidden || w.alpha < 0.01) continue;
            if (w.isKeyWindow) return w;
            if (!fallback) fallback = w;
        }
    }
    return fallback;
}

static UIViewController *ach_top_vc(void) {
    UIViewController *vc = ach_active_window().rootViewController;
    while (vc.presentedViewController && !vc.presentedViewController.isBeingDismissed) {
        vc = vc.presentedViewController;
    }
    return vc;
}

// ---------- Animated Ultra-Rare shimmer border view ----------

@interface DmRarityFrameView : UIView
@property (nonatomic) DmAchTier tier;
@property (nonatomic) BOOL active;
@property (nonatomic) CGFloat cornerRadiusValue;
@property (strong) CAGradientLayer *gradLayer;
@end

@implementation DmRarityFrameView
- (instancetype)initWithFrame:(CGRect)f {
    if ((self = [super initWithFrame:f])) {
        _cornerRadiusValue = 11.0;
        self.clipsToBounds = YES;
        self.layer.cornerRadius = _cornerRadiusValue;
    }
    return self;
}
- (void)layoutSubviews {
    [super layoutSubviews];
    self.layer.cornerRadius = _cornerRadiusValue;
    if (_gradLayer) _gradLayer.frame = self.bounds;
}
- (void)applyTier:(DmAchTier)tier active:(BOOL)active cornerRadius:(CGFloat)r {
    _tier = tier; _active = active; _cornerRadiusValue = r;
    self.layer.cornerRadius = r;
    [_gradLayer removeFromSuperlayer];
    _gradLayer = nil;
    if (!active) {
        self.backgroundColor = [UIColor colorWithWhite:1.0 alpha:0.12];
        return;
    }
    CAGradientLayer *g = [CAGradientLayer layer];
    g.frame = self.bounds;
    g.startPoint = CGPointMake(0, 0);
    g.endPoint = CGPointMake(1, 1);
    if (tier == DmAchTierUltraRare) {
        g.colors = @[
            (id)[UIColor colorWithRed:1.00 green:0.86 blue:0.32 alpha:1.0].CGColor,
            (id)[UIColor colorWithRed:0.96 green:0.62 blue:0.08 alpha:0.95].CGColor,
            (id)[UIColor colorWithRed:1.00 green:0.96 blue:0.64 alpha:1.0].CGColor,
            (id)[UIColor colorWithRed:0.88 green:0.52 blue:0.06 alpha:0.95].CGColor,
        ];
        CABasicAnimation *anim = [CABasicAnimation animationWithKeyPath:@"startPoint"];
        anim.fromValue = [NSValue valueWithCGPoint:CGPointMake(-0.5, 0)];
        anim.toValue   = [NSValue valueWithCGPoint:CGPointMake(1.0, 1.0)];
        anim.duration = 2.6;
        anim.autoreverses = YES;
        anim.repeatCount = HUGE_VALF;
        [g addAnimation:anim forKey:@"shimmer"];
    } else if (tier == DmAchTierGold) {
        g.colors = @[
            (id)[UIColor colorWithRed:1.00 green:0.84 blue:0.32 alpha:0.95].CGColor,
            (id)[UIColor colorWithRed:0.82 green:0.52 blue:0.10 alpha:0.75].CGColor,
        ];
    } else if (tier == DmAchTierSilver) {
        g.colors = @[
            (id)[UIColor colorWithRed:0.90 green:0.94 blue:0.99 alpha:0.88].CGColor,
            (id)[UIColor colorWithRed:0.54 green:0.60 blue:0.70 alpha:0.60].CGColor,
        ];
    } else if (tier == DmAchTierBronze) {
        g.colors = @[
            (id)[UIColor colorWithRed:0.94 green:0.64 blue:0.38 alpha:0.85].CGColor,
            (id)[UIColor colorWithRed:0.62 green:0.34 blue:0.14 alpha:0.55].CGColor,
        ];
    } else {
        g.colors = @[
            (id)[UIColor colorWithWhite:1.0 alpha:0.38].CGColor,
            (id)[UIColor colorWithWhite:1.0 alpha:0.16].CGColor,
        ];
    }
    [self.layer insertSublayer:g atIndex:0];
    _gradLayer = g;
}
@end

// ---------- Toast banner manager (real icons, rarity border, burst coalescing, safe-area aware) ----------

@interface DmAchBannerItem : NSObject
@property (copy) NSString *aid;
@property (copy) NSString *eyebrow;
@property (copy) NSString *title;
@property (copy) NSString *desc;
@property (nonatomic) float globalPct;
@property (nonatomic) BOOL isSummary;
@end
@implementation DmAchBannerItem
@end

@interface DmAchToastManager : NSObject
@property (strong) NSMutableArray<DmAchBannerItem *> *pendingBurst;
@property (strong) NSMutableArray<DmAchBannerItem *> *queue;
@property (nonatomic) BOOL showing;
@property (nonatomic) BOOL burstScheduled;
@end

@implementation DmAchToastManager

+ (instancetype)shared {
    static DmAchToastManager *m;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ m = [DmAchToastManager new]; });
    return m;
}

- (instancetype)init {
    if ((self = [super init])) {
        _pendingBurst = [NSMutableArray array];
        _queue = [NSMutableArray array];
    }
    return self;
}

- (void)enqueueId:(NSString *)aid title:(NSString *)title desc:(NSString *)desc pct:(float)pct {
    DmAchTier tier = ach_tier_for_pct(pct);
    DmAchBannerItem *it = [DmAchBannerItem new];
    it.aid = aid ?: @"";
    if (tier == DmAchTierUltraRare)      it.eyebrow = @"ULTRA RARE ACHIEVEMENT";
    else if (tier == DmAchTierGold)      it.eyebrow = @"RARE ACHIEVEMENT · GOLD";
    else if (tier == DmAchTierSilver)    it.eyebrow = @"ACHIEVEMENT UNLOCKED · SILVER";
    else if (tier == DmAchTierBronze)    it.eyebrow = @"ACHIEVEMENT UNLOCKED · BRONZE";
    else                                 it.eyebrow = @"ACHIEVEMENT UNLOCKED";
    it.title = title ?: @"Achievement";
    it.desc = desc ?: @"";
    it.globalPct = pct;
    [self.pendingBurst addObject:it];
    if (!self.burstScheduled) {
        self.burstScheduled = YES;
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.25 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
            [self flushBurst];
        });
    }
}

- (void)flushBurst {
    self.burstScheduled = NO;
    NSArray<DmAchBannerItem *> *batch = [self.pendingBurst copy];
    [self.pendingBurst removeAllObjects];
    if (!batch.count) return;

    if (batch.count >= 4) {
        DmAchBannerItem *sum = [DmAchBannerItem new];
        sum.aid = batch.firstObject.aid;
        sum.eyebrow = @"ACHIEVEMENTS SYNCED";
        sum.title = [NSString stringWithFormat:@"%lu Achievements Unlocked", (unsigned long)batch.count];
        sum.desc = @"Open Menu → Achievements to view progress";
        sum.globalPct = 0.0f;
        sum.isSummary = YES;
        [self.queue addObject:sum];
    } else {
        [self.queue addObjectsFromArray:batch];
    }
    if (!self.showing) [self showNext];
}

- (void)showNext {
    if (!self.queue.count) { self.showing = NO; return; }
    UIWindow *win = ach_active_window();
    if (!win) {
        self.showing = NO;
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.5 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
            if (!self.showing && self.queue.count) [self showNext];
        });
        return;
    }

    self.showing = YES;
    DmAchBannerItem *item = self.queue.firstObject;
    [self.queue removeObjectAtIndex:0];
    DmAchTier tier = item.isSummary ? DmAchTierGold : ach_tier_for_pct(item.globalPct);

    UIView *shadowWrap = [UIView new];
    shadowWrap.translatesAutoresizingMaskIntoConstraints = NO;
    shadowWrap.userInteractionEnabled = NO;
    shadowWrap.layer.shadowColor = UIColor.blackColor.CGColor;
    shadowWrap.layer.shadowOpacity = 0.50f;
    shadowWrap.layer.shadowRadius = 14.0f;
    shadowWrap.layer.shadowOffset = CGSizeMake(0, 6);

    DmRarityFrameView *outerFrame = [DmRarityFrameView new];
    outerFrame.translatesAutoresizingMaskIntoConstraints = NO;
    outerFrame.userInteractionEnabled = NO;
    [outerFrame applyTier:tier active:YES cornerRadius:18.0];
    [shadowWrap addSubview:outerFrame];

    UIVisualEffectView *pill = [[UIVisualEffectView alloc] initWithEffect:[UIBlurEffect effectWithStyle:UIBlurEffectStyleSystemChromeMaterialDark]];
    pill.translatesAutoresizingMaskIntoConstraints = NO;
    pill.userInteractionEnabled = NO;
    pill.layer.cornerRadius = 16.5;
    pill.clipsToBounds = YES;
    [outerFrame addSubview:pill];

    // Real achievement icon (or fallback gold trophy)
    UIImage *iconImg = (!item.isSummary && item.aid.length) ? ach_load_icon(item.aid, NO) : nil;
    UIView *iconBox = [UIView new];
    iconBox.translatesAutoresizingMaskIntoConstraints = NO;
    iconBox.layer.cornerRadius = 9.0;
    iconBox.clipsToBounds = YES;
    iconBox.backgroundColor = ach_tier_bg(tier);

    UIImageView *iconView = [UIImageView new];
    iconView.translatesAutoresizingMaskIntoConstraints = NO;
    if (iconImg) {
        iconView.image = iconImg;
        iconView.contentMode = UIViewContentModeScaleAspectFill;
    } else {
        iconView.image = [UIImage systemImageNamed:@"trophy.fill"];
        iconView.tintColor = ach_tier_accent(tier);
        iconView.contentMode = UIViewContentModeScaleAspectFit;
    }
    [iconBox addSubview:iconView];

    UILabel *eyebrow = [UILabel new];
    eyebrow.translatesAutoresizingMaskIntoConstraints = NO;
    eyebrow.text = item.eyebrow;
    eyebrow.font = [UIFont systemFontOfSize:9.5 weight:UIFontWeightBold];
    eyebrow.textColor = ach_tier_accent(tier);

    UILabel *titleLbl = [UILabel new];
    titleLbl.translatesAutoresizingMaskIntoConstraints = NO;
    titleLbl.text = item.title;
    titleLbl.font = [UIFont systemFontOfSize:14.0 weight:UIFontWeightSemibold];
    titleLbl.textColor = UIColor.whiteColor;
    titleLbl.lineBreakMode = NSLineBreakByTruncatingTail;

    UILabel *descLbl = [UILabel new];
    descLbl.translatesAutoresizingMaskIntoConstraints = NO;
    descLbl.text = item.desc;
    descLbl.font = [UIFont systemFontOfSize:11.0 weight:UIFontWeightRegular];
    descLbl.textColor = [UIColor colorWithWhite:0.82 alpha:1.0];
    descLbl.lineBreakMode = NSLineBreakByTruncatingTail;
    descLbl.hidden = (item.desc.length == 0);

    UIStackView *textStack = [[UIStackView alloc] initWithArrangedSubviews:@[eyebrow, titleLbl, descLbl]];
    textStack.axis = UILayoutConstraintAxisVertical;
    textStack.spacing = 1.5;
    textStack.translatesAutoresizingMaskIntoConstraints = NO;

    UILabel *pctLbl = [UILabel new];
    pctLbl.translatesAutoresizingMaskIntoConstraints = NO;
    pctLbl.font = [UIFont monospacedDigitSystemFontOfSize:11.0 weight:UIFontWeightBold];
    pctLbl.textAlignment = NSTextAlignmentCenter;
    pctLbl.textColor = ach_tier_accent(tier);
    pctLbl.backgroundColor = ach_tier_bg(tier);
    pctLbl.layer.cornerRadius = 7.0;
    pctLbl.layer.borderWidth = 0.75;
    pctLbl.layer.borderColor = ach_tier_border(tier).CGColor;
    pctLbl.clipsToBounds = YES;
    if (item.globalPct > 0.0f) {
        pctLbl.text = [NSString stringWithFormat:@" %.1f%% ", item.globalPct];
        pctLbl.hidden = NO;
    } else {
        pctLbl.hidden = YES;
    }
    [pctLbl setContentCompressionResistancePriority:UILayoutPriorityRequired forAxis:UILayoutConstraintAxisHorizontal];
    [pctLbl setContentHuggingPriority:UILayoutPriorityRequired forAxis:UILayoutConstraintAxisHorizontal];

    UIView *cv = pill.contentView;
    [cv addSubview:iconBox];
    [cv addSubview:textStack];
    [cv addSubview:pctLbl];
    [win addSubview:shadowWrap];

    CGFloat iconInset = iconImg ? 0.0 : 9.0;
    [NSLayoutConstraint activateConstraints:@[
        [outerFrame.topAnchor constraintEqualToAnchor:shadowWrap.topAnchor],
        [outerFrame.bottomAnchor constraintEqualToAnchor:shadowWrap.bottomAnchor],
        [outerFrame.leadingAnchor constraintEqualToAnchor:shadowWrap.leadingAnchor],
        [outerFrame.trailingAnchor constraintEqualToAnchor:shadowWrap.trailingAnchor],

        [pill.topAnchor constraintEqualToAnchor:outerFrame.topAnchor constant:1.5],
        [pill.bottomAnchor constraintEqualToAnchor:outerFrame.bottomAnchor constant:-1.5],
        [pill.leadingAnchor constraintEqualToAnchor:outerFrame.leadingAnchor constant:1.5],
        [pill.trailingAnchor constraintEqualToAnchor:outerFrame.trailingAnchor constant:-1.5],

        [shadowWrap.centerXAnchor constraintEqualToAnchor:win.safeAreaLayoutGuide.centerXAnchor],
        [shadowWrap.topAnchor constraintEqualToAnchor:win.safeAreaLayoutGuide.topAnchor constant:10.0],
        [shadowWrap.widthAnchor constraintGreaterThanOrEqualToConstant:260.0],
        [shadowWrap.widthAnchor constraintLessThanOrEqualToConstant:370.0],
        [shadowWrap.leadingAnchor constraintGreaterThanOrEqualToAnchor:win.safeAreaLayoutGuide.leadingAnchor constant:14.0],
        [shadowWrap.trailingAnchor constraintLessThanOrEqualToAnchor:win.safeAreaLayoutGuide.trailingAnchor constant:-14.0],

        [iconBox.leadingAnchor constraintEqualToAnchor:cv.leadingAnchor constant:10.0],
        [iconBox.centerYAnchor constraintEqualToAnchor:cv.centerYAnchor],
        [iconBox.widthAnchor constraintEqualToConstant:42.0],
        [iconBox.heightAnchor constraintEqualToConstant:42.0],

        [iconView.topAnchor constraintEqualToAnchor:iconBox.topAnchor constant:iconInset],
        [iconView.bottomAnchor constraintEqualToAnchor:iconBox.bottomAnchor constant:-iconInset],
        [iconView.leadingAnchor constraintEqualToAnchor:iconBox.leadingAnchor constant:iconInset],
        [iconView.trailingAnchor constraintEqualToAnchor:iconBox.trailingAnchor constant:-iconInset],

        [textStack.leadingAnchor constraintEqualToAnchor:iconBox.trailingAnchor constant:10.0],
        [textStack.topAnchor constraintEqualToAnchor:cv.topAnchor constant:9.0],
        [textStack.bottomAnchor constraintEqualToAnchor:cv.bottomAnchor constant:-9.0],

        [pctLbl.leadingAnchor constraintEqualToAnchor:textStack.trailingAnchor constant:8.0],
        [pctLbl.trailingAnchor constraintEqualToAnchor:cv.trailingAnchor constant:-12.0],
        [pctLbl.centerYAnchor constraintEqualToAnchor:cv.centerYAnchor],
        [pctLbl.heightAnchor constraintEqualToConstant:22.0],
    ]];

    shadowWrap.alpha = 0.0;
    shadowWrap.transform = CGAffineTransformMakeTranslation(0, -48.0);

    UINotificationFeedbackGenerator *fb = [UINotificationFeedbackGenerator new];
    [fb notificationOccurred:UINotificationFeedbackTypeSuccess];
    ach_play_chime();

    [UIView animateWithDuration:0.42 delay:0.0 usingSpringWithDamping:0.82 initialSpringVelocity:0.4
                        options:UIViewAnimationOptionCurveEaseOut animations:^{
        shadowWrap.alpha = 1.0;
        shadowWrap.transform = CGAffineTransformIdentity;
    } completion:^(BOOL finished) {
        (void)finished;
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(3.4 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
            [UIView animateWithDuration:0.30 delay:0.0 options:UIViewAnimationOptionCurveEaseIn animations:^{
                shadowWrap.alpha = 0.0;
                shadowWrap.transform = CGAffineTransformMakeTranslation(0, -34.0);
            } completion:^(BOOL done) {
                (void)done;
                [shadowWrap removeFromSuperview];
                dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.18 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
                    [self showNext];
                });
            }];
        });
    }];
}

@end

// Strong implementation of front_achievement_unlocked declared in achievements.h
void front_achievement_unlocked(const char *id, const char *title, const char *desc, float global_pct) {
    NSString *aid = id ? [NSString stringWithUTF8String:id] : @"";
    NSString *t   = title ? [NSString stringWithUTF8String:title] : @"Achievement";
    NSString *d   = desc ? [NSString stringWithUTF8String:desc] : @"";
    dispatch_async(dispatch_get_main_queue(), ^{
        [[DmAchToastManager shared] enqueueId:aid title:t desc:d pct:global_pct];
    });
}

// ---------- Circular Progress Ring View ----------

@interface DmRingView : UIView
@property (strong) CAShapeLayer *trackLayer;
@property (strong) CAShapeLayer *fillLayer;
@property (nonatomic) float progress;
@end

@implementation DmRingView
- (instancetype)initWithFrame:(CGRect)f {
    if ((self = [super initWithFrame:f])) {
        _trackLayer = [CAShapeLayer layer];
        _trackLayer.fillColor = UIColor.clearColor.CGColor;
        _trackLayer.strokeColor = [UIColor colorWithWhite:1.0 alpha:0.13].CGColor;
        _trackLayer.lineWidth = 4.5;
        [self.layer addSublayer:_trackLayer];

        _fillLayer = [CAShapeLayer layer];
        _fillLayer.fillColor = UIColor.clearColor.CGColor;
        _fillLayer.strokeColor = [UIColor colorWithRed:0.98 green:0.78 blue:0.25 alpha:1.0].CGColor;
        _fillLayer.lineWidth = 4.5;
        _fillLayer.lineCap = kCALineCapRound;
        _fillLayer.strokeEnd = 0.0;
        [self.layer addSublayer:_fillLayer];
    }
    return self;
}
- (void)layoutSubviews {
    [super layoutSubviews];
    CGPoint c = CGPointMake(CGRectGetMidX(self.bounds), CGRectGetMidY(self.bounds));
    CGFloat r = MIN(self.bounds.size.width, self.bounds.size.height) * 0.5 - 3.0;
    UIBezierPath *p = [UIBezierPath bezierPathWithArcCenter:c radius:MAX(r, 1.0)
                                                 startAngle:-M_PI_2 endAngle:(M_PI * 1.5) clockwise:YES];
    _trackLayer.path = p.CGPath;
    _fillLayer.path = p.CGPath;
    _fillLayer.strokeEnd = _progress;
}
- (void)setProgress:(float)progress {
    _progress = MAX(0.0f, MIN(1.0f, progress));
    _fillLayer.strokeEnd = _progress;
}
@end

// ---------- Achievement Grid Card Cell ----------

@interface DmAchCardCell : UICollectionViewCell
@property (strong) UIView *cardBg;
@property (strong) DmRarityFrameView *iconFrame;
@property (strong) UIImageView *iconView;
@property (strong) UIVisualEffectView *blurMask;
@property (strong) UIImageView *lockOverlay;
@property (strong) UILabel *titleLabel;
@property (strong) UILabel *descLabel;
@property (strong) UILabel *tierBadge;
@property (strong) UILabel *revealedTag;
@end

@implementation DmAchCardCell
- (instancetype)initWithFrame:(CGRect)f {
    if ((self = [super initWithFrame:f])) {
        _cardBg = [UIView new];
        _cardBg.translatesAutoresizingMaskIntoConstraints = NO;
        _cardBg.layer.cornerRadius = 13.0;
        _cardBg.layer.borderWidth = 1.0;
        _cardBg.clipsToBounds = YES;

        _iconFrame = [DmRarityFrameView new];
        _iconFrame.translatesAutoresizingMaskIntoConstraints = NO;

        _iconView = [UIImageView new];
        _iconView.translatesAutoresizingMaskIntoConstraints = NO;
        _iconView.layer.cornerRadius = 8.0;
        _iconView.clipsToBounds = YES;
        _iconView.backgroundColor = [UIColor colorWithWhite:0.08 alpha:1.0];
        [_iconFrame addSubview:_iconView];

        _blurMask = [[UIVisualEffectView alloc] initWithEffect:[UIBlurEffect effectWithStyle:UIBlurEffectStyleDark]];
        _blurMask.translatesAutoresizingMaskIntoConstraints = NO;
        _blurMask.layer.cornerRadius = 8.0;
        _blurMask.clipsToBounds = YES;
        _blurMask.alpha = 0.92;
        _blurMask.hidden = YES;
        [_iconFrame addSubview:_blurMask];

        _lockOverlay = [[UIImageView alloc] initWithImage:[UIImage systemImageNamed:@"lock.fill"]];
        _lockOverlay.translatesAutoresizingMaskIntoConstraints = NO;
        _lockOverlay.tintColor = [UIColor colorWithWhite:0.85 alpha:0.95];
        _lockOverlay.contentMode = UIViewContentModeScaleAspectFit;
        _lockOverlay.hidden = YES;
        [_iconFrame addSubview:_lockOverlay];

        _titleLabel = [UILabel new];
        _titleLabel.translatesAutoresizingMaskIntoConstraints = NO;
        _titleLabel.font = [UIFont systemFontOfSize:13.0 weight:UIFontWeightSemibold];
        _titleLabel.lineBreakMode = NSLineBreakByTruncatingTail;

        _descLabel = [UILabel new];
        _descLabel.translatesAutoresizingMaskIntoConstraints = NO;
        _descLabel.font = [UIFont systemFontOfSize:11.0 weight:UIFontWeightRegular];
        _descLabel.lineBreakMode = NSLineBreakByTruncatingTail;

        _tierBadge = [UILabel new];
        _tierBadge.translatesAutoresizingMaskIntoConstraints = NO;
        _tierBadge.font = [UIFont monospacedDigitSystemFontOfSize:9.5 weight:UIFontWeightBold];
        _tierBadge.layer.cornerRadius = 5.0;
        _tierBadge.layer.borderWidth = 0.75;
        _tierBadge.clipsToBounds = YES;
        [_tierBadge setContentHuggingPriority:UILayoutPriorityRequired forAxis:UILayoutConstraintAxisHorizontal];

        _revealedTag = [UILabel new];
        _revealedTag.translatesAutoresizingMaskIntoConstraints = NO;
        _revealedTag.text = @"Revealed";
        _revealedTag.font = [UIFont systemFontOfSize:9.5 weight:UIFontWeightMedium];
        _revealedTag.textColor = [UIColor colorWithRed:1.0 green:0.84 blue:0.35 alpha:0.85];
        _revealedTag.hidden = YES;

        UIStackView *metaRow = [[UIStackView alloc] initWithArrangedSubviews:@[_tierBadge, _revealedTag, [UIView new]]];
        metaRow.axis = UILayoutConstraintAxisHorizontal;
        metaRow.spacing = 6.0;
        metaRow.alignment = UIStackViewAlignmentCenter;
        metaRow.translatesAutoresizingMaskIntoConstraints = NO;

        UIStackView *textStack = [[UIStackView alloc] initWithArrangedSubviews:@[_titleLabel, _descLabel, metaRow]];
        textStack.axis = UILayoutConstraintAxisVertical;
        textStack.spacing = 2.5;
        textStack.translatesAutoresizingMaskIntoConstraints = NO;

        [self.contentView addSubview:_cardBg];
        [_cardBg addSubview:_iconFrame];
        [_cardBg addSubview:textStack];

        [NSLayoutConstraint activateConstraints:@[
            [_cardBg.topAnchor constraintEqualToAnchor:self.contentView.topAnchor],
            [_cardBg.bottomAnchor constraintEqualToAnchor:self.contentView.bottomAnchor],
            [_cardBg.leadingAnchor constraintEqualToAnchor:self.contentView.leadingAnchor],
            [_cardBg.trailingAnchor constraintEqualToAnchor:self.contentView.trailingAnchor],

            [_iconFrame.leadingAnchor constraintEqualToAnchor:_cardBg.leadingAnchor constant:9.0],
            [_iconFrame.centerYAnchor constraintEqualToAnchor:_cardBg.centerYAnchor],
            [_iconFrame.widthAnchor constraintEqualToConstant:50.0],
            [_iconFrame.heightAnchor constraintEqualToConstant:50.0],

            [_iconView.topAnchor constraintEqualToAnchor:_iconFrame.topAnchor constant:2.0],
            [_iconView.bottomAnchor constraintEqualToAnchor:_iconFrame.bottomAnchor constant:-2.0],
            [_iconView.leadingAnchor constraintEqualToAnchor:_iconFrame.leadingAnchor constant:2.0],
            [_iconView.trailingAnchor constraintEqualToAnchor:_iconFrame.trailingAnchor constant:-2.0],

            [_blurMask.topAnchor constraintEqualToAnchor:_iconView.topAnchor],
            [_blurMask.bottomAnchor constraintEqualToAnchor:_iconView.bottomAnchor],
            [_blurMask.leadingAnchor constraintEqualToAnchor:_iconView.leadingAnchor],
            [_blurMask.trailingAnchor constraintEqualToAnchor:_iconView.trailingAnchor],

            [_lockOverlay.centerXAnchor constraintEqualToAnchor:_iconFrame.centerXAnchor],
            [_lockOverlay.centerYAnchor constraintEqualToAnchor:_iconFrame.centerYAnchor],
            [_lockOverlay.widthAnchor constraintEqualToConstant:18.0],
            [_lockOverlay.heightAnchor constraintEqualToConstant:18.0],

            [textStack.leadingAnchor constraintEqualToAnchor:_iconFrame.trailingAnchor constant:10.0],
            [textStack.trailingAnchor constraintEqualToAnchor:_cardBg.trailingAnchor constant:-10.0],
            [textStack.centerYAnchor constraintEqualToAnchor:_cardBg.centerYAnchor],

            [_tierBadge.heightAnchor constraintEqualToConstant:17.0],
        ]];
    }
    return self;
}

- (void)setHighlighted:(BOOL)highlighted {
    [super setHighlighted:highlighted];
    [UIView animateWithDuration:0.12 animations:^{
        self.transform = highlighted ? CGAffineTransformMakeScale(0.97, 0.97) : CGAffineTransformIdentity;
    }];
}
@end

// ---------- Landscape-First Achievements View Controller ----------

@interface DmAchievementsVC : UIViewController <UICollectionViewDataSource, UICollectionViewDelegateFlowLayout>
@property (strong) UIView *mainContainer;
@property (strong) UIView *sidebar;
@property (strong) UIView *rightPane;
@property (strong) NSArray<NSLayoutConstraint *> *landscapeConstraints;
@property (strong) NSArray<NSLayoutConstraint *> *portraitConstraints;
@property (nonatomic) BOOL isLandscapeLayout;

// Sidebar widgets
@property (strong) DmRingView *ring;
@property (strong) UILabel *countLabel;
@property (strong) UILabel *pctLabel;
@property (strong) UIStackView *tiersStack;
@property (strong) UISegmentedControl *filterControl;
@property (strong) UIButton *globalHiddenBtn;

// Right pane widgets
@property (strong) UILabel *gridHeaderLabel;
@property (strong) UICollectionView *collectionView;

// Detail modal overlay (tapping any achievement card)
@property (strong) UIView *detailScrim;
@property (strong) UIView *detailCard;
@property (strong) DmRarityFrameView *detIconFrame;
@property (strong) UIImageView *detIconView;
@property (strong) UIVisualEffectView *detBlurMask;
@property (strong) UIImageView *detLockOverlay;
@property (strong) UILabel *detTierPill;
@property (strong) UILabel *detStatusPill;
@property (strong) UILabel *detTitleLabel;
@property (strong) UILabel *detDescLabel;
@property (strong) UIView *detPctSection;
@property (strong) UILabel *detPctValueLabel;
@property (strong) UIProgressView *detPctBar;
@property (strong) UILabel *detMetaLabel;
@property (strong) UIButton *detRevealBtn;

// State
@property (strong) NSArray<NSNumber *> *filteredIndexes;
@property (nonatomic) BOOL globalRevealHidden;
@property (strong) NSMutableSet<NSString *> *revealedIds;
@property (nonatomic) NSInteger selectedAchIndex;
@property (strong) NSDateFormatter *dateFmt;
@end

@implementation DmAchievementsVC

- (void)viewDidLoad {
    [super viewDidLoad];
    self.overrideUserInterfaceStyle = UIUserInterfaceStyleDark;
    self.view.backgroundColor = [UIColor colorWithRed:0.06 green:0.07 blue:0.10 alpha:0.94];
    _revealedIds = [NSMutableSet set];
    _selectedAchIndex = -1;

    _dateFmt = [NSDateFormatter new];
    _dateFmt.dateStyle = NSDateFormatterMediumStyle;
    _dateFmt.timeStyle = NSDateFormatterShortStyle;

    // Blurred full-screen backdrop
    UIVisualEffectView *bgBlur = [[UIVisualEffectView alloc] initWithEffect:[UIBlurEffect effectWithStyle:UIBlurEffectStyleSystemUltraThinMaterialDark]];
    bgBlur.translatesAutoresizingMaskIntoConstraints = NO;
    [self.view addSubview:bgBlur];
    [NSLayoutConstraint activateConstraints:@[
        [bgBlur.topAnchor constraintEqualToAnchor:self.view.topAnchor],
        [bgBlur.bottomAnchor constraintEqualToAnchor:self.view.bottomAnchor],
        [bgBlur.leadingAnchor constraintEqualToAnchor:self.view.leadingAnchor],
        [bgBlur.trailingAnchor constraintEqualToAnchor:self.view.trailingAnchor],
    ]];

    // Safe-area container: guarantees Dynamic Island / camera cutout NEVER clips any side
    _mainContainer = [UIView new];
    _mainContainer.translatesAutoresizingMaskIntoConstraints = NO;
    [self.view addSubview:_mainContainer];

    UILayoutGuide *safe = self.view.safeAreaLayoutGuide;
    [NSLayoutConstraint activateConstraints:@[
        [_mainContainer.topAnchor constraintEqualToAnchor:safe.topAnchor constant:8.0],
        [_mainContainer.bottomAnchor constraintEqualToAnchor:safe.bottomAnchor constant:-8.0],
        [_mainContainer.leadingAnchor constraintEqualToAnchor:safe.leadingAnchor constant:10.0],
        [_mainContainer.trailingAnchor constraintEqualToAnchor:safe.trailingAnchor constant:-10.0],
    ]];

    [self buildSidebar];
    [self buildRightPane];
    [self buildDetailOverlay];

    // Adaptive layout constraints (Landscape Split vs Portrait Stacked)
    _landscapeConstraints = @[
        [_sidebar.topAnchor constraintEqualToAnchor:_mainContainer.topAnchor],
        [_sidebar.bottomAnchor constraintEqualToAnchor:_mainContainer.bottomAnchor],
        [_sidebar.leadingAnchor constraintEqualToAnchor:_mainContainer.leadingAnchor],
        [_sidebar.widthAnchor constraintEqualToConstant:218.0],

        [_rightPane.topAnchor constraintEqualToAnchor:_mainContainer.topAnchor],
        [_rightPane.bottomAnchor constraintEqualToAnchor:_mainContainer.bottomAnchor],
        [_rightPane.leadingAnchor constraintEqualToAnchor:_sidebar.trailingAnchor constant:12.0],
        [_rightPane.trailingAnchor constraintEqualToAnchor:_mainContainer.trailingAnchor],
    ];
    _portraitConstraints = @[
        [_sidebar.topAnchor constraintEqualToAnchor:_mainContainer.topAnchor],
        [_sidebar.leadingAnchor constraintEqualToAnchor:_mainContainer.leadingAnchor],
        [_sidebar.trailingAnchor constraintEqualToAnchor:_mainContainer.trailingAnchor],

        [_rightPane.topAnchor constraintEqualToAnchor:_sidebar.bottomAnchor constant:12.0],
        [_rightPane.bottomAnchor constraintEqualToAnchor:_mainContainer.bottomAnchor],
        [_rightPane.leadingAnchor constraintEqualToAnchor:_mainContainer.leadingAnchor],
        [_rightPane.trailingAnchor constraintEqualToAnchor:_mainContainer.trailingAnchor],
    ];

    [self updateOrientationLayoutForSize:self.view.bounds.size];
    [self reloadData];
}

- (void)viewDidLayoutSubviews {
    [super viewDidLayoutSubviews];
    [self updateOrientationLayoutForSize:self.view.bounds.size];
    [_collectionView.collectionViewLayout invalidateLayout];
}

- (void)updateOrientationLayoutForSize:(CGSize)sz {
    BOOL landscape = (sz.width > sz.height);
    if (_isLandscapeLayout == landscape && (_landscapeConstraints.firstObject.active || _portraitConstraints.firstObject.active)) return;
    _isLandscapeLayout = landscape;
    if (landscape) {
        [NSLayoutConstraint deactivateConstraints:_portraitConstraints];
        [NSLayoutConstraint activateConstraints:_landscapeConstraints];
    } else {
        [NSLayoutConstraint deactivateConstraints:_landscapeConstraints];
        [NSLayoutConstraint activateConstraints:_portraitConstraints];
    }
}

- (void)buildSidebar {
    _sidebar = [UIView new];
    _sidebar.translatesAutoresizingMaskIntoConstraints = NO;
    _sidebar.backgroundColor = [UIColor colorWithWhite:1.0 alpha:0.05];
    _sidebar.layer.cornerRadius = 18.0;
    _sidebar.layer.borderWidth = 1.0;
    _sidebar.layer.borderColor = [UIColor colorWithWhite:1.0 alpha:0.10].CGColor;
    [_mainContainer addSubview:_sidebar];

    const char *gname = dm_ach_game_name();
    UILabel *gameLbl = [UILabel new];
    gameLbl.translatesAutoresizingMaskIntoConstraints = NO;
    gameLbl.text = [(gname && *gname) ? [NSString stringWithUTF8String:gname] : @"Game" uppercaseString];
    gameLbl.font = [UIFont systemFontOfSize:10.0 weight:UIFontWeightBold];
    gameLbl.textColor = [UIColor colorWithWhite:0.55 alpha:1.0];

    UILabel *hdrLbl = [UILabel new];
    hdrLbl.translatesAutoresizingMaskIntoConstraints = NO;
    hdrLbl.text = @"Achievements";
    hdrLbl.font = [UIFont systemFontOfSize:16.5 weight:UIFontWeightBold];
    hdrLbl.textColor = UIColor.whiteColor;

    // Progress card (ring + counts)
    UIView *progCard = [UIView new];
    progCard.translatesAutoresizingMaskIntoConstraints = NO;
    progCard.backgroundColor = [UIColor colorWithWhite:0.0 alpha:0.28];
    progCard.layer.cornerRadius = 12.0;
    progCard.layer.borderWidth = 1.0;
    progCard.layer.borderColor = [UIColor colorWithWhite:1.0 alpha:0.06].CGColor;

    _ring = [DmRingView new];
    _ring.translatesAutoresizingMaskIntoConstraints = NO;
    [progCard addSubview:_ring];

    _countLabel = [UILabel new];
    _countLabel.translatesAutoresizingMaskIntoConstraints = NO;
    _countLabel.font = [UIFont monospacedDigitSystemFontOfSize:15.0 weight:UIFontWeightBold];
    _countLabel.textColor = UIColor.whiteColor;

    _pctLabel = [UILabel new];
    _pctLabel.translatesAutoresizingMaskIntoConstraints = NO;
    _pctLabel.font = [UIFont systemFontOfSize:11.0 weight:UIFontWeightMedium];
    _pctLabel.textColor = [UIColor colorWithRed:1.0 green:0.84 blue:0.35 alpha:0.95];

    UIStackView *progText = [[UIStackView alloc] initWithArrangedSubviews:@[_countLabel, _pctLabel]];
    progText.axis = UILayoutConstraintAxisVertical;
    progText.spacing = 1.5;
    progText.translatesAutoresizingMaskIntoConstraints = NO;
    [progCard addSubview:progText];

    [NSLayoutConstraint activateConstraints:@[
        [_ring.leadingAnchor constraintEqualToAnchor:progCard.leadingAnchor constant:10.0],
        [_ring.centerYAnchor constraintEqualToAnchor:progCard.centerYAnchor],
        [_ring.widthAnchor constraintEqualToConstant:44.0],
        [_ring.heightAnchor constraintEqualToConstant:44.0],
        [progCard.heightAnchor constraintEqualToConstant:60.0],

        [progText.leadingAnchor constraintEqualToAnchor:_ring.trailingAnchor constant:10.0],
        [progText.trailingAnchor constraintEqualToAnchor:progCard.trailingAnchor constant:-10.0],
        [progText.centerYAnchor constraintEqualToAnchor:progCard.centerYAnchor],
    ]];

    // Rarity tier counters row (populated dynamically in reloadData)
    _tiersStack = [UIStackView new];
    _tiersStack.translatesAutoresizingMaskIntoConstraints = NO;
    _tiersStack.axis = UILayoutConstraintAxisHorizontal;
    _tiersStack.distribution = UIStackViewDistributionFillEqually;
    _tiersStack.spacing = 5.0;

    // Filter segmented control
    _filterControl = [[UISegmentedControl alloc] initWithItems:@[@"All", @"Earned", @"Locked"]];
    _filterControl.translatesAutoresizingMaskIntoConstraints = NO;
    _filterControl.selectedSegmentIndex = 0;
    [_filterControl addTarget:self action:@selector(reloadData) forControlEvents:UIControlEventValueChanged];

    // Show Hidden / Hide Spoilers toggle button
    _globalHiddenBtn = [UIButton buttonWithType:UIButtonTypeSystem];
    _globalHiddenBtn.translatesAutoresizingMaskIntoConstraints = NO;
    _globalHiddenBtn.backgroundColor = [UIColor colorWithWhite:1.0 alpha:0.08];
    _globalHiddenBtn.layer.cornerRadius = 9.0;
    _globalHiddenBtn.layer.borderWidth = 1.0;
    _globalHiddenBtn.layer.borderColor = [UIColor colorWithWhite:1.0 alpha:0.12].CGColor;
    _globalHiddenBtn.titleLabel.font = [UIFont systemFontOfSize:12.0 weight:UIFontWeightSemibold];
    [_globalHiddenBtn setTitleColor:UIColor.whiteColor forState:UIControlStateNormal];
    _globalHiddenBtn.tintColor = [UIColor colorWithRed:1.0 green:0.84 blue:0.35 alpha:1.0];
    [_globalHiddenBtn addTarget:self action:@selector(toggleGlobalHidden) forControlEvents:UIControlEventTouchUpInside];

    // Bottom hint + Reset button
    UILabel *tapHint = [UILabel new];
    tapHint.translatesAutoresizingMaskIntoConstraints = NO;
    tapHint.text = @"Tap card for details";
    tapHint.font = [UIFont systemFontOfSize:10.5];
    tapHint.textColor = [UIColor colorWithWhite:0.45 alpha:1.0];

    UIButton *resetBtn = [UIButton buttonWithType:UIButtonTypeSystem];
    resetBtn.translatesAutoresizingMaskIntoConstraints = NO;
    [resetBtn setTitle:@"Reset" forState:UIControlStateNormal];
    [resetBtn setTitleColor:[UIColor colorWithRed:1.0 green:0.45 blue:0.45 alpha:0.9] forState:UIControlStateNormal];
    resetBtn.titleLabel.font = [UIFont systemFontOfSize:11.0 weight:UIFontWeightSemibold];
    [resetBtn addTarget:self action:@selector(confirmReset) forControlEvents:UIControlEventTouchUpInside];

    UIView *footerRow = [UIView new];
    footerRow.translatesAutoresizingMaskIntoConstraints = NO;
    [footerRow addSubview:tapHint];
    [footerRow addSubview:resetBtn];
    [NSLayoutConstraint activateConstraints:@[
        [tapHint.leadingAnchor constraintEqualToAnchor:footerRow.leadingAnchor constant:2.0],
        [tapHint.centerYAnchor constraintEqualToAnchor:footerRow.centerYAnchor],
        [resetBtn.trailingAnchor constraintEqualToAnchor:footerRow.trailingAnchor constant:-2.0],
        [resetBtn.topAnchor constraintEqualToAnchor:footerRow.topAnchor],
        [resetBtn.bottomAnchor constraintEqualToAnchor:footerRow.bottomAnchor],
    ]];

    UIView *spacer = [UIView new];
    spacer.translatesAutoresizingMaskIntoConstraints = NO;
    [spacer setContentHuggingPriority:UILayoutPriorityDefaultLow forAxis:UILayoutConstraintAxisVertical];

    UIStackView *sideStack = [[UIStackView alloc] initWithArrangedSubviews:@[
        gameLbl, hdrLbl, progCard, _tiersStack, _filterControl, spacer, _globalHiddenBtn, footerRow
    ]];
    sideStack.axis = UILayoutConstraintAxisVertical;
    sideStack.spacing = 8.0;
    [sideStack setCustomSpacing:2.0 afterView:gameLbl];
    [sideStack setCustomSpacing:6.0 afterView:_globalHiddenBtn];
    sideStack.translatesAutoresizingMaskIntoConstraints = NO;
    [_sidebar addSubview:sideStack];

    [NSLayoutConstraint activateConstraints:@[
        [sideStack.topAnchor constraintEqualToAnchor:_sidebar.topAnchor constant:12.0],
        [sideStack.bottomAnchor constraintEqualToAnchor:_sidebar.bottomAnchor constant:-10.0],
        [sideStack.leadingAnchor constraintEqualToAnchor:_sidebar.leadingAnchor constant:12.0],
        [sideStack.trailingAnchor constraintEqualToAnchor:_sidebar.trailingAnchor constant:-12.0],
        [_globalHiddenBtn.heightAnchor constraintEqualToConstant:32.0],
    ]];
}

- (void)buildRightPane {
    _rightPane = [UIView new];
    _rightPane.translatesAutoresizingMaskIntoConstraints = NO;
    [_mainContainer addSubview:_rightPane];

    UIView *topBar = [UIView new];
    topBar.translatesAutoresizingMaskIntoConstraints = NO;
    [_rightPane addSubview:topBar];

    _gridHeaderLabel = [UILabel new];
    _gridHeaderLabel.translatesAutoresizingMaskIntoConstraints = NO;
    _gridHeaderLabel.font = [UIFont systemFontOfSize:12.0 weight:UIFontWeightSemibold];
    _gridHeaderLabel.textColor = [UIColor colorWithWhite:0.62 alpha:1.0];
    [topBar addSubview:_gridHeaderLabel];

    // Clean top-right X close button (clearly dismisses the Achievements screen)
    UIButton *closeBtn = [UIButton buttonWithType:UIButtonTypeSystem];
    closeBtn.translatesAutoresizingMaskIntoConstraints = NO;
    closeBtn.backgroundColor = [UIColor colorWithWhite:1.0 alpha:0.12];
    closeBtn.layer.cornerRadius = 16.0;
    closeBtn.layer.borderWidth = 1.0;
    closeBtn.layer.borderColor = [UIColor colorWithWhite:1.0 alpha:0.16].CGColor;
    UIImageSymbolConfiguration *cfg = [UIImageSymbolConfiguration configurationWithPointSize:13.0 weight:UIImageSymbolWeightBold];
    [closeBtn setImage:[UIImage systemImageNamed:@"xmark" withConfiguration:cfg] forState:UIControlStateNormal];
    closeBtn.tintColor = [UIColor colorWithWhite:0.92 alpha:1.0];
    closeBtn.accessibilityLabel = @"Close Achievements";
    [closeBtn addTarget:self action:@selector(closeSelf) forControlEvents:UIControlEventTouchUpInside];
    [topBar addSubview:closeBtn];

    UICollectionViewFlowLayout *layout = [UICollectionViewFlowLayout new];
    layout.minimumInteritemSpacing = 8.0;
    layout.minimumLineSpacing = 8.0;

    _collectionView = [[UICollectionView alloc] initWithFrame:CGRectZero collectionViewLayout:layout];
    _collectionView.translatesAutoresizingMaskIntoConstraints = NO;
    _collectionView.backgroundColor = UIColor.clearColor;
    _collectionView.alwaysBounceVertical = YES;
    _collectionView.showsVerticalScrollIndicator = YES;
    _collectionView.dataSource = self;
    _collectionView.delegate = self;
    [_collectionView registerClass:DmAchCardCell.class forCellWithReuseIdentifier:@"card"];
    [_rightPane addSubview:_collectionView];

    [NSLayoutConstraint activateConstraints:@[
        [topBar.topAnchor constraintEqualToAnchor:_rightPane.topAnchor],
        [topBar.leadingAnchor constraintEqualToAnchor:_rightPane.leadingAnchor],
        [topBar.trailingAnchor constraintEqualToAnchor:_rightPane.trailingAnchor],
        [topBar.heightAnchor constraintEqualToConstant:34.0],

        [_gridHeaderLabel.leadingAnchor constraintEqualToAnchor:topBar.leadingAnchor constant:2.0],
        [_gridHeaderLabel.centerYAnchor constraintEqualToAnchor:topBar.centerYAnchor],

        [closeBtn.trailingAnchor constraintEqualToAnchor:topBar.trailingAnchor],
        [closeBtn.centerYAnchor constraintEqualToAnchor:topBar.centerYAnchor],
        [closeBtn.widthAnchor constraintEqualToConstant:32.0],
        [closeBtn.heightAnchor constraintEqualToConstant:32.0],

        [_collectionView.topAnchor constraintEqualToAnchor:topBar.bottomAnchor constant:6.0],
        [_collectionView.bottomAnchor constraintEqualToAnchor:_rightPane.bottomAnchor],
        [_collectionView.leadingAnchor constraintEqualToAnchor:_rightPane.leadingAnchor],
        [_collectionView.trailingAnchor constraintEqualToAnchor:_rightPane.trailingAnchor],
    ]];
}

- (void)buildDetailOverlay {
    _detailScrim = [UIView new];
    _detailScrim.translatesAutoresizingMaskIntoConstraints = NO;
    _detailScrim.backgroundColor = [UIColor colorWithWhite:0.0 alpha:0.68];
    _detailScrim.hidden = YES;
    _detailScrim.alpha = 0.0;
    UITapGestureRecognizer *bgTap = [[UITapGestureRecognizer alloc] initWithTarget:self action:@selector(scrimTapped:)];
    [_detailScrim addGestureRecognizer:bgTap];
    [self.view addSubview:_detailScrim];

    _detailCard = [UIView new];
    _detailCard.translatesAutoresizingMaskIntoConstraints = NO;
    _detailCard.backgroundColor = [UIColor colorWithRed:0.09 green:0.11 blue:0.15 alpha:0.98];
    _detailCard.layer.cornerRadius = 20.0;
    _detailCard.layer.borderWidth = 1.0;
    _detailCard.layer.borderColor = [UIColor colorWithWhite:1.0 alpha:0.16].CGColor;
    _detailCard.layer.shadowColor = UIColor.blackColor.CGColor;
    _detailCard.layer.shadowOpacity = 0.55f;
    _detailCard.layer.shadowRadius = 22.0f;
    [_detailScrim addSubview:_detailCard];

    _detIconFrame = [DmRarityFrameView new];
    _detIconFrame.translatesAutoresizingMaskIntoConstraints = NO;

    _detIconView = [UIImageView new];
    _detIconView.translatesAutoresizingMaskIntoConstraints = NO;
    _detIconView.layer.cornerRadius = 11.0;
    _detIconView.clipsToBounds = YES;
    _detIconView.backgroundColor = [UIColor colorWithWhite:0.08 alpha:1.0];
    [_detIconFrame addSubview:_detIconView];

    _detBlurMask = [[UIVisualEffectView alloc] initWithEffect:[UIBlurEffect effectWithStyle:UIBlurEffectStyleDark]];
    _detBlurMask.translatesAutoresizingMaskIntoConstraints = NO;
    _detBlurMask.layer.cornerRadius = 11.0;
    _detBlurMask.clipsToBounds = YES;
    _detBlurMask.alpha = 0.92;
    _detBlurMask.hidden = YES;
    [_detIconFrame addSubview:_detBlurMask];

    _detLockOverlay = [[UIImageView alloc] initWithImage:[UIImage systemImageNamed:@"lock.fill"]];
    _detLockOverlay.translatesAutoresizingMaskIntoConstraints = NO;
    _detLockOverlay.tintColor = [UIColor colorWithWhite:0.90 alpha:0.95];
    _detLockOverlay.contentMode = UIViewContentModeScaleAspectFit;
    _detLockOverlay.hidden = YES;
    [_detIconFrame addSubview:_detLockOverlay];

    _detTierPill = [UILabel new];
    _detTierPill.translatesAutoresizingMaskIntoConstraints = NO;
    _detTierPill.font = [UIFont systemFontOfSize:10.5 weight:UIFontWeightBold];
    _detTierPill.layer.cornerRadius = 9.0;
    _detTierPill.layer.borderWidth = 0.85;
    _detTierPill.clipsToBounds = YES;

    _detStatusPill = [UILabel new];
    _detStatusPill.translatesAutoresizingMaskIntoConstraints = NO;
    _detStatusPill.font = [UIFont systemFontOfSize:10.5 weight:UIFontWeightSemibold];
    _detStatusPill.layer.cornerRadius = 9.0;
    _detStatusPill.layer.borderWidth = 0.85;
    _detStatusPill.clipsToBounds = YES;

    UIStackView *pills = [[UIStackView alloc] initWithArrangedSubviews:@[_detTierPill, _detStatusPill, [UIView new]]];
    pills.axis = UILayoutConstraintAxisHorizontal;
    pills.spacing = 6.0;
    pills.translatesAutoresizingMaskIntoConstraints = NO;

    _detTitleLabel = [UILabel new];
    _detTitleLabel.translatesAutoresizingMaskIntoConstraints = NO;
    _detTitleLabel.font = [UIFont systemFontOfSize:17.5 weight:UIFontWeightBold];
    _detTitleLabel.textColor = UIColor.whiteColor;
    _detTitleLabel.numberOfLines = 0;

    _detDescLabel = [UILabel new];
    _detDescLabel.translatesAutoresizingMaskIntoConstraints = NO;
    _detDescLabel.font = [UIFont systemFontOfSize:13.0 weight:UIFontWeightRegular];
    _detDescLabel.textColor = [UIColor colorWithWhite:0.78 alpha:1.0];
    _detDescLabel.numberOfLines = 0;

    UIStackView *headText = [[UIStackView alloc] initWithArrangedSubviews:@[pills, _detTitleLabel, _detDescLabel]];
    headText.axis = UILayoutConstraintAxisVertical;
    headText.spacing = 5.0;
    headText.translatesAutoresizingMaskIntoConstraints = NO;

    UIView *topRow = [UIView new];
    topRow.translatesAutoresizingMaskIntoConstraints = NO;
    [topRow addSubview:_detIconFrame];
    [topRow addSubview:headText];

    [NSLayoutConstraint activateConstraints:@[
        [_detIconFrame.topAnchor constraintEqualToAnchor:topRow.topAnchor],
        [_detIconFrame.leadingAnchor constraintEqualToAnchor:topRow.leadingAnchor],
        [_detIconFrame.widthAnchor constraintEqualToConstant:76.0],
        [_detIconFrame.heightAnchor constraintEqualToConstant:76.0],
        [_detIconFrame.bottomAnchor constraintLessThanOrEqualToAnchor:topRow.bottomAnchor],

        [_detIconView.topAnchor constraintEqualToAnchor:_detIconFrame.topAnchor constant:2.5],
        [_detIconView.bottomAnchor constraintEqualToAnchor:_detIconFrame.bottomAnchor constant:-2.5],
        [_detIconView.leadingAnchor constraintEqualToAnchor:_detIconFrame.leadingAnchor constant:2.5],
        [_detIconView.trailingAnchor constraintEqualToAnchor:_detIconFrame.trailingAnchor constant:-2.5],

        [_detBlurMask.topAnchor constraintEqualToAnchor:_detIconView.topAnchor],
        [_detBlurMask.bottomAnchor constraintEqualToAnchor:_detIconView.bottomAnchor],
        [_detBlurMask.leadingAnchor constraintEqualToAnchor:_detIconView.leadingAnchor],
        [_detBlurMask.trailingAnchor constraintEqualToAnchor:_detIconView.trailingAnchor],

        [_detLockOverlay.centerXAnchor constraintEqualToAnchor:_detIconFrame.centerXAnchor],
        [_detLockOverlay.centerYAnchor constraintEqualToAnchor:_detIconFrame.centerYAnchor],
        [_detLockOverlay.widthAnchor constraintEqualToConstant:26.0],
        [_detLockOverlay.heightAnchor constraintEqualToConstant:26.0],

        [headText.topAnchor constraintEqualToAnchor:topRow.topAnchor],
        [headText.leadingAnchor constraintEqualToAnchor:_detIconFrame.trailingAnchor constant:14.0],
        [headText.trailingAnchor constraintEqualToAnchor:topRow.trailingAnchor],
        [headText.bottomAnchor constraintEqualToAnchor:topRow.bottomAnchor],

        [_detTierPill.heightAnchor constraintEqualToConstant:20.0],
        [_detStatusPill.heightAnchor constraintEqualToConstant:20.0],
    ]];

    // Global Steam % progress bar section
    _detPctSection = [UIView new];
    _detPctSection.translatesAutoresizingMaskIntoConstraints = NO;

    UIView *divider = [UIView new];
    divider.translatesAutoresizingMaskIntoConstraints = NO;
    divider.backgroundColor = [UIColor colorWithWhite:1.0 alpha:0.10];
    [_detPctSection addSubview:divider];

    UILabel *pctTitle = [UILabel new];
    pctTitle.translatesAutoresizingMaskIntoConstraints = NO;
    pctTitle.text = @"Global Steam players unlocked";
    pctTitle.font = [UIFont systemFontOfSize:11.5];
    pctTitle.textColor = [UIColor colorWithWhite:0.58 alpha:1.0];
    [_detPctSection addSubview:pctTitle];

    _detPctValueLabel = [UILabel new];
    _detPctValueLabel.translatesAutoresizingMaskIntoConstraints = NO;
    _detPctValueLabel.font = [UIFont monospacedDigitSystemFontOfSize:12.0 weight:UIFontWeightBold];
    _detPctValueLabel.textColor = UIColor.whiteColor;
    [_detPctSection addSubview:_detPctValueLabel];

    _detPctBar = [[UIProgressView alloc] initWithProgressViewStyle:UIProgressViewStyleDefault];
    _detPctBar.translatesAutoresizingMaskIntoConstraints = NO;
    _detPctBar.trackTintColor = [UIColor colorWithWhite:1.0 alpha:0.12];
    _detPctBar.layer.cornerRadius = 3.0;
    _detPctBar.clipsToBounds = YES;
    [_detPctSection addSubview:_detPctBar];

    [NSLayoutConstraint activateConstraints:@[
        [divider.topAnchor constraintEqualToAnchor:_detPctSection.topAnchor],
        [divider.leadingAnchor constraintEqualToAnchor:_detPctSection.leadingAnchor],
        [divider.trailingAnchor constraintEqualToAnchor:_detPctSection.trailingAnchor],
        [divider.heightAnchor constraintEqualToConstant:1.0],

        [pctTitle.topAnchor constraintEqualToAnchor:divider.bottomAnchor constant:10.0],
        [pctTitle.leadingAnchor constraintEqualToAnchor:_detPctSection.leadingAnchor],

        [_detPctValueLabel.centerYAnchor constraintEqualToAnchor:pctTitle.centerYAnchor],
        [_detPctValueLabel.trailingAnchor constraintEqualToAnchor:_detPctSection.trailingAnchor],

        [_detPctBar.topAnchor constraintEqualToAnchor:pctTitle.bottomAnchor constant:7.0],
        [_detPctBar.leadingAnchor constraintEqualToAnchor:_detPctSection.leadingAnchor],
        [_detPctBar.trailingAnchor constraintEqualToAnchor:_detPctSection.trailingAnchor],
        [_detPctBar.heightAnchor constraintEqualToConstant:6.0],
        [_detPctBar.bottomAnchor constraintEqualToAnchor:_detPctSection.bottomAnchor],
    ]];

    _detMetaLabel = [UILabel new];
    _detMetaLabel.translatesAutoresizingMaskIntoConstraints = NO;
    _detMetaLabel.font = [UIFont systemFontOfSize:11.5 weight:UIFontWeightMedium];
    _detMetaLabel.textColor = [UIColor colorWithWhite:0.55 alpha:1.0];

    // Action buttons row (Reveal/Hide for hidden achievements + Close)
    _detRevealBtn = [UIButton buttonWithType:UIButtonTypeSystem];
    _detRevealBtn.translatesAutoresizingMaskIntoConstraints = NO;
    _detRevealBtn.backgroundColor = [UIColor colorWithRed:1.0 green:0.84 blue:0.35 alpha:0.16];
    _detRevealBtn.layer.cornerRadius = 10.0;
    _detRevealBtn.layer.borderWidth = 1.0;
    _detRevealBtn.layer.borderColor = [UIColor colorWithRed:1.0 green:0.84 blue:0.35 alpha:0.45].CGColor;
    _detRevealBtn.titleLabel.font = [UIFont systemFontOfSize:12.5 weight:UIFontWeightSemibold];
    [_detRevealBtn setTitleColor:[UIColor colorWithRed:1.0 green:0.88 blue:0.48 alpha:1.0] forState:UIControlStateNormal];
    _detRevealBtn.contentEdgeInsets = UIEdgeInsetsMake(7, 13, 7, 13);
    [_detRevealBtn addTarget:self action:@selector(toggleSelectedHiddenReveal) forControlEvents:UIControlEventTouchUpInside];

    UIButton *detCloseBtn = [UIButton buttonWithType:UIButtonTypeSystem];
    detCloseBtn.translatesAutoresizingMaskIntoConstraints = NO;
    detCloseBtn.backgroundColor = [UIColor colorWithWhite:1.0 alpha:0.14];
    detCloseBtn.layer.cornerRadius = 10.0;
    detCloseBtn.titleLabel.font = [UIFont systemFontOfSize:12.5 weight:UIFontWeightSemibold];
    [detCloseBtn setTitle:@"Close" forState:UIControlStateNormal];
    [detCloseBtn setTitleColor:UIColor.whiteColor forState:UIControlStateNormal];
    detCloseBtn.contentEdgeInsets = UIEdgeInsetsMake(7, 16, 7, 16);
    [detCloseBtn addTarget:self action:@selector(dismissDetail) forControlEvents:UIControlEventTouchUpInside];

    UIView *btnSpacer = [UIView new];
    btnSpacer.translatesAutoresizingMaskIntoConstraints = NO;
    UIStackView *btnRow = [[UIStackView alloc] initWithArrangedSubviews:@[_detRevealBtn, btnSpacer, detCloseBtn]];
    btnRow.axis = UILayoutConstraintAxisHorizontal;
    btnRow.spacing = 8.0;
    btnRow.translatesAutoresizingMaskIntoConstraints = NO;

    UIStackView *cardStack = [[UIStackView alloc] initWithArrangedSubviews:@[topRow, _detPctSection, _detMetaLabel, btnRow]];
    cardStack.axis = UILayoutConstraintAxisVertical;
    cardStack.spacing = 12.0;
    cardStack.translatesAutoresizingMaskIntoConstraints = NO;
    [_detailCard addSubview:cardStack];

    UILayoutGuide *safe = self.view.safeAreaLayoutGuide;
    [NSLayoutConstraint activateConstraints:@[
        [_detailScrim.topAnchor constraintEqualToAnchor:self.view.topAnchor],
        [_detailScrim.bottomAnchor constraintEqualToAnchor:self.view.bottomAnchor],
        [_detailScrim.leadingAnchor constraintEqualToAnchor:self.view.leadingAnchor],
        [_detailScrim.trailingAnchor constraintEqualToAnchor:self.view.trailingAnchor],

        [_detailCard.centerXAnchor constraintEqualToAnchor:safe.centerXAnchor],
        [_detailCard.centerYAnchor constraintEqualToAnchor:safe.centerYAnchor],
        [_detailCard.widthAnchor constraintLessThanOrEqualToConstant:450.0],
        [_detailCard.leadingAnchor constraintGreaterThanOrEqualToAnchor:safe.leadingAnchor constant:20.0],
        [_detailCard.trailingAnchor constraintLessThanOrEqualToAnchor:safe.trailingAnchor constant:-20.0],
        [_detailCard.widthAnchor constraintGreaterThanOrEqualToConstant:300.0],

        [cardStack.topAnchor constraintEqualToAnchor:_detailCard.topAnchor constant:16.0],
        [cardStack.bottomAnchor constraintEqualToAnchor:_detailCard.bottomAnchor constant:-16.0],
        [cardStack.leadingAnchor constraintEqualToAnchor:_detailCard.leadingAnchor constant:16.0],
        [cardStack.trailingAnchor constraintEqualToAnchor:_detailCard.trailingAnchor constant:-16.0],
    ]];
}

// ---------- Data & UI state ----------

- (BOOL)isMasked:(const dm_ach_info_t *)info {
    if (info->unlocked || !info->hidden) return NO;
    if (_globalRevealHidden) return NO;
    NSString *aid = [NSString stringWithUTF8String:info->id];
    return ![_revealedIds containsObject:aid];
}

- (UIView *)makeTierBox:(DmAchTier)tier done:(int)done total:(int)total {
    UIView *v = [UIView new];
    v.backgroundColor = ach_tier_bg(tier);
    v.layer.cornerRadius = 9.0;
    v.layer.borderWidth = 0.8;
    v.layer.borderColor = ach_tier_border(tier).CGColor;

    UILabel *num = [UILabel new];
    num.translatesAutoresizingMaskIntoConstraints = NO;
    num.text = [NSString stringWithFormat:@"%d/%d", done, total];
    num.font = [UIFont monospacedDigitSystemFontOfSize:11.5 weight:UIFontWeightBold];
    num.textColor = ach_tier_accent(tier);
    num.textAlignment = NSTextAlignmentCenter;

    UILabel *lbl = [UILabel new];
    lbl.translatesAutoresizingMaskIntoConstraints = NO;
    lbl.text = (tier == DmAchTierUltraRare) ? @"Ultra" : ach_tier_name(tier);
    lbl.font = [UIFont systemFontOfSize:9.5 weight:UIFontWeightMedium];
    lbl.textColor = [ach_tier_accent(tier) colorWithAlphaComponent:0.80];
    lbl.textAlignment = NSTextAlignmentCenter;

    UIStackView *st = [[UIStackView alloc] initWithArrangedSubviews:@[num, lbl]];
    st.axis = UILayoutConstraintAxisVertical;
    st.spacing = 1.0;
    st.translatesAutoresizingMaskIntoConstraints = NO;
    [v addSubview:st];
    [NSLayoutConstraint activateConstraints:@[
        [st.topAnchor constraintEqualToAnchor:v.topAnchor constant:5.0],
        [st.bottomAnchor constraintEqualToAnchor:v.bottomAnchor constant:-5.0],
        [st.leadingAnchor constraintEqualToAnchor:v.leadingAnchor constant:2.0],
        [st.trailingAnchor constraintEqualToAnchor:v.trailingAnchor constant:-2.0],
    ]];
    return v;
}

- (void)reloadData {
    int total = dm_ach_count();
    int unlocked = dm_ach_unlocked_count();
    int pct = total > 0 ? (unlocked * 100 / total) : 0;

    _ring.progress = total > 0 ? (float)unlocked / (float)total : 0.0f;
    _countLabel.text = [NSString stringWithFormat:@"%d / %d", unlocked, total];
    _pctLabel.text = [NSString stringWithFormat:@"%d%% completed", pct];

    int tTotal[5] = {0}, tDone[5] = {0};
    int hiddenLockedCount = 0;
    NSInteger seg = _filterControl.selectedSegmentIndex;
    NSMutableArray<NSNumber *> *unlockedRows = [NSMutableArray array];
    NSMutableArray<NSNumber *> *lockedRows = [NSMutableArray array];

    for (int i = 0; i < total; i++) {
        dm_ach_info_t info;
        if (!dm_ach_get(i, &info)) continue;
        DmAchTier tier = ach_tier_for_pct(info.global_pct);
        tTotal[tier]++;
        if (info.unlocked) {
            tDone[tier]++;
            if (seg != 2) [unlockedRows addObject:@(i)];
        } else {
            if (info.hidden) hiddenLockedCount++;
            if (seg != 1) [lockedRows addObject:@(i)];
        }
    }

    // Rebuild rarity tier summary boxes
    for (UIView *sub in [_tiersStack.arrangedSubviews copy]) {
        [_tiersStack removeArrangedSubview:sub];
        [sub removeFromSuperview];
    }
    DmAchTier order[] = { DmAchTierUltraRare, DmAchTierGold, DmAchTierSilver, DmAchTierBronze };
    BOOL anyTier = NO;
    for (int k = 0; k < 4; k++) {
        DmAchTier t = order[k];
        if (tTotal[t] > 0) {
            [_tiersStack addArrangedSubview:[self makeTierBox:t done:tDone[t] total:tTotal[t]]];
            anyTier = YES;
        }
    }
    _tiersStack.hidden = !anyTier;

    // Update Show Hidden / Hide Spoilers button
    _globalHiddenBtn.hidden = (hiddenLockedCount == 0);
    if (hiddenLockedCount > 0) {
        UIImageSymbolConfiguration *icfg = [UIImageSymbolConfiguration configurationWithPointSize:12.0 weight:UIImageSymbolWeightSemibold];
        NSString *sym = _globalRevealHidden ? @"eye.slash.fill" : @"eye.fill";
        NSString *ttl = _globalRevealHidden ? @"  Hide Spoilers" : [NSString stringWithFormat:@"  Show Hidden (%d)", hiddenLockedCount];
        [_globalHiddenBtn setImage:[UIImage systemImageNamed:sym withConfiguration:icfg] forState:UIControlStateNormal];
        [_globalHiddenBtn setTitle:ttl forState:UIControlStateNormal];
    }

    NSMutableArray<NSNumber *> *merged = [NSMutableArray arrayWithArray:unlockedRows];
    [merged addObjectsFromArray:lockedRows];
    _filteredIndexes = merged;

    NSString *filterName = (seg == 1) ? @"Earned" : (seg == 2) ? @"Locked" : @"All";
    _gridHeaderLabel.text = [NSString stringWithFormat:@"%@ · %lu shown", filterName, (unsigned long)_filteredIndexes.count];
    [_collectionView reloadData];
}

- (void)toggleGlobalHidden {
    _globalRevealHidden = !_globalRevealHidden;
    if (!_globalRevealHidden) [_revealedIds removeAllObjects];
    [self reloadData];
    if (_selectedAchIndex >= 0) [self presentDetailForIndex:_selectedAchIndex animated:NO];
}

- (void)closeSelf { [self dismissViewControllerAnimated:YES completion:nil]; }

- (void)confirmReset {
    UIAlertController *ac = [UIAlertController alertControllerWithTitle:@"Reset Achievements?"
                                                                message:@"This clears all unlocked achievements for this game on this device."
                                                         preferredStyle:UIAlertControllerStyleAlert];
    [ac addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
    [ac addAction:[UIAlertAction actionWithTitle:@"Reset" style:UIAlertActionStyleDestructive handler:^(UIAlertAction *a) {
        (void)a;
        dm_ach_reset_all();
        [_revealedIds removeAllObjects];
        _globalRevealHidden = NO;
        [self reloadData];
    }]];
    [self presentViewController:ac animated:YES completion:nil];
}

// ---------- Detail Modal ----------

- (void)presentDetailForIndex:(NSInteger)achIndex animated:(BOOL)animated {
    dm_ach_info_t info;
    if (!dm_ach_get((int)achIndex, &info)) return;
    _selectedAchIndex = achIndex;

    BOOL isUnlocked = info.unlocked != 0;
    BOOL masked = [self isMasked:&info];
    DmAchTier tier = ach_tier_for_pct(info.global_pct);
    NSString *aid = [NSString stringWithUTF8String:info.id];

    [_detIconFrame applyTier:tier active:isUnlocked cornerRadius:14.0];

    UIImage *iconImg = ach_load_icon(aid, !isUnlocked);
    if (iconImg) {
        _detIconView.image = iconImg;
        _detIconView.contentMode = UIViewContentModeScaleAspectFill;
        _detIconView.tintColor = nil;
    } else {
        _detIconView.image = [UIImage systemImageNamed:(masked ? @"lock.fill" : (isUnlocked ? @"trophy.fill" : @"trophy"))];
        _detIconView.contentMode = UIViewContentModeCenter;
        _detIconView.tintColor = isUnlocked ? ach_tier_accent(tier) : [UIColor colorWithWhite:0.55 alpha:1.0];
    }
    _detBlurMask.hidden = !(masked && iconImg != nil);
    _detLockOverlay.hidden = !(masked && iconImg != nil);

    // Tier pill
    if (tier != DmAchTierNone) {
        _detTierPill.hidden = NO;
        _detTierPill.text = [NSString stringWithFormat:@"  %@  ", [ach_tier_name(tier) uppercaseString]];
        _detTierPill.textColor = ach_tier_accent(tier);
        _detTierPill.backgroundColor = ach_tier_bg(tier);
        _detTierPill.layer.borderColor = ach_tier_border(tier).CGColor;
    } else {
        _detTierPill.hidden = YES;
    }

    // Status pill
    if (isUnlocked) {
        _detStatusPill.text = @"  Unlocked  ";
        _detStatusPill.textColor = [UIColor colorWithRed:0.45 green:0.93 blue:0.65 alpha:1.0];
        _detStatusPill.backgroundColor = [UIColor colorWithRed:0.20 green:0.80 blue:0.48 alpha:0.18];
        _detStatusPill.layer.borderColor = [UIColor colorWithRed:0.35 green:0.88 blue:0.58 alpha:0.42].CGColor;
    } else if (info.hidden) {
        _detStatusPill.text = masked ? @"  Hidden  " : @"  Hidden · Revealed  ";
        _detStatusPill.textColor = [UIColor colorWithRed:1.0 green:0.86 blue:0.42 alpha:1.0];
        _detStatusPill.backgroundColor = [UIColor colorWithRed:1.0 green:0.82 blue:0.30 alpha:0.16];
        _detStatusPill.layer.borderColor = [UIColor colorWithRed:1.0 green:0.82 blue:0.30 alpha:0.38].CGColor;
    } else {
        _detStatusPill.text = @"  Locked  ";
        _detStatusPill.textColor = [UIColor colorWithWhite:0.68 alpha:1.0];
        _detStatusPill.backgroundColor = [UIColor colorWithWhite:1.0 alpha:0.08];
        _detStatusPill.layer.borderColor = [UIColor colorWithWhite:1.0 alpha:0.16].CGColor;
    }

    _detTitleLabel.text = masked ? @"Hidden Achievement" : [NSString stringWithUTF8String:info.title];
    _detDescLabel.text  = masked ? @"Tap \"Reveal Details\" below to peek at this spoiler achievement, or keep playing to unlock it naturally."
                                 : [NSString stringWithUTF8String:info.desc];

    if (info.global_pct > 0.0f) {
        _detPctSection.hidden = NO;
        _detPctValueLabel.text = [NSString stringWithFormat:@"%.1f%%", info.global_pct];
        _detPctBar.progress = MAX(0.03f, MIN(1.0f, info.global_pct / 100.0f));
        _detPctBar.progressTintColor = ach_tier_accent(tier);
    } else {
        _detPctSection.hidden = YES;
    }

    if (isUnlocked && info.unlocked_at > 0) {
        NSDate *dt = [NSDate dateWithTimeIntervalSince1970:(NSTimeInterval)info.unlocked_at];
        _detMetaLabel.text = [NSString stringWithFormat:@"Unlocked %@", [_dateFmt stringFromDate:dt]];
        _detMetaLabel.textColor = [UIColor colorWithRed:1.0 green:0.84 blue:0.35 alpha:0.90];
    } else if (isUnlocked) {
        _detMetaLabel.text = @"Unlocked";
        _detMetaLabel.textColor = [UIColor colorWithRed:1.0 green:0.84 blue:0.35 alpha:0.90];
    } else {
        _detMetaLabel.text = @"Not yet unlocked on this device";
        _detMetaLabel.textColor = [UIColor colorWithWhite:0.52 alpha:1.0];
    }

    if (!isUnlocked && info.hidden) {
        _detRevealBtn.hidden = NO;
        [_detRevealBtn setTitle:(masked ? @"Reveal Details" : @"Hide Again") forState:UIControlStateNormal];
    } else {
        _detRevealBtn.hidden = YES;
    }

    if (animated && _detailScrim.hidden) {
        _detailScrim.hidden = NO;
        _detailScrim.alpha = 0.0;
        _detailCard.transform = CGAffineTransformMakeScale(0.92, 0.92);
        [UIView animateWithDuration:0.24 delay:0.0 usingSpringWithDamping:0.86 initialSpringVelocity:0.4
                            options:UIViewAnimationOptionCurveEaseOut animations:^{
            self.detailScrim.alpha = 1.0;
            self.detailCard.transform = CGAffineTransformIdentity;
        } completion:nil];
    }
}

- (void)toggleSelectedHiddenReveal {
    if (_selectedAchIndex < 0) return;
    dm_ach_info_t info;
    if (!dm_ach_get((int)_selectedAchIndex, &info)) return;
    NSString *aid = [NSString stringWithUTF8String:info.id];

    if (_globalRevealHidden) {
        // Switching from global reveal -> hide just this one while keeping the others revealed
        _globalRevealHidden = NO;
        int total = dm_ach_count();
        for (int i = 0; i < total; i++) {
            dm_ach_info_t other;
            if (dm_ach_get(i, &other) && !other.unlocked && other.hidden) {
                NSString *oid = [NSString stringWithUTF8String:other.id];
                if (![oid isEqualToString:aid]) [_revealedIds addObject:oid];
            }
        }
    } else if ([_revealedIds containsObject:aid]) {
        [_revealedIds removeObject:aid];
    } else {
        [_revealedIds addObject:aid];
    }
    [self reloadData];
    [self presentDetailForIndex:_selectedAchIndex animated:NO];
}

- (void)scrimTapped:(UITapGestureRecognizer *)gr {
    CGPoint pt = [gr locationInView:_detailCard];
    if (!CGRectContainsPoint(_detailCard.bounds, pt)) [self dismissDetail];
}

- (void)dismissDetail {
    _selectedAchIndex = -1;
    [UIView animateWithDuration:0.18 animations:^{
        self.detailScrim.alpha = 0.0;
        self.detailCard.transform = CGAffineTransformMakeScale(0.94, 0.94);
    } completion:^(BOOL finished) {
        (void)finished;
        self.detailScrim.hidden = YES;
        self.detailCard.transform = CGAffineTransformIdentity;
    }];
}

// ---------- UICollectionViewDataSource & DelegateFlowLayout ----------

- (NSInteger)collectionView:(UICollectionView *)collectionView numberOfItemsInSection:(NSInteger)section {
    (void)collectionView; (void)section;
    return (NSInteger)_filteredIndexes.count;
}

- (UICollectionViewCell *)collectionView:(UICollectionView *)collectionView cellForItemAtIndexPath:(NSIndexPath *)indexPath {
    DmAchCardCell *cell = [collectionView dequeueReusableCellWithReuseIdentifier:@"card" forIndexPath:indexPath];
    int idx = _filteredIndexes[indexPath.item].intValue;
    dm_ach_info_t info;
    if (!dm_ach_get(idx, &info)) return cell;

    BOOL isUnlocked = info.unlocked != 0;
    BOOL masked = [self isMasked:&info];
    DmAchTier tier = ach_tier_for_pct(info.global_pct);
    NSString *aid = [NSString stringWithUTF8String:info.id];

    cell.cardBg.backgroundColor = isUnlocked ? [UIColor colorWithWhite:1.0 alpha:0.065] : [UIColor colorWithWhite:1.0 alpha:0.025];
    cell.cardBg.layer.borderColor = isUnlocked ? [UIColor colorWithWhite:1.0 alpha:0.14].CGColor : [UIColor colorWithWhite:1.0 alpha:0.07].CGColor;

    [cell.iconFrame applyTier:tier active:isUnlocked cornerRadius:10.0];

    UIImage *iconImg = ach_load_icon(aid, !isUnlocked);
    if (iconImg) {
        cell.iconView.image = iconImg;
        cell.iconView.contentMode = UIViewContentModeScaleAspectFill;
        cell.iconView.tintColor = nil;
    } else {
        cell.iconView.image = [UIImage systemImageNamed:(masked ? @"lock.fill" : (isUnlocked ? @"trophy.fill" : @"trophy"))];
        cell.iconView.contentMode = UIViewContentModeCenter;
        cell.iconView.tintColor = isUnlocked ? ach_tier_accent(tier) : [UIColor colorWithWhite:0.48 alpha:1.0];
    }
    cell.blurMask.hidden = !(masked && iconImg != nil);
    cell.lockOverlay.hidden = !(masked && iconImg != nil);

    cell.titleLabel.text = masked ? @"Hidden Achievement" : [NSString stringWithUTF8String:info.title];
    cell.titleLabel.textColor = isUnlocked ? UIColor.whiteColor : [UIColor colorWithWhite:0.68 alpha:1.0];
    cell.descLabel.text = masked ? @"Tap to reveal or keep playing" : [NSString stringWithUTF8String:info.desc];
    cell.descLabel.textColor = isUnlocked ? [UIColor colorWithWhite:0.70 alpha:1.0] : [UIColor colorWithWhite:0.46 alpha:1.0];

    if (tier != DmAchTierNone) {
        cell.tierBadge.hidden = NO;
        cell.tierBadge.text = [NSString stringWithFormat:@" %@ · %.1f%% ", ach_tier_name(tier), info.global_pct];
        cell.tierBadge.textColor = ach_tier_accent(tier);
        cell.tierBadge.backgroundColor = ach_tier_bg(tier);
        cell.tierBadge.layer.borderColor = ach_tier_border(tier).CGColor;
    } else {
        cell.tierBadge.hidden = YES;
    }
    cell.revealedTag.hidden = !(!isUnlocked && info.hidden && !masked);
    return cell;
}

- (void)collectionView:(UICollectionView *)collectionView didSelectItemAtIndexPath:(NSIndexPath *)indexPath {
    (void)collectionView;
    int idx = _filteredIndexes[indexPath.item].intValue;
    [self presentDetailForIndex:idx animated:YES];
}

- (CGSize)collectionView:(UICollectionView *)collectionView layout:(UICollectionViewLayout *)collectionViewLayout sizeForItemAtIndexPath:(NSIndexPath *)indexPath {
    (void)collectionViewLayout; (void)indexPath;
    CGFloat w = collectionView.bounds.size.width;
    int cols = (w >= 410.0) ? 2 : 1;
    CGFloat spacing = 8.0 * (cols - 1);
    CGFloat itemW = floor((w - spacing) / cols);
    return CGSizeMake(MAX(itemW, 140.0), 70.0);
}

@end

void dm_achievements_show(void) {
    dispatch_async(dispatch_get_main_queue(), ^{
        UIViewController *top = ach_top_vc();
        if (!top) return;
        DmAchievementsVC *vc = [DmAchievementsVC new];
        vc.modalPresentationStyle = UIModalPresentationOverFullScreen;
        vc.modalTransitionStyle = UIModalTransitionStyleCrossDissolve;
        [top presentViewController:vc animated:YES completion:nil];
    });
}
