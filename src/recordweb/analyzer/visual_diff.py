"""Screenshot visual diff (Pillow): fraction of pixels that changed."""
from PIL import Image, ImageChops


def compare_images(path_a, path_b, threshold=25, out_diff=None):
    ia = Image.open(path_a).convert("RGB")
    ib = Image.open(path_b).convert("RGB")
    same_size = ia.size == ib.size
    if not same_size:
        ib = ib.resize(ia.size)
    diff = ImageChops.difference(ia, ib)
    gray = diff.convert("L")
    hist = gray.histogram()
    total = max(ia.width * ia.height, 1)
    changed = sum(hist[int(threshold) + 1:])
    mean = sum(i * c for i, c in enumerate(hist)) / total
    if out_diff:
        diff.point(lambda v: min(255, v * 4)).save(out_diff)
    return {
        "ratio": round(changed / total, 6),
        "mean_diff": round(mean, 3),
        "width": ia.width,
        "height": ia.height,
        "size_a": list(ia.size),
        "size_b": list(ib.size),
        "same_size": same_size,
    }
