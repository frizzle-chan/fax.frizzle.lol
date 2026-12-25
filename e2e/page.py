"""
Reading a printed fax: where its parts are, and how it differs from another one.

golden/page.png is what the image named in golden/page.json printed for
`fax_test.FAX_TEXT` and friends; `e2e/run <image> --update-golden` replaces it.
"""
import json
from pathlib import Path
from typing import Dict, List, Tuple

from PIL import Image, ImageChops

GOLDEN = Path(__file__).parent / 'golden' / 'page.png'
PARTS = ['avatar', 'name', 'timestamp', 'text', 'png', 'jpeg']

Rows = Tuple[int, int]


def split(page: Image.Image) -> List[Rows]:
    """The [top, bottom) rows of each part: parts have 8 or more blank rows between."""
    parts: List[Rows] = []
    for y in range(page.height):
        if page.crop((0, y, page.width, y + 1)).getextrema() == (255, 255):
            continue  # nothing but white
        if parts and y - parts[-1][1] < 8:
            parts[-1] = (parts[-1][0], y + 1)
        else:
            parts.append((y, y + 1))
    return parts


def parts(page: Image.Image) -> Dict[str, Image.Image]:
    rows = split(page)
    assert len(rows) == len(PARTS), f'expected the parts {PARTS}, but found {rows}'
    return {name: page.crop((0, top, page.width, bottom))
            for name, (top, bottom) in zip(PARTS, rows, strict=True)}


def pixels_apart(a: Image.Image, b: Image.Image) -> int:
    assert a.size == b.size, f'{a.size} is not {b.size}'
    return ImageChops.logical_xor(a.convert('1'), b.convert('1')).histogram()[255]


def tone_apart(a: Image.Image, b: Image.Image) -> float:
    """The worst difference in grey, 0 to 1, over all 16x16 squares.

    Another CPU or image library may round a photo's greys differently, which
    moves dots around without changing what one sees.
    """
    small = [i.convert('L').resize((i.width // 16, i.height // 16), Image.Resampling.BOX)
             for i in (a, b)]
    darkest = ImageChops.difference(small[0], small[1]).getextrema()[1]
    assert isinstance(darkest, (int, float))
    return darkest / 255


def compare(page: Image.Image, reference: Image.Image) -> Tuple[str, List[str]]:
    """A one-line summary, and what is wrong (nothing, if it is the same fax)."""
    if page.size != reference.size:
        return 'different page size', [f'the page is {page.size}, not {reference.size}']
    count = pixels_apart(page, reference)
    box = ImageChops.logical_xor(page, reference).getbbox()
    share = 100 * count / (page.width * page.height)
    summary = f'{count} of {page.width * page.height} pixels differ ({share:.3f}%)'
    summary += f', all within {box}' if box else ''
    wrong = []
    ours, theirs = parts(page), parts(reference)
    for name in PARTS:
        if ours[name].size != theirs[name].size:
            wrong.append(f'{name}: {ours[name].size}, not {theirs[name].size}')
        elif name in ('name', 'timestamp', 'text'):
            if moved := pixels_apart(ours[name], theirs[name]):
                wrong.append(f'{name}: {moved} pixels differ')
        elif (tone := tone_apart(ours[name], theirs[name])) > 0.1:
            wrong.append(f'{name}: up to {tone:.0%} lighter or darker')
    return summary, wrong


def save_golden(page: Image.Image, image: str, digest: str) -> None:
    parts(page)  # refuses a page that is not laid out as expected
    page.save(GOLDEN, optimize=True)
    about = {'printed_by': image, 'image_id': digest}
    GOLDEN.with_suffix('.json').write_text(json.dumps(about, indent=4) + '\n')
