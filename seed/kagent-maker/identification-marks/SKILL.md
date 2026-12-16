---
name: identification-marks
description: Prefer recessed (deboss) identification marks on the face that prints UP, and verify engraving in the exported mesh.
version: 1
---
# Identification marks

- Prefer recessed (deboss) glyphs on the face that prints UP (raised bed-side marks float the part off the plate).

## Build

- Build with sketch.text + solid.emboss {mode:'deboss', depth, targets, face:[point on target face]}.
- The built-in font has no bold face.
- A closed sketch.line loop stays under-constrained (fix its curves to keep dof 0).
- Hide finished mark sketches so they do not overlay snapshots and fake visual QA.

## Verify engraving in the exported mesh

- Recess-floor triangles.
- Removed volume == mark-profile area x depth.
- Feature counts and world coordinates unchanged.
