# Greek localization for Middle-earth: Shadow of Mordor (GOTY, Steam)

**Status: ready to install. In-game confirmation is still pending** — the mod and installer were
built and tested on synthetic game fixtures (no Shadow of Mordor install was available on the build
machine). Your run on the real CachyOS Steam copy is the first in-game test.

Fan-made Greek (el-GR) **text** localization for *Middle-earth: Shadow of Mordor — Game of the Year
Edition* (Steam app 241930). Choose one of two styles at install time:

- **Full Greek** — UI, menus, HUD, tutorials, items, skills, Nemesis text, dialogue and subtitles
  all become Greek.
- **Subtitles & dialogue only** — all spoken dialogue, cutscene subtitles, ambient orc chatter and
  sound captions become Greek; menus, HUD, buttons, tutorials, item/skill descriptions, objectives,
  intel, names and other UI/system text stay English.

**English voice audio stays in both styles.** Not affiliated with or endorsed by Monolith
Productions, Warner Bros., Middle-earth Enterprises or Valve.

No game files are included in this package: it ships our installer, our Greek translation data and
the rebuilt mod payloads only (see `CREDITS.md`, `LICENSE`, `payload/SHA256SUMS`).

## What is in the package

| File | What it is |
|---|---|
| `install.sh` | One-command installer / checker / uninstaller (calls `tools/install.py`) |
| `tools/install.py` | Installer logic (Python 3 stdlib only) |
| `tools/ltar05.py`, `tools/parse_embb.py` | Archive / bundle readers used by the optional archive mode |
| `payload/globalresources_en.embb` | Full Greek string database bundle (27,863 / 27,863 strings translated; 32,354 non-empty) |
| `payload/globalresources_en.subtitles.embb` | Subtitles & dialogue mixed bundle (dialogue/subtitles in Greek, all other strings in English) |
| `payload/font_latin.embb` | Greek-capable font bundle (all 69 Greek letters + 3 quoted Hebrew letters added to all 3 fonts) |
| `payload/*.bndlxml05` | Bundle manifests (used only by the optional archive mode) |
| `payload/SHA256SUMS` | SHA-256 of all six payloads (verified before every install) |
| `README.md`, `LICENSE`, `CREDITS.md`, `BUILD-INFO.json` | Docs, credits, build record |

## Requirements

- CachyOS / Arch (or any Linux) with Steam and the GOTY edition installed.
- `bash` and `python3` (standard library only; no pip packages, **no root**).
- Steam game language set to **English** (game Properties → Language → English). The mod replaces
  the English string table, so another language selected in Steam bypasses it.
- About 15 MB free disk space.

## Install (English)

Close the game first. Open a terminal in the extracted `shadow-of-mordor-greek/` folder:

```bash
./install.sh --dry-run     # 1. preview: shows game folder, chosen style, files to copy and config change
./install.sh               # 2. install: asks you to choose 1) Full Greek or 2) Subtitles & dialogue only
./install.sh --check       # 3. verify: style, payload hashes, config line, CRLF, backup
```

When run in a terminal without `--style`, the installer shows a two-option menu:

```
Choose a Greek language style:
  1) Full Greek — UI, menus, HUD, items, tutorials, dialogue and subtitles all in Greek
  2) Subtitles & dialogue only — spoken dialogue and subtitles in Greek; UI, menus, items and tutorials stay English
Select 1 or 2 [1]:
```

For scripts / non-interactive use, or to skip the prompt, pass `--style`:

```bash
./install.sh --style full         # everything in Greek
./install.sh --style subtitles    # subtitles & dialogue only; UI stays English
```

You can switch styles at any time by running `./install.sh --style full` or
`./install.sh --style subtitles` again (no uninstall needed). `--check` automatically reports the
installed style; add `--style ...` to `--check` to require a specific one.

If auto-detection fails, pass the game folder explicitly — the folder that contains
`x64/default.archcfg` and the `*.arch05` files (Steam: Library → right-click the game → Manage →
Browse local files):

```bash
./install.sh --game-dir "$HOME/.local/share/Steam/steamapps/common/ShadowOfMordor"
```

