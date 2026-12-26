---
title: Use cutouts for curator suggestions in the original page frame
author: Yoad
date: 2026-12-26
branch: main
id: l-164dabf9
scope: repo
status: active
src: agent
touches:
  - ".env.example"
  - app/api/routes/admin.py
  - app/config.py
  - frontend/src/api.ts
  - frontend/src/screens/CuratePageScreen.module.css
  - frontend/src/screens/CuratePageScreen.tsx
  - frontend/src/types.ts
---

## Decided
- Send the original stored image to the generic ORLI cutouts endpoint. Donate HTR's target-label endpoint assumes contributors are copying known text, which Transcriptor does not have for these pages.
- Apply the returned clockwise angle as the page's absolute rotation and use the polygons as returned. ORLI has already applied that angle to its output geometry, so adding the saved page rotation or rotating the polygons again would misalign the overlay.

In the code: `app/services/alignment.py` sends the image to `/v1/cutouts` without crop previews and checks the rotated dimensions; `frontend/src/screens/CuratePageScreen.tsx` uses the result for the preview and the accepted draft. `tests/test_admin_alignment.py` covers a page whose saved rotation differs from the suggestion.
