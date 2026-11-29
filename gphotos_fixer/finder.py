"""
finder.py
---------
Locates the companion .json metadata file for a given media file.

Google Takeout is notorious for inconsistent JSON naming. Known patterns:

    photo.jpg.json                        standard
    photo.jpg.supplemental-metadata.json  newer exports
    photo.jpg.supplemental-met.json       truncated (Windows MAX_PATH)
    photo.jpg.supplemental-meta.json      truncated
    photo.jpg.supplemen.json              truncated
    photo.jpg.suppl.json                  truncated
    photo.jp.json                         file extension truncated
    photo.json                            extension replaced
    photo_.mp4 → photo.json              trailing underscore in media name
    lp_image (21)(1).jpeg                 duplicate copies share one JSON
      → lp_image (21).jpeg.supplemental-metadata.json
    IMG_0204-edited.JPG                   edited copy has NO JSON of its own;
      → IMG_0204.JPG.supplemental-metadata.json  (the original's JSON)

Rather than maintaining an ever-growing list of suffixes, we use
os.listdir() and a prefix-match strategy, which handles all current and
future truncation variants without any changes to this file.

Windows MAX_PATH (260 chars) makes glob() unreliable for long filenames,
so we deliberately avoid it here.
"""

import os
import re
import unicodedata
from bisect import bisect_left
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=16)
def _index(parent: Path) -> tuple[frozenset[str], list[str]]:
    """
    List *parent* once and keep it in memory.

    Returns (all entry names as a set, sorted list of the *.json names).
    Without this, every single photo triggered a fresh os.listdir() plus
    several linear scans over it, which is O(n^2) per folder -- a Takeout
    "Photos from YYYY" folder with tens of thousands of files took hours.
    The source folder is never modified during a run, so caching is safe.
    """
    names = os.listdir(parent)
    return frozenset(names), sorted(n for n in names if n.lower().endswith(".json"))


# Google Photos writes an edited copy next to the original as
# "<name>-edited.<ext>" (localized in non-English accounts). The edited copy
# never gets a sidecar JSON of its own -- the metadata lives on the original.
_EDITED_WORDS = frozenset({
    "edited", "edit", "effects", "smile", "mix",               # en
    "düzenlendi", "duzenlendi",                                # tr
    "bearbeitet", "bewerkt", "modifié", "modifie", "éditée",   # de nl fr
    "editado", "modificato", "edytowane", "redigerad",         # es/pt it pl sv
    "redigeret", "muokattu",                                   # da fi
})
# "-" + letters (combining marks allowed so NFD names from macOS still match)
_DASH_WORD_RE = re.compile(r"-((?:[^\W\d_]|[\u0300-\u036f])+)$")


def original_candidates(photo_path: Path) -> list[Path]:
    """
    If *photo_path* looks like a Google Photos edited copy
    (``IMG_0204-edited.JPG``), return the path its original would have
    (``IMG_0204.JPG``); otherwise return [].

    Known localized words are trusted. For an unknown word (a locale we
    haven't listed) we only accept it when the original really exists next to
    it, so a plain name like ``my-photo.jpg`` is never mistaken for an edit.
    """
    stem, suffix = photo_path.stem, photo_path.suffix
    m = _DASH_WORD_RE.search(stem)
    if not m:
        return []
    base = stem[:m.start()]
    if not base:
        return []
    candidate = photo_path.with_name(base + suffix)
    word = unicodedata.normalize("NFC", m.group(1)).lower()
    if word in _EDITED_WORDS:
        return [candidate]
    try:
        entries, _ = _index(photo_path.parent)
    except OSError:
        return []
    return [candidate] if candidate.name in entries else []


def find_json(photo_path: Path, _try_original: bool = True) -> Path | None:
    """
    Return the companion JSON metadata file for *photo_path*, or None.

    Search order:
      1. Exact name prefix match:  photo.jpg → photo.jpg*.json
      2. Extension replaced:       photo.jpg → photo.json
      3. Trailing punctuation:     photo_.mp4 → photo.mp4*.json / photo.json
      4. Trailing copy index:      lp_image (21)(1).jpeg → lp_image (21).jpeg*.json
      5. All copy indices removed: lp_image (3)(1).jpeg → lp_image.jpeg*.json
      6. Truncated extension:      photo.jpg → photo.jp*.json, photo.j*.json
      7. Edited copy:              photo-edited.jpg → (steps 1-6 for photo.jpg)
    """
    parent = photo_path.parent
    name   = photo_path.name    # e.g. lp_image (21)(1).jpeg
    stem   = photo_path.stem    # e.g. lp_image (21)(1)
    suffix = photo_path.suffix  # e.g. .jpeg

    try:
        entries, json_names = _index(parent)
    except OSError:
        return None

    def first_with_prefix(prefix: str) -> Path | None:
        """Return the first .json entry whose name starts with *prefix* (binary search)."""
        i = bisect_left(json_names, prefix)
        if i < len(json_names) and json_names[i].startswith(prefix):
            return parent / json_names[i]
        return None

    def exact(name_: str) -> Path | None:
        """Return entry if it exists verbatim in the directory."""
        if name_ in entries:
            return parent / name_
        return None

    # ── 1. Full name prefix ───────────────────────────────────────────────────
    result = first_with_prefix(name)
    if result:
        return result

    # ── 2. Extension replaced: photo.jpg → photo.json ────────────────────────
    result = exact(stem + ".json")
    if result:
        return result

    # ── 3. Trailing _ or - in stem: photo_.mp4 → photo.mp4 / photo ──────────
    clean_trail = re.sub(r"[_-]+$", "", stem)
    if clean_trail != stem:
        result = (
            first_with_prefix(clean_trail + suffix)
            or exact(clean_trail + ".json")
        )
        if result:
            return result

    # ── 4. Trailing copy index: lp_image (21)(1) → lp_image (21) ─────────────
    clean_last = re.sub(r"\(\d+\)$", "", stem).strip()
    if clean_last != stem:
        result = first_with_prefix(clean_last + suffix)
        if result:
            return result

    # ── 5. All copy indices removed: lp_image (3)(1) → lp_image ─────────────
    clean_all = re.sub(r"\(\d+\)", "", stem).strip()
    if clean_all != stem:
        result = first_with_prefix(clean_all + suffix)
        if result:
            return result

    # ── 6. Truncated file extension: photo.jpg → photo.jp, photo.j ──────────
    for trim in range(1, len(suffix) - 1):
        result = first_with_prefix(name[:-trim])
        if result:
            return result

    # ── 7. Edited copy: IMG_0204-edited.JPG → JSON of IMG_0204.JPG ───────────
    if _try_original:
        for original in original_candidates(photo_path):
            result = find_json(original, _try_original=False)
            if result:
                return result

    return None