Then start the game **from Steam** (language: English). The installer also looks at
`~/.steam/steam`, `~/.local/share/Steam`, Flatpak Steam paths, `steamapps/libraryfolders.vdf`,
`appmanifest_241930.acf`, and the env vars `SOM_GAME_DIR` / `SHADOW_OF_MORDOR_DIR`.

### What the install changes (overlay mode, default)

1. Creates `<game>/el_overlay/` with only two files:
   - `el_overlay/globalbundles/globalresources_en.embb` — full Greek bundle, or the mixed
     subtitles & dialogue bundle if you chose `--style subtitles`
   - `el_overlay/interface/bundles/gfx/font_latin.embb` — Greek-capable font (needed by both styles)
2. Appends the line `..\el_overlay` at the **end** of `<game>/x64/default.archcfg`
   (later lines win; the new line uses CRLF and the original bytes are kept unchanged).
3. Before touching anything, backs up the original `x64/default.archcfg` and writes a manifest with
   SHA-256 hashes to `<game>/_greek_mod_backup/`.

Stock `*.arch05` archives are **not modified**. Re-running `./install.sh` is safe (idempotent): it
never overwrites the original backup with modded files.

### Uninstall / restore

```bash
./install.sh --restore
```

This puts the original `x64/default.archcfg` bytes back (SHA-256 verified byte-identical), removes
the two overlay files and their now-empty folders, verifies the hash, and deletes
`_greek_mod_backup/`. If other mods edited `default.archcfg` after install, restore removes only
our line, keeps your other edits, tells you so and keeps the backup folder.

### Steam verify-integrity, updates and backups

- **Steam → right-click game → Properties → Installed Files → Verify integrity of game files**
  also restores the stock files (it rewrites `default.archcfg`, dropping our line). After a Steam
  verify or game update, run `./install.sh --restore` (if the backup is still there) and then
  `./install.sh` again.
- To remove the mod manually: delete `<game>/el_overlay/` and remove the `..\el_overlay` line from
  `<game>/x64/default.archcfg` (keep the file CRLF).
- Keep `_greek_mod_backup/` until you are happy with the mod; it is the only record of the original
  config. `--restore` refuses to run if the backup is damaged.

### Optional fallback: archive mode

If the overlay is not picked up by your game build, you can patch the bundles inside the archives
instead:

```bash
./install.sh --mode archive --dry-run
./install.sh --mode archive
./install.sh --mode archive --check
./install.sh --restore
```

Archive mode scans `*.arch05` and loose `game/` files for `globalresources_en.embb` /
`font_latin.embb` (and their `.bndlxml05` manifests), backs up every touched file, and replaces
only those entries (other archive entries are copied byte-for-byte). It is slower and rewrites the
touched archives (e.g. `hotchunk_Patch.arch05`, `ui_assets.arch05`), so it is **not** the default.
Overlay mode never needs it. Both modes are reversible with `--restore`.

## In-game confirmation needed — what to report back

We could not launch the game on the build machine, so boot, text rendering and font glyphs still
need **your** confirmation. After installing:

1. Launch from Steam with language = English.
2. Check the main menu, options, HUD, a mission briefing and subtitles.
3. Report back:
   - **Screenshots** (main menu, HUD, a subtitle line, an item/skill screen).
   - **Missing boxes / glyphs**: `□`, empty squares, cut-off letters, wrong characters — say where.
   - **Any error**: game crash, black screen, endless load, assertion log
     (`<game>/x64/firebird_assert00.log` if present).
   - Output of `./install.sh --check` and which install mode you used (`overlay` or `archive`).
   - Any text that is still English (e.g. DLC content) or mistranslated.
4. To go back to stock English at any time: `./install.sh --restore`.

## Known limitations

- **Not yet seen in-game.** Format research is verified against public references and local
  fixtures, but boot/rendering on the real GOTY build is unconfirmed until you report back.
- Overlay method is based on public GOTY fan-patch guides (Japanese / Thai localizations); GOTY's
  `x64/default.archcfg` must exist and preserve CRLF line endings.
