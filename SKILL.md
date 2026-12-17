---
name: sheet-music-cleanup
description: "Clean up scanned sheet music PDFs: exact target format (normally A4), centered, straightened, binding marks (spiral, rings, staples, book gutter) and handwritten notes removed, printed music untouched; always delivers a check PDF that shows every removal in a contrast colour. Use when the user asks to clean, prepare or tidy scanned sheet music or a score scan, also in German, e.g. \"Noten aufbereiten\", \"gescannte Noten\", \"Notenscan säubern\"."
---

# 🎼 Sheet Music Cleanup

> • 🎯 **Purpose:** a scanned score looks like the original print, so the user can read + print it without scan clutter
> • ✅ **Works when:** every printed mark is unchanged; the user's input per document = target format + 1 short look at the check PDF
> • **Runs:** on demand (`/sheet-music-cleanup`)

## 📌 Rules
- **Effort:** scanned score in → clean score out, mostly automated; the user at most looks over the result briefly, without long lists of manual input
- **Target format:** ask for it right when a PDF arrives; normally A4
- **File names:** full title only, e.g. `Winter Songs 2.pdf`; check file adds `CHECK`: `Winter Songs 2 CHECK.pdf`
  - **Ask at the start, together with the format**
  - **Title unclear or long** (e.g. all subtitles of a film score) → ask in any case
- **Print stays exactly as it is:** notes + every instruction that was on the original print, also pale gray print; extremely important
- **Layout:** unchanged; result looks like the original document, not like a scan
- **Page:** exact target format, content nicely centered, pages straightened
- **Remove:** binding artifacts (staples, rings, book or similar) + handwritten notes, completely: no half strokes, no leftovers
  - **Only the mark:** nothing around it; no white patch, no missing piece of a clef or staff line
  - **Hand-added notes** (music written in by hand): remove for now; keeping them = maybe a later version
  - **Handwritten dots, carets, commas, strokes over a syllable:** remove; printed ones of the same kind on the same page stay
  - **Tiny dots:** may stay
- **No traces:** a spot where something was removed must not look erased; fix such spots afterwards
  - A repaired staff line must not reach past a barline
- **Check PDF:** always, in addition to the final PDF
  - **Side by side:** per score page 1 landscape page, check view left, new clean page right → 1 file to open; target A4 → check page A3 landscape; the final PDF stays untouched
  - **Check view:** old scan + new version overlaid
  - New: black, white, gray; old underneath in a contrast colour
  - Nothing may vanish from it unmarked: everything missing in the new version shows
  - Redrawn staff lines show in blue, not in the removal colour
- **Comment language:** the comment lines at the bottom of the check pages come in a language the user can choose
- **Report:** per document, the format detected + the format written
- **Later, maybe:** extra binding margin on alternating pages, for documents that get printed + bound

## 🖨️ Scan Settings
- **Mode:** grayscale, 300 dpi, normal PDF
- **Off:** "Compact PDF" / high compression → pencil + thin print get the same gray, pencil can no longer be told apart
- **Whole sheet on the glass:** US Letter is 6 mm wider than A4 glass → print at one edge gets cut off by the scan
- **Tested:** gray at 300 dpi works; a compact scan of Letter paper on A4 glass works with losses: print cut off at the edge, pencil only removable where it is paler than the print
- **No rescan possible:** work with the scan as it is + list what it cost

## 🧱 How Claude Meets These Rules
- **Delete only, 1 exception:** the script sets pixels to white; it never redraws notes, text or symbols
  - **Exception `repair_lines`:** closes gaps in staff lines inside a rectangle Claude marks; blue in the check PDF
