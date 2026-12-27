# Standalone PCB Review release checks

This local check used the parser at Copperbrain commit
`cb8929e6152fc999653949037013e79a9d012552` with the buyer workflow for issue #5.
The packaged script was 18,802 bytes, SHA-256
`9542c30273c85504714ed4e3cfc3ed99365e4874eb728b9ce690a4dd27b52948`.

## Reproduce the delivery test

Run `python scripts/build_review.py` followed by `python scripts/verify_review.py`.
Both the extracted demo and the standalone temporary script passed locally on
Windows (Python 3.11.18 and 3.13.14) and Ubuntu under WSL (3.11.18 and 3.13.18).
The existing [CI matrix](../.github/workflows/review.yml) runs those two commands.

The verifier rejects extra or duplicate ZIP members and uses a conservative limit
of less than 20,000 bytes for the entire script under the
[Agensi packaging guideline](https://www.agensi.io/docs/packaging). Before extraction,
it stages the unchanged script alone, supplies absolute paths with spaces and runs
from an unrelated directory. It compares both reports to the golden files, checks
the write set, replays a declaration, changes a report without changing its findings,
and exercises a malformed manifest, missing ERC and conflicting revision. The synthetic
sample is intentionally blocked. Each temporary workspace is removed after the check.

## Native inputs

KiCad CLI 10.0.9 on Windows supplied both ECC83 examples in
`share/kicad/demos/ecc83`. A denotes `ecc83-pp` and B denotes `ecc83-pp_v2`.
These are local snapshot labels. No upstream commit lineage is assumed.
In separate temporary directories A and B, copy each example's project, schematic
and board to the common stem `demo` without modifying their contents. Include the
demo library tables, symbol library, footprints.pretty and 3d_shapes.
The three source files in each directory retained their original hashes.
No customer assets, native exports or board files are bundled in the skill.

Run from A. Repeat the ERC and BOM commands from B for the substitution test.

```text
kicad-cli version
kicad-cli sch erc --format json --severity-all -o erc.json demo.kicad_sch
kicad-cli sch export bom --fields Reference,Value,Footprint,QUANTITY,DNP,MPN,LCSC --labels Refs,Value,Footprint,Qty,DNP,MPN,LCSC -o bom.csv demo.kicad_sch
kicad-cli pcb drc --format json --severity-all --schematic-parity -o drc.json demo.kicad_pcb
```

| File | SHA-256 for this run |
| --- | --- |
| `A/demo.kicad_pro` | `84cf9a3cbd96164bfb9c381c84772341f9a70b35f7645d03efef32a12503d9eb` |
| `A/demo.kicad_sch` | `a10616bf2f96e889f6293b485329271f91607fd1e70ba9f1478855db44d96c21` |
| `A/demo.kicad_pcb` | `dec4d97c6c0e4551e0d42dfa99e27d3cb64979f9d70a3ee0d44c2101881dfceb` |
| `B/demo.kicad_pro` | `4c9691e5223c551622abebe45383c17708de7ff1e6bda98b1c5846efff57be09` |
| `B/demo.kicad_sch` | `765b920196007874b454da1824913c907503f19106e35b70d2713212f7f66784` |
| `B/demo.kicad_pcb` | `6bf836ce6524056c40581cfebe36951f1637bedfbd53c7f47f6bc85b6856d5c4` |
| `A/erc.json` | `eae09820999a12f93e725da1b5f4bc4c011150489dfe2d99a4ec2088f1050261` |
| `A/drc.json` | `075e2c28c91c99e45330892d1c92c4adbb73be7da2a27e65008807d99ea088a0` |
| `A/bom.csv` | `82500b401607b0e26183d870d0454e3b16f91b91cbd6ffba158a6cd9ccd6c863` |
| `B/erc.json` | `32dc64c049c2583eda392a9047d85c5b7586ab5c06614951707b10adb0c54415` |
| `B/bom.csv` | `7c4c550fc8cbfe2ce985849de97c03f9bcb112c47fe9615e3c958d91c8a96871` |

KiCad embeds timestamps in JSON. Fresh runs can have different hashes. Use a new
manifest for a newly confirmed export set. The hashes above identify this run only.

## Packaged CLI results

Python 3.12.14 ran the ZIP's unchanged scripts/review.py from a separate temporary
directory. The following commands show the equivalent invocation with paths shortened
for readability. The test passed absolute paths as separate arguments.

```text
python -ISB review.py --erc A/erc.json --drc A/drc.json --bom A/bom.csv --output plain
python -ISB review.py --erc A/erc.json --drc A/drc.json --bom A/bom.csv --declare demo A --output declared
python -ISB review.py --erc A/erc.json --drc A/drc.json --bom A/bom.csv --manifest declared/exports.manifest.json --output same
python -ISB review.py --erc A/erc.json --drc A/drc.json --bom B/bom.csv --manifest declared/exports.manifest.json --output mixed
```

| Run | Status | Evidence |
| --- | --- | --- |
| plain | incomplete | Native exports lacked a common revision and the BOM lacked a project identifier. |
| declared | review_required | Operator declared demo A. All three basenames and hashes were recorded. |
| same | review_required | Both reports matched declared byte for byte. |
| mixed | incomplete | B had the same BOM filename and quantity but a different digest. No declaration was accepted. |

All four runs parsed their inputs and reported 19 warnings. A had no ERC findings,
two silkscreen clearance warnings, six footprint parity warnings, zero open connections
and eleven populated BOM entries lacking identifiers. Four ERC and three DRC rules
were ignored. B's C1 footprint changed from D10.0mm P5.00mm to D12.5mm P7.50mm.
The substitution was detected even though the count of warnings was unchanged.

KiCad 10.0.9 ERC and DRC v1 reports and the specified CSV columns worked in this test.
Other versions, including 10.0.1 and 10.0.4, were not tested. Hashes bind bytes to an
unsigned declaration. They cannot establish actual design provenance or production
readiness. Actual agent delivery and [distribution terms](REVIEW_DISTRIBUTION.md)
remain separate maintainer checks before a paid listing.
