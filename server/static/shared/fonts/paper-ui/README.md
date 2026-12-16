# Paper UI font assets

The Latin display and stationery fonts used by the blog's Paper UI stylesheet are self-hosted from Fontsource packages. Each font's original SIL Open Font License is kept beside the font files.

| Family | Fontsource package | Version | Role |
| --- | --- | --- | --- |
| Fraunces | `@fontsource-variable/fraunces` | 5.3.2 | Display and editorial headings |
| Courier Prime | `@fontsource/courier-prime` | 5.3.1 | Typewriter-like UI and prose Latin |
| IBM Plex Mono | `@fontsource/ibm-plex-mono` | 5.3.2 | Metadata and numeric labels |
| Caveat | `@fontsource/caveat` | 5.3.1 | Handwritten accent text |
| Anton | `@fontsource/anton` | 5.3.1 | Stamp-like numeric navigation badges |

The existing self-hosted LXGW Wenkai font remains the CJK fallback, because the Paper UI font families above primarily cover Latin glyphs. The design direction is informed by the paper theme described in the [Ephemera Paper UI design system](https://ephemera.kerrshift.com/components/paper-theme); this project uses its own vanilla HTML/CSS implementation and does not bundle Ephemera components.
