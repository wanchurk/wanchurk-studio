# Workspace browser assets

`templates/base.html` serves its UI libraries from `static/vendor` using Django's `static` tag. Do not replace these with public CDN tags: one stalled stylesheet can leave the document blank on navigation, and stalled scripts can prevent Alpine from initializing. No npm install, network access, or postinstall script is required to serve these files.

The checked-in files are selected from these npm distributions (MIT). When updating, download the exact release tarball from the npm registry, verify `dist.integrity` (SHA-512) before extracting, retain the bundled licenses, and update the versioned directory and template together.

- `flatpickr@4.6.13`: `dist/flatpickr.min.css`, `dist/flatpickr.min.js`, `dist/l10n/zh.js` (stored as `zh.js`), and `LICENSE.md`.
- `chart.js@4.4.6`: `dist/chart.umd.js` (already minified) and `LICENSE.md`. Only the final source-map directive is omitted; its optional map is not distributed. The UMD bundle includes `@kurkle/color@0.3.2`; its `LICENSE.md` is included as `LICENSE.kurkle-color.md`.
- `sortablejs@1.15.6`: `Sortable.min.js` and `LICENSE` (license line endings normalized to LF).

Archive integrity values:

```
flatpickr@4.6.13     sha512-97PMG/aywoYpB4IvbvUJi0RQi8vearvU0oov1WW3k0WZPBMrTQVqekSX5CjSG/M4Q3i6A/0FKXC7RyAoAUUSPw==
chart.js@4.4.6       sha512-8Y406zevUPbbIBA/HRk33khEmQPk5+cxeflWE/2rx1NJsjVWMPw/9mSP9rxHP5eqi6LNoPBVMfZHxbwLSgldYA==
@kurkle/color@0.3.2  sha512-fuscdXJ9G1qb7W8VdHi+IwRqij3lBkosAm4ydQtEmbY58OzHXqQhvlxqEkoz0yssNVn38bcpRWgA9PP+OGoisw==
sortablejs@1.15.6    sha512-aNfiuwMEpfBM/CN6LY0ibyhxPfPbyFeBTYJKCvzkJ2GkUpazIt3H+QIPAMHwqQ7tMKaHz1Qj+rJJCqljnf4p3A==
```

Run `tests/test_workspace_assets.py` and production-style `collectstatic` after changing these files. In a signed-in browser with public network requests blocked, click through the sidebar and exercise the calendar picker, idea board, and analytics chart, not just the health endpoint.

For changes to the workspace shell, use a fresh local test workspace with onboarding still active. Rebuild the stylesheet, then check these transitions in the browser:

- Set the browser's default font to 14px, open the drawer at 850px, and widen the same tab to 960px. Click the media search and type; the input must work and keep its value when narrowed again. CSS and the drawer controller must agree on the `64rem` breakpoint.
- In Chinese and English, open the mobile menu by keyboard. The named close button must receive focus and appear in the browser's accessibility tree only while the drawer is open. Close with Enter, Space, Escape and a click outside, checking focus returns to the menu toggle each time. A DOM role locator alone is not evidence that an inert node is exposed to assistive technology.
- On separate fresh visits to the narrow media library, click the onboarding icon and the Folders button. Each must open only its own panel. Test the icon itself, not only the center of the full-width onboarding button.