- **Strings**: the translation covers the 27,863-string table from the 2017 GOTY-era data. Any
  newer/DLC-only strings outside that table stay in English. Empty source strings stay empty.
- **Subtitles & dialogue style is a reviewed selection, not an official engine category.** Every
  string was classified as spoken dialogue/subtitle vs UI/system text: **20,744** dialogue/subtitle
  strings (including orc chatter, cutscene subtitles, voice captions and Elvish/Black Speech lines)
  vs **7,119** UI/system/other text ids in this release. In the mixed bundle, **24,102** key entries
  contain Greek and **8,252** non-empty key entries stay English; exact payload counts are in
  `BUILD-INFO.json` (`subtitles`). Borderline strings (short shouts vs objective text, poetic narration vs lore text,
  Nemesis intel lines) may be placed differently than you would; please report any string that is
  in the wrong language with a screenshot. Game-generated sentences built by the game engine
  (e.g. dynamically concatenated objective/notification lines) cannot always be separated and
  stay English.
- **Subtitles style still installs the font bundle** (the same font covers both English and Greek),
  so Latin text renders with the same font as in Full Greek mode.
- **Font**: all 69 Greek letters (24 uppercase, 25 lowercase incl. final sigma `ς`, 20
  accented/dialytika) were added to all three fonts in `font_latin.embb` (Ubuntu Mono,
  FrizQuadrataTT, MS PGothic). The 48 basic Greek glyphs that FrizQuadrataTT already had were
  replaced with DejaVuSerif shapes so basic and accented Greek match; Greek pairs have no kerning.
  One source string (id 7127) keeps a 3-letter Hebrew quote (U+05D3, U+05D9, U+05DD); those 3
  glyphs were missing from all three stock fonts and were added from DejaVuSans, so all 192 code
  points used by the 27,863 strings now have a glyph in every font (58/58 font checks pass). The
  font bundle comes from a public Korean fan patch (see `CREDITS.md`), so it also carries that CJK
  glyph set.
- **Audio**: English voice stays; subtitles/text are Greek.
- Tested on synthetic fixtures, not on a retail install; if your layout differs the installer stops
  before changing anything and prints diagnostics.

## Troubleshooting

| Message | Fix |
|---|---|
| `Could not find a Shadow of Mordor ... install` | Pass `--game-dir PATH` (folder with `x64/default.archcfg`). |
| `default.archcfg not found` | Wrong folder, or older loose layout: try `--mode archive`. |
| `payload checksum mismatch` | Re-extract the `.tar.gz`; the payload files are corrupted. |
| `... was not created by this installer` | Move the foreign `el_overlay/` folder aside, then re-run. |
| `existing backup is damaged` | Restore `_greek_mod_backup/` from your own backup or Steam verify; installer refuses to guess. |
| Game still English | Steam language must be English; run `./install.sh --check`; report `default.archcfg` tail and log. |

## Ελληνικά — οδηγίες εγκατάστασης

**Κατάσταση: έτοιμο για εγκατάσταση. Επιβεβαίωση μέσα στο παιχνίδι εκκρεμεί** — δοκιμάστηκε σε
προσομοιωμένα αρχεία παιχνιδιού, όχι ακόμη σε πραγματική εγκατάσταση Steam.

Ανεπίσημη ελληνική μετάφραση **κειμένων** για το *Middle-earth: Shadow of Mordor — GOTY* (Steam
app 241930). Μενού, HUD, οδηγίες, αντικείμενα, ικανότητες, κείμενα Nemesis και υπότιτλοι γίνονται
ελληνικά. **Η αγγλική φωνή παραμένει.** Δεν περιλαμβάνονται αρχεία του παιχνιδιού.

Απαιτήσεις: CachyOS/Arch (ή οποιοδήποτε Linux) με Steam, `bash` και `python3` (μόνο stdlib, **χωρίς
root**), περίπου 10 MB ελεύθερο χώρο, και **γλώσσα παιχνιδιού στο Steam: English** (Ιδιότητες →
Γλώσσα → English).

