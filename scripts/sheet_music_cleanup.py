#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pymupdf>=1.24,<2", "opencv-python-headless>=4.9", "numpy>=1.26"]
# ///
"""Sheet Music Cleanup: scanned sheet music PDF -> clean PDF in the target format (default A4) + check PDF.

Purpose:    scanned sheet music looks like the original print: target format, centered,
            straight, without binding marks or handwriting.
Works when: every printed mark survives untouched, and the check PDF shows
            every removed pixel in a contrast colour.

Hard rule:  this script only DELETES pixels (sets them to white). It never draws
            or redraws notes, text or symbols. Single exception: `repair_lines`
            closes gaps in staff lines inside rectangles the reviewer marks (blue in the
            check PDF). Geometry = 1 uniform rotate + scale + shift per page, so
            the layout cannot change.

Process (driven by the skill file; reviewer = Claude, or a person, looking at the pictures):
    analyze   render + straighten each page, propose removal candidates
    crop      zoom into a region of a page overview (for the review)
    sheet     contact sheets of all candidates of a class (for the review)
    rects     before/after picture of every hand-set rectangle (mandatory check)
    touches   before/after picture of every place where a removal touches print (mandatory check)
    leftovers scan the result for marks that are still gray inside (missed pencil)
    proof     the result of every page in 2 halves with a pixel ruler (the reviewer reads each page once)
    compare   before/after picture of every difference to an earlier clean PDF (after script changes)
    build     apply the reviewed plan -> clean PDF, check PDF, report; `ask` rectangles in plan.json =
              marks left in because the reviewer is unsure: numbered orange frame in the check PDF.
              Check PDF: per page the check view (left) + the clean page (right), twice the sheet width

Rectangles in plan.json (per page, analysis px): erase, erase_faint, erase_pale, erase_strokes, repair_lines,
keep, ask; `paper` = the sheet inside the scan, set by `analyze` when the paper is shorter than the glass.
    selftest  synthetic scan; fails if printed ink is lost

Run:  uv run sheet_music_cleanup.py <command> ...

PyMuPDF stays below version 2: from 2.0 on it installs pymupdf_layout, which this script does not use and
which is not free for commercial use (PolyForm Noncommercial, checked 15.12.26). 1.x is plain AGPL.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import cv2
import pymupdf as fitz
import numpy as np

FORMATS = {"A3": (297.0, 420.0), "A4": (210.0, 297.0), "A5": (148.0, 210.0), "B4": (250.0, 353.0),
           "B5": (176.0, 250.0), "Letter": (215.9, 279.4)}   # target sheet, portrait, mm


def sheet_size(name: str) -> tuple[str, tuple[float, float]]:
    """Target format by name ("A4") or as width x height in mm ("230x305")."""
    for key, size in FORMATS.items():
        if key.lower() == name.strip().lower():
            return key, size
    try:
        w, h = (float(v) for v in name.lower().replace(",", ".").split("x"))
    except ValueError:
        raise SystemExit(f"unknown format {name!r}: use one of {', '.join(FORMATS)} or WIDTHxHEIGHT in mm") from None
    return f"{w:g} x {h:g} mm", (w, h)
LOOSE = 205            # flattened gray below this = ink of any kind (paper = 255)
# Tone curve of the clean page: >= WHITE -> white, <= BLACK -> black. WHITE sits just below paper
# white so that pale gray print survives (bug 21.11.26: 235 silently wiped a light-gray subtitle).
WHITE, BLACK = 250, 50
EDGE_BAND_MM = 15      # ink touching the scan edge and staying inside this band = scan edge artifact
MARGIN_BAND_MM = 25    # punch holes + loose margin marks are searched inside this band
HARD = {"edge", "edge?", "hole", "hole?", "margin", "margin-faint", "dust"}  # removed as whole shapes
SOFT = {"faint", "color"}                           # removed pixel-wise, dark print underneath stays
ERASERS = ("erase", "erase_faint", "erase_pale", "erase_strokes")   # rectangle kinds in plan.json that remove
MAGENTA = (126, 0, 230)  # BGR
BLUE = (255, 120, 0)     # BGR
ORANGE = (0, 140, 255)   # BGR
# Comment lines at the bottom of the check PDF, per language (--lang). New language = 1 more entry with the same keys.
COMMENTS = {
    "de": {"left": "S. {page} · Drehung {angle:+.2f}° · Maßstab {scale:.0f} % · {regions} Bereiche entfernt ({pct:.1f} % der Schwärze) · "
                   "Magenta = entfernt · Blau = ergänzt (Linien-Reparatur)",
           "ask": " · Orange = Rückfrage, bleibt drin", "right": "S. {page} · bereinigte Seite, wie im finalen PDF"},
    "en": {"left": "p. {page} · rotated {angle:+.2f}° · scale {scale:.0f} % · {regions} areas removed ({pct:.1f} % of the ink) · "
                   "magenta = removed · blue = added (line repair)",
           "ask": " · orange = question, left in", "right": "p. {page} · cleaned page, as in the final PDF"},
    "fr": {"left": "p. {page} · rotation {angle:+.2f}° · échelle {scale:.0f} % · {regions} zones supprimées ({pct:.1f} % de l'encre) · "
                   "magenta = supprimé · bleu = ajouté (réparation de ligne)",
           "ask": " · orange = question, conservé", "right": "p. {page} · page nettoyée, comme dans le PDF final"},
    "it": {"left": "p. {page} · rotazione {angle:+.2f}° · scala {scale:.0f} % · {regions} aree rimosse ({pct:.1f} % dell'inchiostro) · "
                   "magenta = rimosso · blu = aggiunto (riparazione linee)",
           "ask": " · arancione = domanda, lasciato", "right": "p. {page} · pagina pulita, come nel PDF finale"},
}


def px(mm: float, dpi: float) -> float:
    return mm / 25.4 * dpi


def mm2_to_px(area_mm2: float, dpi: float) -> float:
    return area_mm2 * (dpi / 25.4) ** 2


# ---------- rendering ----------

def source_dpi(page: fitz.Page) -> int:
    """Native resolution of the scan image on this page, clamped to 200-600."""
    best = 0.0
    for info in page.get_image_info():
        width_pt = info["bbox"][2] - info["bbox"][0]
        if width_pt > 0.5 * page.rect.width:
            best = max(best, info["width"] / (width_pt / 72))
    return int(min(600, max(200, round(best)))) if best else 300


def render(page: fitz.Page, dpi: int) -> np.ndarray:
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csRGB, alpha=False)
    rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


# ---------- image basics ----------

def estimate_skew(gray: np.ndarray) -> tuple[float, float]:
    """Angle (degrees) that makes staff + text lines horizontal, plus a confidence ratio."""
    h, w = gray.shape
    s = 1200 / max(h, w)
    small = cv2.resize(gray, None, fx=s, fy=s, interpolation=cv2.INTER_AREA) if s < 1 else gray
    thr, _ = cv2.threshold(small, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    ink = (small < thr).astype(np.float32)
    hh, ww = ink.shape
    y0, y1, x0, x1 = int(0.1 * hh), int(0.9 * hh), int(0.1 * ww), int(0.9 * ww)

    def score(a: float) -> float:
        m = cv2.getRotationMatrix2D((ww / 2, hh / 2), a, 1.0)
        p = cv2.warpAffine(ink, m, (ww, hh), flags=cv2.INTER_LINEAR)[y0:y1, x0:x1].sum(axis=1)
        return float(((p[1:] - p[:-1]) ** 2).sum())

    coarse = np.arange(-7, 7.01, 0.25)
    sc = [score(a) for a in coarse]
    a0 = coarse[int(np.argmax(sc))]
    fine = np.arange(a0 - 0.25, a0 + 0.2501, 0.02)
    sf = [score(a) for a in fine]
    conf = max(sf) / (float(np.median(sc)) + 1e-9)
    return float(fine[int(np.argmax(sf))]), float(conf)


def rot_matrix(w: int, h: int, angle: float) -> tuple[np.ndarray, tuple[int, int]]:
    m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    c, s = abs(m[0, 0]), abs(m[0, 1])
    nw, nh = int(np.ceil(w * c + h * s)), int(np.ceil(w * s + h * c))
    m[0, 2] += nw / 2 - w / 2
    m[1, 2] += nh / 2 - h / 2
    return m, (nw, nh)


def flatten(gray: np.ndarray, dpi: float, paper: float) -> np.ndarray:
    """Even out paper tone + shadows so paper = 255. Shapes are not touched."""
    s = 75 / dpi
    small = cv2.resize(gray, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    k = int(round(px(6, 75))) | 1
    bg = cv2.morphologyEx(small, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8))
    bg = cv2.GaussianBlur(bg, (0, 0), k / 4)
    bg = np.maximum(bg.astype(np.float32), 0.6 * paper)  # large dark areas stay dark
    bg = cv2.resize(bg, (gray.shape[1], gray.shape[0]), interpolation=cv2.INTER_LINEAR)
    return np.clip(gray.astype(np.float32) / bg * 255, 0, 255).astype(np.uint8)


def levels(img: np.ndarray) -> np.ndarray:
    lut = (np.clip((np.arange(256) - BLACK) / (WHITE - BLACK), 0, 1) * 255).astype(np.uint8)
    return cv2.LUT(img, lut)


def dilate(mask: np.ndarray, size: int) -> np.ndarray:
    return cv2.dilate(mask.astype(np.uint8), np.ones((size, size), np.uint8)) > 0


def prepare(bgr: np.ndarray, dpi: int, angle: float | None = None) -> SimpleNamespace:
    """Straightened working copy of one page + its ink masks (analysis space)."""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    paper = float(np.percentile(gray[::8, ::8], 90))
    conf = None
    if angle is None:
        angle, conf = estimate_skew(gray)
        if conf < 1.5:  # no clear lines on the page -> do not rotate on a guess
            angle = 0.0
    rot, (w, h) = rot_matrix(gray.shape[1], gray.shape[0], angle)
    g = cv2.warpAffine(gray, rot, (w, h), flags=cv2.INTER_CUBIC, borderValue=paper)
    col = cv2.warpAffine(bgr, rot, (w, h), flags=cv2.INTER_LINEAR, borderValue=(paper,) * 3)
    valid = cv2.warpAffine(np.full(gray.shape, 255, np.uint8), rot, (w, h), flags=cv2.INTER_NEAREST) > 0
    flat = flatten(g, dpi, paper)
    loose = (flat < LOOSE) & valid
    sample = flat[loose][::16]
    dark = float(np.percentile(sample, 5)) if sample.size else 0.0
    # Measured 21.11.26 on 2 gray scans: print stroke centres 0-70, pencil 85-170.
    core_thr = dark + 0.28 * (255 - dark)  # adapts to how black the print is in this scan
    core = (flat < core_thr) & valid
    r = max(1, round(dpi / 150))
    # Pale strokes away from solid print (pencil?). Lone black grains <= 0.06 mm2 do not count as print:
    # a pencil stroke is full of them, and they used to hide most of the stroke from this mask.
    n, lab, st, _ = cv2.connectedComponentsWithStats(core.astype(np.uint8), connectivity=8)
    solid = (st[:, cv2.CC_STAT_AREA] > mm2_to_px(0.06, dpi))[lab] & core
    faint = loose & ~dilate(solid, 2 * r + 1)
    return SimpleNamespace(gray=gray, paper=paper, angle=float(angle), conf=conf, rot=rot, size=(w, h),
                           col=col, valid=valid, flat=flat, loose=loose, core=core, faint=faint)


def paper_bottom(P: SimpleNamespace, dpi: int) -> int | None:
    """Row where the paper ends above the scan's bottom edge (sheet shorter than the scanner glass), else None.

    Sign: a gray band >= 4 mm high, across the page, reaching the bottom edge, without black ink in it.
    The row is set 1.5 mm above the band so the paper's edge line goes too. (21.11.26: US Letter
    on an A4 glass left a gray band + edge line on all 89 pages.)
    "Gray" = darker than this page's own paper in its middle half; print = any 1 mm of rows with ink in it.
    (17.12.26: on a yellowed page, slightly darker at the foot, the footer line was cut off as "below the paper".)
    """
    w, h = P.size
    g = cv2.warpAffine(P.gray, P.rot, (w, h), flags=cv2.INTER_LINEAR, borderValue=128)
    rows = np.median(g[:, w // 10: w * 9 // 10], axis=1)
    gray_row = rows < min(245.0, float(np.median(rows[h // 4: h * 3 // 4])) - 8)
    white = np.flatnonzero(~gray_row)
    y = int(white.max()) + 1 if white.size else 0
    # black ink is looked for in the same middle 80 % of the width: binding rings at the side run through the band
    if h - y < px(4, dpi) or y < 0.75 * h:
        return None
    k = max(1, int(px(1, dpi)))
    if np.convolve(P.core[y:, w // 10: w * 9 // 10].mean(axis=1), np.ones(k) / k, "same").max() > 0.002:
        return None
    return y - int(px(1.5, dpi))


# ---------- candidates ----------

def find_candidates(P: SimpleNamespace, dpi: int) -> tuple[np.ndarray, list[dict]]:
    """Propose things to remove. Only scan-edge marks + punch holes default to 'remove'."""
    h, w = P.flat.shape
    v = P.valid.astype(np.uint8)
    v[0, :] = v[-1, :] = 0
    v[:, 0] = v[:, -1] = 0
    dist = cv2.distanceTransform(v, cv2.DIST_L2, 3)  # distance to the scan edge
    n, labels, stats, _ = cv2.connectedComponentsWithStats(P.loose.astype(np.uint8), connectivity=8)

    def present(mask: np.ndarray) -> np.ndarray:
        out = np.bincount(labels[mask], minlength=n) > 0
        out[0] = False
        return out

    edge_band = dist <= px(EDGE_BAND_MM, dpi)
    touch = present(dist <= 3)
    inner = present(~edge_band)
    deep = present(dist > px(MARGIN_BAND_MM, dpi))
    bw = stats[:, cv2.CC_STAT_WIDTH] / dpi * 25.4
    bh = stats[:, cv2.CC_STAT_HEIGHT] / dpi * 25.4
    area = stats[:, cv2.CC_STAT_AREA]
    ratio = bw / np.maximum(bh, 1e-6)
    # punch holes: solid, isolated discs of 4-10 mm near the edge. Letters + digits fail these tests.
    pre = ~touch & ~deep & (bw >= 4) & (bw <= 10) & (bh >= 4) & (bh <= 10) & (ratio > 0.75) & (ratio < 1.33)
    pre[0] = False
    discs = []
    for i in np.nonzero(pre)[0]:
        x, y, ww, hh = (int(t) for t in stats[i, :4])
        shape = (labels[y:y + hh, x:x + ww] == i).astype(np.uint8)
        contours, _ = cv2.findContours(shape, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        _, radius = cv2.minEnclosingCircle(max(contours, key=cv2.contourArea))
        g = int(px(2.5, dpi))  # a hole stands alone; a bold "e" or "0" has neighbours
        near = labels[max(0, y - g):y + hh + g, max(0, x - g):x + ww + g]
        alone = not ((near != i) & (near != 0) & ~touch[near]).any()
        if alone and area[i] >= 0.8 * np.pi * radius ** 2:
            discs.append(i)
    cx = stats[:, cv2.CC_STAT_LEFT] + stats[:, cv2.CC_STAT_WIDTH] / 2
    cy = stats[:, cv2.CC_STAT_TOP] + stats[:, cv2.CC_STAT_HEIGHT] / 2
    tol = px(3, dpi)
    hole, hole_single = np.zeros(n, bool), np.zeros(n, bool)
    for i in discs:  # only a row of >= 2 discs is removed without asking
        row = any(j != i and (abs(cx[i] - cx[j]) < tol or abs(cy[i] - cy[j]) < tol) for j in discs)
        (hole if row else hole_single)[i] = True
    margin = ~touch & ~deep & ~hole & ~hole_single
    margin[0] = False
    tiny = area < mm2_to_px(0.1, dpi)

    cand = np.zeros((h, w), np.uint16)
    cands: list[dict] = []

    def add(mask: np.ndarray, cls: str, decision: str, join_mm: float, min_mm2: float, cap: int = 200) -> int:
        if not mask.any():
            return 0
        j = max(1, int(round(px(join_mm, dpi))))
        m, lab, st, _ = cv2.connectedComponentsWithStats(dilate(mask, 2 * j + 1).astype(np.uint8), connectivity=8)
        lab[~mask] = 0
        areas = np.bincount(lab.ravel(), minlength=m)
        order = [i for i in np.argsort(-areas) if i > 0 and areas[i] >= mm2_to_px(min_mm2, dpi)]
        for i in order[:cap]:
            x, y, ww, hh = (int(t) for t in st[i, :4])
            sub = lab[y:y + hh, x:x + ww] == i
            cid = len(cands) + 1
            view = cand[y:y + hh, x:x + ww]
            view[sub & (view == 0)] = cid
            ys, xs = np.nonzero(sub)
            cands.append({"id": cid, "cls": cls, "decision": decision,
                          "bbox": [x + int(xs.min()), y + int(ys.min()), x + int(xs.max()) + 1, y + int(ys.max()) + 1],
                          "area_mm2": round(float(areas[i]) / dpi ** 2 * 645.16, 2)})
        return max(0, len(order) - cap)

    # Scan-edge ink. Print can sit right at the scan edge too (sheet wider than the glass, page number
    # close to the edge), so only these go without asking:
    #   - lines along >= half a page side, slivers hugging the edge (<= 1 mm)
    #   - thin bits (<= 1 mm) lying within 1 mm of such an edge line: pieces of the same paper-edge shadow
    #   - a binding = a row of >= 10 rings on one side, plus the loose bits between its rings
    # Bug 21.11.26: a wider rule removed page numbers near the bottom edge -> self-test has one there now.
    band = int(px(EDGE_BAND_MM, dpi))
    at_edge = touch & ~inner
    wpx, hpx = stats[:, cv2.CC_STAT_WIDTH], stats[:, cv2.CC_STAT_HEIGHT]
    long_line = np.maximum(hpx / h, wpx / w) >= 0.5
    edge_auto = at_edge & (long_line | ~present(dist > px(1, dpi)))
    edge_auto[0] = False
    beside_line = dilate(edge_auto[labels], 2 * int(px(1, dpi)) + 1)
    edge_auto |= ~present(~beside_line) & (np.minimum(wpx, hpx) <= px(1, dpi))
    edge_auto[0] = False
    free = at_edge & ~edge_auto
    auto_ink = edge_auto[labels]
    ys, xs = np.arange(h)[:, None], np.arange(w)[None, :]
    mid_y, mid_x = (ys >= band) & (ys < h - band), (xs >= band) & (xs < w - band)  # corners belong to no side
    for d_side, mid, along_y in ((xs, mid_y, True), (w - 1 - xs, mid_y, True), (ys, mid_x, False), (h - 1 - ys, mid_x, False)):
        d_side = np.broadcast_to(d_side, (h, w))
        strip = (d_side < band) & mid
        in_strip = ~present(~strip)
        rings = free & in_strip
        if rings.sum() >= 10 and area[rings].sum() >= mm2_to_px(150, dpi):
            edge_auto |= rings                                   # separate rings
        depths = d_side[strip & edge_auto[labels]]
        if depths.size < mm2_to_px(150, dpi):
            continue
        depth = float(np.percentile(depths, 95))
        # rings fused with the edge line: cut through them half-way in -> a spiral shows >= 10 teeth,
        # a plain shadow (scanner lid, book gutter) shows 1; only a spiral may take loose bits with it
        cut = (strip & edge_auto[labels] & (d_side == int(depth / 2))).any(axis=1 if along_y else 0)
        teeth = int(np.count_nonzero(cut[1:] & ~cut[:-1]))
        if teeth >= 10:
            loose_bits = ~touch & in_strip & ~present(strip & (d_side > depth))
            loose_bits[0] = False
            edge_auto |= loose_bits
    margin &= ~edge_auto
    hole &= ~edge_auto
    hole_single &= ~edge_auto
    add(edge_auto[labels], "edge", "remove", 3, 0)
    add((at_edge & ~edge_auto)[labels], "edge?", "keep", 3, 0)
    add((touch & inner)[labels] & edge_band, "edge?", "keep", 3, 0)
    add(hole[labels], "hole", "remove", 0.5, 0)
    add(hole_single[labels], "hole?", "keep", 0.5, 0)
    solid = np.bincount(labels[P.core], minlength=n) / np.maximum(area, 1)  # share of print-black pixels
    pale = margin & ~tiny & (solid < 0.15)
    add((margin & ~tiny & ~pale)[labels], "margin", "keep", 2, 0.1)
    add(pale[labels], "margin-faint", "keep", 2, 0.1)
    dust = (margin & tiny)[labels]
    if dust.any():
        cid = len(cands) + 1
        cand[dust & (cand == 0)] = cid
        cands.append({"id": cid, "cls": "dust", "decision": "keep", "bbox": [0, 0, w, h],
                      "area_mm2": round(float(dust.sum()) / dpi ** 2 * 645.16, 2)})

    taken = cand > 0
    k = max(2, round(dpi / 150))
    chroma = P.col.max(axis=2).astype(np.int16) - P.col.min(axis=2)
    paper_chroma = float(np.median(chroma[::8, ::8][~P.loose[::8, ::8]])) if (~P.loose).any() else 0.0
    color = P.loose & (chroma > max(60, paper_chroma + 35)) & ~taken
    color = cv2.morphologyEx(color.astype(np.uint8), cv2.MORPH_OPEN, np.ones((k, k), np.uint8)) > 0
    add(color, "color", "keep", 2, 0.2)
    faint = P.faint & ~taken & ~color
    faint = cv2.morphologyEx(faint.astype(np.uint8), cv2.MORPH_OPEN, np.ones((k, k), np.uint8)) > 0
    skipped = add(faint, "faint", "keep", 1.5, 1.0, cap=80)
    if skipped:
        cands.append({"id": len(cands) + 1, "cls": "note", "decision": "keep", "bbox": [0, 0, 0, 0], "area_mm2": 0,
                      "info": f"{skipped} more small faint groups not listed"})
    return cand, cands


def draw_overview(P: SimpleNamespace, cand: np.ndarray, cands: list[dict], full: Path, small: Path) -> None:
    """Page picture for the review: magenta = will be removed, blue = undecided (kept)."""
    img = cv2.cvtColor(P.flat, cv2.COLOR_GRAY2BGR)
    img[~P.valid] = (225, 225, 225)
    h, w = P.flat.shape
    t, fs = max(2, w // 800), w / 1500
    for c in cands:
        x0, y0, x1, y1 = c["bbox"]
        if x1 <= x0:
            continue
        colr = MAGENTA if c["decision"] == "remove" else BLUE
        roi = img[y0:y1, x0:x1]
        sub = cand[y0:y1, x0:x1] == c["id"]
        roi[sub] = (0.35 * roi[sub] + 0.65 * np.array(colr)).astype(np.uint8)
        if c["cls"] == "dust":
            continue
        p = 4 * t
        cv2.rectangle(img, (x0 - p, y0 - p), (x1 + p, y1 + p), colr, t)
        cv2.putText(img, str(c["id"]), (max(0, x0 - p), max(int(30 * fs), y0 - 2 * p)),
                    cv2.FONT_HERSHEY_SIMPLEX, fs, colr, t + 1, cv2.LINE_AA)
    for x in range(0, w, 200):  # rulers in analysis pixels, for `erase` rectangles
        cv2.line(img, (x, 0), (x, int(25 * fs)), (0, 140, 0), t)
        cv2.putText(img, str(x), (x + 4, int(22 * fs)), cv2.FONT_HERSHEY_SIMPLEX, fs * 0.6, (0, 140, 0), t, cv2.LINE_AA)
    for y in range(200, h, 200):
        cv2.line(img, (0, y), (int(25 * fs), y), (0, 140, 0), t)
        cv2.putText(img, str(y), (4, y - 4), cv2.FONT_HERSHEY_SIMPLEX, fs * 0.6, (0, 140, 0), t, cv2.LINE_AA)
    cv2.imwrite(str(full), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
    s = 2000 / max(h, w)
    cv2.imwrite(str(small), cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA) if s < 1 else img,
                [cv2.IMWRITE_JPEG_QUALITY, 88])


# ---------- commands ----------

def parse_pages(spec: str | None, count: int) -> list[int]:
    if not spec:
        return list(range(1, count + 1))
    out: list[int] = []
    for part in spec.split(","):
        a, _, b = part.partition("-")
        out += range(int(a), int(b or a) + 1)
    return [n for n in out if 1 <= n <= count]


def analyze(pdf: Path, work: Path, dpi_override: int | None = None, pages: str | None = None) -> dict:
    work.mkdir(parents=True, exist_ok=True)
    doc = fitz.open(pdf)
    plan = {"source": str(pdf.resolve()), "pages": []}
    for i in parse_pages(pages, len(doc)):
        page = doc[i - 1]
        dpi = dpi_override or source_dpi(page)
        bgr = render(page, dpi)
        P = prepare(bgr, dpi)
        cand, cands = find_candidates(P, dpi)
        stem = f"p{i:03d}"
        cv2.imwrite(str(work / f"{stem}_cand.png"), cand)
        draw_overview(P, cand, cands, work / f"{stem}_overview_full.jpg", work / f"{stem}_overview.jpg")
        flags = []
        if P.conf is not None and P.conf < 1.5:
            flags.append("skew unclear: not rotated")
        if P.size[0] > 1.1 * P.size[1]:
            flags.append("landscape: double page or rotated scan?")
        if len(np.unique(P.gray[::16, ::16])) <= 4:
            flags.append("1-bit scan: pencil cannot be told from print")
        plan["pages"].append({"page": i, "dpi": dpi, "angle": P.angle, "skew_conf": round(P.conf or 0, 2),
                              "size": list(P.size), "flags": flags, "candidates": cands,
                              "erase": [], "erase_faint": []})
        end = paper_bottom(P, dpi)
        if end is not None:   # sheet shorter than the glass: everything below the paper goes
            plan["pages"][-1]["paper"] = [0, 0, P.size[0], end]
        by = {}
        for c in cands:
            by.setdefault(c["decision"], {}).setdefault(c["cls"], 0)
            by[c["decision"]][c["cls"]] += 1
        print(f"p{i}: {dpi} dpi, angle {P.angle:+.2f}° (conf {P.conf:.1f}), remove {by.get('remove', {})}, "
              f"review {by.get('keep', {})}" + (f", paper ends at y {end}" if end is not None else "")
              + (f", FLAGS {flags}" if flags else ""))
    (work / "plan.json").write_text(json.dumps(plan, indent=1, ensure_ascii=False))
    print(f"plan: {work / 'plan.json'}")
    return plan


def crop(work: Path, page: int, box: list[int]) -> Path:
    img = cv2.imread(str(work / f"p{page:03d}_overview_full.jpg"))
    x0, y0, x1, y1 = box
    part = img[max(0, y0):y1, max(0, x0):x1]
    s = min(4.0, 1600 / max(part.shape[:2]))
    if s > 1:
        part = cv2.resize(part, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC)
    out = work / f"crop_p{page:03d}_{x0}_{y0}_{x1}_{y1}.png"
    cv2.imwrite(str(out), part)
    print(out)
    return out


def sheet(work: Path, classes: list[str], skip_pages: str | None = None) -> list[Path]:
    """Contact sheets of all candidates of some classes: review 30 per picture instead of page by page."""
    plan = json.loads((work / "plan.json").read_text())
    skip = set(parse_pages(skip_pages, 10 ** 6)) if skip_pages else set()
    tiles = []
    for pg in plan["pages"]:
        todo = [c for c in pg["candidates"] if c["cls"] in classes and c["bbox"][2] > c["bbox"][0]]
        if pg["page"] in skip or not todo:
            continue
        img = cv2.imread(str(work / f"p{pg['page']:03d}_overview_full.jpg"))
        for c in todo:
            x0, y0, x1, y1 = c["bbox"]
            t = img[max(0, y0 - 45):y1 + 45, max(0, x0 - 45):x1 + 45]
            f = min(150 / t.shape[0], 330 / t.shape[1], 1.0)
            t = cv2.resize(t, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
            cell = np.full((178, 340, 3), 255, np.uint8)
            cell[24:24 + t.shape[0], 4:4 + t.shape[1]] = t
            cv2.putText(cell, f"p{pg['page']} #{c['id']} {c['cls']} {c['decision']}", (4, 17),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 200), 1, cv2.LINE_AA)
            cv2.rectangle(cell, (0, 0), (339, 177), (180, 180, 180), 1)
            tiles.append(cell)
    out = []
    for n in range(0, len(tiles), 30):
        chunk = tiles[n:n + 30]
        chunk += [np.full((178, 340, 3), 255, np.uint8)] * (-len(chunk) % 5)
        out.append(work / f"sheet_{'-'.join(classes).replace('?', 'q')}_{n // 30 + 1}.jpg")
        cv2.imwrite(str(out[-1]), np.vstack([np.hstack(chunk[i:i + 5]) for i in range(0, len(chunk), 5)]),
                    [cv2.IMWRITE_JPEG_QUALITY, 85])
    print(f"{len(tiles)} candidates on {len(out)} sheets:", *out, sep="\n")
    return out


def rects(work: Path) -> list[Path]:
    """Before/after picture of every hand-set rectangle (erase, erase_faint, erase_strokes, repair_lines, keep).

    Mandatory after setting rectangles (bug 21.11.26: 3 misplaced ones cut a rest, a word and a beam).
    Left = scan with the rectangle drawn in, right = result incl. line repairs.
    """
    plan = json.loads((work / "plan.json").read_text())
    src = fitz.open(plan["source"])
    tiles = []
    for pg in plan["pages"]:
        todo = [(k, r) for k in (*ERASERS, "repair_lines", "keep") for r in pg.get(k, [])]
        if not todo:
            continue
        P = prepare(render(src[pg["page"] - 1], pg["dpi"]), pg["dpi"], pg["angle"])
        cand = cv2.imread(str(work / f"p{pg['page']:03d}_cand.png"), cv2.IMREAD_UNCHANGED)
        after = _result(P, kill_mask(P, cand, pg, pg["dpi"]), pg)
        for kind, r in todo:
            x0, y0, x1, y1 = r[:4]
            pad = 70
            a, b = max(0, x0 - pad), max(0, y0 - pad)
            before = cv2.cvtColor(P.flat[b:y1 + pad, a:x1 + pad], cv2.COLOR_GRAY2BGR)
            cv2.rectangle(before, (x0 - a, y0 - b), (x1 - a, y1 - b), (0, 0, 230) if kind in ERASERS else BLUE, 1)
            tiles.append(_pair_tile(before, cv2.cvtColor(after[b:y1 + pad, a:x1 + pad], cv2.COLOR_GRAY2BGR),
                                    f"p{pg['page']} {kind} {r[:4]}"))
    out = _tile_sheets(tiles, work / "rects") if tiles else []
    print(f"{len(tiles)} rectangles on {len(out)} pictures:", *out, sep="\n")
    return out


def compare(old_pdf: Path, new_pdf: Path, out: Path) -> list[Path]:
    """Before/after picture of every place where two clean PDFs of the same scan differ (left = old).

    After every change to the script or the plan: compare with the last delivered result, so nothing
    changes unseen (bug 21.11.26: a new rule brought back a fixed bug, the crossbar of an "e", unnoticed).
    """
    old, new, tiles = fitz.open(old_pdf), fitz.open(new_pdf), []

    def image(doc: fitz.Document, i: int) -> np.ndarray:
        data = doc.extract_image(doc[i].get_images(full=True)[0][0])["image"]
        return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)

    for i in range(min(len(old), len(new))):
        a, b = image(old, i), image(new, i)
        if a.shape != b.shape:
            print(f"page {i + 1}: different size, not comparable")
            continue
        diff = a.astype(np.int16) - b
        lighter, darker = int((diff < -60).sum()), int((diff > 60).sum())
        if min(lighter, darker) > 5000:   # everything moved: the page sits elsewhere on the sheet
            print(f"page {i + 1}: placement on the sheet changed, not comparable pixel by pixel")
            continue
        m, _, st, _ = cv2.connectedComponentsWithStats(dilate(np.abs(diff) > 60, 25).astype(np.uint8), connectivity=8)
        for x, y, w, h, _a in st[1:]:
            x0, y0, x1, y1 = max(0, x - 40), max(0, y - 25), x + w + 40, y + h + 25
            tiles.append(_pair_tile(cv2.cvtColor(a[y0:y1, x0:x1], cv2.COLOR_GRAY2BGR),
                                    cv2.cvtColor(b[y0:y1, x0:x1], cv2.COLOR_GRAY2BGR), f"p{i + 1} at {x},{y} (sheet px)"))
    out.mkdir(parents=True, exist_ok=True)
    files = _tile_sheets(tiles, out / "compare") if tiles else []
    print(f"{len(tiles)} places differ, on {len(files)} pictures:", *files, sep="\n")
    return files


def printed_lines(P: SimpleNamespace, dpi: int) -> tuple[np.ndarray, np.ndarray]:
    """Thin print-black lines: staff lines (horizontal) + stems and barlines (vertical).

    Staff lines are followed along their rows through marks that cross them and through stretches
    where the print is faded, so a removal can never cut a staff line. A scanned line wanders by a
    pixel and has 1-2 pixel breaks (bug 21.11.26: single-row tracking left gaps), hence the 3-pixel band.
    """
    t = max(3, int(px(0.6, dpi))) + 2  # thicker than ~0.6 mm = beam or notehead, not a line
    ink = P.flat < WHITE

    def thin(length_mm: float, horizontal: bool) -> np.ndarray:
        n = int(px(length_mm, dpi))
        band = cv2.dilate(P.core.astype(np.uint8), np.ones((3, 1) if horizontal else (1, 3), np.uint8))
        band = cv2.morphologyEx(band, cv2.MORPH_CLOSE, np.ones((1, 5) if horizontal else (5, 1), np.uint8))
        runs = cv2.morphologyEx(band, cv2.MORPH_OPEN, np.ones((1, n) if horizontal else (n, 1), np.uint8))
        thick = cv2.morphologyEx(runs, cv2.MORPH_OPEN, np.ones((t, 1) if horizontal else (1, t), np.uint8))
        return runs & ~cv2.dilate(thick, np.ones((3, 3), np.uint8))

    runs = thin(8, True)
    rows = cv2.morphologyEx(runs, cv2.MORPH_CLOSE, np.ones((1, int(px(40, dpi))), np.uint8))
    # a line exists only between its first and last run. Closing alone stretches a staff that ends within
    # 20 mm of the sheet edge out to that edge, and then protects pencil + binding bits lying in those
    # rows beyond the last barline (bug 21.11.26: short dashes sticking out past the end of a staff)
    seen = runs > 0
    span = np.maximum.accumulate(seen, axis=1) & np.maximum.accumulate(seen[:, ::-1], axis=1)[:, ::-1]
    return (rows > 0) & span & ink, (thin(3, False) > 0) & ink


def kill_mask(P: SimpleNamespace, cand: np.ndarray, pg: dict, dpi: int = 300) -> np.ndarray:
    """Pixels to whiten, in analysis space. Dark print next to removed marks is protected."""
    n = max(int(cand.max()), max((c["id"] for c in pg["candidates"]), default=0)) + 1
    hard_l, soft_l, edge_l = np.zeros(n, bool), np.zeros(n, bool), np.zeros(n, bool)
    for c in pg["candidates"]:
        if c["decision"] == "remove":
            (hard_l if c["cls"] in HARD else soft_l)[c["id"]] = True
            edge_l[c["id"]] = c["cls"] in ("edge", "edge?", "hole", "hole?")
    hard, soft = hard_l[cand], soft_l[cand]
    h_lines, v_lines = printed_lines(P, dpi)
    # erase: only marks lying completely inside the rectangles go. Ink that continues beyond them is
    # print passing through (staff line, clef, slur) and stays, so a rectangle drawn too big cannot cut
    # print (bug 21.11.26: a square around a dot took a piece of a staff line + clef with it).
    # 5th value "all": for a mark that touches print. Everything inside goes except staff lines, also
    # print, so the rectangle has to end exactly where the mark ends.
    zone = np.zeros_like(hard)
    for x0, y0, x1, y1, *mode in pg.get("erase", []):
        if mode[:1] == ["all"]:
            hard[y0:y1, x0:x1] |= ~h_lines[y0:y1, x0:x1]
        else:
            zone[y0:y1, x0:x1] = True
    if zone.any():
        # a staff line does not tie a mark to the print on it; neither does a mark that goes anyway
        free = P.loose & ~h_lines & ~hard & ~soft
        m, lab = cv2.connectedComponents((free & zone).astype(np.uint8), connectivity=8)
        passing = np.zeros(m, bool)
        # "continues" = dark ink right outside the rectangle; the pale rim of a removed pencil stroke is not
        passing[np.unique(lab[zone & dilate(free & ~zone & (P.flat < 160), 3)])] = True
        passing[0] = True
        inside = ~passing[lab]
        hard |= inside | (zone & ~P.loose & ~dilate(P.loose & ~inside, 5))   # + pale haze away from kept ink
    for x0, y0, x1, y1 in pg.get("erase_faint", []):
        soft[y0:y1, x0:x1] |= P.faint[y0:y1, x0:x1]
    # erase_pale: only strokes without a dark centre go (pencil paler than any print). Every pixel within
    # 2 px of ink darker than the limit stays, so print, its soft rim + staff lines cannot be touched; a
    # 5th value sets the limit. (21.11.26: in a compact PDF gray print sits at the print threshold,
    # and `erase_faint` took the dot of a clef + thinned an italic word.)
    pale = np.zeros_like(hard)
    for x0, y0, x1, y1, *lim in pg.get("erase_pale", []):
        a, b = max(0, y0 - 3), max(0, x0 - 3)
        dark = dilate(P.flat[a:y1 + 3, b:x1 + 3] < (lim[0] if lim else 150), 5)
        pale[y0:y1, x0:x1] = ~dark[y0 - a:y1 - a, x0 - b:x1 - b]

    # leftovers of a removed pencil mark, within 1 mm of it: what does not hang on a bigger shape goes.
    # "Bigger shape" = what is left once the mark + its 2-pixel rim are taken away and is more than a
    # speck (> 0.5 mm2, or more print-black than a grain of 0.06 mm2; printed dots are >= 0.15 mm2).
    # A letter's thin crossbar hangs on its letter and stays (bug 21.11.26, twice: a wider rule, then
    # a rule for dark grains on their own, each took the crossbar of an "e").
    near = dilate(soft, 2 * int(px(1, dpi)) + 1)
    left = P.loose & ~soft
    rest = left & ~dilate(soft, 5)
    m, lab, st, _ = cv2.connectedComponentsWithStats(rest.astype(np.uint8), connectivity=8)
    area = st[:, cv2.CC_STAT_AREA]
    speck = ((np.bincount(lab[P.core], minlength=m) <= mm2_to_px(0.06, dpi)) & (np.bincount(lab[near], minlength=m) == area)
             & (area <= mm2_to_px(0.5, dpi)))
    m0, lab0 = cv2.connectedComponents(left.astype(np.uint8), connectivity=8)
    stays = np.zeros(m0, bool)
    stays[np.unique(lab0[rest & ~speck[lab]])] = True      # holds a bigger shape
    stays[np.unique(lab0[left & ~near])] = True            # reaches out of the mark's surroundings
    stays[0] = True
    soft |= ~stays[lab0]
    keep_core = P.core & ~hard & ~soft
    soft_kill = (soft | (dilate(soft, 5) & ~dilate(keep_core, 3))) & ~h_lines

    # eraser: inside these rectangles everything goes except printed lines. For dark strokes that
    # cross a staff (breath marks, slashes); the rectangle must not contain notes, text or symbols.
    strokes = np.zeros_like(hard)
    for x0, y0, x1, y1, *mode in pg.get("erase_strokes", []):
        keep = h_lines[y0:y1, x0:x1] if mode[:1] == ["h"] else (h_lines | v_lines)[y0:y1, x0:x1]
        strokes[y0:y1, x0:x1] = ~keep

    # pale haze that is not ink: within 6 mm of the scan edge + within 2 mm of removed binding marks
    v = P.valid.astype(np.uint8)
    v[0, :] = v[-1, :] = 0
    v[:, 0] = v[:, -1] = 0
    near_edge = cv2.distanceTransform(v, cv2.DIST_L2, 3) <= px(6, dpi)
    haze = ~P.loose & (near_edge | dilate(edge_l[cand], 2 * int(px(2, dpi)) + 1))
    gone = hard | (dilate(hard, 5) & ~(P.loose & ~hard)) | soft_kill | strokes | pale
    haze &= ~dilate(P.loose & ~gone, 5)  # the soft rim of ink that stays (e.g. a page number) is not haze
    kill = gone | haze
    if pg.get("paper"):   # the sheet is smaller than the scan: everything outside the paper goes
        x0, y0, x1, y1 = pg["paper"]
        outside = np.ones_like(kill)
        outside[y0:y1, x0:x1] = False
        kill |= outside
    for x0, y0, x1, y1 in pg.get("keep", []):  # print that a removed mark touches: nothing inside goes
        kill[y0:y1, x0:x1] = False          # (bug 21.11.26: a pencil "b" touching the word "start." took the top of its "s")
    return kill | ~P.valid


def touch_points(P: SimpleNamespace, kill: np.ndarray, dpi: int) -> list[list[int]]:
    """Places where removed ink touches ink that stays, staff lines + stems aside: [x, y] in analysis px.

    These are the only places where a removal can damage print, so each one gets looked at (`touches`).
    """
    h_lines, v_lines = printed_lines(P, dpi)
    stays = P.loose & ~kill & ~dilate(h_lines | v_lines, 3)
    touch = dilate(kill & P.loose, 3) & stays
    m, _, _, cen = cv2.connectedComponentsWithStats(dilate(touch, 2 * int(px(1.5, dpi)) + 1).astype(np.uint8), connectivity=8)
    return [[int(c[0]), int(c[1])] for c in cen[1:]]


def _tile_sheets(tiles: list[np.ndarray], stem: Path, per_row: int = 3, rows: int = 4) -> list[Path]:
    out, n = [], per_row * rows
    for i in range(0, len(tiles), n):
        chunk = tiles[i:i + n]
        chunk += [np.full_like(tiles[0], 205)] * (-len(chunk) % per_row)
        out.append(stem.with_name(f"{stem.name}_{i // n + 1}.jpg"))
        cv2.imwrite(str(out[-1]), np.vstack([np.hstack(chunk[j:j + per_row]) for j in range(0, len(chunk), per_row)]),
                    [cv2.IMWRITE_JPEG_QUALITY, 88])
    return out


def _pair_tile(before: np.ndarray, after: np.ndarray, label: str) -> np.ndarray:
    pair = np.hstack([before, np.full((before.shape[0], 4, 3), (0, 0, 255), np.uint8), after])
    f = min(4.0, 300 / pair.shape[0], 620 / pair.shape[1])
    pair = cv2.resize(pair, None, fx=f, fy=f, interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_CUBIC)
    cell = np.full((330, 630, 3), 205, np.uint8)
    cell[26:26 + pair.shape[0], 4:4 + pair.shape[1]] = pair
    cv2.putText(cell, label, (4, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 200), 1, cv2.LINE_AA)
    return cell


def _result(P: SimpleNamespace, kill: np.ndarray, pg: dict) -> np.ndarray:
    """The page as the build will make it, in analysis space: tone, deletions, line repairs."""
    after = levels(P.flat)
    after[kill] = 255
    for r in pg.get("repair_lines", []):
        repair_lines(after, tuple(r[:4]), int(px(5, pg["dpi"])))
    return after


def touches(work: Path) -> list[Path]:
    """Before/after picture of every place where a removal touches print that stays. Mandatory before delivery.

    Left = scan, right = result. Print on the right must look exactly like on the left.
    (bugs 21.11.26: square cut out of a staff line + clef; top of an "s" gone with the pencil mark touching it)
    """
    plan = json.loads((work / "plan.json").read_text())
    src = fitz.open(plan["source"])
    tiles = []
    for pg in plan["pages"]:
        P = prepare(render(src[pg["page"] - 1], pg["dpi"]), pg["dpi"], pg["angle"])
        cand = cv2.imread(str(work / f"p{pg['page']:03d}_cand.png"), cv2.IMREAD_UNCHANGED)
        kill = kill_mask(P, cand, pg, pg["dpi"])
        pts = touch_points(P, kill, pg["dpi"])
        if not pts:
            continue
        after, scan = _result(P, kill, pg), levels(P.flat)
        for x, y in pts:
            a, b = max(0, x - 75), max(0, y - 37)
            tiles.append(_pair_tile(cv2.cvtColor(scan[b:y + 37, a:x + 75], cv2.COLOR_GRAY2BGR),
                                    cv2.cvtColor(after[b:y + 37, a:x + 75], cv2.COLOR_GRAY2BGR), f"p{pg['page']} at {x},{y}"))
    out = _tile_sheets(tiles, work / "touches") if tiles else []
    print(f"{len(tiles)} places where a removal touches print, on {len(out)} pictures:", *out, sep="\n")
    return out


def leftovers(work: Path, skip_pages: str | None = None) -> list[Path]:
    """Scan the RESULT of every page for marks that are still gray inside: pencil the detector missed.

    Print is black inside; pencil strokes, pencil dots and dirt are mid-gray. Thin print (hairpins,
    slurs, ties) shows up too, so every hit needs a look. Tiles show the cleaned page; title = page + x,y.
    """
    plan = json.loads((work / "plan.json").read_text())
    src = fitz.open(plan["source"])
    skip = set(parse_pages(skip_pages, 10 ** 6)) if skip_pages else set()
    tiles, found = [], []
    for pg in plan["pages"]:
        if pg["page"] in skip:
            continue
        dpi = pg["dpi"]
        P = prepare(render(src[pg["page"] - 1], dpi), dpi, pg["angle"])
        kill = kill_mask(P, cv2.imread(str(work / f"p{pg['page']:03d}_cand.png"), cv2.IMREAD_UNCHANGED), pg, dpi)
        stays = (P.loose & ~kill).astype(np.uint8)
        inner = cv2.erode(stays, np.ones((3, 3), np.uint8)) & (P.flat > 85).astype(np.uint8)
        inner = cv2.morphologyEx(inner, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
        h_lines, v_lines = printed_lines(P, dpi)
        inner[h_lines | v_lines] = 0
        j = 2 * int(px(0.5, dpi)) + 1
        n, lab, st, _ = cv2.connectedComponentsWithStats(cv2.dilate(inner, np.ones((j, j), np.uint8)), connectivity=8)
        lab[inner == 0] = 0
        area = np.bincount(lab.ravel(), minlength=n)
        after = levels(P.flat)
        after[kill] = 255
        for i in np.argsort(-area):
            if i == 0 or area[i] < mm2_to_px(0.1, dpi):
                continue
            x, y, w, h = (int(t) for t in st[i, :4])
            found.append({"page": pg["page"], "bbox": [x, y, x + w, y + h]})
            t = cv2.cvtColor(after[max(0, y - 40):y + h + 40, max(0, x - 60):x + w + 60], cv2.COLOR_GRAY2BGR)
            f = min(2.0, 118 / t.shape[0], 226 / t.shape[1])
            t = cv2.resize(t, None, fx=f, fy=f, interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_CUBIC)
            cell = np.full((140, 232, 3), 255, np.uint8)
            cell[18:18 + t.shape[0], 3:3 + t.shape[1]] = t
            cv2.putText(cell, f"p{pg['page']} {x},{y}", (3, 13), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 0, 200), 1, cv2.LINE_AA)
            cv2.rectangle(cell, (0, 0), (231, 139), (180, 180, 180), 1)
            tiles.append(cell)
    (work / "leftovers.json").write_text(json.dumps(found))
    out = []
    for k in range(0, len(tiles), 56):
        chunk = tiles[k:k + 56]
        chunk += [np.full((140, 232, 3), 255, np.uint8)] * (-len(chunk) % 8)
        out.append(work / f"leftovers_{k // 56 + 1}.jpg")
        cv2.imwrite(str(out[-1]), np.vstack([np.hstack(chunk[i:i + 8]) for i in range(0, len(chunk), 8)]),
                    [cv2.IMWRITE_JPEG_QUALITY, 86])
    print(f"{len(tiles)} gray leftovers on {len(out)} pictures (boxes in leftovers.json):", *out, sep="\n")
    return out


def proof(work: Path, pages: str | None = None, parts: int = 2) -> list[Path]:
    """The result of every page in 2 halves (dense pages) or 1 picture (sparse pages, `parts=1`) with a pixel
    ruler: the reviewer reads each page once, like a proofreader.

    The only way to find handwriting as black as print, which no detector sees (21.11.26: a firm stroke
    above a syllable). Ruler = analysis px, ready for rectangles in plan.json.
    """
    plan = json.loads((work / "plan.json").read_text())
    src = fitz.open(plan["source"])
    want = set(parse_pages(pages, 10 ** 6)) if pages else None
    out = []
    for pg in plan["pages"]:
        if want is not None and pg["page"] not in want:
            continue
        P = prepare(render(src[pg["page"] - 1], pg["dpi"]), pg["dpi"], pg["angle"])
        kill = kill_mask(P, cv2.imread(str(work / f"p{pg['page']:03d}_cand.png"), cv2.IMREAD_UNCHANGED), pg, pg["dpi"])
        after = _result(P, kill, pg)
        ys, xs = np.nonzero(after < LOOSE)
        if not len(xs):
            continue
        x0, x1 = max(0, int(xs.min()) - 40), min(after.shape[1], int(xs.max()) + 40)
        y0, y1 = max(0, int(ys.min()) - 40), min(after.shape[0], int(ys.max()) + 40)
        mid = (y0 + y1) // 2
        for part, (a, b) in zip("ab", ((y0, min(y1, mid + 60)), (max(y0, mid - 60), y1)) if parts == 2 else ((y0, y1),)):
            img = cv2.cvtColor(after[a:b, x0:x1], cv2.COLOR_GRAY2BGR)
            img = cv2.copyMakeBorder(img, 44, 0, 90, 0, cv2.BORDER_CONSTANT, value=(235, 235, 235))
            for x in range(-(-x0 // 200) * 200, x1, 200):
                cv2.line(img, (90 + x - x0, 30), (90 + x - x0, 44), (0, 0, 200), 2)
                cv2.putText(img, str(x), (90 + x - x0 - 30, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 200), 2, cv2.LINE_AA)
            for y in range(-(-a // 200) * 200, b, 200):
                cv2.line(img, (76, 44 + y - a), (90, 44 + y - a), (0, 0, 200), 2)
                cv2.putText(img, str(y), (2, 44 + y - a + 9), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 200), 2, cv2.LINE_AA)
            fz = min(1.0, 1960 / img.shape[1], 1960 / img.shape[0])
            out.append(work / f"proof_p{pg['page']:03d}{part}.jpg")
            cv2.imwrite(str(out[-1]), cv2.resize(img, None, fx=fz, fy=fz, interpolation=cv2.INTER_AREA), [cv2.IMWRITE_JPEG_QUALITY, 88])
    print(f"{len(out)} proof pictures (result, ruler in analysis px):", *out, sep="\n")
    return out


def repair_lines(img: np.ndarray, rect: tuple[int, int, int, int], flank: int) -> np.ndarray:
    """The ONLY place that adds ink: close gaps in staff lines inside a rectangle the reviewer marked.

    Works along each staff line, column by column: a column where the line is missing or faded gets
    the line's cross-section from the nearest intact columns left + right of the gap, at the height
    the line has there. No intact line on one side of a gap -> nothing is drawn, so a repair cannot run
    past the end of a staff, and intact stretches are not touched (bug 21.11.26: whole pixel rows were
    filled across the rectangle -> line thicker than the print + sticking out 10 px past a barline).
    Returns the mask of the pixels it darkened: blue in the check PDF.
    """
    h, w = img.shape
    x0, y0, x1, y1 = max(0, rect[0]), max(0, rect[1]), min(w, rect[2]), min(h, rect[3])
    a, b = max(0, x0 - flank), min(w, x1 + flank)
    drawn = np.zeros(img.shape, bool)
    if x1 <= x0 or y1 <= y0:
        return drawn
    ref = img[y0:y1, a:b].copy()
    # staff line rows = rows that are line gray along the flank left or right of the rectangle
    rows = np.zeros(y1 - y0, np.uint8)
    for side in (ref[:, :x0 - a], ref[:, x1 - a:]):
        if side.shape[1] >= 5:
            rows |= (np.median(side, axis=1) < 225).astype(np.uint8)
    m, lab, st, _ = cv2.connectedComponentsWithStats(cv2.dilate(rows[:, None], np.ones((5, 1), np.uint8)), connectivity=8)
    for r0, rh in ((st[i, cv2.CC_STAT_TOP], st[i, cv2.CC_STAT_HEIGHT]) for i in range(1, m)):
        r0, r1 = max(0, r0 - 1), min(y1 - y0, r0 + rh + 1)
        if r1 - r0 > 16:                                   # too thick for a staff line (beam, text) -> hands off
            continue
        band = ref[r0:r1].astype(np.float32)
        dark = band.min(axis=0)
        pure = (band[0] > 215) & (band[-1] > 215) & (dark < 215)     # the line and nothing else in this column
        if pure.sum() < 5:
            continue
        level = float(np.percentile(dark[pure], 30))                # how dark an intact line is here
        source = pure & (dark <= level + 30)
        gap = dark > level + 45
        gap[:x0 - a] = gap[x1 - a:] = False
        rr = np.arange(r1 - r0, dtype=np.float32)
        xs = np.flatnonzero(gap)
        for run in np.split(xs, np.flatnonzero(np.diff(xs) > 1) + 1) if xs.size else []:
            g0, g1 = int(run[0]), int(run[-1]) + 1
            left = np.flatnonzero(source[max(0, g0 - flank):g0])[-6:] + max(0, g0 - flank)
            right = np.flatnonzero(source[g1:g1 + flank])[:6] + g1
            if left.size < 2 or right.size < 2:              # nothing to hold on to on one side -> no drawing
                continue
            pl, pr = np.median(band[:, left], axis=1), np.median(band[:, right], axis=1)
            cl, cr = (float((rr * (255 - q)).sum() / max(1.0, (255 - q).sum())) for q in (pl, pr))
            for x in range(g0, g1):
                t = (x - g0 + 0.5) / (g1 - g0)
                c = (1 - t) * cl + t * cr                   # height of the line in this column
                prof = 0.5 * (np.interp(rr - (c - cl), rr, pl, 255, 255) + np.interp(rr - (c - cr), rr, pr, 255, 255))
                col = img[y0 + r0:y0 + r1, a + x]
                new = np.minimum(col, np.round(prof).astype(np.uint8))
                drawn[y0 + r0:y0 + r1, a + x] = new < col
                col[:] = new
    return drawn


def removed_words(page: fitz.Page, dpi: int, P: SimpleNamespace, kill: np.ndarray) -> list[str]:
    """Words from the scan's own text layer (if it has one) that lose > 10 % of their ink.

    Recognised words are almost always print, so every hit needs a look before delivery.
    """
    hits = []
    k = dpi / 72
    for x0, y0, x1, y1, word, *_ in page.get_text("words"):
        if not any(ch.isalnum() for ch in word):
            continue
        corners = np.array([[x0 * k, y0 * k, 1], [x1 * k, y0 * k, 1], [x0 * k, y1 * k, 1], [x1 * k, y1 * k, 1]]) @ P.rot.T
        ax0, ay0 = np.maximum(np.floor(corners.min(axis=0)).astype(int), 0)
        ax1, ay1 = np.ceil(corners.max(axis=0)).astype(int)
        ink = P.loose[ay0:ay1, ax0:ax1]
        total = int(ink.sum())
        if total >= 20 and int((ink & kill[ay0:ay1, ax0:ax1]).sum()) > 0.1 * total:
            hits.append(word)
    return hits


def content_geometry(remaining: np.ndarray, dpi: int) -> dict | None:
    """Bounding box of what stays (mm) + horizontal extent of the staff systems."""
    n, _, st, _ = cv2.connectedComponentsWithStats(remaining.astype(np.uint8), connectivity=8)
    keep = st[:, cv2.CC_STAT_AREA] >= mm2_to_px(0.05, dpi)
    keep[0] = False
    if not keep.any():
        return None
    left, top = st[:, cv2.CC_STAT_LEFT], st[:, cv2.CC_STAT_TOP]
    right, bottom = left + st[:, cv2.CC_STAT_WIDTH], top + st[:, cv2.CC_STAT_HEIGHT]
    x0, y0, x1, y1 = left[keep].min(), top[keep].min(), right[keep].max(), bottom[keep].max()
    wide = keep & (st[:, cv2.CC_STAT_WIDTH] >= 0.5 * (x1 - x0))
    sx0, sx1 = (left[wide].min(), right[wide].max()) if wide.any() else (x0, x1)
    f = 25.4 / dpi
    return {"x0": x0 * f, "y0": y0 * f, "x1": x1 * f, "y1": y1 * f, "sx0": sx0 * f, "sx1": sx1 * f}


def comment(page: fitz.Page, x: float, width: float, text: str) -> None:
    """One comment line at the bottom of a check page; a long line gets a smaller font instead of running out of its half."""
    size = min(6.5, 6.5 * width / fitz.get_text_length(text, fontname="helv", fontsize=6.5))
    page.insert_text((x, page.rect.height - 12), text, fontsize=size, fontname="helv", color=(0.35, 0.35, 0.35))


def build(work: Path, out_dir: Path | None = None, fit: str = "fill", margin: float = 12.0,
          max_scale: float = 1.5, min_margin: float = 5.0, frames: bool = False, paper: str = "A4",
          name: str | None = None, lang: str = "en") -> dict:
    """`name` = title only, e.g. "Winter Songs 2" -> "<name>.pdf" + "<name> CHECK.pdf" (user rule,
    15.12.26); without it the files are named after the scan: "<scan> (clean).pdf" + "<scan> (check).pdf"."""
    fmt, sheet_mm = sheet_size(paper)
    sheet_pt = (sheet_mm[0] / 25.4 * 72, sheet_mm[1] / 25.4 * 72)
    plan = json.loads((work / "plan.json").read_text())
    src_path = Path(plan["source"])
    src = fitz.open(src_path)
    out_dir = out_dir or src_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    # pass 1: what gets removed + where the remaining content sits
    geos, word_hits, cuts = [], [], []
    for pg in plan["pages"]:
        P = prepare(render(src[pg["page"] - 1], pg["dpi"]), pg["dpi"], pg["angle"])
        cand = cv2.imread(str(work / f"p{pg['page']:03d}_cand.png"), cv2.IMREAD_UNCHANGED)
        kill = kill_mask(P, cand, pg, pg["dpi"])
        cv2.imwrite(str(work / f"p{pg['page']:03d}_kill.png"), kill.astype(np.uint8) * 255)
        word_hits.append(removed_words(src[pg["page"] - 1], pg["dpi"], P, kill))
        cuts.append(touch_points(P, kill, pg["dpi"]))   # every one of these gets looked at: `touches`
        # undecided scan-edge bits + dust stay in the picture but must not push the music off-centre
        skip = np.zeros(max(int(cand.max()), len(pg["candidates"])) + 1, bool)
        for c in pg["candidates"]:
            skip[c["id"]] = c["decision"] == "keep" and c["cls"] in ("edge?", "dust")
        geos.append(content_geometry(P.loose & ~kill & ~skip[cand], pg["dpi"]))

    # one scale for the whole document, so staff size is the same on every page
    sizes = [(g["x1"] - g["x0"], g["y1"] - g["y0"]) for g in geos if g]

    def fit_scale(m: float) -> float:
        return min([min((sheet_mm[0] - 2 * m) / w, (sheet_mm[1] - 2 * m) / h) for w, h in sizes] or [1.0])

    scale = min(fit_scale(margin), max_scale)   # enlarge until the comfortable margin is reached
    if scale < 1:                               # never shrink the music unless the sheet is too small
        scale = min(1.0, fit_scale(min_margin))
    if fit == "original":
        scale = min(scale, 1.0)
    out_dpi = int(np.clip(round(max(pg["dpi"] for pg in plan["pages"]) * scale), 300, 600))
    cw, ch = round(px(sheet_mm[0], out_dpi)), round(px(sheet_mm[1], out_dpi))
    h_max = max([h for _, h in sizes] or [0]) * scale
    chk_dpi = min(out_dpi, 300)

    clean, check = fitz.open(), fitz.open()
    report = {"source": str(src_path), "format": fmt, "format_mm": list(sheet_mm), "scale": round(scale, 4),
              "out_dpi": out_dpi, "questions": [], "pages": []}
    hashes = []
    # full pages are centred; short pages (last page, "left blank" page) keep the height they had on
    # the sheet, taken from the typical shift of the full pages (bug 21.11.26: they jumped to the top)
    full = [g for g in geos if g and (g["y1"] - g["y0"]) * scale >= 0.75 * h_max]
    typical_ty = float(np.median([(sheet_mm[1] - (g["y1"] - g["y0"]) * scale) / 2 - g["y0"] * scale for g in full])) if full else 0.0
    for pg, g, words, cut in zip(plan["pages"], geos, word_hits, cuts):
        dpi = pg["dpi"]
        gray = cv2.cvtColor(render(src[pg["page"] - 1], dpi), cv2.COLOR_BGR2GRAY)
        paper = float(np.percentile(gray[::8, ::8], 90))
        rot, _ = rot_matrix(gray.shape[1], gray.shape[0], pg["angle"])
        if g:
            tx = sheet_mm[0] / 2 - (g["sx0"] + g["sx1"]) / 2 * scale       # staff block centered
            lo, hi = min_margin - g["x0"] * scale, sheet_mm[0] - min_margin - g["x1"] * scale
            tx = min(max(tx, lo), hi) if lo <= hi else sheet_mm[0] / 2 - (g["x0"] + g["x1"]) / 2 * scale
            height = (g["y1"] - g["y0"]) * scale
            ty = (sheet_mm[1] - height) / 2 - g["y0"] * scale if height >= 0.75 * h_max else typical_ty
            ty = min(max(ty, min_margin - g["y0"] * scale), sheet_mm[1] - min_margin - g["y1"] * scale)
        else:
            tx = ty = 0.0
        k = scale * out_dpi / dpi
        place = np.array([[k, 0, px(tx, out_dpi)], [0, k, px(ty, out_dpi)]])
        total = (np.vstack([place, [0, 0, 1]]) @ np.vstack([rot, [0, 0, 1]]))[:2]

        # one interpolation from scan to A4, then tone, then deletions. Nothing else.
        canvas = cv2.warpAffine(gray, total, (cw, ch), flags=cv2.INTER_CUBIC, borderValue=paper)
        kill = cv2.imread(str(work / f"p{pg['page']:03d}_kill.png"), cv2.IMREAD_GRAYSCALE)
        kill_c = cv2.warpAffine(kill, place, (cw, ch), flags=cv2.INTER_LINEAR, borderValue=255) > 80
        old = flatten(canvas, out_dpi, paper)
        new = levels(old)
        new[kill_c] = 255
        allowed, drawn = np.zeros_like(kill_c), np.zeros_like(kill_c)
        for x0, y0, x1, y1 in pg.get("repair_lines", []):  # analysis px -> canvas px
            r = (int(k * x0 + place[0, 2]), int(k * y0 + place[1, 2]), int(k * x1 + place[0, 2]), int(k * y1 + place[1, 2]))
            drawn |= repair_lines(new, r, int(px(5, out_dpi)))
            allowed[r[1]:r[3], r[0]:r[2]] = True
        ink_added = new.astype(np.int16) < levels(old).astype(np.int16) - 8
        added = int(np.count_nonzero(ink_added & ~allowed))          # must be 0: ink appears only in repairs
        lost_outside = int(np.count_nonzero(~kill_c & ~allowed & (new != levels(old))))

        page = clean.new_page(width=sheet_pt[0], height=sheet_pt[1])
        page.insert_image(page.rect, stream=cv2.imencode(".png", new)[1].tobytes())
        hashes.append(hashlib.sha256(new.tobytes()).hexdigest())

        # check page: clean page in gray on top, everything that was removed in magenta
        # Everything the scan had and the clean page lacks shows, 3x amplified, however pale it was.
        od = np.clip((255 - old.astype(np.float32)) / (255 - BLACK), 0, 1)
        nd = 1 - new.astype(np.float32) / 255
        rem = np.minimum(np.clip((od - nd - 0.02) * 3, 0, 1), 1 - nd)
        silent = int(np.count_nonzero(~kill_c & (od - nd > 0.06)))  # must be 0: lost without being marked
        rgb = (255 * (1 - nd - rem))[..., None] + rem[..., None] * np.array(MAGENTA, np.float32)
        rgb = np.clip(rgb, 0, 255).astype(np.uint8)
        # every pixel a repair drew, 1 px bolder: a 2-pixel line is easy to miss next to magenta
        # (bug 21.11.26: blue only where the page got darker than the scan -> invisible under removed pencil)
        rgb[dilate(drawn, 3) | ink_added] = BLUE
        removed_ink = kill_c & (old < 215)
        f = chk_dpi / out_dpi
        if f < 1:
            rgb = cv2.resize(rgb, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        j = max(1, int(round(px(2, out_dpi))))
        m, _, st, _ = cv2.connectedComponentsWithStats(dilate(removed_ink, 2 * j + 1).astype(np.uint8), connectivity=8)
        regions = 0
        for x, y, ww, hh, _a in st[1:]:
            regions += 1
            if frames and ww * hh < 0.25 * cw * ch:  # optional frames around small removals
                cv2.rectangle(rgb, (int(x * f), int(y * f)), (int((x + ww) * f), int((y + hh) * f)), MAGENTA, 2)
        asks = pg.get("ask", [])
        for x0, y0, x1, y1, *text in asks:   # left in because the reviewer is unsure: numbered frame, the user answers by number
            n = len(report["questions"]) + 1
            report["questions"].append({"n": n, "page": pg["page"], "box": [x0, y0, x1, y1], "text": " ".join(text)})
            a = (int((k * x0 + place[0, 2]) * f) - 8, int((k * y0 + place[1, 2]) * f) - 8)
            b = (int((k * x1 + place[0, 2]) * f) + 8, int((k * y1 + place[1, 2]) * f) + 8)
            cv2.rectangle(rgb, a, b, ORANGE, 3)
            cv2.putText(rgb, str(n), (a[0], max(34, a[1] - 8)), cv2.FONT_HERSHEY_SIMPLEX, 1.1, ORANGE, 3, cv2.LINE_AA)
        # check page = 2 sheets side by side (A4 target -> A3 landscape): left the check view, right the
        # clean page as it is in the final PDF, so the user compares both in 1 file (user rule, 21.11.26)
        cpage = check.new_page(width=2 * sheet_pt[0], height=sheet_pt[1])
        # JPEG: the check PDF is for looking, not for printing; keeps it ~10x smaller
        cpage.insert_image(fitz.Rect(0, 0, sheet_pt[0], sheet_pt[1]),
                           stream=cv2.imencode(".jpg", rgb, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes())
        side = new if f >= 1 else cv2.resize(new, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        cpage.insert_image(fitz.Rect(sheet_pt[0], 0, 2 * sheet_pt[0], sheet_pt[1]),
                           stream=cv2.imencode(".jpg", side, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes())
        cpage.draw_line((sheet_pt[0], 0), (sheet_pt[0], sheet_pt[1]), color=(0.6, 0.6, 0.6), width=0.5)
        comment(cpage, sheet_pt[0] + 24, sheet_pt[0] - 48, COMMENTS[lang]["right"].format(page=pg["page"]))
        ink_total = int(np.count_nonzero(old < 215))
        pct = 100 * int(removed_ink.sum()) / max(1, ink_total)
        comment(cpage, 24, sheet_pt[0] - 48, COMMENTS[lang]["left"].format(page=pg["page"], angle=pg["angle"], scale=scale * 100,
                regions=regions, pct=pct) + (COMMENTS[lang]["ask"] if asks else ""))
        report["pages"].append({"page": pg["page"], "angle": round(pg["angle"], 2), "regions_removed": regions,
                                "ink_removed_pct": round(pct, 2), "ink_added_px": added, "repaired_px": int(drawn.sum()),
                                "changed_outside_removals_px": lost_outside, "silent_loss_px": silent,
                                "blank": g is None, "transform": total.tolist(),
                                "scan_page_mm": [round(src[pg["page"] - 1].rect.width / 72 * 25.4),
                                                 round(src[pg["page"] - 1].rect.height / 72 * 25.4)],
                                "recognised_words_hit": words, "touches": cut,
                                "content_mm": [round(g["x1"] - g["x0"]), round(g["y1"] - g["y0"])] if g else None,
                                "content_box_mm": [round(g[k]) for k in ("x0", "y0", "x1", "y1")] if g else None,
                                "review_left": sum(c["decision"] == "keep" and c["cls"] in SOFT | {"edge?", "hole?", "margin", "margin-faint"}
                                                   for c in pg["candidates"]), "flags": pg.get("flags", [])})

    if name and ("/" in name or name.lower().endswith(".pdf")):
        raise SystemExit(f"--name is a title without folder or .pdf: {name!r}")
    clean_path = out_dir / (f"{name}.pdf" if name else f"{src_path.stem} (clean).pdf")
    check_path = out_dir / (f"{name} CHECK.pdf" if name else f"{src_path.stem} (check).pdf")
    if clean_path.resolve() == src_path.resolve():
        raise SystemExit("the clean PDF would overwrite the scan: choose another --out or --name")
    clean.set_metadata({"title": name or src_path.stem})
    check.set_metadata({"title": f"{name or src_path.stem} CHECK"})
    clean.save(clean_path, deflate=True, garbage=3)
    check.save(check_path, deflate=True, garbage=3)

    # integrity: read the saved clean PDF back and compare with what was computed
    back = fitz.open(clean_path)
    ok = True
    for page, digest, row in zip(back, hashes, report["pages"]):
        imgs = page.get_images(full=True)
        same = False
        if len(imgs) == 1:
            data = back.extract_image(imgs[0][0])["image"]
            arr = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
            same = arr is not None and hashlib.sha256(arr.tobytes()).hexdigest() == digest
        right_size = abs(page.rect.width - sheet_pt[0]) < 0.01 and abs(page.rect.height - sheet_pt[1]) < 0.01
        row["integrity"] = bool(same and right_size and row["ink_added_px"] == 0 and row["changed_outside_removals_px"] == 0
                                and row["silent_loss_px"] == 0)
        ok &= row["integrity"]
    report.update({"integrity": bool(ok), "clean": str(clean_path), "check": str(check_path)})
    (work / "report.json").write_text(json.dumps(report, indent=1, ensure_ascii=False))

    sizes_mm = sorted({tuple(r["scan_page_mm"]) for r in report["pages"]})
    print(f"scan pages {', '.join(f'{a} x {b} mm' for a, b in sizes_mm)} -> {fmt} {sheet_mm[0]:g} x {sheet_mm[1]:g} mm at {scale * 100:.0f} %, "
          f"{out_dpi} dpi, integrity {'OK' if ok else 'FAILED'}")
    print("| page | angle | removed regions | ink removed | still to review | integrity | touches print | recognised words hit | flags |")
    print("|---|---|---|---|---|---|---|---|---|")
    for r in report["pages"]:
        print(f"| {r['page']} | {r['angle']:+.2f}° | {r['regions_removed']} | {r['ink_removed_pct']} % | "
              f"{r['review_left']} | {'OK' if r['integrity'] else 'FAILED'} | {len(r['touches'])} | {' '.join(r['recognised_words_hit'])} | "
              f"{'; '.join(r['flags'])} |")
    print(f"removals touching print: {sum(len(r['touches']) for r in report['pages'])} -> look at each one with `touches`")
    for q in report["questions"]:
        print(f"question {q['n']}: p{q['page']} {q['text']}")
    print(f"clean: {clean_path}\ncheck: {check_path}")
    return report


# ---------- self-test ----------

GRAY_BOX = (900, 3200, 1320, 3250)      # self-test: where the pale gray print sits (x0, y0, x1, y1)
STROKE_BOX = (1680, 1708, 1740, 1912)   # self-test: around the dark stroke that crosses a staff
PALE_BOX = (1560, 2700, 1700, 2850)     # self-test: `erase_pale` around a pale pencil ring that circles a note + crosses 3 staff lines
ERASE_BOX = (296, 440, 380, 520)        # self-test: `erase` drawn far too big around a dot: crosses 2 staff lines + a barline
GAP_BOXES = ((1000, 2156, 1075, 2180),  # self-test: `repair_lines` around a gap in a staff line
             (2090, 2380, 2260, 2414))  # ... and one reaching 7 mm past the end of the staff
SYN_TURN = 1.3                          # self-test: the synthetic scan is skewed by this angle


def _synthetic(dirty: bool) -> np.ndarray:
    rng = np.random.default_rng(1)
    w, h, ink = 2480, 3508, (22, 22, 22)
    img = np.full((h, w, 3), 225, np.uint8)
    cv2.putText(img, "Selftest Etude", (800, 300), cv2.FONT_HERSHEY_TRIPLEX, 3, ink, 4, cv2.LINE_AA)
    for s in range(9):
        y = 480 + s * 320
        for i in range(5):
            cv2.line(img, (300, y + i * 22), (2180, y + i * 22), ink, 3)
        for x in (300, 2180):
            cv2.line(img, (x, y), (x, y + 88), ink, 4)
        for j, x in enumerate(range(420, 2100, 95)):
            cy = y + 11 * ((j * 5) % 9)
            cv2.ellipse(img, (x, cy), (14, 10), -20, 0, 360, ink, -1, cv2.LINE_AA)
            cv2.line(img, (x + 13, cy), (x + 13, cy - 75), ink, 3)
    cv2.putText(img, "12", (2100, 3330), cv2.FONT_HERSHEY_TRIPLEX, 1.5, ink, 2, cv2.LINE_AA)
    cv2.putText(img, "- 8 -", (1180, 3462), cv2.FONT_HERSHEY_SIMPLEX, 1.1, ink, 3, cv2.LINE_AA)  # 4 mm above the edge
    cv2.putText(img, "pale gray print", (*GRAY_BOX[:1], GRAY_BOX[3]), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (200, 200, 200), 4, cv2.LINE_AA)
    if dirty:
        img[:, :45] = 35                                                              # dark scan edge
        img[3490:, :] = 60                                                            # paper-edge shadow at the bottom
        for cy in (1100, 2400):
            cv2.circle(img, (150, cy), 35, (45, 45, 45), -1, cv2.LINE_AA)             # punch holes
        cv2.putText(img, "3", (700, 440), cv2.FONT_HERSHEY_SIMPLEX, 2, (150, 150, 150), 5, cv2.LINE_AA)  # pencil
        cv2.line(img, (900, 760), (1400, 900), (150, 150, 150), 5, cv2.LINE_AA)       # pencil across staff + note
        cv2.line(img, (1500, 1380), (1900, 1420), (170, 70, 40), 6, cv2.LINE_AA)      # blue pen
        cv2.line(img, (1725, 1720), (1695, 1900), (80, 80, 80), 5, cv2.LINE_AA)       # dark stroke across a staff
        cv2.circle(img, (345, 468), 6, (80, 80, 80), -1, cv2.LINE_AA)                 # dark dot just above a staff line
        img[2162:2175, 1020:1056] = 225                                               # gap in a staff line
        ring = np.full_like(img, 225)                                                 # very pale pencil ring, on top of the print
        cv2.ellipse(ring, (1630, 2775), (50, 60), 0, 0, 360, (196, 196, 196), 3, cv2.LINE_AA)
        img = np.minimum(img, ring)
        img[2394:2407, 2120:2151] = 225                                               # gap near the end of a staff
    img = cv2.GaussianBlur(img, (0, 0), 0.8)
    img = np.clip(img.astype(np.int16) + rng.normal(0, 2.5, img.shape), 0, 255).astype(np.uint8)
    m = cv2.getRotationMatrix2D((w / 2, h / 2), SYN_TURN, 1.0)
    return cv2.warpAffine(img, m, (w, h), flags=cv2.INTER_CUBIC, borderValue=(225, 225, 225))


def selftest(keep: Path | None = None) -> bool:
    """Dirty scan must come out equal to the same scan without dirt: no print lost, no dirt left."""
    with tempfile.TemporaryDirectory() as td:
        base = keep or Path(td)
        finals = {}
        false_alarms, pale_kept = 0, True
        for name in ("clean", "dirty"):
            img = _synthetic(name == "dirty")
            pdf = base / f"{name}.pdf"
            base.mkdir(parents=True, exist_ok=True)
            d = fitz.open()
            p = d.new_page(width=img.shape[1] / 300 * 72, height=img.shape[0] / 300 * 72)
            p.insert_image(p.rect, stream=cv2.imencode(".png", img)[1].tobytes())
            d.save(pdf)
            work = base / f"work_{name}"
            plan = analyze(pdf, work)
            turn = np.vstack([cv2.getRotationMatrix2D((img.shape[1] / 2, img.shape[0] / 2), SYN_TURN, 1.0), [0, 0, 1]])
            straight = np.vstack([rot_matrix(img.shape[1], img.shape[0], plan["pages"][0]["angle"])[0], [0, 0, 1]])

            def moved(box: tuple, mat: np.ndarray) -> list[int]:
                x0, y0, x1, y1 = box
                pts = np.array([[x0, y0, 1], [x1, y0, 1], [x0, y1, 1], [x1, y1, 1]]) @ mat.T
                return [int(pts[:, 0].min()), int(pts[:, 1].min()), int(pts[:, 0].max()) + 1, int(pts[:, 1].max()) + 1]

            if name == "dirty":  # stands in for the reviewer marking the dark stroke
                plan["pages"][0]["erase_strokes"] = [moved(STROKE_BOX, straight @ turn)]
                plan["pages"][0]["erase"] = [moved(ERASE_BOX, straight @ turn)]
                plan["pages"][0]["repair_lines"] = [moved(g, straight @ turn) for g in GAP_BOXES]
                plan["pages"][0]["erase_pale"] = [moved(PALE_BOX, straight @ turn)]
                plan["pages"][0]["ask"] = [[*moved(STROKE_BOX, straight @ turn), "self-test question"]]   # frame only in the check PDF
            for c in plan["pages"][0]["candidates"]:
                if name == "clean":  # reference: print only, nothing removed
                    false_alarms += c["decision"] == "remove"
                    c["decision"] = "keep"
                elif c["cls"] in SOFT:  # stands in for the review: handwriting -> remove
                    c["decision"] = "remove"
            (work / "plan.json").write_text(json.dumps(plan))
            rep = build(work, base / "out", name="Selftest Etude" if name == "dirty" else None, lang="de" if name == "dirty" else "en")
            out = fitz.open(rep["clean"])
            data = out.extract_image(out[0].get_images(full=True)[0][0])["image"]
            final = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
            gx0, gy0, gx1, gy1 = moved(GRAY_BOX, np.vstack([rep["pages"][0]["transform"], [0, 0, 1]]) @ turn)
            pale_kept &= float((final[gy0:gy1, gx0:gx1] < 240).mean()) > 0.05   # the pale print is still there
            boxes = [moved(bx, np.vstack([rep["pages"][0]["transform"], [0, 0, 1]]) @ turn) for bx in (ERASE_BOX, *GAP_BOXES, PALE_BOX)]
            finals[name] = (final, rep, boxes)
        a, b = finals["clean"][0] < 128, finals["dirty"][0] < 128
        total = int(a.sum())
        lost, left = a & ~dilate(b, 7), b & ~dilate(a, 7)
        missing, extra = int(lost.sum()) / total, int(left.sum()) / total
        integrity = finals["clean"][1]["integrity"] and finals["dirty"][1]["integrity"]
        # hand-set rectangles: inside each one the result must equal the print, to the pixel count
        # (an oversized `erase` must not cut print; a repair closes the gap + draws nothing past the staff end)
        in_boxes = sum(int(m[y0:y1, x0:x1].sum()) for m in (lost, left) for x0, y0, x1, y1 in finals["dirty"][2])
        repaired = finals["dirty"][1]["pages"][0]["repaired_px"] > 0
        quiet = len(finals["clean"][1]["pages"][0]["touches"]) == 0      # nothing removed -> nothing touches print
        formats = sheet_size("a4")[1] == (210.0, 297.0) and sheet_size("230x305")[1] == (230.0, 305.0)
        # check PDF: check view + clean page side by side = twice the sheet width; the clean PDF keeps the sheet
        cr, fr = fitz.open(finals["dirty"][1]["check"])[0].rect, fitz.open(finals["dirty"][1]["clean"])[0].rect
        formats &= abs(cr.width - 2 * fr.width) < 0.01 and abs(cr.height - fr.height) < 0.01 and abs(fr.width - 595.28) < 0.1
        # paper shorter than the glass: band found, row above the edge line; no band / black ink in it -> None
        short = np.full((3508, 2480, 3), 250, np.uint8)
        cv2.line(short, (300, 600), (2180, 600), (20, 20, 20), 3)
        short[3300:] = 205
        short[3296:3300] = 170
        inked = short.copy()
        cv2.putText(inked, "- 8 -", (1180, 3440), cv2.FONT_HERSHEY_SIMPLEX, 3, (20, 20, 20), 8, cv2.LINE_AA)
        plain = short.copy()
        plain[3290:] = 250
        # yellowed paper, darker towards the foot, only a small plate number in the footer: all paper, nothing to cut (bug 17.12.26);
        # once with mild shading, once with shading as strong as a real band, where only the print tells
        yellow = np.full((3508, 2480, 3), (190, 219, 226), np.uint8)
        yellow[:700], yellow[3290:] = (196, 226, 233), (185, 213, 220)
        cv2.putText(yellow, "8364", (300, 3400), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (40, 40, 40), 2, cv2.LINE_AA)
        darker = yellow.copy()
        darker[3290:] = (darker[3290:] * 0.93).astype(np.uint8)
        ends = [paper_bottom(prepare(im, 300, 0.0), 300) for im in (short, inked, plain, yellow, darker)]
        Ps = prepare(short, 300, 0.0)
        cut = kill_mask(Ps, np.zeros(Ps.loose.shape, np.uint16), {"candidates": [], "paper": [0, 0, 2480, ends[0] or 0]}, 300)
        paper_ok = (ends[0] is not None and 3270 <= ends[0] <= 3290 and ends[1:] == [None] * 4
                    and bool(cut[ends[0] or 0:].all()) and not (cut & Ps.loose)[:ends[0] or 0].any())   # the staff line above stays
        # the pale ring is gone, except stubs of 2 px where it crosses print (10 crossings): measured 194 gray
        # pixels more than on the clean page; the whole ring has ~1700
        x0, y0, x1, y1 = finals["dirty"][2][-1]
        grays = [int(((f[0][y0:y1, x0:x1] > 60) & (f[0][y0:y1, x0:x1] < 245)).sum()) for f in (finals["clean"], finals["dirty"])]
        ring_gone = grays[1] - grays[0] <= 260
        # comment lines: in the chosen language, inside their half of the page; every language has the same fields
        lines = {n: fitz.open(finals[n][1]["check"])[0] for n in finals}
        spoken = ("Drehung" in lines["dirty"].get_text() and "bleibt drin" in lines["dirty"].get_text() and "rotated" in lines["clean"].get_text()
                  and "Drehung" not in lines["clean"].get_text())
        sample = {"page": 188, "angle": -1.25, "scale": 100, "regions": 1234, "pct": 12.3}
        for texts in COMMENTS.values():
            probe = fitz.open().new_page(width=1190.6, height=841.9)
            comment(probe, 24, 547.3, texts["left"].format(**sample) + texts["ask"])
            comment(probe, 619.3, 547.3, texts["right"].format(**sample))
            x = sorted((w[0], w[2]) for w in probe.get_text("words"))
            spoken &= set(texts) == set(COMMENTS["en"]) and max(b for a, b in x if a < 595) < 595 and max(b for _, b in x) < 1190 and "?" not in probe.get_text()
        named = ([Path(finals["dirty"][1][k]).name for k in ("clean", "check")] == ["Selftest Etude.pdf", "Selftest Etude CHECK.pdf"]
                 and Path(finals["clean"][1]["clean"]).name == "clean (clean).pdf")
        asked = [q["n"] for q in finals["dirty"][1]["questions"]] == [1] and not finals["clean"][1]["questions"]
        ok = (missing < 0.003 and extra < 0.003 and integrity and false_alarms == 0 and pale_kept
              and in_boxes == 0 and repaired and quiet and formats and asked and paper_ok and ring_gone and named and spoken)
        print(f"print proposed for removal {false_alarms}, pale print kept {pale_kept}, print lost {missing * 100:.3f} %, "
              f"dirt left {extra * 100:.3f} %, wrong pixels in hand-set rectangles {in_boxes}, line gaps repaired {repaired}, question listed {asked}, files named {named}, comments in the chosen language {spoken}, paper end found {paper_ok}, pale ring gone {ring_gone} ({grays[0]} -> {grays[1]} gray px), "
              f"integrity {integrity} -> {'PASS' if ok else 'FAIL'}")
        return ok


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("analyze")
    a.add_argument("pdf", type=Path)
    a.add_argument("--work", type=Path, required=True)
    a.add_argument("--dpi", type=int)
    a.add_argument("--pages", help='e.g. "1-4,10"; default: all')
    c = sub.add_parser("crop")
    c.add_argument("--work", type=Path, required=True)
    c.add_argument("--page", type=int, required=True)
    c.add_argument("--box", type=int, nargs=4, required=True, metavar=("X0", "Y0", "X1", "Y1"))
    h = sub.add_parser("sheet")
    h.add_argument("--work", type=Path, required=True)
    h.add_argument("--cls", nargs="+", required=True, help="classes, e.g. faint color")
    h.add_argument("--skip-pages", help='e.g. "1,11"')
    r = sub.add_parser("rects")
    r.add_argument("--work", type=Path, required=True)
    t = sub.add_parser("touches")
    t.add_argument("--work", type=Path, required=True)
    cp = sub.add_parser("compare")
    cp.add_argument("old", type=Path)
    cp.add_argument("new", type=Path)
    cp.add_argument("--out", type=Path, required=True)
    pf = sub.add_parser("proof")
    pf.add_argument("--work", type=Path, required=True)
    pf.add_argument("--pages", help='e.g. "1-4,10"; default: all')
    pf.add_argument("--parts", type=int, choices=[1, 2], default=2, help="pictures per page: 2 = halves (dense pages), 1 = whole page")
    lo = sub.add_parser("leftovers")
    lo.add_argument("--work", type=Path, required=True)
    lo.add_argument("--skip-pages", help='pages with gray print, e.g. "1,11"')
    b = sub.add_parser("build")
    b.add_argument("--work", type=Path, required=True)
    b.add_argument("--out", type=Path)
    b.add_argument("--fit", choices=["fill", "original"], default="fill")
    b.add_argument("--margin", type=float, default=12.0, help="margin in mm the music is enlarged up to")
    b.add_argument("--min-margin", type=float, default=5.0, help="margin in mm below which the music is shrunk")
    b.add_argument("--max-scale", type=float, default=1.5)
    b.add_argument("--frames", action="store_true", help="frame small removals in the check PDF")
    b.add_argument("--name", help='title for the file names, e.g. "Winter Songs 2"; ask the user')
    b.add_argument("--format", default="A4", help=f"target sheet: {', '.join(FORMATS)} or WIDTHxHEIGHT in mm; ask the user")
    b.add_argument("--lang", choices=sorted(COMMENTS), default="en", help="language of the comment lines in the check PDF")
    s = sub.add_parser("selftest")
    s.add_argument("--keep", type=Path, help="keep the test files in this folder")
    args = ap.parse_args()
    if args.cmd == "analyze":
        analyze(args.pdf, args.work, args.dpi, args.pages)
    elif args.cmd == "crop":
        crop(args.work, args.page, args.box)
    elif args.cmd == "sheet":
        sheet(args.work, args.cls, args.skip_pages)
    elif args.cmd == "rects":
        rects(args.work)
    elif args.cmd == "touches":
        touches(args.work)
    elif args.cmd == "compare":
        compare(args.old, args.new, args.out)
    elif args.cmd == "proof":
        proof(args.work, args.pages, args.parts)
    elif args.cmd == "leftovers":
        leftovers(args.work, args.skip_pages)
    elif args.cmd == "build":
        return 0 if build(args.work, args.out, args.fit, args.margin, args.max_scale, args.min_margin, args.frames, args.format, args.name, args.lang)["integrity"] else 1
    elif args.cmd == "selftest":
        return 0 if selftest(args.keep) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
