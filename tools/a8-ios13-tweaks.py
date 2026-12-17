#!/usr/bin/env python3
"""Bring-up changes for an iOS 13 (A11, arm64) root: sweet-root-tweaks.py's steps that still apply, plus iOS 13's own.

  sudo a8-ios13-tweaks.py MOUNTED_ROOT

iOS 13 has no /System/Library/xpc/launchd.plist: launchd reads /System/Library/LaunchDaemons, and its boot tasks are
inside the launchd binary. So here the CommCenter jobs move to LaunchDaemons.disabled, and /etc/fstab (an iPhone's
disks, not the A8's) becomes fstab.orig. Safe to run twice.
"""
import importlib.util, os, sys

root = sys.argv[1]
spec = importlib.util.spec_from_file_location(
    'tw', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'sweet-root-tweaks.py'))
sys.dont_write_bytecode = True
tw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tw)

sv = tw.load(os.path.join(root, 'System/Library/CoreServices/SystemVersion.plist'))
tw.BUILD, tw.VERSION = sv['ProductBuildVersion'], sv['ProductVersion']
if not tw.VERSION.startswith('13.'):
    sys.exit(f'this is iOS {tw.VERSION}, not 13')
print('root build', tw.BUILD, tw.VERSION)

src, dst = (os.path.join(root, 'System/Library/' + d) for d in ('LaunchDaemons', 'LaunchDaemons.disabled'))
os.makedirs(dst, exist_ok=True)
for name in sorted(os.listdir(src)):
    if name.startswith('com.apple.CommCenter'):
        os.rename(os.path.join(src, name), os.path.join(dst, name))
        print('job disabled:', name)

fstab = os.path.join(root, 'private/etc/fstab')
if os.path.exists(fstab):
    os.rename(fstab, fstab + '.orig')
    print('fstab -> fstab.orig')

for sub in ('Library', 'Library/Preferences'):
    d = os.path.join(root, 'private/var/mobile', sub)
    if not os.path.isdir(d):
        os.mkdir(d, 0o755)
        os.chown(d, tw.MOBILE, tw.MOBILE)
        print('mkdir', d)
tw.containers(root)
tw.audio(root)
tw.staged_apps(root)
tw.merge_pref(root, 'com.apple.migration', {
    'LastSystemVersion': tw.BUILD, 'DMUserDataDisposition': {'SyntheticDidUpgrade': False, 'buildVersion': tw.BUILD}})
tw.merge_pref(root, 'com.apple.springboard', {
    'BKNoWatchdogs': True, 'FBLaunchWatchdogExceptions': {'com.apple.purplebuddy': 100.0},
    'MCForceShowCloudConfigurationUI': False})
tw.merge_pref(root, 'com.apple.purplebuddy', {
    'SetupDone': True, 'SetupFinishedAllSteps': True, 'SetupVersion': 11, 'daemonizeNeedsToRun': False})
print('IOS13_TWEAKS_OK')
