# Brand

The integration ships a plain, self-drawn projector icon in
`custom_components/nec_cinema/brand/`. That icon is deliberately generic: the
Sharp NEC marks belong to Sharp NEC Display Solutions and are not redistributed
here. This project is not affiliated with or endorsed by Sharp NEC.

Home Assistant 2026.3 and newer serve brand images from that folder, and local
files take priority over the central brands CDN. If you have the right to use
a manufacturer's artwork and want it on your own installation, put your files
in `custom_components/nec_cinema/brand/`, replacing the ones there. They appear
on the integration page after a restart.

| File | Size | Required |
| --- | --- | --- |
| `icon.png` | 256 x 256 | yes |
| `icon@2x.png` | 512 x 512 | no |
| `logo.png` | shortest side 128 to 256 pixels | no |
| `logo@2x.png` | shortest side 256 to 512 pixels | no |

Requirements, following the Home Assistant brands image specification:

- PNG only. A URL to an image elsewhere on the web cannot be used; Home
  Assistant serves these files from disk.
- Only the files above and their `dark_` variants (for a dark background) may
  be in that folder. Anything else, a readme included, is reported by
  Home Assistant's checks and refused by the HACS store.
- The icon must be square. Leave out the logo files and the icon is used as
  the logo as well; an `@2x` file needs its normal size file next to it.
- Transparency is preferred, and the image should be trimmed so there is no
  empty space around the subject.
- Do not use Home Assistant branded images here.

Manufacturer press kits are usually the best source. Whether you may use a
manufacturer's mark is between you and that manufacturer.