```bash
./install.sh --dry-run     # 1. προεπισκόπηση — δεν αλλάζει τίποτα
./install.sh               # 2. εγκατάσταση: ρωτά 1) Πλήρη ελληνικά ή 2) Μόνο υπότιτλοι & διάλογοι
./install.sh --check       # 3. έλεγχος: στυλ, hashes, γραμμή ρυθμίσεων, CRLF, αντίγραφο ασφαλείας

# Χωρίς ερώτηση (ή για αλλαγή στυλ αργότερα):
./install.sh --style full         # όλα στα ελληνικά
./install.sh --style subtitles    # μόνο υπότιτλοι & διάλογοι στα ελληνικά, UI στα αγγλικά
```

Το **Subtitles & dialogue only** (`--style subtitles`) μεταφράζει στα ελληνικά τους διαλόγους, τους
υπότιτλους, τα σχόλια Orc και τις λεζάντες ήχου· μενού, HUD, κουμπιά, οδηγίες, περιγραφές
αντικειμένων/ικανοτήτων, στόχοι, intel και ονόματα μένουν αγγλικά. Η επιλογή έγινε με έλεγχο κάθε
κειμένου (δεν είναι επίσημη κατηγορία της μηχανής)· αναφέρετε τυχόν κείμενο που θα θέλατε αλλιώς.

Η εγκατάσταση (προεπιλογή, overlay): δημιουργεί τον φάκελο `<game>/el_overlay/` με δύο αρχεία
(`globalbundles/globalresources_en.embb` και `interface/bundles/gfx/font_latin.embb`) και προσθέτει
τη γραμμή `..\el_overlay` στο τέλος του `<game>/x64/default.archcfg` (διατηρώντας CRLF). Πριν
αγγίξει οτιδήποτε, κρατά αντίγραφο του αρχικού `default.archcfg` και manifest SHA-256 στον φάκελο
`<game>/_greek_mod_backup/`. Τα αρχεία `*.arch05` **δεν** τροποποιούνται. Ξεκινήστε το παιχνίδι
από το Steam με γλώσσα English.

Αφαίρεση / επαναφορά:

```bash
./install.sh --restore
```

Επαναφέρει το αρχικό `default.archcfg` byte-προς-byte (με έλεγχο SHA-256), διαγράφει τα δύο αρχεία
του overlay και τον φάκελο `_greek_mod_backup/`. Αν άλλα mods πρόσθεσαν γραμμές στο `default.archcfg`
μετά την εγκατάσταση, αφαιρείται μόνο η δική μας γραμμή και ο φάκελος backup διατηρείται.

Το **Steam → Verify integrity of game files** (ή κάποιο update) επαναφέρει τα αρχικά αρχεία και
σβήνει τη γραμμή μας. Μετά από verify/update: `./install.sh --restore` και ξανά `./install.sh`.
Εναλλακτικά (αν το overlay δεν φορτώνει): `./install.sh --mode archive` τροποποιεί τα `*.arch05`
(με backup και `--restore`).

**Τι να αναφέρετε:** στιγμιότυπα οθόνης (μενού, HUD, υπότιτλοι), χαρακτήρες που λείπουν (κενά
τετράγωνα `□`, κομμένα γράμματα), τυχόν σφάλμα ή crash + το `x64/firebird_assert00.log`, την έξοδο
του `./install.sh --check`, και κείμενα που έμειναν αγγλικά (π.χ. DLC). Περιορισμοί: η μετάφραση
καλύπτει 27,863 συμβολοσειρές (DLC εκτός πίνακα μένουν αγγλικά)· στο FrizQuadrataTT τα βασικά
ελληνικά γράμματα αντικαταστάθηκαν με σχήματα DejaVuSerif· χωρίς kerning στα ελληνικά· δεν έχει
επιβεβαιωθεί ακόμη μέσα στο παιχνίδι.

## License & credits

Installer and tools: MIT (`LICENSE`). Translation and font bundle: fan-made; font glyph donors are
the DejaVu fonts (Bitstream Vera license) and the font bundle derives from a public Korean fan
patch (`CREDITS.md`). No game files, no FFDec binaries, no Korean patch executables are included.
