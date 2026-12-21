# Midgar

A quiet, private place to write and read your own books — now a native
Linux desktop app built with GTK 4 and libadwaita, designed for Arch Linux
and tuned for tiling Wayland compositors such as **Hyprland**.

Organise long-form writing into books and chapters, write in Markdown with
inline pictures, and read it back in a clean, book-like view. Everything
stays on your device. There are no accounts, no sync and no network
connections — ever.

---

## Features

- **Library** — a cover grid of your books. Drag covers to reorder them (or
  use *Move Earlier / Later* from the card menu). Books without a cover get a
  typographic one automatically.
- **Books & chapters** — any number of chapters per book. Chapters can be
  marked as **information chapters** (notes, glossaries, worldbuilding); they
  are labelled `INFO`, left out of the chapter numbering and counted
  separately. Drag chapters in the sidebar to reorder them.
- **Reader** — a typeset reading view with chapter eyebrows, previous / next
  navigation, adjustable text size and a serif or sans typeface. It follows
  your light / dark preference.
  Midgar remembers where you stopped: each book reopens at the chapter you
  last read, scrolled to where you left it.
- **Editor** — Markdown with syntax highlighting, a formatting toolbar,
  live **Write / Preview** switcher, word and character counts, and an
  unsaved-changes guard (you can't lose work by closing the editor or the
  window).
- **Crash recovery** — while you write, unsaved text and pictures are copied
  to a recovery draft every few seconds. If Midgar or your computer goes down,
  the library offers the draft back at the next start: **Open** it as unsaved
  changes, or **Discard** it. The saved chapter is never changed until you
  save. New chapters are saved as soon as you write their title.
- **Version history** — every chapter keeps its earlier versions. When you
  save, the text you replaced is kept (at most one version every ten minutes,
  plus one before any big change). Open *Version History…* from the editor's ⋮
  menu to see **what changed**, like a diff on GitHub: removed lines in red,
  added lines in green, with the changed words highlighted, compared with
  the text now or with the version before. Switch to *Preview* to read an
  earlier version as a page, and **Restore** it; the restored text is an
  ordinary edit until you save, so you can still undo it. Recent versions are
  all kept; older ones are thinned to one per day, then one per week.
  *Clear History…* deletes a chapter's earlier versions for good.
