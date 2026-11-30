# Kesa brand

Kesa is from Igbo *késà*, "share out widely, distribute". Say it KEH-sa.

The mark is the word "Kesa" in IBM Plex Sans SemiBold with a small amber square on the
baseline: the batch is paid. The app icon is the same amber square holding a dark "K".

Use the files here. Don't redraw or retype the mark.

## Files

| File | Use |
|------|-----|
| `kesa-wordmark.svg` / `.png` / `.pdf` | Wordmark, Ink letters, transparent: for light backgrounds |
| `kesa-wordmark-reversed.svg` / `.png` / `.pdf` | Wordmark, Paper letters, transparent: for dark backgrounds |
| `kesa-lockup-light.png`, `kesa-lockup-dark.png` | The wordmark on Paper and on Console, 1200 × 600 |
| `kesa-clearspace.png` / `.pdf` | Clear space and minimum size |
| `kesa-icon.svg` / `.png` | App icon and favicon, 128 px |
| `kesa-icon.ico` | Windows icon, 16 to 256 px |
| `kesa-avatar.png` | Social avatar, 512 px, safe for a round crop |
| `kesa-social-preview.png` | GitHub social preview, 1280 × 640 |
| `kesa-brand-guidelines.pdf` | This guide as an 8-page PDF (A4 landscape) |

## Wordmark

- IBM Plex Sans SemiBold (600), tracking −1.5%, title case.
- The square is Amber, 0.40 of the cap height, sitting on the baseline, 0.13 em after the "a".
- Ink letters on light backgrounds, Paper letters on dark. The square is always Amber.

The square belongs to the wordmark. In type and static layouts, don't use it alone as a bullet, divider or ornament. In motion and celebration moments (an animation, a payout completing) it can move on its own.

## Clear space and minimum size

Keep a space of **U** on every side, where U is the cap height (the height of the K).
Nothing goes inside it: no text, edges or other marks.

Smallest size: 20 px cap height on screen (about 76 px wide), 20 mm wide in print.
Below that, use the icon.

![Clear space and minimum size](kesa-clearspace.png)

## Icon

The amber square with an Ink "K" in IBM Plex Sans Bold. The K is 0.74 of the square's
height, centred top to bottom on its cap height, and nudged 1 px (at 128) right of the
ink centre to balance its heavy stem.

- Sharp corners. Platforms that round or mask icons may do so; don't round it yourself.
- It reads down to 16 px on light and dark.
- For a round crop (social avatars), use `kesa-avatar.png`: the K is smaller there so
  the circle doesn't clip it.

## Colours

| Name | Hex | Role |
|------|-----|------|
| Amber | `#E0A42B` | The one accent: the square, the icon, a single highlight |
| Verified green | `#2FA76B` | Status only (paid, connected). Never in the logo |
| Slate | `#2E466B` | Secondary text and lines on light |
| Ink | `#0E1726` | Text on light, the K in the icon |
| Paper | `#F6F8FB` | Light background, text on dark |
| Console | `#0D1420` | Dark background (the app) |

One accent at a time. Amber marks the thing that matters on a page; it doesn't fill
backgrounds or colour body text.

Contrast (WCAG):

| Pair | Ratio | Use |
|------|-------|-----|
| Ink on Paper | 16.9 | Body text |
| Paper on Console | 17.3 | Body text |
| Slate on Paper | 9.0 | Secondary text |
| Ink on Amber | 8.1 | The icon |
| Amber on Console | 8.4 | Highlights on dark |
| Green on Console | 6.0 | Status text on dark |
| Green on Paper | 2.9 | Too low for text: pair it with an icon or use a fill |
| Amber on Paper | 2.1 | Never for text |

## Type

IBM Plex Sans for the wordmark, headings and interface. IBM Plex Mono for figures and labels. Both are under the SIL Open Font License. The app ships its own
subset (`kesa/static/fonts/`) and never loads fonts from the web.

## Do and don't

Do:

- Use the supplied files, scaled in proportion.
- Put the normal wordmark on light, the reversed one on dark.
- Keep the clear space.
- Write the name as **Kesa** in text. Lowercase `kesa` only where code needs it.

Don't:

- Retype the wordmark in another font or weight, or set it as KESA.
- Stretch, condense, rotate or outline it, or add shadows or gradients.
- Move, resize, recolour or round the square.
- Use green, Slate or a gradient in the logo.
- Put the wordmark on photos or mid-tone backgrounds where it loses contrast.
- Put the K on any colour but Amber.

## Applications

**App icon.** `kesa-icon.ico` for the window, taskbar and desktop shortcut.

**Favicon.** `kesa-icon.svg`, with `kesa-icon.ico` as the fallback.

**Social avatar.** `kesa-avatar.png` (512 px) for GitHub, Nostr, X and the like.

**GitHub social preview.** `kesa-social-preview.png`: the reversed wordmark and the tagline,
"Batch Lightning payouts from your own wallet.", on Console. Upload it under the
repository's Settings, Social preview.

**Desktop installer.** The installer uses `kesa-icon.ico` as its icon
(`SetupIconFile` in `packaging/`) and the standard Inno Setup wizard, with no extra
artwork. The product name in the installer is "Kesa".

**README header.**

```html
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/kesa-wordmark-reversed.svg">
  <img src="docs/brand/kesa-wordmark.svg" alt="Kesa" height="44">
</picture>
```

## Credit lines

- Copyright: "The Kesa authors".
- README: "Built by JigLab".
- Where a person is named, the maker is "Glenn".