- **One move per page:** 1 rotation + 1 scale + 1 shift, same scale for the whole document → layout + proportions cannot change
- **Tools that cannot cut print:** staff lines + stems are protected; an `erase` rectangle takes only marks lying completely inside it
- **In doubt → keep:** unsure whether a mark is print or handwriting → it stays + is listed for the user
- **Automatic removal only at the scan edge:** edge lines, a row of ≥ 10 binding rings, rows of punch holes, pale haze within 6 mm of the edge, everything below the paper's bottom edge when the sheet is shorter than the scanner glass; everything else Claude decides by looking at it
- **Proofs instead of trust**
  - `integrity`: saved PDF read back + compared; no ink added outside repairs; nothing lost unmarked
  - `touches`: before/after picture of every place where a removal touches print that stays = the only places where print can get damaged; Claude looks at each one
  - `recognised words hit`: words from the scanner's own text layer that lost > 10 % of their ink → each needs a look
  - `compare`: every difference to the last delivered version, after a change to script or plan
  - Check PDF: everything the clean page lacks in magenta, 3× amplified, however pale it was; redrawn line pixels in blue, 1 pixel bolder
- **Claude's eyes are not a proof:** damaged print was missed although Claude had looked at its own rectangles → a check counts only if the script finds the spots to look at, not Claude

## 🚦 One Pass
- **Claude runs 0️⃣–5️⃣ in one go:** 1 question round to the user (0️⃣), then none until the report
- **Loop inside the pass:** build → checks in 4️⃣ → fix → build again, until every check is clean; after 3 builds deliver anyway + list what is still open
- **Print or handwriting:** Claude decides by this table; a new kind of case from the user's answers → new row

| Mark | Decision |
|---|---|
| Pencil gray, any shape | remove |
| Coloured pen or highlighter on black print | remove |
| Binding marks + shadows at the scan edge | remove |
| As black as print + a shape music print uses: notehead, stem, dot, accidental, rest, dynamic, text in the print's typeface | keep, no question; also in an odd place, e.g. dotted half notes whose stem looks like the 2nd line of a double bar |
| Gray print (subtitle, "TACET"), tiny dots | keep, no question |
| As black as print + drawn by hand: uneven stroke, e.g. a line above a syllable | remove if `erase` or `erase` + `"all"` takes it without touching print; else keep + `ask` |
| Music that may be added by hand, but as dark + even as print | keep + `ask` |
| Claude cannot tell | keep + `ask` |

- **`ask`:** rectangle in `plan.json`, `[x0, y0, x1, y1, "what Claude is unsure about"]` → the mark stays in + gets a numbered orange frame in the check PDF; only where a wrong guess would cost print
- **The user's part:** look over the check PDF: magenta = removed, blue = redrawn staff line, orange number = left in on purpose
  - **Answer:** by number, e.g. "remove 3"; anything else the user notices, by page
- **After the user's answer:** rectangles → build → `compare` against the delivered version → deliver again; no new full review
- **Work folder:** `~/.local/share/sheet-music-cleanup/<pdf name>/` (copy of the PDF + `work/`) → the answer can be handled in a later session; delete it once the user has OK'd the document

## 🧰 Script
- **File:** `scripts/sheet_music_cleanup.py` in this skill's folder
- **Run:** `uv run "${CLAUDE_SKILL_DIR}/scripts/sheet_music_cleanup.py" <command>`; `uv` installs the 3 libraries (PyMuPDF, OpenCV, NumPy) on first run; `uv` missing → tell the user how to install it: https://docs.astral.sh/uv/getting-started/installation/
- **Test:** `... selftest` → must print `PASS`; run after every change to the script
- **Work folder:** see 🚦; 1 folder per document, ~80 MB for 33 pages; speed ~1 s per page per step

## 0️⃣ Ask
- **Target format:** ask the user before anything else, as a click question; offer A4 first
- **Title + output folder, in the same question round:** propose the title from the cover page, short form (film score → film + number, no subtitles)
- **Comment language** (`--lang`): `de`, `en`, `fr`, `it`; take the language the user writes in, else `en`; no extra question
- **Known to the script:** A3, A4, A5, B4, B5, Letter, or width × height in mm (`--format 230x305`)
- **Nothing else:** every other decision → 🚦

## 1️⃣ Analyze
- Copy the PDF into the work folder; never change the original
- `analyze <pdf> --work <folder>` (`--pages 1-4,10` while testing) → per page:
  - `pNNN_overview.jpg`: straightened page, candidates boxed + numbered; magenta = will be removed, blue = undecided (stays)
  - `plan.json`: every candidate with `id`, `cls`, `decision`
- **Classes**

