---
name: mesh-validation
description: Export STEP/.sc/STL/geometry-only 3MF and independently validate exported meshes; persist evidence with the deliverables.
version: 1
---
# Mesh validation

## Export

- Export exact STEP, editable .sc, one-part STL and geometry-only 3MF (quality:'fine').
- A geometry 3MF is not a sliced Bambu Studio project.

## Validate exported meshes independently

- mm units
- bbox
- one connected component
- welded-edge manifold counts
- consistent edge orientations
- no degenerate triangles
- mesh volume agreement
- Floating-point seams may need a small explicit weld tolerance.

## Deliverables

- Persist verification evidence and scripts with the deliverables so they survive scratch cleanup.
- Package a README stating actual clearances, manufacturing assumptions and unverified physical properties.
