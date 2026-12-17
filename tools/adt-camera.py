#!/usr/bin/env python3
"""Give the A8's ADT /arm-io/isp with camera-rear, so MobileGestalt answers still-camera / rear-facing-camera and SpringBoard
shows Camera.app (its SBAppTags = still-camera). The method is HakiOS's adt-isp-node.py (MIT-0); no compatible or
device_type, so nothing matches it. Only camera-rear: the A8's kernel (xnu 0202) drives the rear S5K2P6 only.

  adt-camera.py IN.adt OUT.adt
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import adt

src, dst = sys.argv[1], sys.argv[2]
root, _ = adt.parse(open(src, 'rb').read())
armio = next(c for c in root.children if c.name == 'arm-io')
assert not any(c.name == 'isp' for c in armio.children), 'already has /arm-io/isp'
n = adt.Node()
n.props = [('name', 0, b'isp\0'), ('camera-rear', 0, (1).to_bytes(4, 'little'))]
armio.children.append(n)
open(dst, 'wb').write(adt.serialize(root))
print(f'{dst}: /arm-io/isp with camera-rear')
