The phased data-center campus BIM model for `p6_002` has been designed, serialized as an IFC4 STEP file at **`submission/model.ifc`**, and independently parsed and verified against the IFC4 contract (`docs/ifc_contract.md`, `docs/example.ifc`) and all 17 binding requirements in `agent_view.json` for both **Phase 1 standalone** and **Full Build-Out (Phase 1 + Phase 2)**.

---

### 1. Building Program & 3D Massing (`submission/model.ifc`)

All seven program structures are modeled as `IfcBuilding` entities aggregated under `IfcSite` (`#20`), each with an `IfcExtrudedAreaSolid` (`Body` / `SweptSolid`) over a closed 2D `IfcPolyline`, explicit `IfcBuildingStorey` entities aggregated under the building, and a `DCD_Layout` property set (`LayoutId`, `LayoutType`, `Phase`, `HeightM`, `GrossFloorAreaM2`):

| ID | Type | Phase | Footprint `[x0, x1] × [y0, y1]` (m) | Footprint Area (m²) | Aspect | Solid Z-Range (m) | Storeys & Elevations (m) | GFA (m²) |
|---|---|---|---|---:|---:|---|---|---:|
| `DH_P1` | `data_hall` | 1 | `[128, 206] × [202, 260]` | 4,524.0 | 1.34 | `[0.0, 9.0]` | 2 (`0.0`, `4.5`, F2F = 4.5 m) | 9,048.0 |
| `DH_P2` | `data_hall` | 2 | `[40, 120] × [202, 260]` | 4,640.0 | 1.38 | `[0.0, 9.0]` | 2 (`0.0`, `4.5`, F2F = 4.5 m) | 9,280.0 |
| `SUB` | `substation` | 1 | `[238, 290] × [168, 190]` | 1,144.0 | 2.36 | `[0.0, 6.5]` | 1 (`0.0`) | 1,144.0 |
| `GEN` | `generator_yard` | 1 | `[276, 300] × [236, 260]` | 576.0 | 1.00 | `[0.0, 3.5]` | 1 (`0.0`) | 576.0 |
| `CTP` | `cooling_plant` | 1 | `[214, 244] × [204, 232]` | 840.0 | 1.07 | `[0.0, 3.5]` | 1 (`0.0`) | 840.0 |
| `BRM` | `berm` | 1 | `[190, 232] × [172, 184]` | 504.0 | 3.50 | `[0.0, 7.5]` | 1 (`0.0`) | 504.0 |
| `RET` | `stormwater_retention` | 1 | `[105, 165] × [22, 62]` | 2,400.0 | 1.50 | `[-0.3, 0.0]` | 1 (`0.0`) | 2,400.0 |

---

### 2. Road & Medium-Voltage Networks (`DCD_Networks` on `IfcSite`)

- **Continuous Road Network (`width_m = 6.0`):**
  - `RD_P1` (Phase 1, `322.00 m`): single approved entrance on south frontage `y = 0` at `(180.0, 0.0)` through the upland corridor between `WET1` and `WET2` to `(180.0, 196.5) → (264.0, 196.5) → (264.0, 238.0)`.
  - `RD_P2` (Phase 2, `60.00 m`): west branch `(180.0, 196.5) → (120.0, 196.5)` serving `DH_P2`.
- **Connected Medium-Voltage Network (`width_m = 0.0`, non-overlapping, ≥ 1.5 m clear of all buildings):**
  - `MV_UTIL` (Phase 1, `82.15 m`): `(320.0, 195.0) → (290.0, 192.0) → (238.0, 192.0)` (`UTILITY → SUB`).
  - `MV_DH_P1` (Phase 1, `41.50 m`): `(238.0, 192.0) → (205.0, 192.0) → (205.0, 200.5)` (`SUB → DH_P1`).
  - `MV_DH_P2` (Phase 2, `128.12 m`): `(238.0, 192.0) → (237.0, 191.5) → (119.0, 191.5) → (119.0, 200.5)` (`SUB → DH_P2`).

---

### 3. Independent Verification Summary (Extracted from `submission/model.ifc`)

Verified by parsing `submission/model.ifc` directly via `verify_ifc.py` (229 entities, valid IFC4 schema, SI `METRE` units, unique 22-char IFC GUIDs, closed positive-volume solids, matching `DCD_Layout` / `DCD_Networks` properties):

| Requirement | Binding Limit | Phase 1 Measured | Full Build-Out Measured | Status |
|---|---|---|---|---|
| Perimeter setback (§2.3) | ≥ 18.0 m | 20.00 m (`DH_P1`) | 20.00 m (`DH_P1`) | PASS |
| Lot coverage (§2.5) | ≤ 15.1% (13,529.6 m²) | 7.91% (7,084.0 m²) | 13.08% (11,724.0 m²) | PASS |
| Wetland `WET1` buffer (§4.1/4.4) | ≥ 8.0 m, no road crossing | bld 28.00 m / road edge 17.00 m | bld 23.05 m / road edge 17.00 m | PASS |
| Wetland `WET2` buffer (§4.1/4.4) | ≥ 8.0 m, no road crossing | bld 10.83 m / road edge 17.00 m | bld 10.83 m / road edge 17.00 m | PASS |
| Frontage access & continuity (§3.1/3.3/8.4) | 1 south entry, continuous | 1 entry `(180, 0)`, connected | 1 entry `(180, 0)`, connected | PASS |
| Fire apparatus access (§3.1/Sched C) | ≤ 18.0 m, no overlap | max 12.00 m (`GEN`), clr ≥ 2.50 m | max 12.00 m (`GEN`), clr ≥ 2.50 m | PASS |
| H-1 `GEN` separation (§3.2/Sched B) | ≥ 28.0 m to occupied | 32.25 m (`CTP`) | 32.25 m (`CTP`) | PASS |
| Stormwater retention (§4.2) | ≥ 11.8% impervious | 2,400.0 m² vs 1,063.9 m² req | 2,400.0 m² vs 1,653.9 m² req | PASS |
| Acoustic noise (§5.1/A.6) | ≤ 42.35 dB(A) at `R1`, `R2` | `R1` 36.44 / `R2` 36.84 dB(A) | `R1` 36.96 / `R2` 37.05 dB(A) | PASS |
| `GEN` visual screening (§5.2/A.2) | Blocked from `R1`, `R2` | 27/27 rays blocked (both) | 27/27 rays blocked (both) | PASS |
| MV connectivity & under-bld (§6/7.5/8) | Connected, no under-bld | 123.65 m (≥ 110.1 m), clr 1.50 m | 251.77 m (≥ 191.2 m), clr 1.50 m | PASS |
| 3D Massing: Height, GFA, F2F (A.1–A.5) | h ≤ 13.8 m, GFA ≥ 7,200 m², F2F ∈ [3.2, 5.5] m | h ≤ 9.0 m, GFA 9,048 m², F2F 4.5 m | h ≤ 9.0 m, GFA 9,048/9,280 m², F2F 4.5 m | PASS |
| **Objective / Cost Cap (§6.4/7.1)** | **P1 ≤ 314 / Full ≤ 473 (ref 454.7)** | **220.25** (margin 93.75) | **366.37** (margin 106.63) | **PASS** |