| Class | What | Default |
|---|---|---|
| `edge` | Scan-edge lines, binding rings + loose bits between them | remove |
| `edge?` | Other ink touching the scan edge, e.g. rings in the page corners, print cut off by the scan edge | keep |
| `hole` | Row of ≥ 2 solid, isolated discs near the edge | remove |
| `hole?` | Single disc near the edge | keep |
| `margin` | Dark marks in the outer 25 mm: mostly print (page numbers, headers, labels) | keep |
| `margin-faint` | Pale marks in the outer 25 mm: pencil or gray print | keep |
| `dust` | Specks < 0.1 mm² in the margin | keep |
| `color` | Coloured ink: pen, highlighter | keep |
| `faint` | Pale strokes away from solid print: pencil or gray print | keep |

- **Flags to act on:** `skew unclear`, `landscape`, `1-bit scan`
- **`paper ends at y`:** sheet shorter than the glass → `paper` rectangle in `plan.json`, set by the script; everything outside it goes
- **Small `edge` candidates at the left or right side** (not the long frame lines): look at each on the raw scan before the first build; slivers of print the scan cut off (brace, voice label, first letter of a word) → `edge?` + `keep`

## 2️⃣ Review
- **Contact sheets, not page by page:** `sheet --work <folder> --cls faint color margin-faint edge? hole?` → 30 candidates per picture
- **Per candidate:** print or not?
  - **Print**, also gray print (e.g. gray "TACET" in a contents list) → `keep`
  - **Not print** (binding, shadow, handwriting) → `remove`
  - **Unsure** → `keep` + `ask` rectangle
- **Never approve a class wholesale:** small thin print looks like pencil to the detector, e.g. a printed "♩ = 174" → name the exceptions per page + id
- **Write decisions as a small script** over `plan.json`, not by hand → traceable; after a re-analysis ids change → look at the sheets again, and re-apply every earlier decision (a forgotten edge speck shrinks the whole document)
- **Then scan the result:** `leftovers --work <folder> --skip-pages <pages with gray print>` → every mark that is still gray inside, on 1 picture per 56
  - **Print** (hairpins, slurs, ties, beams) → nothing to do
  - **Pencil, dots, dirt** → rectangle in `plan.json`; exact boxes are in `leftovers.json`
  - **Unsure** → keep + `ask` rectangle
- **Then read the result:** `proof --work <folder>` → every page in 2 halves with a pixel ruler (`--parts 1` = 1 picture per page, enough for sparse pages); read each one like a proofreader: anything a printer would not have put there?
  - Only way to find handwriting as black as print; found → rectangle or `ask`, by the table in 🚦
  - **Write finds to a notes file in the work folder as you go:** page + rough place; pictures drop out of memory
  - **Ruler positions are rough (± 30 px):** before setting a rectangle, zoom into the spot at ≥ 2.5× with 50-pixel ticks, scan next to result

| Rectangle | Effect | Use for |
|---|---|---|
| `erase` | Marks lying completely inside go; ink that continues beyond the rectangle (clef, slur, staff line) stays | Dots, strokes, crumbs; a rectangle drawn too big does no harm |
| `erase` + `"all"` as 5th value | Everything inside goes except staff lines, also print | A mark that touches print; rectangle ends exactly where the mark ends |
| `erase_pale` | Only strokes without a dark centre go: pixels paler than 150 that are ≥ 2 pixels away from anything darker; 5th value = other limit | Pale pencil on or around print, e.g. a circle around a note; first choice for pencil; the box may be generous; where the stroke crosses print, 2-pixel stubs stay |
| `erase_faint` | Only strokes the detector classes as pale go | Pencil darker than 150, close to print; ⚠️ not on compact PDFs: there gray print counts as pale (took the dot of a clef, thinned an italic word) |
| `erase_strokes` | Everything goes except staff lines, stems, barlines; `"h"` as 5th value = keep only staff lines | Dark strokes or hand-added notes on a staff; must not contain printed notes, text, symbols |
| `repair_lines` | Gaps in staff lines get the line's cross-section from the intact line left + right of the gap; no intact line on one side → nothing drawn | Lines faded by erasing, lines cut under removed handwriting |
| `keep` | Nothing inside goes | Print that a removed pencil mark touches, e.g. a word next to a pencil "b" |
| `ask` + text as 5th value | Removes nothing; numbered orange frame in the check PDF + line in the report | A mark left in because Claude is unsure |

