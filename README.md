# National Geographic catalogue

This project replaces the old "Complete National Geographic" software for a copy of
the magazine collection stored on a local disk. It reads the CD-ROM collection's
original navigation (`navdb`) and category (`catdb`) databases and builds SQLite
catalogues that can be browsed with a PyQt5 viewer.

The collection is normally organised as one or more `CNG_*` folders:

```text
NationalGeographic/
├── CNG_1888_1907/
│   ├── navdb/
│   │   ├── ngnvdd00
│   │   └── ngnvdi00
│   ├── catdb/
│   │   └── ngctdd00
│   └── images/
├── CNG_1908_1927/
│   ├── navdb/
│   ├── catdb/
│   └── images/
└── ...
```

The folder names describe broad year ranges, but issue dates and page relationships
come from the nav records. Image filenames are resolved from the metadata, for example
`188J0003` becomes `images/188j/188j0003.jpg`.

This repository does not contain the National Geographic scans. You must provide a
copy of the collection that you are legally entitled to use.

## Features

- Browse magazine covers and issues in a cover-flow interface.
- View facing magazine pages, and navigate with buttons, arrow keys, or the cover
  browser.
- Open on a left/right page pair, navigate within issues, and select article starts.
- Toggle page enhancement, 90-degree landscape handling, and fit/zoom display.
- Search article categories from the original `catdb` data.
- Generate and search OCR text, with matching text highlighted on pages.
- Keep OCR processing resumable and split the OCR index into a separate SQLite database.

## Requirements

- Python 3.10 or newer is recommended.
- PyQt5 for the graphical viewer.
- Pillow for image handling.
- RapidOCR, ONNX Runtime, NumPy, and wordfreq for optional OCR and OCR reporting.

The repository includes both `requirements.txt` and `Pipfile`/`Pipfile.lock`.
`requirements.txt` is the simplest setup option.

## Setup

### Linux

```bash
./setup_venv.sh
source .venv/bin/activate
```

To use a specific Python executable:

```bash
./setup_venv.sh python3.12
```

### Build a distributable Linux application

From Linux, create a PyInstaller one-folder distribution and a compressed archive:

```bash
./build_linux.sh
```

The first build creates `.build-venv`; the resulting archive is
`dist/nationalgeo-viewer-linux-<architecture>.tar.gz`. Extract the archive and run
`nationalgeo-viewer/nationalgeo-viewer`. The archive does not include the catalogue,
image collection, or OCR database. After extraction, put `nationalgeo_all.sqlite`
beside the executable and set `data_root` in the included `nationalgeo.json` to the
collection directory. An optional `nationalgeo_ocr.sqlite` can also be placed there.

Build on the oldest Linux distribution you intend to support: the archive includes
Python and Qt libraries, but still depends on the system's glibc and graphics stack.

### Windows PowerShell

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\setup_venv.ps1
.\.venv\Scripts\Activate.ps1
```

The scripts create `.venv` and install the packages in `requirements.txt`.

### Configure the collection location

Edit `nationalgeo.json` and set `data_root` to the directory that contains the
`CNG_*` folders:

```json
{
  "zoom_scale": 1.0,
  "data_root": "/home/you/Images/NationalGeographic"
}
```

`zoom_scale` can be `1.0` or `1.2`. It is used by the viewer unless overridden on the
command line.

The viewer stores the last issue, page, display toggles, and folded panels in a separate per-user
file at `$XDG_CONFIG_HOME/nationalgeo/user.json` (normally `~/.config/nationalgeo/user.json`).
Bookmarks are stored per user in the SQLite database
`$XDG_CONFIG_HOME/nationalgeo/bookmarks.sqlite`, separate from the shared catalogue
(override with `--bookmarks-db`).

The default data root is `~/Images/NationalGeographic`. Individual commands can
override it with `--data-root` or `--source-root`, as described below.

## Recommended workflow

### 1. Build the catalogue

Using the configured `data_root`:

```bash
python ngcatalog.py
```

The default output is `nationalgeo_all.sqlite`. To choose another source or output:

```bash
python ngcatalog.py \
  --source-root /path/to/NationalGeographic \
  --output /path/to/nationalgeo_all.sqlite
```

`ngcatalog.py` scans every `CNG_*` folder containing `navdb/ngnvdd00`, reads issue and
page metadata, infers missing navigation records where possible, and writes issues,
pages, and articles to the SQLite catalogue. It also creates the category index
automatically when a `catdb` is found.

To convert legacy absolute image paths in an existing catalogue to portable paths
relative to `data_root`:

```bash
python ngcatalog.py --relativize /old/data/root --output nationalgeo_all.sqlite
```

### 2. Build or search categories separately

`ngcatalog.py` normally builds categories too, but `ngcategories.py` can manage them
explicitly.

Build from the first available `CNG_*/catdb`:

```bash
python ngcategories.py build
```

Choose a catalogue or category database explicitly:

```bash
python ngcategories.py \
  --catalog nationalgeo_all.sqlite \
  build --catdb /path/to/CNG_1888_1907/catdb
```

Search category names from the command line:

```bash
python ngcategories.py search volcano
python ngcategories.py search "south africa" --limit 50
```

The category search returns matching categories and articles whose titles correlate
with those categories.

### 3. Open the viewer

```bash
python ngviewer.py
```

Common overrides:

```bash
python ngviewer.py \
  --catalog nationalgeo_all.sqlite \
  --data-root /path/to/NationalGeographic \
  --ocr-db nationalgeo_ocr.sqlite \
  --zoom-scale 1.2