- **Canvases** — open boards for planning a book: click **Canvases** in the
  library's header bar (or press `Ctrl+Shift+C`) to switch between your books
  and your canvases. Put notes, chapters and pictures anywhere on an endless,
  zoomable board, colour them, and connect them with arrows you can label.
  Chapter cards always show the chapter as it is now (title, word count, the
  opening lines); double-click one to read it. *Lay Out Book* adds every
  chapter of a book as a chain to plan or rework its structure. Drag a card's
  ⊕ onto empty board to start a new, already connected note. Deleting can be
  undone. Canvases are kept in your library and its backups, and can also be
  backed up on their own (see [Backups](#backups)); they aren't part of
  Markdown exports.
- **Writing goal** — set a daily word target in the main menu (*Writing
  Goal…*). The editor's status bar shows today's progress as you type, and the
  goal dialog shows your streak and the last two weeks. Words you add count;
  cutting and rewriting never take words away, and imports don't count.
- **Pictures** — paste, drag-and-drop or insert images. Large photos are
  downscaled automatically; pictures are stored inside the library and
  referenced from the text as `img:<id>`.
- **PDFs** — add PDFs to a book and read them in a built-in viewer, exactly
  as they were made. See [PDFs](#pdfs) below.
- **Library-wide search** — `Ctrl+F` searches book titles, descriptions,
  chapter titles and chapter text, with result snippets.
- **Import Markdown** — bulk-import `.md` / `.markdown` / `.mdown` / `.txt`
  files as chapters. Select the referenced pictures at the same time and they
  are matched up by file name.
- **Export & backup** — see [Your data](#your-data).

## Install (Arch Linux)

```bash
git clone https://github.com/StudioCrimson-dev/Midgar.git
cd Midgar/packaging/arch
makepkg -si
```

This builds a regular pacman package (`midgar`) from your checkout, runs the
test-suite and installs the `midgar` command, desktop entry, icon and
AppStream metadata. To remove it, see [Uninstalling](#uninstalling).

Runtime dependencies (installed automatically): `python`, `python-gobject`,
`gtk4`, `libadwaita`, `webkitgtk-6.0`, `gtksourceview5`, `gdk-pixbuf2`,
`poppler-glib` and `python-cairo` (for PDFs).

Recommended optional packages:

| Package                  | Why                                                             |
|--------------------------|-----------------------------------------------------------------|
| `xdg-desktop-portal-gtk` | Native file pickers and light/dark following on Hyprland        |
| `webp-pixbuf-loader`     | Lets you add `.webp` pictures                                   |
| `noto-fonts`             | A good serif face for the reader (any installed serif works)    |

### Troubleshooting

- **`No module named build` / `No module named gi`** — an older copy of the
  PKGBUILD, or running from source, picked up a Python from a version manager
  (mise, pyenv, asdf, conda — Omarchy sets up mise by default) instead of
  Arch's. The current PKGBUILD always uses `/usr/bin/python`; `git pull` and
  run `makepkg -si` again. To run from source, use `/usr/bin/python -m midgar`.
- **`git pull` says "cannot pull with rebase: You have unstaged changes"** —
  an older PKGBUILD rewrote its own version line on every build. The current
  one doesn't, but a clone built with the old one still has that change. It
  is safe to throw away (it is only the version number); do it once:

  ```bash
  git checkout -- packaging/arch/PKGBUILD
  git pull
  ```

### Running from source

No build step is needed during development:

```bash
/usr/bin/python -m midgar
```

Run the tests with `/usr/bin/python -m pytest`.

To test with a throw-away library instead of your real one:

```bash
MIDGAR_DATA_DIR=/tmp/midgar-test /usr/bin/python -m midgar
```

### Keeping a development checkout separate

If you keep one clone for development and another for the copy you actually
use, mark the development clone so it can never build or install a package
over your installed app:

```bash
cd ~/Midgar-Development               # your development clone
touch .no-package
echo .no-package >> .git/info/exclude # keep the marker out of git
```

`makepkg` then stops with an error in that clone; run it from source instead.

## Updating

Midgar never checks for updates by itself (it makes no network connections),
so updating is a quick manual step. Your library is never touched by an
update — it lives in `~/.local/share/midgar`, separate from the app.

1. Go to the folder you cloned Midgar into (`Midgar`, or `The-Library` if you
   cloned it before the repository was renamed — both work) and fetch the
   latest version:

   ```bash
   cd ~/Midgar          # or wherever you cloned it
   git pull
   ```

2. Rebuild and reinstall the package; pacman replaces the old version:

   ```bash
   cd packaging/arch
   makepkg -si --cleanbuild
   ```

   The package version includes the git commit (for example
   `3.0.0.r25.g1a2b3c4`), so every update builds a newer package. If pacman
   ever says Midgar is "up to date" when it isn't, an old package file was
   reused: run `makepkg -sif` to force a rebuild.

3. Restart Midgar if it was open.

To check which version you have, open **About Midgar** in the main menu.

**Get notified about new versions:** on the repository page click
**Watch → Custom → Releases**. GitHub will then email you when a new release
is published.

**Optional — before a big update**, make a backup with *Back Up Library…*
(`Ctrl+Shift+B`). Midgar also keeps a daily snapshot automatically.

If you cloned before the rename, you can point your copy at the new address
(the old one keeps redirecting, so this is only tidying up):

```bash
git remote set-url origin https://github.com/StudioCrimson-dev/Midgar.git
```

## Uninstalling

Remove the app (the `midgar` command, desktop entry, icon and metadata):

```bash
sudo pacman -R midgar
```

Your library is **not** removed — it stays in `~/.local/share/midgar`, so
reinstalling later brings everything back. To delete your books for good,
first make a backup if you might want them again (*Back Up Library…*), then:

```bash
rm -rf ~/.local/share/midgar          # or your $MIDGAR_DATA_DIR
```

Optionally delete the folder you cloned Midgar into (e.g. `rm -rf ~/Midgar`).

## PDFs

Midgar keeps PDFs **exactly as they are** — the file is stored byte-for-byte
inside your library and displayed as-is, never converted to text or images.
*Save a Copy…* gives you back the identical file.

**Adding PDFs**

- **As chapters:** in a book, open the ⋮ menu → **Import PDFs…**
  (`Ctrl+Shift+I`). Each PDF becomes its own chapter, titled from the PDF's
  metadata (or its file name), and is marked `PDF` in the chapter list.
  Rename, move or delete it like any chapter.
- **Inside a chapter:** in the editor, use *Insert pictures or PDFs*
  (`Ctrl+Shift+I`), or drop / paste a PDF file into the text. The reader shows
  it as a card with the first page; click it to open the full viewer.
- **With Markdown imports:** select PDFs together with your `.md` files; links
  such as `![Report](files/report.pdf)` are matched by file name.

**The viewer** (modelled on Obsidian's PDF viewer)

- Continuous scrolling, with a sidebar of **page thumbnails** and the PDF's
  **outline** (table of contents). The sidebar hides itself in narrow windows.
- Page number box, previous / next page, and zoom: **Fit Width**, **Fit
  Page** or 50–400 % (`Ctrl+=` / `Ctrl+-` / `Ctrl+0`, `Ctrl`+scroll, or pinch
  on a touchpad).
- **Find in PDF** (`Ctrl+F`): every match is highlighted; `Enter` /
  `Shift+Enter` step through them.
- **Select text and copy** (`Ctrl+C`) by dragging across it.
- **Links**: links inside the PDF jump to their page; web links open in your
  browser only when you click them.
- **Password-protected PDFs** ask for the password each time you open them; it
  is never saved.
- Midgar remembers the page and zoom you left each PDF at.
- ⋮ menu: *Save a Copy…*, *Open in Another App*, *Document Properties*.

PDFs are rendered with Poppler (the engine behind GNOME's document viewers).
It never runs scripts embedded in a PDF and never connects to the network.

**Other Midgar apps:** libraries containing PDFs open fine in the Windows and
macOS apps and the PDFs are kept safe there, but those apps don't display PDFs
yet (an embedded PDF shows as a missing picture).

## Hyprland notes

Midgar is a native Wayland client (no XWayland) and draws its own header bar,
so it doesn't depend on compositor decorations.

- **Window class / app id:** `io.github.studiocrimson_dev.Midgar` — use it in
  window rules, e.g. (Hyprland's `windowrulev2` syntax; adjust to your
  version):

  ```ini
  windowrulev2 = workspace 3, class:^(io\.github\.studiocrimson_dev\.Midgar)$
  ```

- **Tiling-friendly layout:** the book view collapses its chapter sidebar into
  an overlay below ~760 px wide, so it stays usable in narrow tiles; the
  library grid reflows to any width.
- **Dark mode:** libadwaita reads the system colour scheme through the
  desktop portal. On Hyprland install `xdg-desktop-portal-gtk` and set:

  ```bash
  gsettings set org.gnome.desktop.interface color-scheme prefer-dark
  ```

- **Hide the window buttons** if you never use them (tiling users often
  don't): add `gtk-decoration-layout=:` under `[Settings]` in
  `~/.config/gtk-4.0/settings.ini`.
- **Keyboard first:** everything is reachable from the keyboard — see below or
  press `Ctrl+?` in the app.

## Keyboard shortcuts

| Shortcut                   | Action                              |
|----------------------------|-------------------------------------|
| `Ctrl+N`                   | New book                            |
| `Ctrl+F`                   | Search the library                  |
| `Ctrl+Shift+B`             | Back up library                     |
| `Ctrl+?`                   | Show all shortcuts                  |
| `Ctrl+Q`                   | Quit                                |
| `Alt+←` / `Alt+→`          | Previous / next chapter             |
| `Ctrl+E`                   | Edit chapter                        |
| `Ctrl+Shift+N`             | New chapter                         |
| `Ctrl+I` (reading)         | Import Markdown into this book      |
| `Ctrl+Shift+I` (reading)   | Import PDFs into this book          |
| `Alt+↑` / `Alt+↓`          | Move chapter up / down              |
| `Ctrl+=` / `Ctrl+-` / `Ctrl+0` | Reader text size                |
| `F9`                       | Toggle chapter sidebar              |
| `Ctrl+S`                   | Save chapter                        |
| `Ctrl+P`                   | Toggle Write / Preview              |
| `Ctrl+B` / `Ctrl+I` (editor) | Bold / italic                     |
| `Ctrl+K`                   | Insert link                         |
| `Ctrl+Shift+I` (editor)    | Insert pictures or PDFs             |
| `Esc` / `Ctrl+W`           | Close the editor                    |
| `Ctrl+F` (PDF)             | Find in the PDF                     |
| `Enter` / `Shift+Enter`    | Next / previous match               |
| `Ctrl+C` (PDF)             | Copy selected text                  |
| `Ctrl+=` / `Ctrl+-` (PDF)  | Zoom in / out                       |
| `Ctrl+0` (PDF)             | Fit width                           |
| `Home` / `End` (PDF)       | First / last page                   |

## Your data

### Where it lives

Everything — books, chapters and pictures — is stored in one SQLite database:

```
~/.local/share/midgar/library.db        ($XDG_DATA_HOME/midgar)
~/.local/share/midgar/snapshots/        automatic daily snapshots (last 7)
~/.local/share/midgar/safety/           copies made before a restore
```

Set `MIDGAR_DATA_DIR` to use a different folder (handy for a second, separate
library or for testing).

### Why SQLite

- **Crash-safe.** Every change is a transaction written with write-ahead
  logging and full sync, so a crash or power cut can't leave a half-saved
  chapter or a corrupted library.
- **Private.** The data folder is created `0700` and the database `0600` —
  readable only by your user.
- **One file to protect.** Easy to back up, easy to move.

### Backups

- **Automatic snapshots:** once a day, on start-up, Midgar keeps a consistent
  copy of the library in `snapshots/` (the last seven days).
- **Back Up Library…** (main menu, `Ctrl+Shift+B`) writes a single
  self-contained `.midgar` file. Copy it wherever you like — a USB drive, your
  own NAS or your own cloud storage. Midgar itself never uploads anything.
- **Restore from Backup…** checks that the file is an intact Midgar library,
  saves a safety copy of your current library, then replaces it.
- **Canvases on their own:** on the Canvases page, **Back Up** (`Ctrl+Shift+B`
  there) writes all your canvases to a `.midgar-canvases` file; *Back Up This
  Canvas…* (in a canvas's ⋮ menu, or on the canvas itself) saves just one.
  The file holds every card, connection and picture. **Restore** brings the
  canvases in a file back: ones you still have are replaced by the backed-up
  version, the others are added, and canvases that aren't in the file are
  left alone. A safety copy of your current canvases goes to `safety/` first.
  Chapter cards find their chapters again by book and chapter title if the
  chapters were re-imported since. (The library backup above includes
  canvases too.)

> Tip: don't copy `library.db` by hand while Midgar is running — use *Back Up
> Library…*, which always produces a consistent file.

### Export / import as Markdown

- **Export as Markdown…** (per book, or *Export Library as Markdown…* from the
  main menu) writes a zip containing one folder per book: numbered chapter
  `.md` files with front matter (`title:`, `info: true`), an `images/`
  folder, the cover, and a `book.json` with the book's details.
- **Import Books from Export…** turns such a zip back into books (always as
  new books — nothing existing is overwritten).
- The chapter files are plain Markdown, so they also open in any other editor.

## Privacy & security

- No network code, no telemetry, no update checks.
- The reader is a WebKitGTK view with JavaScript, plugins, media and storage
  disabled, an ephemeral session (no cookies or cache on disk) and a strict
  Content-Security-Policy that blocks every network fetch. Pictures are
  inlined from the local database.
- **Remote images are never loaded.** `![](https://…)` shows a "remote image
  not loaded" note instead, so reading a chapter can't contact a server.
- Links open in your web browser only when you click them.
- PDFs are displayed by Poppler, which never runs scripts embedded in a PDF and
  never fetches anything.
- Markdown never renders raw HTML — it is escaped and shown as text, so
  imported files can't inject anything.

## Markdown reference

```markdown
# Heading 1
## Heading 2

**bold**, *italic*, ***bold italic***, ~~strikethrough~~

> A blockquote,
> which can span multiple lines.

- A bullet list
  - nested

1. A numbered list
2. Keeps its order

`inline code`

​```
a fenced code block
​```

| Column A | Column B |
|----------|:--------:|
| left     | centered |

[A link](https://example.com)
![A picture](img:abc123)

---
```

## Project structure

```
midgar/
├── application.py   # Adw.Application: startup, CSS, accelerators
├── window.py        # Main window, navigation, import/export/backup actions
├── library_page.py  # Cover grid, search, drag-to-reorder
├── book_page.py     # Chapter sidebar + reader
├── editor_page.py   # Markdown editor (GtkSourceView) + preview
├── book_dialog.py   # New / edit book dialog
├── reader.py        # Hardened WebKit reading view
├── pdf_view.py      # PDF viewer (Poppler): pages, thumbnails, outline, search, selection
├── attachments.py   # PDF detection and how PDFs are referenced from chapters (no GTK)
├── markdown.py      # Dependency-free, escaping Markdown renderer
├── store.py         # SQLite data layer (no GTK — unit-tested)
├── transfer.py      # Markdown import, zip export/import (no GTK)
├── images.py        # Picture validation, downscaling, textures
├── ui.py            # Dialog / file-picker helpers
├── paths.py         # XDG data locations
└── style.css        # App stylesheet
data/                # .desktop file, AppStream metadata, icons
packaging/arch/      # PKGBUILD
tests/               # pytest suite: storage, Markdown, import/export, PDFs
```

## Coming from the web version

The previous browser version kept everything in the browser's IndexedDB,
which the desktop app can't read. To bring writing across, copy each
chapter's text into a `.md` file and use **Import Markdown…** in the book
(select the pictures at the same time).

## License

Midgar is free software, licensed under the **GNU General Public License,
version 3 or (at your option) any later version** (GPL-3.0-or-later).

```
Copyright (C) 2026 Studio Crimson

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See the GNU General Public License for more details.

You should have received a copy of the GNU General Public License along with
this program (see `LICENSE`). If not, see <https://www.gnu.org/licenses/>.

The name "Midgar" and the Midgar icon identify the official apps. If you
distribute a modified version, please give it a different name and icon so
people can tell it apart from the original.
```
