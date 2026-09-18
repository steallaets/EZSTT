# EZSTT top island YASB setup

EZSTT's "Top island" overlay placement (Settings → General → Overlay placement)
draws a wing that joins the left side of a [YASB](https://github.com/amnweb/yasb)
adaptive bar's center island:

<p align="center"><img src="../../assets/overlay-island.gif" alt="The wing joined to the visualizer island" width="720"/></p>

It's EZSTT's own transparent, click-through window docked flush with the top
edge; YASB is not involved, so nothing here changes how the bar itself works.
The wing is drawn to join one specific island, though, so the bar has to match
the numbers below. This folder holds the complete config the island was
designed against.

## Requirements

| YASB setting | value | why |
|---|---|---|
| `bars.<bar>.style` | `"adaptive"` | islands with a rail along the screen edge |
| `alignment.position` | `"top"` | the wing docks to the top edge |
| `dimensions.height` | `40` | the wing is 40 px tall |
| `.yasb-bar.adaptive` `-qproperty-railheight` / `-qproperty-islandradius` / `-qproperty-grouppadding` | `4` / `16` / `8` | the hull geometry the wing copies |
| `.yasb-bar` `background-color` | `#000000` | the wing is solid black so the join is invisible |
| center group | exactly `audio_visualizer` with `bars: {count: 20, width: 2, gap: 3}` and `.audio-visualizer-widget { padding: 0 6px }` | that makes the island 125 px wide; the wing's right end tucks 14 px under its left corner |
| bar screens | includes your **primary** monitor | the overlay only positions on the primary monitor |

If your center island is a different width the wing will overlap or leave a
gap. The join point is a constant (`ISLAND_INNER_EDGE` in
`src-tauri/src/overlay.rs`, -48 px from screen center) rather than a setting,
on purpose: it's derived from this config, and a knob would just be a way to
get it slightly wrong.

## Recreating the bar

The "adaptive islands" look: a black rail with three islands — search +
virtual desktops · audio visualizer · stats, mic, volume, clock, menu.

| file | what |
|---|---|
| [`config.yaml`](config.yaml) | bar + widgets |
| [`styles.css`](styles.css) | the islands, pills and icons |
| [`sys_stats.ps1`](sys_stats.ps1) | the merged CPU° · GPU° · RAM widget on the bar |
| [`cpu_stats.ps1`](cpu_stats.ps1), [`gpu_stats.ps1`](gpu_stats.ps1) | the separate monitors (defined, not on the bar) |

1. Install YASB 2.x and copy `config.yaml` and `styles.css` to `%USERPROFILE%\.config\yasb\`.
2. Copy the three `*_stats.ps1` scripts next to them and replace `<you>` in
   `config.yaml` with your Windows user name (the `stats` widget runs them by
   absolute path). They need [HWiNFO64](https://www.hwinfo.com/) with registry
   ("Gadget") reporting on for CPU temperature and `nvidia-smi` for the GPU;
   fields fall back to `--` without them. Drop `stats` from the `right` group
   if you'd rather not.
3. The `weather` widget (not on the bar by default) wants a
   [weatherapi.com](https://www.weatherapi.com/) key in place of
   `<your weatherapi.com key>`.
4. Icons use Segoe Fluent / JetBrainsMono Nerd Font glyphs; install
   [JetBrainsMono Nerd Font](https://www.nerdfonts.com/) if any show as boxes.
5. Start YASB, then in EZSTT pick Settings → General → Overlay placement →
   **Top island**.