```

The viewer opens `nationalgeo_all.sqlite` and the default OCR database
`nationalgeo_ocr.sqlite`. OCR features remain disabled until an OCR database exists.

Inside the viewer:

- Use **Previous** and **Next**, or the left/right arrow keys, to change pages.
- Double-click or activate an issue in **Browse issues** to open it.
- Scroll or use Page Up/Page Down in the issue browser to move by more than one issue.
- Use **Zoom: Fit** or **Zoom: 100%/120%** to switch display modes.
- Use **Pages: Landscape** for sideways-printed pages.
- Use **Text: Original/Enhanced** to enhance the displayed ink and paper contrast.
- Search categories in the Categories panel, including **Include weak matches** for
  lower-confidence title matches.
- Search OCR text in the Text search panel and double-click a result to open its page.
- Use **★ Bookmark** to bookmark the page being viewed. The name and description are
  optional; a blank name defaults to the current article and page number.
- The right panel has foldable **Bookmarks**, **Text search**, and **Categories** sections
  (click a header to fold or unfold it; folded sections are remembered).
  **Supplementary images** always stays visible below them.
- The **Bookmarks** section lists your bookmarks with their issue, page, article, and
  description. Double-click one to open its page; right-click to edit its name and
  description, or to delete it.
  The selected bookmark's description is shown below the list: links in it
  (`https://...` or `www....`) can be clicked to open them in your browser, and the
  text can be selected and copied. The right-click menu also offers **Open** and
  **Copy** for each link.
- Use **¶ Page text** to replace the right panel with the OCR text of the page, reflowed
  into paragraphs and set black on white in a serif font. The page layout is recovered from
  the line positions: bands and columns are read in order, headings and captions are kept
  apart, and a sentence running from one column to the next is rejoined even when a caption
  sits between them. The ◀/▶ buttons switch between
  the left and right page of the spread; words from the current text search are highlighted.

### 4. Build the OCR index

OCR is optional. The index is stored separately in `nationalgeo_ocr.sqlite`, so it does
not change the page catalogue.

OCR the collection with four processes:

```bash
python ngocr.py build --workers 4
```

OCR a year range or stop after a set number of pages:

```bash
python ngocr.py build \
  --from-year 1930 --to-year 1939 \
  --workers 4 --limit 500
```

Override the catalogue or data location:

```bash
python ngocr.py build \
  --catalog nationalgeo_all.sqlite \
  --ocr-db nationalgeo_ocr.sqlite \
  --data-root /path/to/NationalGeographic
```

Building is resumable: pages already present in the OCR database are skipped. It is safe
to stop the process and run the same command again.

Search the index from the command line:

```bash
python ngocr.py search "glacier national park" --limit 20
python ngocr.py stats
python ngocr.py stats --from-year 1930 --to-year 1939
```

`stats` reports the pages already OCRed and how many eligible catalogue pages remain
(optionally limited to a range of years).

Lines are stored in reading order (bands, then columns, from the line positions). To
bring pages OCRed with an older version up to date, rewrite their line order and rebuild
the text index; back up `nationalgeo_ocr.sqlite` first, as the file is updated in place:

```bash
python ngocr.py reorder
```

It can be interrupted and run again.

See `python ngocr.py --help` for the complete command syntax.

## OCR quality test

`ocr_sample.py` OCRs a deterministic sample of pages per decade and writes text plus a
CSV quality summary:

```bash
python ocr_sample.py
```

Options:

```bash
python ocr_sample.py \
  --db nationalgeo_all.sqlite \
  --per-decade 3 \
  --seed 1 \
  --out ocr_report
```

This creates `ocr_report/<decade>_<image-id>.txt` and `ocr_report/summary.csv`. The
quality estimates use ONNX/RapidOCR confidence and an English word-frequency list;
they are not ground-truth accuracy measurements.

## Supporting modules

- `ngconfig.py` loads `nationalgeo.json`, resolves `data_root`, and converts stored
  relative image paths back to local filesystem paths.
- `ngcoverflow.py` implements the cover browser used by the viewer.
- `ngstyle.py` provides the dark Qt theme.
- `ngcatalog.py`, `ngcategories.py`, `ngocr.py`, `ocr_sample.py`, and `ngviewer.py`
  are the command-line/data-processing entry points.

## SQLite data files

The checked-in databases may be used as examples or saved working outputs:

- `nationalgeo_all.sqlite` - full generated catalogue.
- `nationalgeo.sqlite` - smaller or earlier catalogue.
- `nationalgeo_ocr.sqlite` - OCR text and full-text index.
- `db_backup/` - database backups.
- `ocr_report/` - OCR sample reports.

You can inspect a database with SQLite tools, such as:

```bash
sqlite3 nationalgeo_all.sqlite ".tables"
sqlite3 nationalgeo_all.sqlite "SELECT display_date, title FROM issues LIMIT 20;"
```

These files are generated working data and can be rebuilt or replaced with the scripts
when the source collection is available.

## Tests

Run the unit tests from the repository root:

```bash
python -m unittest
```

To run a specific test module:

```bash
python -m unittest test_ngcatalog.py
python -m unittest test_ngcategories.py
python -m unittest test_ngviewer.py
```

## Troubleshooting

- **`Catalogue not found`**: run `python ngcatalog.py` first, or pass `--catalog` with
  the correct database path.
- **No images or missing images**: verify `data_root` and confirm that each collection
  has an `images` directory.
- **Text search is disabled**: run `python ngocr.py build`; the viewer uses
  `nationalgeo_ocr.sqlite` by default.
- **Categories are missing**: run `python ngcategories.py build`, or rebuild the main
  catalogue with a valid `CNG_*/catdb`.
- **Qt cannot start on Linux**: install the system packages required by PyQt5 and run
  the viewer from a graphical desktop session.

## License

See [LICENSE](LICENSE). This project provides software for browsing a collection; it
does not license or redistribute the magazine scans themselves.
