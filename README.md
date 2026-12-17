# 🎼 Sheet Music Cleanup

Turns a scan of printed sheet music back into something that looks close to the original print. It is a skill for [Claude Code](https://code.claude.com/docs/en/setup) plus the Python script that skill uses.

> 🇩🇪 **Kurz auf Deutsch:** Räumt gescannte Noten auf: begradigt, zentriert, bringt sie auf A4, entfernt Bindung, dunkle Ränder und Bleistiftnotizen. Gedrucktes bleibt, wie es ist. Dazu gibt es ein Kontroll-PDF, das alles Entfernte in Pink zeigt. Für die Bleistiftnotizen braucht es Claude Code; das Skript allein macht den Rest.

![The same page 3 times. Before: scan with spiral binding and pencil notes. Check: everything removed is marked in magenta. After: clean, straight page with the print unchanged](docs/before-after.png)

**Check** is the page from the check PDF: magenta = removed, blue = repaired staff line.

*Demo page, put together for this picture and cleaned with this skill: [a madrigal by Thomas Morley](https://archive.org/details/novellospartsong00unse/page/n411/mode/1up), edited by Lionel Benson (1849-1929), no longer under copyright. The spiral binding and the pencil notes are real, but come from other scans.*

## What It Does

- Straightens + centers every page, on an exact sheet format (A4 by default)
- Removes binding rings, punch holes, dark scan edges
- Removes handwritten notes
- Never redraws notes, text or symbols; the only thing it may add are short missing pieces of staff lines
- Delivers 2 files: the clean PDF, and a check PDF with the marked-up page on the left and the clean page on the right
  - Magenta = removed, blue = repaired staff line, orange frame = Claude was unsure, left in

## How It Works

| Part | Job |
|---|---|
| `scripts/sheet_music_cleanup.py` | Finds suspicious marks, removes what it is told to remove, builds + checks the PDFs |
| `SKILL.md` | Tells Claude how to look at the pages, decide between print and handwriting, and verify the result |

The script alone never removes handwriting by itself: deciding what is print and what is pencil needs someone who looks. That is Claude's part.

## Install

1. Install [Claude Code](https://code.claude.com/docs/en/setup) (needs a paid Claude plan or a Console account) and [uv](https://docs.astral.sh/uv/getting-started/installation/) (uv fetches Python + the 3 libraries by itself)
2. Put this folder at `~/.claude/skills/sheet-music-cleanup/`: with the command below, or "Code → Download ZIP" + rename the folder

```bash
git clone https://github.com/JuliaNiggemeyer/sheet-music-cleanup.git ~/.claude/skills/sheet-music-cleanup
```

3. Check the script:

```bash
uv run ~/.claude/skills/sheet-music-cleanup/scripts/sheet_music_cleanup.py selftest
```

The last line must end in `PASS`.

## Use

In Claude Code: `/sheet-music-cleanup path/to/scan.pdf`, or just ask it to clean up the scan. It asks for the sheet format, title and output folder, then works on its own. A long score takes a while (89 pages: 40 min) and uses a good part of a plan's limit, because Claude looks at every page.

⚠️ **Check the result:** go through the check PDF thoroughly, page by page, before you use the clean one. Everything removed is magenta, so make sure nothing is gone that should have stayed, e.g. a note, dot or accidental. Claude can mistake print for handwriting.

**Language** of the comment lines at the bottom of the check pages: German, English, French or Italian (`--lang de|en|fr|it`). Claude takes the language you write in.

**Without Claude** (no handwriting removed):

```bash
S=~/.claude/skills/sheet-music-cleanup/scripts/sheet_music_cleanup.py
uv run $S analyze scan.pdf --work work
uv run $S build --work work --out out --format A4 --name "Title" --lang en
```

## Best Scan Settings

Grayscale, 300 dpi, normal PDF. Switch "compact PDF" or high compression off: it gives pencil and thin print the same gray.

## Limits

- Tested on 2 real scans (33 + 89 pages, spiral-bound choir parts), on macOS only
- Pencil as black as the print may stay in, also pencil lying directly on notes
- It does not improve the resolution of the scan: what is blurry stays blurry
- Yellowed paper turns white, but print showing through from the back of the page can stay as a pale shadow
- The result is an image PDF, without searchable text
- Print the scanner cut off cannot be brought back

## Copyright

Only use it on scores you are allowed to copy. Cleaning a scan does not change who owns the music, so the result must not be passed on any more than the original. Please never upload scans or cleaned scores here; the demo page above is an exception because its copyright has expired.

## License

[GNU AGPL 3.0](LICENSE), the license of the PDF library it uses, [PyMuPDF](https://pypi.org/project/PyMuPDF/). No warranty.

A private project, not an official Anthropic product.
