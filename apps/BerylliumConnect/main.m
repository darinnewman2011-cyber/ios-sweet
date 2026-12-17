/* Copyright (c) 2026 Darin. MIT License (see LICENSE); keep this notice. Written by Claude (Anthropic) for the ios-sweet Galaxy A8 port. */
/*
 * Beryllium Connect (was Sweet Connect): device status, Wi-Fi and Bluetooth for the Galaxy A8 port while iOS's own Settings panes cannot drive the radio.
 * Talks to the kernel through the text sysctls kern.sweet_wifi and kern.sweet_bt (xnu 0140, bsd/dev/sweet_a8net.c);
 * the formats are described there. Plain UIKit, no storyboards.
 */
#import <UIKit/UIKit.h>
#import <CallKit/CallKit.h>
#include <sys/sysctl.h>

/* SystemConfiguration exports these on iOS, but its headers mark them unavailable there. */
typedef const struct __SCDynamicStore *SCDynamicStoreRef;
extern SCDynamicStoreRef SCDynamicStoreCreate(CFAllocatorRef allocator, CFStringRef name, void *callout, void *context);
extern Boolean SCDynamicStoreSetMultiple(SCDynamicStoreRef store, CFDictionaryRef set, CFArrayRef remove, CFArrayRef notify);
extern int SCError(void);
extern const char *SCErrorString(int status);
#include <errno.h>
#include <string.h>

/* ---- kernel interface ---- */

static NSString *SCRead(const char *name)
{
	size_t len = 0;
	if (sysctlbyname(name, NULL, &len, NULL, 0) != 0 || len == 0) {
		return [NSString stringWithFormat:@"state missing the kernel has no %s (needs xnu 0140): %s\n", name, strerror(errno)];
	}
	NSMutableData *d = [NSMutableData dataWithLength:len + 1];
	if (sysctlbyname(name, d.mutableBytes, &len, NULL, 0) != 0) {
		return [NSString stringWithFormat:@"state error %s\n", strerror(errno)];
	}
	((char *)d.mutableBytes)[len] = 0;
	return [NSString stringWithUTF8String:d.bytes] ?: @"state error unreadable\n";
}

/* Returns nil on success, else a message for the user. */
static NSString *SCWrite(const char *name, NSString *cmd)
{
	const char *c = cmd.UTF8String;
	if (sysctlbyname(name, NULL, NULL, (void *)c, strlen(c)) == 0) {
		return nil;
	}
	if (errno == EAGAIN) {
		return @"The radio isn't running yet. The command was handed to the kernel and will work once the Wi-Fi/Bluetooth driver is up.";
	}
	return [NSString stringWithFormat:@"The kernel refused it: %s", strerror(errno)];
}

/* Parses "state <word> <detail>" and the tab-separated item lines starting with `tag`. */
static void SCParse(NSString *text, NSString *tag, NSString **state, NSString **detail, NSArray<NSArray<NSString *> *> **items)
{
	NSMutableArray *out = [NSMutableArray array];
	*state = @"unknown";
	*detail = @"";
	for (NSString *line in [text componentsSeparatedByString:@"\n"]) {
		if ([line hasPrefix:@"state "]) {
			NSString *rest = [line substringFromIndex:6];
			NSRange sp = [rest rangeOfString:@" "];
			*state = sp.location == NSNotFound ? rest : [rest substringToIndex:sp.location];
			*detail = sp.location == NSNotFound ? @"" : [rest substringFromIndex:sp.location + 1];
		} else if ([line hasPrefix:[tag stringByAppendingString:@" "]]) {
			[out addObject:[[line substringFromIndex:tag.length + 1] componentsSeparatedByString:@"\t"]];
		}
	}
	*items = out;
}

static UIImage *SCSymbol(NSString *name) { return [UIImage systemImageNamed:name]; }

/*
 * Internet for iOS: the kernel's en2 interface is not an IOKit network interface, so configd never makes a network
 * service for it. When kern.sweet_wifi carries "ip ADDR\tMASK\tROUTER\tDNS\tIF", post that as a state-only service
 * (IPMonitor accepts services without a Setup: entry, like VPN agents do): IPv4 + DNS, so iOS routes through en2 and
 * apps can resolve names. Needs com.apple.SystemConfiguration.SCDynamicStore-write-access. Returns a note or nil.
 */
static NSString *SCPosted;

