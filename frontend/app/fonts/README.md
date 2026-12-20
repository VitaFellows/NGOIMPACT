# Fonts

These fonts are stored here so the build does not download from Google Fonts, which sometimes serves URLs
that `next/font/google` cannot handle. `app/layout.tsx` loads them with `next/font/local`.

| File | Family | Weights | Google Fonts version |
|---|---|---|---|
| `SpaceGrotesk-latin-var.woff2` | Space Grotesk (`--font-display`) | variable, used 500–700 | v22 |
| `SourceSans3-latin-var.woff2` | Source Sans 3 (`--font-body`) | variable, used 400–700 | v20 |
| `IBMPlexMono-latin-400.woff2`, `-500.woff2` | IBM Plex Mono (`--font-mono`) | 400, 500 | v23 |

All files are the Latin subset that Google Fonts serves as woff2. Each family is under the SIL Open Font
License 1.1; its licence is the matching `OFL-*.txt` file here, and must stay with the font.

To add a weight or subset, get the woff2 file from fonts.gstatic.com (the URL is in the CSS that
`fonts.googleapis.com/css2` returns to a current browser), add it here, and list it in `app/layout.tsx`.
