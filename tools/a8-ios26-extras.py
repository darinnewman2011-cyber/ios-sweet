#!/usr/bin/env python3
"""Re-apply the phone's iOS 26.6.2 (23G90) root changes to a freshly built root (after mkiosroot-mac.sh).

  sudo a8-ios26-extras.py MOUNTED_ROOT STUDIO_DIR

STUDIO_DIR holds disabled-daemons.plist and disabled-apps.txt. From the studio PATCHES.txt (11-25 entries):
  launchd.plist     the jobs in disabled-daemons.plist removed
  /Applications     the apps in disabled-apps.txt moved to /Applications.disabled
  extensions        -[EXExtensionPointEnumerator initWithSDKDictionary:urls:config:] always reads extensions.plist
  activation        /private/var/mobile/Library/mad/data_ark.plist
NOT here: the GPU driver (install-gpu-root.py), and the phone's SSH, Wi-Fi, LSE and audio changes.
Safe to run twice.
"""
import os, plistlib, sys

root, studio = sys.argv[1:3]
R = lambda p: os.path.join(root, p)
sv = plistlib.load(open(R('System/Library/CoreServices/SystemVersion.plist'), 'rb'))
if sv['ProductBuildVersion'] != '23G90':
    sys.exit(f"root is {sv['ProductBuildVersion']}, these changes are for 23G90 only")

p = R('System/Library/xpc/launchd.plist')
plist = plistlib.load(open(p, 'rb'))
off = plistlib.load(open(os.path.join(studio, 'disabled-daemons.plist'), 'rb'))
gone = [k for k in off if plist['LaunchDaemons'].pop(k, None) is not None]
data = plistlib.dumps(plist, fmt=plistlib.FMT_BINARY)
with open(p, 'r+b') as f:                       # in place: owner and mode stay
    f.write(data)
    f.truncate()
print(f'launchd.plist: {len(gone)} of {len(off)} jobs removed')

dst, moved, missing = R('Applications.disabled'), 0, []
os.makedirs(dst, exist_ok=True)
for name in open(os.path.join(studio, 'disabled-apps.txt')).read().split('\n'):
    name = name.strip()
    if not name:
        continue
    app = name if name.endswith('.app') else name + '.app'
    if '/' in app:
        sys.exit(f'unexpected name in disabled-apps.txt: {name!r}')
    if os.path.isdir(R('Applications/' + app)) and not os.path.exists(os.path.join(dst, app)):
        os.rename(R('Applications/' + app), os.path.join(dst, app))
        moved += 1
    elif not os.path.isdir(os.path.join(dst, app)):
        missing.append(app)
print(f'apps: {moved} moved to /Applications.disabled; not found: {missing or "none"}')

p, at = R('System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e.01'), 0x4bc1984
old, new = bytes.fromhex('20030036'), bytes.fromhex('19000014')
with open(p, 'r+b') as f:
    f.seek(at)
    cur = f.read(4)
    if cur == old:
        f.seek(at)
        f.write(new)
        print('extensions patch: applied')
    elif cur == new:
        print('extensions patch: already there')
    else:
        print(f'WARNING: extensions patch NOT applied: {cur.hex()} at 0x{at:x}, expected {old.hex()}')

d = R('private/var/mobile/Library/mad')
for q in (R('private/var/mobile/Library'), d):
    if not os.path.isdir(q):
        os.mkdir(q, 0o755)
        os.chown(q, 501, 501)
ark = os.path.join(d, 'data_ark.plist')
with open(ark, 'wb') as f:
    plistlib.dump({'-ActivationState': 'Activated', '-BrickState': False, '-BuildVersion': '23G90',
                   '-ProductVersion': '26.6.2', '-DataMigrationCompleted': True,
                   '-PreSydroDataMigrationCompleted': True}, f, fmt=plistlib.FMT_BINARY)
os.chown(ark, 501, 501)
os.chmod(ark, 0o600)
print('activation ark written')