static NSString *SCPublishNetwork(NSString *text)
{
	NSString *ip = nil;
	for (NSString *line in [text componentsSeparatedByString:@"\n"]) {
		if ([line hasPrefix:@"ip "]) {
			ip = [line substringFromIndex:3];
		}
	}
	if ([(ip ?: @"") isEqualToString:(SCPosted ?: @"")]) {
		return nil;
	}
	SCDynamicStoreRef st = SCDynamicStoreCreate(NULL, CFSTR("SweetConnect"), NULL, NULL);
	if (st == NULL) {
		return [NSString stringWithFormat:@"configd: %s", SCErrorString(SCError())];
	}
	NSString *svc = @"State:/Network/Service/com.iossweet.wifi";
	NSString *k4 = [svc stringByAppendingString:@"/IPv4"], *kd = [svc stringByAppendingString:@"/DNS"];
	Boolean ok;
	if (ip) {
		NSArray<NSString *> *f = [ip componentsSeparatedByString:@"\t"];
		if (f.count < 5) {
			CFRelease(st);
			return nil;
		}
		NSMutableArray *dns = [NSMutableArray array];
		if (![f[3] isEqualToString:@"0.0.0.0"]) {
			[dns addObject:f[3]];
		}
		[dns addObjectsFromArray:@[ @"1.1.1.1", @"8.8.8.8" ]];
		NSDictionary *v4 = @{ @"Addresses": @[ f[0] ], @"SubnetMasks": @[ f[1] ], @"Router": f[2], @"InterfaceName": f[4] };
		NSDictionary *d = @{ @"ServerAddresses": dns };
		ok = SCDynamicStoreSetMultiple(st, (__bridge CFDictionaryRef)@{ k4: v4, kd: d }, NULL, NULL);
	} else {
		ok = SCDynamicStoreSetMultiple(st, NULL, (__bridge CFArrayRef)@[ k4, kd ], NULL);
	}
	NSString *note = nil;
	if (ok) {
		SCPosted = ip ?: @"";
	} else {
		note = [NSString stringWithFormat:@"iOS refused the network settings: %s", SCErrorString(SCError())];
	}
	CFRelease(st);
	return note;
}

/* ---- a list screen shared by Wi-Fi and Bluetooth ---- */

@interface SCListController : UITableViewController
@property (nonatomic) BOOL bluetooth;
@property (nonatomic, copy) NSString *state, *detail;
@property (nonatomic, copy) NSArray<NSArray<NSString *> *> *items;
@property (nonatomic, strong) NSTimer *timer;
@end

@implementation SCListController

- (const char *)node { return self.bluetooth ? "kern.sweet_bt" : "kern.sweet_wifi"; }

- (void)viewDidLoad
{
	[super viewDidLoad];
	self.title = self.bluetooth ? @"Bluetooth" : @"Wi-Fi";
	self.tableView = [[UITableView alloc] initWithFrame:CGRectZero style:UITableViewStyleInsetGrouped];
	self.navigationItem.rightBarButtonItem = [[UIBarButtonItem alloc] initWithTitle:@"Scan" style:UIBarButtonItemStylePlain
	                                                                         target:self action:@selector(scan)];
	self.refreshControl = [UIRefreshControl new];
	[self.refreshControl addTarget:self action:@selector(scan) forControlEvents:UIControlEventValueChanged];
	[self reload];
}

- (void)viewWillAppear:(BOOL)animated
{
	[super viewWillAppear:animated];
	self.timer = [NSTimer scheduledTimerWithTimeInterval:2.0 target:self selector:@selector(reload) userInfo:nil repeats:YES];
}

- (void)viewWillDisappear:(BOOL)animated
{
	[super viewWillDisappear:animated];
	[self.timer invalidate];
	self.timer = nil;
}

- (void)reload
{
	NSString *s, *d;
	NSArray *items;
	NSString *text = SCRead(self.node);
	SCParse(text, self.bluetooth ? @"dev" : @"net", &s, &d, &items);
	if (!self.bluetooth) {
		static NSString *lastNote;
		NSString *note = SCPublishNetwork(text);
		if (note) {
			lastNote = note;
		} else if (SCPosted.length) {
			lastNote = nil;
		}
		if (lastNote) {
			d = [d stringByAppendingFormat:@" (%@)", lastNote];
		} else if (SCPosted.length) {
			d = [d stringByAppendingString:@" · iOS is online through Wi-Fi"];
		}
	}
	self.state = s;
	self.detail = d;
	self.items = items;
	[self.tableView reloadData];
}

