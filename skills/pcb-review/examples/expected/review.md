# PCB review

**blocked** · 3 blocking

error 3 · warning 1

## Coverage
- ERC erc.json · parsed · sample rev \?
- DRC drc.json · parsed · sample rev \?
- BOM bom.csv · parsed · \? rev \?

Populated quantity 3. Excluded references 1. Costs unassessed.

## Missing evidence
- project unverifiable across all inputs
- revision unverifiable across all inputs

## Observations
- DRC-17675f6fa2359275 · error · unconnected_items  · unconnected items (/unconnected_items/0)
  - Pin 1 of U1 d987096e-45c8-48a5-b252-a32547eccf3b
- DRC-c8b2cd99e4c4f79a · error · violations  · clearance (/violations/0)
  - Pin 1 of U1 d987096e-45c8-48a5-b252-a32547eccf3b
- ERC-9d651fbfe0b26376 · error · violations /Power/ · pin not connected (/sheets/0/violations/0)
  - Pin 1 of U1 d987096e-45c8-48a5-b252-a32547eccf3b
- BOM-0253a029a7139ea0 · warning · components  · U1 missing identifier (record 2)

## Manual checks before ordering

- [ ] Confirm source revision, enabled checks, exclusions and population variant.
- [ ] Review electrical ratings, protection, isolation and component substitutions.
- [ ] Inspect placement, return paths, stackup, impedance, SI/PI, EMC and thermals.
- [ ] Confirm fabrication and assembly DFM, polarity, test access and compliance.