- **Coordinates:** analysis pixels, from crops with a ruler at a known zoom; check the picture's real pixel size before converting
- ⚠️ **After every change to rectangles:** `rects --work <folder>` → before/after picture of each one; look at all of them
- ⚠️ **Dark pen across notes or text:** not removable without redrawing them → leave, tell the user

## 3️⃣ Build
- `build --work <folder> --out <output folder> --format <target format> --name "<title>" --lang <language>`
  - `<name>.pdf`: target format, gray, lossless
  - `<name> CHECK.pdf`: twice the sheet width; left the check view (clean page in gray, removals in magenta, repairs in blue, `ask` frames in orange; footer line with angle, scale, removed regions), right the clean page; ~1.3 MB per page
  - `--frames`: boxes around small removals; off by default
- **Scale:** enlarged until a 12 mm margin is reached (`--margin`); never shrunk unless the content would come closer than 5 mm to the sheet edge (`--min-margin`); `--fit original` = never enlarge

## 4️⃣ Verify
- `integrity` must be `OK` on every page; `FAILED` → do not deliver, fix first
- ⚠️ `touches --work <folder>` → look at every picture; print on the right must look exactly like on the left; damaged → `keep` rectangle or change the removal, then again
- `recognised words hit`: explain every entry (ring misread as "D"/"o", handwriting) or look at the spot
- **Later rounds:** `compare <last delivered clean PDF> <new clean PDF> --out <folder>` → every difference must be one I intended
  - **Only the check PDF changes** (e.g. other comment language): build into a separate folder, `compare` must say 0 places differ, deliver only the check PDF
- **Look at the real output, not a simulation:** crops of the clean + check PDF at every spot I touched by hand
- Check PDF: contact sheet of all pages + all page-number strips
- Magenta on top of notes, staff lines, text, page numbers → wrong removal → back to 2️⃣
- **Scale < 100 % without reason:** a leftover at the sheet edge inflates the content box → `content_box_mm` in `report.json` shows which page

## 5️⃣ Report
- **Short, in the user's language:** both files, pages, 1 line on the format: scan page size, paper format detected (+ how), output format + scale
- **Questions:** 1 line each, same number as the orange frame: page, what, why unsure
- **Also, 1 line each, only if any:** handwritten music removed, line repairs, flagged pages, checks not clean after 3 builds
- No "all good" without the check PDF

## ⚠️ Limits
- **Tested on 2 real scans only** (33 + 89 pages, both spiral-bound choir parts); 89 pages took 40 min
- **`erase` (safe) leaves a mark that hangs on the pale rim of a staff line:** use a tight `erase` + `"all"` between the lines
- **Print the scan itself cut off:** cannot be brought back; list the pages
- **Pencil as black as print:** found by neither detector nor `leftovers`; only by eye in the `proof` pass, e.g. a firm stroke above a syllable
  - **Idea, not tested:** pencil rarely reaches full black for its stroke width → class by darkness per width
- **Dark pencil stroke lying along a staff line for ≥ 8 mm:** taken for a piece of the line → stays
- **Pencil shading inside a printed notehead:** not removable cleanly yet → keep + list
- **Pencil lying on a staff line:** the 3-pixel band of the line stays as scanned → tiny thickenings possible
- **Dark pencil crumbs > 0.06 mm²** inside a removed pale stroke: stay until a rectangle takes them
- **1-bit scans + compact PDFs:** see 🖨️ Scan Settings
- **Resolution:** not improved, a blurry scan stays blurry
- **Yellowed paper:** turns white; print showing through from the back page stays as a pale shadow until rectangles take it (tested on 1 page)
- **Output is an image PDF:** no searchable text; re-engraving the notes would break the "print stays as it is" rule
- **Removed marks outside the target sheet** (far scan edges): not visible in the check PDF
- **Double pages, pages turned 90°:** not handled yet; flagged
