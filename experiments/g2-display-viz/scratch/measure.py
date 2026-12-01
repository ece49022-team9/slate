import io, sys, zlib, glob, time, base64
import numpy as np
from PIL import Image

def rgb565(a):
    a = a.astype(np.uint16)
    return ((a[...,0] >> 3) << 11) | ((a[...,1] >> 2) << 5) | (a[...,2] >> 3)

W, H = 224, 168
print(f"{'image':10} {'raw565':>8} {'z565':>8} {'pal256':>8} {'pal64':>8} {'pal32':>8} {'jpg70':>8} {'jpg85':>8}")
for path in sorted(glob.glob(sys.argv[1] + "/*.jpg")):
    im = Image.open(path).convert("RGB")
    im = im.resize((W, int(im.height * W / im.width)), Image.LANCZOS)
    top = max(0, (im.height - H) // 2)
    im = im.crop((0, top, W, top + H))
    a = np.asarray(im)
    raw = rgb565(a).astype("<u2").tobytes()
    out = [len(raw), len(zlib.compress(raw, 9))]
    for colors in (256, 64, 32):
        q = im.quantize(colors=colors, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.FLOYDSTEINBERG)
        idx = np.asarray(q).astype(np.uint8)
        if colors <= 16:
            packed = idx.tobytes()
        else:
            packed = idx.tobytes()
        out.append(len(zlib.compress(packed, 9)) + colors * 2)
    for qual in (70, 85):
        b = io.BytesIO(); im.save(b, "JPEG", quality=qual, optimize=True); out.append(len(b.getvalue()))
    print(f"{path.split('/')[-1]:10} " + " ".join(f"{v:8d}" for v in out))