- (void)send:(NSString *)cmd
{
	/* Bluetooth stage 2 (xnu 0139): pair / connect / disconnect / forget go to the kernel (classic devices; no audio yet) */
	NSString *err = SCWrite(self.node, cmd);
	if (err) {
		UIAlertController *a = [UIAlertController alertControllerWithTitle:self.title message:err
		                                                    preferredStyle:UIAlertControllerStyleAlert];
		[a addAction:[UIAlertAction actionWithTitle:@"OK" style:UIAlertActionStyleDefault handler:nil]];
		[self presentViewController:a animated:YES completion:nil];
	}
	[self reload];
}

- (void)scan
{
	[self.refreshControl endRefreshing];
	[self send:@"scan"];
}

- (void)toggle:(UISwitch *)sw { [self send:sw.on ? @"on" : @"off"]; }

- (NSInteger)numberOfSectionsInTableView:(UITableView *)tv { return 2; }

- (NSInteger)tableView:(UITableView *)tv numberOfRowsInSection:(NSInteger)section
{
	return section == 0 ? 1 : (NSInteger)MAX(self.items.count, 1);
}

- (NSString *)tableView:(UITableView *)tv titleForHeaderInSection:(NSInteger)section
{
	return section == 0 ? nil : (self.bluetooth ? @"Devices" : @"Networks");
}

- (NSString *)tableView:(UITableView *)tv titleForFooterInSection:(NSInteger)section
{
	return section == 0 ? self.detail : nil;
}

- (UITableViewCell *)tableView:(UITableView *)tv cellForRowAtIndexPath:(NSIndexPath *)ip
{
	UITableViewCell *c = [[UITableViewCell alloc] initWithStyle:UITableViewCellStyleSubtitle reuseIdentifier:nil];
	if (ip.section == 0) {
		UISwitch *sw = [UISwitch new];
		sw.on = ![self.state isEqualToString:@"off"] && ![self.state isEqualToString:@"missing"];
		[sw addTarget:self action:@selector(toggle:) forControlEvents:UIControlEventValueChanged];
		c.textLabel.text = self.title;
		c.detailTextLabel.text = self.state;
		c.accessoryView = sw;
		c.selectionStyle = UITableViewCellSelectionStyleNone;
		return c;
	}
	if (self.items.count == 0) {
		c.textLabel.text = self.bluetooth ? @"No devices yet. Tap Scan." : @"No networks yet. Tap Scan.";
		c.textLabel.textColor = UIColor.secondaryLabelColor;
		c.selectionStyle = UITableViewCellSelectionStyleNone;
		return c;
	}
	NSArray<NSString *> *f = self.items[(NSUInteger)ip.row];
	if (self.bluetooth) {      /* addr, name, rssi, paired, connected */
		BOOL paired = f.count > 3 && [f[3] isEqualToString:@"1"], conn = f.count > 4 && [f[4] isEqualToString:@"1"];
		c.textLabel.text = f.count > 1 && f[1].length ? f[1] : f[0];
		c.detailTextLabel.text = conn ? @"Connected" : paired ? @"Paired" : f[0];
		c.imageView.image = SCSymbol(conn ? @"headphones.circle.fill" : @"headphones");
		c.accessoryType = conn ? UITableViewCellAccessoryCheckmark : UITableViewCellAccessoryNone;
	} else {                   /* ssid, rssi, secure, connected */
		BOOL secure = f.count > 2 && [f[2] isEqualToString:@"1"], conn = f.count > 3 && [f[3] isEqualToString:@"1"];
		int rssi = f.count > 1 ? f[1].intValue : -100;
		c.textLabel.text = f[0];
		c.detailTextLabel.text = [NSString stringWithFormat:@"%@%d dBm%@", conn ? @"Connected · " : @"", rssi,
		                          secure ? @" · secured" : @""];
		c.imageView.image = SCSymbol(rssi > -60 ? @"wifi" : rssi > -75 ? @"wifi.exclamationmark" : @"wifi.slash");
		c.accessoryType = conn ? UITableViewCellAccessoryCheckmark : UITableViewCellAccessoryNone;
		if (secure && !conn) {
			c.accessoryView = [[UIImageView alloc] initWithImage:SCSymbol(@"lock.fill")];
		}
	}
	return c;
}

