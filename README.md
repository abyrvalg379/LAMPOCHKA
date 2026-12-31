# LAMPOCHKA

![LAMPOCHKA](screen/LAMPOCHKA_cover.png)

*Документация на русском: [README.ru.md](README.ru.md)*

[![Smoke](https://github.com/abyrvalg379/LAMPOCHKA/actions/workflows/smoke.yml/badge.svg)](https://github.com/abyrvalg379/LAMPOCHKA/actions/workflows/smoke.yml)

Blender addon for managing all lights in the scene from a single panel — plus HDRI / IES / Gobo browsers, lighting setup presets, a sun helper and interactive placement.

**Blender 4.2 LTS · 4.5 LTS · 5.2 (CI-tested) · Author: Maksim Kovalev**

---

### Changes in 3.5.4

Light transforms skip repeated scene scans and directory checks. HDRI, IES, Gobo and Presets load in steps. Use Refresh after replacing .blend files with identical size and timestamp. Clear Lights also releases unused dependencies imported by this version.

### Changes in 3.5.3

- Up and Down reorder scene rows without renaming lights. Cycling skips unavailable View Layer objects.
- Solo reveals the target temporarily and restores visibility when it is deleted. Clear Batch keeps the tuned power. Joining a batch makes shared Light data single-user.
- North Offset follows Blender angle units. Existing values and keys are preserved. Check older scenes with manual compensation for the previous offset error. Time uses decimal hours. Sky Sync uses the owning scene and copies a shared World when needed.
- Placement respects parent transforms. G accepts the position and the next G restarts placement. Preset rotation preserves the first root pivot.
- Unavailable folders no longer replace the last valid directory. Update checks respect Blender online access.

Instead of searching for lights in the Outliner or switching between objects, you get a dedicated panel with instant access to every light's settings — color, power, shadow, type-specific parameters, and transforms.

## Features

### Light List
- All scene lights displayed with type icons (Point / Sun / Spot / Area)
- Fixed-height scrollable list (8 rows) — the panel size stays stable no matter how the light count changes
- Filter by name
- Click to select in viewport
- Gear icon (⚙) opens inline settings
- **Solo Light** — the SOLO button on each row isolates the light: every other light is hidden (viewport + render) until toggled off or moved to another light
- **Cycle Select** — ◀ ▶ in the header walk through the scene lights without scrolling the list
- **Batch mode** — the checkbox in the header switches to group editing: click names to collect a group, then scale all their powers with one slider, Show/Hide them together, or release the group

### Visibility Controls
- 👁 — toggle viewport visibility per light
- 📷 — toggle render visibility per light
- 🗑 — delete the light right from the row (Ctrl+Z friendly)
- Global toggle all visibility / render from header

### Inline Settings (via ⚙)
- Light type, color, power
- **Kelvin temperature (v2.3)** — toggle drives light color from blackbody temperature (1500–12000 K slider); the original color is remembered and restored on toggle off. Node lights (e.g. with an IES profile) are driven through a Blackbody node instead. Works in Cycles and EEVEE
- **Place Offset (v3.5.1)** — distance from the surface kept by the Alt snap in placement mode (stored on the light, so presets carry it)
- Shadow toggle + shadow size
- **Point** — radius
- **Sun** — angle
- **Spot** — size, blend, show cone
- **Area** — shape, size X/Y
- **Cycles** — use nodes, emission strength
- Contact shadow (distance, bias, thickness)
- Volume factor
- Transform (collapsed by default): location, rotation, scale

### Light Management
- Add light (Point / Sun / Spot / Area) from header menu
- **Add Light on Surface** — the FACESEL menu next to Add: the light is created under the cursor and slides across scene surfaces, aimed along the surface normals (LMB/Enter places it, RMB/Esc cancels)
- Duplicate / Delete buttons in settings
- Move up / down in list

### Viewport Sync
- Selecting a light in the viewport automatically highlights it in the panel
- Selecting a light in the panel selects it in the viewport
- Settings state transfers when switching between lights:
  - If settings were open → they open for the new light
  - If settings were closed → they stay closed

### HDRI Browser (v2.1)
- Collapsible **HDRI** sub-panel below the light list
- Pick a folder — all `.exr` / `.hdr` files appear as a thumbnail grid
- **Preview carousel (v2.4)** — one compact row of three cards (previous / active / next) with large previews; flip through the folder with the arrows, click a card to apply instantly
- **Prev / Next arrows (v2.4)** — flip through the folder and apply each HDRI instantly, no need to hit Apply every time
- **Apply HDRI** — builds the world node setup (TexCoord → Mapping → Environment → Background) in one click
- If the world already has an environment setup, only the image is swapped — existing nodes are not destroyed
- **Hide from Camera (v2.4)** — show a flat color to the camera instead of the HDRI (black by default) while lighting and reflections keep the HDRI; handy for rendering on a clean plate with real lighting
- **Clear HDRI** restores the original World surface connection and removes the managed HDRI branch.
- **Rotation** — rotate the environment (Z for turntable-style spin, X/Y for tilt)
- **Strength** — environment intensity, live update
- **Rotate: Shift+RMB** — toggle; when enabled, drag with **Shift + Right Mouse** in the viewport to spin the HDRI around Z. Ctrl+Z undoes the whole drag. The toggle is always off in a fresh session (resets on every file load) so the default navigation is never hijacked unexpectedly
- Rotation and strength apply to the HDRI node setup even after re-applying a different HDRI
- **Remembered folder (v3.5.1)** — the last folder of every library (HDRI / IES / Gobo / Presets) is remembered in a small config file outside Blender and restored automatically in each new project — no re-picking after switching scenes or upgrading Blender. A path typed into the panel field is remembered exactly like a picked one; an individual `.blend` can still override it with its own folder
- **Folder auto-repair (v3.3)** — if a saved folder no longer exists on disk (library moved or deleted), it is repaired on file load from preferences, then from the shared folder memory, then from the bundled team library. The same repair runs when you edit the folder in preferences. A dead path that cannot be repaired shows "Folder not found: …" in the panel instead of a misleading "no files" message; this applies to the HDRI, IES, Gobo and Presets browsers alike

#### Where is the remembered folder stored?
In a small config file outside Blender's preferences: `%APPDATA%\LAMPOCHKA\config.json` (Windows), `~/Library/Application Support/LAMPOCHKA/config.json` (macOS) or `~/.config/lampochka/config.json` (Linux). It survives Blender upgrades and is shared by all Blender versions. The Preferences defaults still work and take priority over the remembered folders.

### Sun (v2.5)
- Collapsible **Sun** sub-panel: aim any sun light by time of day, date and location
- Time / date / latitude / longitude / UTC offset / north offset / distance
- Presets: **Noon**, **Golden Hour** (one hour before sunset), **Sunset**
- Read-out of elevation, azimuth, sunrise and sunset times
- **Day animation**: keyframe the *Time* property — the sun follows every frame (paused during renders/bakes)
- Solar position computed with the public-domain NOAA algorithm

### IES Browser (v2.3)
- Collapsible **IES** sub-panel below the light list
- Pick a folder — all `.ies` files appear as a grid (thumbnails are picked up from a `thumbnails/` subfolder if present, like `thumbnails/<name>.jpg`)
- **Apply IES** — builds the IES node setup on the **active light** (Point or Spot): `IES → Emission → Output`
- If the light already has the LAMPOCHKA IES setup, only the file is swapped; if it has an Emission chain, the IES node is inserted without destroying nodes
- **Remove IES** strips the IES node from the active light
- **Per-light IES settings**: **Power** (brightness multiplier for the profile) and **Mix** (0–100%: how strongly the profile shapes the light vs uniform output)
- IES profiles work in **Cycles only** (the panel warns when another engine is active)
- The last picked folder is remembered in preferences, same as HDRI

### Light Setup Presets
- Collapsible **Presets** sub-panel: light setups live as `.blend` packages, applied by appending the setup collection — empty hierarchies, light node trees and world transforms arrive exactly as authored
- **Install from Zip** — install one or more preset packages from `.zip` archives; each zip becomes a sub-folder of your presets folder. PLS-compatible layout (`library/*.blend` + `library/thumbs/`) is flattened automatically
- Pick a presets folder — every collection of every `.blend` in the folder (recursive) appears as a setup in the carousel; optional previews from `thumbs/<name>.png` or `thumbnails/<name>.png` beside the package
- **Save Setup** — writes the scene's lights (with their parent empties and rig subtrees) as a `.blend` setup into the presets folder. Use meaningful names for your lights (Key, Rim, Fill) — the setup reads as a lighting scheme
- **Carousel browsing** — one row of preview cards (previous / active / next) with ◀ ▶ arrows, like the HDRI browser; **switching presets applies them immediately**, no separate Apply click. Clicking a neighbouring card jumps to it; the catalog wraps around
- **Flip Preset** — Flip X / Flip Y mirror the applied preset rig across the root's axes (double flip restores)
- **Master Intensity** — one slider scales every applied preset light against its authored energies (no compounding on re-applies)
- **Pivot Rotation Z** — rotate the applied preset around its parent empty on the world Z axis; returning the slider to zero restores the authored orientation
- **Favorites** — mark setups with the ♥ next to the setup name; the heart toggle in the panel header switches the carousel between all setups and favorites only (stored in preferences, survives library moves)
- **Apply** — re-applies the selected setup on demand
- **Clear Lights** removes the private rig in the current scene. **Keep Lights and Detach** leaves it in place and releases it from preset management. Shared and mixed collections are protected.
- **Installed Preset Packages** manages packages marked by 3.5.2 or later. Removal and replacement move the old folder to .lm-recovery-* beside the package. Restore by renaming it to the original name recorded in .lampochka-package-v1 when the destination is free. Legacy libraries remain readable. Save Setup requires a new file name. Unmarked nodes and collections from earlier versions are preserved.
- Unresolved image textures (a package installed without its `textures/` folder) are reported on apply instead of failing silently

### Interactive Placement (v3)
- **Cursor button** on each light row is the master switch, manual only:
  - **ON** — the light follows the cursor freely (no snapping), viewport navigation keeps working
  - **Alt** (held) — snap the light to the surface under the cursor, holding the light's **Place Offset** distance (⚙ settings)
  - **G** — works as the placement operator while the button is ON: applies the current run, press again to place again; with the button OFF, G is the native Grab
  - **LMB / Enter** — apply the current run, **RMB / Esc** — reset the run to where it started
  - **Wheel** — power, **Shift + wheel** — size, **Ctrl + wheel** — depth of the movement plane
  - **OFF** — everything returns to normal, nothing runs
- The button state is reset when a file loads, so the mode is never active unexpectedly

### Light & Shadow Linking (v3)
- **Light Linking: Pick** / **Shadow Linking: Pick** in the light's ⚙ settings (Blender 4.x / 5.x)
- The pick buttons show how many objects are linked; the Clear buttons gray out while there is nothing to clear
- Click objects in the viewport to link/unlink them as receivers or blockers of the light — faster than digging through outliner collections
- Enter confirms, Esc / Right click rolls back to the state before the picking session
- Clear Receivers / Clear Blockers buttons wipe the link assignments

### Gobo Projection (v3)
- Collapsible **Gobo** sub-panel: project a texture from the active **spot light** (Cycles)
- Pick a folder — textures appear as a thumbnail grid, click Apply
- Works on **any active light**: spots get the classic cone projection, areas get a planar "patterned softbox", points are converted to spots automatically on Apply (suns are refused — no position, no projection)
- Built on **the active light**: if the light has no node setup, a clean `TexCoord → Mapping → Image → Emission → Output` chain is built; if it already has an Emission chain, the gobo is multiplied in without destroying nodes
- **Per-light projection settings** (stored on the light, so every gobo is independent):
  **Rotation**, **Scale X / Y** (stretch patterns into blinds/stripes), **Offset X / Y**,
  **Mix** (0–100%: gobo as an accent over the base light output), **Invert** and **Flip X**
- Presets keep the gobo texture and node chain (the per-light gobo knobs reset to defaults on apply)
- **Remove Gobo** strips the gobo nodes and restores the previous color source
- The last picked folder is remembered in preferences, same as HDRI and IES

## Installation

`lampochka_extension.zip` is attached to the [latest release](https://github.com/abyrvalg379/LAMPOCHKA/releases/latest).

1. `Edit → Preferences → Get Extensions`
2. ⚙ → `Install from Disk...`
3. Select `lampochka_extension.zip`

## Usage

`View3D → Sidebar (N) → LAMPOCHKA`

![Panel](screen/LAMPOCHKA_panel.png)

## Project Structure

```
LAMPOCHKA/
├── out/                       ← distributives per version (out/v3.4.7/)
└── work/                      ← sources (git repo)
    ├── extension/             ← Blender 4.2+ (manifest, no bl_info)
    │   ├── __init__.py
    │   └── blender_manifest.toml
    ├── screen/                ← cover & panel screenshots
    ├── tests/                 ← mock suite + live headless tests
    └── ROADMAP.md             ← development history & plans
```

## Support

Questions, ideas and bug reports: [Discussions](https://github.com/abyrvalg379/LAMPOCHKA/discussions).

## Requirements

Blender 4.2 LTS, 4.5 LTS or 5.2 — all gated by the [CI smoke matrix](https://github.com/abyrvalg379/LAMPOCHKA/actions/workflows/smoke.yml)
(Ubuntu + Windows) on every push — see `.github/workflows/smoke.yml`.

## License

GPL-3.0-or-later — see [LICENSE](LICENSE). © Maksim Kovalev

## Credits

- Inspired by the **Lumio** add-on — HDRI browser concept
- Solar position — public-domain NOAA algorithm

## Author

Maksim Kovalev


---

## 🔗 Related Tools

| Tool | Description |
|------|-------------|
| [STUKACH](https://github.com/abyrvalg379/STUKACH) | Pipeline asset validator for Blender |
| [LAMPOCHKA](https://github.com/abyrvalg379/LAMPOCHKA) | Scene light manager |
| [Switch_UDIM](https://github.com/abyrvalg379/Switch_UDIM) | Single ↔ UDIM texture switcher |
| [FLOMASTER](https://github.com/abyrvalg379/FLOMASTER) | OCIO launcher for DCC apps |
| [FILTER](https://github.com/abyrvalg379/FILTER) | Toggle visibility/selection by type, name, collection + bulk modifier management (apply, remove, diff) |
| [KARUSELKA](https://github.com/abyrvalg379/karuselka) | Fast camera turntable rig: orbit or object spin |