- (void)tableView:(UITableView *)tv didSelectRowAtIndexPath:(NSIndexPath *)ip
{
	[tv deselectRowAtIndexPath:ip animated:YES];
	if (ip.section != 1 || self.items.count == 0) {
		return;
	}
	NSArray<NSString *> *f = self.items[(NSUInteger)ip.row];
	if (self.bluetooth) {
		BOOL paired = f.count > 3 && [f[3] isEqualToString:@"1"], conn = f.count > 4 && [f[4] isEqualToString:@"1"];
		NSString *addr = f[0], *name = f.count > 1 && f[1].length ? f[1] : f[0];
		UIAlertController *a = [UIAlertController alertControllerWithTitle:name message:addr
		                                                    preferredStyle:UIAlertControllerStyleActionSheet];
		if (!paired) {
			[a addAction:[UIAlertAction actionWithTitle:@"Pair" style:UIAlertActionStyleDefault handler:^(UIAlertAction *x) {
				[self send:[@"pair " stringByAppendingString:addr]];
			}]];
		} else if (!conn) {
			[a addAction:[UIAlertAction actionWithTitle:@"Connect" style:UIAlertActionStyleDefault handler:^(UIAlertAction *x) {
				[self send:[@"connect " stringByAppendingString:addr]];
			}]];
		} else {
			[a addAction:[UIAlertAction actionWithTitle:@"Disconnect" style:UIAlertActionStyleDefault handler:^(UIAlertAction *x) {
				[self send:[@"disconnect " stringByAppendingString:addr]];
			}]];
		}
		if (paired) {
			[a addAction:[UIAlertAction actionWithTitle:@"Forget This Device" style:UIAlertActionStyleDestructive handler:^(UIAlertAction *x) {
				[self send:[@"forget " stringByAppendingString:addr]];
			}]];
		}
		[a addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
		a.popoverPresentationController.sourceView = [tv cellForRowAtIndexPath:ip];
		[self presentViewController:a animated:YES completion:nil];
		return;
	}
	NSString *ssid = f[0];
	BOOL secure = f.count > 2 && [f[2] isEqualToString:@"1"], conn = f.count > 3 && [f[3] isEqualToString:@"1"];
	if (conn) {
		UIAlertController *a = [UIAlertController alertControllerWithTitle:ssid message:@"Connected"
		                                                    preferredStyle:UIAlertControllerStyleAlert];
		[a addAction:[UIAlertAction actionWithTitle:@"Disconnect" style:UIAlertActionStyleDestructive handler:^(UIAlertAction *x) {
			[self send:@"leave"];
		}]];
		[a addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
		[self presentViewController:a animated:YES completion:nil];
		return;
	}
	if (!secure) {
		[self send:[NSString stringWithFormat:@"join %@\t", ssid]];
		return;
	}
	UIAlertController *a = [UIAlertController alertControllerWithTitle:[NSString stringWithFormat:@"Enter the password for “%@”", ssid]
	                                                            message:nil preferredStyle:UIAlertControllerStyleAlert];
	[a addTextFieldWithConfigurationHandler:^(UITextField *t) {
		t.placeholder = @"Password";
		t.secureTextEntry = YES;
	}];
	[a addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
	[a addAction:[UIAlertAction actionWithTitle:@"Join" style:UIAlertActionStyleDefault handler:^(UIAlertAction *x) {
		NSString *pw = a.textFields.firstObject.text ?: @"";
		[self send:[NSString stringWithFormat:@"join %@\t%@", ssid, pw]];
	}]];
	[self presentViewController:a animated:YES completion:nil];
}

@end

/* ---- glass on iOS 26, ordinary materials and tinted buttons before it (iOS 18) ---- */

static UIVisualEffect *BCCardEffect(void)
{
	if (@available(iOS 26.0, *)) {
		UIGlassEffect *glass = [UIGlassEffect effectWithStyle:UIGlassEffectStyleRegular];
		glass.interactive = YES;
		return glass;
	}
	return [UIBlurEffect effectWithStyle:UIBlurEffectStyleSystemThinMaterial];
}

static UIButtonConfiguration *BCButtonStyle(BOOL prominent)
{
	if (@available(iOS 26.0, *)) {
		return prominent ? UIButtonConfiguration.prominentGlassButtonConfiguration : UIButtonConfiguration.glassButtonConfiguration;
	}
	return prominent ? UIButtonConfiguration.filledButtonConfiguration : UIButtonConfiguration.tintedButtonConfiguration;
}

/* ---- Device tab: cards over a gradient (Liquid Glass on iOS 26) ---- */

static NSString *BCSysctlString(const char *name)
{
	char buf[256]; size_t n = sizeof(buf);
	if (sysctlbyname(name, buf, &n, NULL, 0) != 0) return @"?";
	buf[sizeof(buf) - 1] = 0;
	return [NSString stringWithUTF8String:buf] ?: @"?";
}

static long long BCSysctlNum(const char *name)
{
	long long v = 0; size_t n = sizeof(v);
	if (sysctlbyname(name, &v, &n, NULL, 0) != 0) return -1;
	return n == 4 ? (long long)*(int *)&v : v;
}

@interface BCDeviceController : UIViewController <CXProviderDelegate>
@property (nonatomic, strong) UIStackView *stack;
@property (nonatomic, strong) CXProvider *provider;
@property (nonatomic, strong) CXCallController *callController;
@end

@implementation BCDeviceController

- (UIView *)cardWithTitle:(NSString *)title symbol:(NSString *)symbol rows:(NSArray<NSArray<NSString *> *> *)rows
{
	UIVisualEffectView *card = [[UIVisualEffectView alloc] initWithEffect:BCCardEffect()];
	card.layer.cornerRadius = 26;
	card.layer.cornerCurve = kCACornerCurveContinuous;
	card.clipsToBounds = YES;
	UIStackView *v = [UIStackView new];
	v.axis = UILayoutConstraintAxisVertical;
	v.spacing = 8;
	v.translatesAutoresizingMaskIntoConstraints = NO;
	UILabel *head = [UILabel new];
	NSMutableAttributedString *t = [NSMutableAttributedString new];
	NSTextAttachment *ic = [NSTextAttachment textAttachmentWithImage:[SCSymbol(symbol) imageWithTintColor:UIColor.labelColor renderingMode:UIImageRenderingModeAlwaysOriginal]];
	[t appendAttributedString:[NSAttributedString attributedStringWithAttachment:ic]];
	[t appendAttributedString:[[NSAttributedString alloc] initWithString:[@"  " stringByAppendingString:title]]];
	head.attributedText = t;
	head.font = [UIFont systemFontOfSize:20 weight:UIFontWeightSemibold];
	[v addArrangedSubview:head];
	for (NSArray<NSString *> *r in rows) {
		UIStackView *h = [UIStackView new];
		UILabel *k = [UILabel new], *val = [UILabel new];
		k.text = r[0]; k.textColor = UIColor.secondaryLabelColor;
		val.text = r[1]; val.textAlignment = NSTextAlignmentRight; val.numberOfLines = 0;
		k.font = val.font = [UIFont systemFontOfSize:16];
		[h addArrangedSubview:k]; [h addArrangedSubview:val];
		[v addArrangedSubview:h];
	}
	[card.contentView addSubview:v];
	[NSLayoutConstraint activateConstraints:@[
		[v.topAnchor constraintEqualToAnchor:card.contentView.topAnchor constant:18],
		[v.bottomAnchor constraintEqualToAnchor:card.contentView.bottomAnchor constant:-18],
		[v.leadingAnchor constraintEqualToAnchor:card.contentView.leadingAnchor constant:20],
		[v.trailingAnchor constraintEqualToAnchor:card.contentView.trailingAnchor constant:-20],
	]];
	return card;
}

- (void)viewDidLoad
{
	[super viewDidLoad];
	self.title = @"Beryllium";
	/* something colourful behind the glass, so it has light to bend */
	CAGradientLayer *g = [CAGradientLayer layer];
	g.colors = @[ (id)[UIColor colorWithRed:0.10 green:0.55 blue:0.95 alpha:1].CGColor,
	              (id)[UIColor colorWithRed:0.55 green:0.25 blue:0.95 alpha:1].CGColor,
	              (id)[UIColor colorWithRed:0.98 green:0.45 blue:0.35 alpha:1].CGColor ];
	g.startPoint = CGPointMake(0, 0); g.endPoint = CGPointMake(1, 1);
	g.frame = UIScreen.mainScreen.bounds;
	[self.view.layer insertSublayer:g atIndex:0];
	UIScrollView *sc = [UIScrollView new];
	sc.translatesAutoresizingMaskIntoConstraints = NO;
	[self.view addSubview:sc];
	self.stack = [UIStackView new];
	self.stack.axis = UILayoutConstraintAxisVertical;
	self.stack.spacing = 16;
	self.stack.translatesAutoresizingMaskIntoConstraints = NO;
	[sc addSubview:self.stack];
	[NSLayoutConstraint activateConstraints:@[
		[sc.topAnchor constraintEqualToAnchor:self.view.topAnchor], [sc.bottomAnchor constraintEqualToAnchor:self.view.bottomAnchor],
		[sc.leadingAnchor constraintEqualToAnchor:self.view.leadingAnchor], [sc.trailingAnchor constraintEqualToAnchor:self.view.trailingAnchor],
		[self.stack.topAnchor constraintEqualToAnchor:sc.contentLayoutGuide.topAnchor constant:12],
		[self.stack.bottomAnchor constraintEqualToAnchor:sc.contentLayoutGuide.bottomAnchor constant:-24],
		[self.stack.leadingAnchor constraintEqualToAnchor:sc.frameLayoutGuide.leadingAnchor constant:16],
		[self.stack.trailingAnchor constraintEqualToAnchor:sc.frameLayoutGuide.trailingAnchor constant:-16],
	]];
	UIDevice.currentDevice.batteryMonitoringEnabled = YES;
	[self refresh];
}

- (void)refresh
{
	for (UIView *v in self.stack.arrangedSubviews) { [self.stack removeArrangedSubview:v]; [v removeFromSuperview]; }
	UIDevice *d = UIDevice.currentDevice;
	struct timeval bt = {0}; size_t n = sizeof(bt); sysctlbyname("kern.boottime", &bt, &n, NULL, 0);
	long up = (long)(time(NULL) - bt.tv_sec);
	long long mem = BCSysctlNum("hw.memsize");
	float lvl = d.batteryLevel;
	NSArray *states = @[ @"unknown", @"on battery", @"charging", @"full" ];
	NSArray *therm = @[ @"nominal", @"fair", @"serious", @"critical" ];
	[self.stack addArrangedSubview:[self cardWithTitle:@"Galaxy A8 (2018)" symbol:@"iphone.gen3" rows:@[
		@[ @"Running", [NSString stringWithFormat:@"iOS %@", d.systemVersion] ],
		@[ @"Kernel", BCSysctlString("kern.osrelease") ],
		@[ @"Presented as", BCSysctlString("hw.machine") ],
		@[ @"Uptime", [NSString stringWithFormat:@"%ldh %02ldm", up / 3600, (up / 60) % 60] ],
	]]];
	[self.stack addArrangedSubview:[self cardWithTitle:@"Processor & memory" symbol:@"cpu" rows:@[
		@[ @"CPU cores", [NSString stringWithFormat:@"%lld active of %lld", BCSysctlNum("hw.activecpu"), BCSysctlNum("hw.ncpu")] ],
		@[ @"Memory", mem > 0 ? [NSString stringWithFormat:@"%.2f GB", mem / 1073741824.0] : @"?" ],
		@[ @"Thermal", therm[MIN((NSUInteger)NSProcessInfo.processInfo.thermalState, therm.count - 1)] ],
	]]];
	[self.stack addArrangedSubview:[self cardWithTitle:@"Battery" symbol:@"battery.100.bolt" rows:@[
		@[ @"Level", lvl < 0 ? @"?" : [NSString stringWithFormat:@"%.0f %%", lvl * 100] ],
		@[ @"State", states[MIN((NSUInteger)d.batteryState, states.count - 1)] ],
	]]];
	[self.stack addArrangedSubview:[self powerCard]];
	[self.stack addArrangedSubview:[self callCard]];
	UIButton *b = [UIButton buttonWithConfiguration:BCButtonStyle(YES) primaryAction:
		[UIAction actionWithTitle:@"Refresh" image:SCSymbol(@"arrow.clockwise") identifier:nil handler:^(__kindof UIAction *a) { [self refresh]; }]];
	[self.stack addArrangedSubview:b];
}

/* Power: the A8 kernel's kern.sweet_power (xnu 1011): 1 restart into TWRP, 2 restart, 3 power off. Elsewhere (the
 * iOS Simulator, a real iPhone) the control does not exist and the buttons say so. */
static BOOL BCHasPowerControl(void)
{
	size_t n = 0;
	return sysctlbyname("kern.sweet_power", NULL, &n, NULL, 0) == 0;
}

- (void)askPower:(int)what title:(NSString *)title message:(NSString *)message
{
	UIAlertController *a = [UIAlertController alertControllerWithTitle:title message:message
							     preferredStyle:UIAlertControllerStyleAlert];
	[a addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
	[a addAction:[UIAlertAction actionWithTitle:title style:UIAlertActionStyleDestructive handler:^(UIAlertAction *x) {
		int v = what;
		if (sysctlbyname("kern.sweet_power", NULL, NULL, &v, sizeof(v)) != 0) {
			UIAlertController *e = [UIAlertController alertControllerWithTitle:@"Not available"
				message:[NSString stringWithFormat:@"The kernel refused (%s).", strerror(errno)]
				preferredStyle:UIAlertControllerStyleAlert];
			[e addAction:[UIAlertAction actionWithTitle:@"OK" style:UIAlertActionStyleDefault handler:nil]];
			[self presentViewController:e animated:YES completion:nil];
		}
	}]];
	[self presentViewController:a animated:YES completion:nil];
}

/* Phone: iOS's real incoming-call screen through CallKit (no modem: the A8 has no cellular yet). The caller shows as
 * "Beryllium Test"; answering opens iOS's in-call screen, ending it goes back. Delay lets you lock the phone first. */
- (CXProvider *)callProvider
{
	if (!self.provider) {
		CXProviderConfiguration *c = [[CXProviderConfiguration alloc] init];
		c.supportsVideo = NO;
		c.maximumCallsPerCallGroup = 1;
		c.supportedHandleTypes = [NSSet setWithObject:@(CXHandleTypePhoneNumber)];
		c.iconTemplateImageData = UIImagePNGRepresentation(SCSymbol(@"atom"));
		self.provider = [[CXProvider alloc] initWithConfiguration:c];
		[self.provider setDelegate:self queue:nil];
		self.callController = [[CXCallController alloc] init];
	}
	return self.provider;
}

- (void)fakeCallAfter:(NSTimeInterval)delay
{
	CXProvider *p = [self callProvider];
	dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(delay * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
		CXCallUpdate *u = [[CXCallUpdate alloc] init];
		u.remoteHandle = [[CXHandle alloc] initWithType:CXHandleTypePhoneNumber value:@"+1 555 0100"];
		u.localizedCallerName = @"Beryllium Test";
		u.hasVideo = NO;
		[p reportNewIncomingCallWithUUID:[NSUUID UUID] update:u completion:^(NSError *e) {
			if (e) {
				dispatch_async(dispatch_get_main_queue(), ^{
					UIAlertController *a = [UIAlertController alertControllerWithTitle:@"No call screen"
						message:e.localizedDescription preferredStyle:UIAlertControllerStyleAlert];
					[a addAction:[UIAlertAction actionWithTitle:@"OK" style:UIAlertActionStyleDefault handler:nil]];
					[self presentViewController:a animated:YES completion:nil];
				});
			}
		}];
	});
}

- (void)providerDidReset:(CXProvider *)provider { }
- (void)provider:(CXProvider *)provider performAnswerCallAction:(CXAnswerCallAction *)action { [action fulfill]; }
- (void)provider:(CXProvider *)provider performEndCallAction:(CXEndCallAction *)action { [action fulfill]; }
- (void)provider:(CXProvider *)provider performSetMutedCallAction:(CXSetMutedCallAction *)action { [action fulfill]; }

- (UIView *)callCard
{
	UIView *card = [self cardWithTitle:@"Phone" symbol:@"phone.fill" rows:@[ @[ @"Incoming call", @"simulated (CallKit)" ] ]];
	UIStackView *v = (UIStackView *)((UIVisualEffectView *)card).contentView.subviews.firstObject;
	UIStackView *row = [UIStackView new];
	row.axis = UILayoutConstraintAxisHorizontal;
	row.distribution = UIStackViewDistributionFillEqually;
	row.spacing = 10;
	NSArray *labels = @[ @"Ring now", @"In 10 s" ];
	NSArray *delays = @[ @1.0, @10.0 ];
	for (NSUInteger i = 0; i < labels.count; i++) {
		NSTimeInterval d = [delays[i] doubleValue];
		UIButtonConfiguration *c = BCButtonStyle(NO);
		c.imagePlacement = NSDirectionalRectEdgeTop;
		c.imagePadding = 6;
		UIButton *b = [UIButton buttonWithConfiguration:c primaryAction:
			[UIAction actionWithTitle:labels[i] image:SCSymbol(i ? @"timer" : @"phone.arrow.down.left") identifier:nil
					  handler:^(__kindof UIAction *x) { [self fakeCallAfter:d]; }]];
		[row addArrangedSubview:b];
	}
	[v addArrangedSubview:row];
	return card;
}

- (UIView *)powerCard
{
	BOOL ok = BCHasPowerControl();
	UIView *card = [self cardWithTitle:@"Power" symbol:@"power" rows:ok ? @[] : @[
		@[ @"Controls", @"only on the Galaxy A8" ] ]];
	UIStackView *v = (UIStackView *)((UIVisualEffectView *)card).contentView.subviews.firstObject;
	struct { NSString *title, *symbol, *message; int what; } items[3] = {
		{ @"Restart", @"arrow.clockwise.circle", @"Restart the phone into iOS?", 2 },
		{ @"Recovery", @"wrench.and.screwdriver", @"Restart the phone into TWRP?", 1 },
		{ @"Power Off", @"power", @"Turn the phone off? With a cable plugged in it may show the charging screen instead.", 3 },
	};
	UIStackView *row = [UIStackView new];
	row.axis = UILayoutConstraintAxisHorizontal;
	row.distribution = UIStackViewDistributionFillEqually;
	row.spacing = 10;
	for (int i = 0; i < 3; i++) {
		int what = items[i].what;
		NSString *title = items[i].title, *message = items[i].message;
		UIButtonConfiguration *c = BCButtonStyle(NO);
		c.imagePlacement = NSDirectionalRectEdgeTop;
		c.imagePadding = 6;
		UIButton *b = [UIButton buttonWithConfiguration:c primaryAction:
			[UIAction actionWithTitle:title image:SCSymbol(items[i].symbol) identifier:nil handler:^(__kindof UIAction *x) {
				[self askPower:what title:title message:message];
			}]];
		b.enabled = ok;
		[row addArrangedSubview:b];
	}
	[v addArrangedSubview:row];
	return card;
}

@end

/* ---- app ---- */

@interface SCAppDelegate : UIResponder <UIApplicationDelegate>
@property (nonatomic, strong) UIWindow *window;
@end

@implementation SCAppDelegate

- (BOOL)application:(UIApplication *)app didFinishLaunchingWithOptions:(NSDictionary *)opts
{
	SCListController *wifi = [SCListController new], *bt = [SCListController new];
	bt.bluetooth = YES;
	UINavigationController *n1 = [[UINavigationController alloc] initWithRootViewController:wifi];
	UINavigationController *n2 = [[UINavigationController alloc] initWithRootViewController:bt];
	n1.navigationBar.prefersLargeTitles = n2.navigationBar.prefersLargeTitles = YES;
	n1.tabBarItem = [[UITabBarItem alloc] initWithTitle:@"Wi-Fi" image:SCSymbol(@"wifi") tag:0];
	n2.tabBarItem = [[UITabBarItem alloc] initWithTitle:@"Bluetooth" image:SCSymbol(@"dot.radiowaves.left.and.right") tag:1];
	UINavigationController *n0 = [[UINavigationController alloc] initWithRootViewController:[BCDeviceController new]];
	n0.navigationBar.prefersLargeTitles = YES;
	n0.tabBarItem = [[UITabBarItem alloc] initWithTitle:@"Device" image:SCSymbol(@"iphone.gen3") tag:2];
	UITabBarController *tabs = [UITabBarController new];
	tabs.viewControllers = @[ n0, n1, n2 ];
	self.window = [[UIWindow alloc] initWithFrame:UIScreen.mainScreen.bounds];
	self.window.rootViewController = tabs;
	[self.window makeKeyAndVisible];
	return YES;
}

@end

int main(int argc, char *argv[])
{
	@autoreleasepool {
		return UIApplicationMain(argc, argv, nil, NSStringFromClass([SCAppDelegate class]));
	}
}
