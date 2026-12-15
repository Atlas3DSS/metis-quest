"""Cartridge definitions, validation, and municipal/state work-order exporters."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from metis_quest.json_guard import strict_loads
from metis_quest.ledger import validate_tile_id

CARTRIDGE_DIR = Path(__file__).resolve().parent / "cartridges"
BUILTIN_CARTRIDGE_IDS = ("ada_sidewalk_curb_v1", "broadband_bead_v1")
DIGEST_WORD_CAP = 400


class CartridgeError(ValueError):
    """Raised when a cartridge definition is missing or malformed."""


@dataclass(frozen=True)
class DefectSpec:
    code: str
    short_label: str
    description: str
    authority_code: str
    work_order_action: str


@dataclass(frozen=True)
class TileSpec:
    tile_id: str
    zone: str
    corridor_label: str
    grid_x: int
    grid_y: int
    geojson_lon: float
    geojson_lat: float
    official_map_claim: str
    ground_truth_label: str
    rubric_ambiguity_risk: bool


@dataclass(frozen=True)
class Cartridge:
    cartridge_id: str
    title: str
    domain: str
    authority_reference: str
    official_claim_label: str
    official_source: str
    export_pack_name: str
    synthetic_dataset: bool
    synthetic_crs_note: str
    pass_label: str
    pass_description: str
    defect_specs: tuple[DefectSpec, ...]
    grid_cols: int
    grid_rows: int
    tiles: tuple[TileSpec, ...]

    @property
    def defect_codes(self) -> tuple[str, ...]:
        return tuple(d.code for d in self.defect_specs)

    @property
    def valid_labels(self) -> frozenset[str]:
        return frozenset((self.pass_label, *self.defect_codes))

    def defect_map(self) -> dict[str, DefectSpec]:
        return {d.code: d for d in self.defect_specs}

    def tile_map(self) -> dict[str, TileSpec]:
        return {t.tile_id: t for t in self.tiles}

    def public_metadata(self) -> dict[str, Any]:
        """Public metadata view (never exposes sim-only ground_truth_label)."""
        return {
            "cartridge_id": self.cartridge_id,
            "title": self.title,
            "domain": self.domain,
            "authority_reference": self.authority_reference,
            "official_claim_label": self.official_claim_label,
            "official_source": self.official_source,
            "export_pack_name": self.export_pack_name,
            "synthetic_dataset": self.synthetic_dataset,
            "synthetic_crs_note": self.synthetic_crs_note,
            "pass_label": self.pass_label,
            "pass_description": self.pass_description,
            "defect_labels": [
                {
                    "code": d.code,
                    "short_label": d.short_label,
                    "description": d.description,
                    "authority_code": d.authority_code,
                    "work_order_action": d.work_order_action,
                }
                for d in self.defect_specs
            ],
            "grid_cols": self.grid_cols,
            "grid_rows": self.grid_rows,
            "tile_count": len(self.tiles),
        }


def load_cartridge(cartridge_id: str) -> Cartridge:
    if cartridge_id not in BUILTIN_CARTRIDGE_IDS:
        raise CartridgeError(
            f"Unknown cartridge {cartridge_id!r}; expected one of {BUILTIN_CARTRIDGE_IDS}."
        )
    path = CARTRIDGE_DIR / f"{cartridge_id}.json"
    if not path.is_file():
        raise CartridgeError(f"Cartridge JSON missing at {path.name}.")
    raw = strict_loads(path.read_bytes())
    if not isinstance(raw, dict):
        raise CartridgeError("Cartridge JSON root must be an object.")
    if raw.get("cartridge_id") != cartridge_id:
        raise CartridgeError("Cartridge JSON id mismatch.")

    defects = tuple(
        DefectSpec(
            code=str(item["code"]),
            short_label=str(item["short_label"]),
            description=str(item["description"]),
            authority_code=str(item["authority_code"]),
            work_order_action=str(item["work_order_action"]),
        )
        for item in raw["defect_labels"]
    )
    pass_label = str(raw["pass_label"])
    valid = {pass_label, *(d.code for d in defects)}

    seen_ids: set[str] = set()
    tiles_list: list[TileSpec] = []
    for t in raw["tiles"]:
        tid = validate_tile_id(str(t["tile_id"]))
        if tid in seen_ids:
            raise CartridgeError(f"Duplicate tile_id {tid} in {cartridge_id}.")
        seen_ids.add(tid)
        gt = str(t["ground_truth_label"])
        if gt not in valid:
            raise CartridgeError(f"Invalid ground_truth_label {gt!r} on {tid}.")
        tiles_list.append(
            TileSpec(
                tile_id=tid,
                zone=str(t["zone"]),
                corridor_label=str(t["corridor_label"]),
                grid_x=int(t["grid_x"]),
                grid_y=int(t["grid_y"]),
                geojson_lon=float(t["geojson_lon"]),
                geojson_lat=float(t["geojson_lat"]),
                official_map_claim=str(t["official_map_claim"]),
                ground_truth_label=gt,
                rubric_ambiguity_risk=bool(t["rubric_ambiguity_risk"]),
            )
        )

    return Cartridge(
        cartridge_id=cartridge_id,
        title=str(raw["title"]),
        domain=str(raw["domain"]),
        authority_reference=str(raw["authority_reference"]),
        official_claim_label=str(raw["official_claim_label"]),
        official_source=str(raw["official_source"]),
        export_pack_name=str(raw["export_pack_name"]),
        synthetic_dataset=bool(raw["synthetic_dataset"]),
        synthetic_crs_note=str(raw["synthetic_crs_note"]),
        pass_label=pass_label,
        pass_description=str(raw["pass_description"]),
        defect_specs=defects,
        grid_cols=int(raw["grid_cols"]),
        grid_rows=int(raw["grid_rows"]),
        tiles=tuple(tiles_list),
    )


def load_all_cartridges() -> dict[str, Cartridge]:
    return {cid: load_cartridge(cid) for cid in BUILTIN_CARTRIDGE_IDS}


def _csv_safe(value: Any) -> str:
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@"):
        return "'" + text
    return text


def export_geojson(
    cartridge: Cartridge,
    verified_seams: list[dict[str, Any]],
    *,
    ledger_head_hash: str,
) -> dict[str, Any]:
    """Build RFC 7946 FeatureCollection containing only monotonically promoted Verified Seams."""
    tmap = cartridge.tile_map()
    dmap = cartridge.defect_map()
    features: list[dict[str, Any]] = []
    for seam in verified_seams:
        tid = str(seam["tile_id"])
        tile = tmap[tid]
        label = str(seam["verified_label"])
        spec = dmap[label]
        features.append(
            {
                "type": "Feature",
                "id": tid,
                "geometry": {
                    "type": "Point",
                    "coordinates": [tile.geojson_lon, tile.geojson_lat],
                },
                "properties": {
                    "tile_id": tid,
                    "cartridge_id": cartridge.cartridge_id,
                    "zone": tile.zone,
                    "corridor_label": tile.corridor_label,
                    "official_map_claim": tile.official_map_claim,
                    "verified_defect_label": label,
                    "verified_epoch": int(seam["verified_epoch"]),
                    "authority_code": spec.authority_code,
                    "work_order_action": spec.work_order_action,
                    "receipt_hash": str(seam["receipt_hash"]),
                    "stale_repair_risk": bool(seam.get("stale_repair_risk", False)),
                    "raw_pii_stored": False,
                    "biometrics_required": False,
                    "certifies_zero_unknowns": False,
                },
            }
        )
    return {
        "type": "FeatureCollection",
        "name": cartridge.export_pack_name,
        "metadata": {
            "cartridge_id": cartridge.cartridge_id,
            "authority_reference": cartridge.authority_reference,
            "synthetic_dataset": cartridge.synthetic_dataset,
            "synthetic_crs_note": cartridge.synthetic_crs_note,
            "verified_seam_count": len(features),
            "ledger_head_hash": ledger_head_hash,
            "raw_pii_stored": False,
            "biometrics_required": False,
            "certifies_zero_unknowns": False,
        },
        "features": features,
    }


def export_csv(cartridge: Cartridge, verified_seams: list[dict[str, Any]]) -> str:
    """Build RFC 4180 CSV work-order table for monotonically promoted Verified Seams."""
    tmap = cartridge.tile_map()
    dmap = cartridge.defect_map()
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        [
            "tile_id",
            "cartridge_id",
            "zone",
            "corridor_label",
            "official_map_claim",
            "verified_defect_label",
            "verified_epoch",
            "authority_code",
            "work_order_action",
            "receipt_hash",
            "stale_repair_risk",
            "raw_pii_stored",
            "certifies_zero_unknowns",
        ]
    )
    for seam in verified_seams:
        tid = str(seam["tile_id"])
        tile = tmap[tid]
        label = str(seam["verified_label"])
        spec = dmap[label]
        writer.writerow(
            [
                _csv_safe(tid),
                _csv_safe(cartridge.cartridge_id),
                _csv_safe(tile.zone),
                _csv_safe(tile.corridor_label),
                _csv_safe(tile.official_map_claim),
                _csv_safe(label),
                int(seam["verified_epoch"]),
                _csv_safe(spec.authority_code),
                _csv_safe(spec.work_order_action),
                _csv_safe(seam["receipt_hash"]),
                "true" if seam.get("stale_repair_risk") else "false",
                "false",
                "false",
            ]
        )
    return buf.getvalue()


def build_work_order_digest(
    cartridge: Cartridge,
    *,
    stats: dict[str, Any],
    verified_seams: list[dict[str, Any]],
    contested_tiles: list[dict[str, Any]],
    ledger_head_hash: str,
) -> dict[str, Any]:
    """Generate a strict <400w Municipal/State Work-Order Digest."""
    dmap = cartridge.defect_map()
    tmap = cartridge.tile_map()
    max_listed = 6
    seam_lines: list[str] = []
    for seam in verified_seams[:max_listed]:
        tid = str(seam["tile_id"])
        lbl = str(seam["verified_label"])
        spec = dmap[lbl]
        stale_note = " [STALE-REAUDIT]" if seam.get("stale_repair_risk") else ""
        seam_lines.append(
            f"- {tid} ({tmap[tid].zone}): `{lbl}` [{spec.authority_code}] ep {seam['verified_epoch']}{stale_note}"
        )
    if len(verified_seams) > max_listed:
        seam_lines.append(
            f"- Plus {len(verified_seams) - max_listed} additional verified seams in GeoJSON/CSV pack."
        )
    if not seam_lines:
        seam_lines.append("- None promoted yet. Blind consensus from two distinct walkers is required.")

    contested_ids = [str(c["tile_id"]) for c in contested_tiles[:4]]
    contested_note = (
        ", ".join(contested_ids) + (" (+more)" if len(contested_tiles) > 4 else "")
        if contested_ids
        else "none"
    )

    lines = [
        f"# {cartridge.export_pack_name} -- Work-Order Digest",
        "",
        f"Authority: {cartridge.authority_reference}. Official claim tested: `{cartridge.official_claim_label}`.",
        f"Ledger head: `{ledger_head_hash[:16]}` | Epoch: {stats['current_epoch']} | Monotonic r_to_w: {stats['r_to_w']}.",
        "",
        "## Queue Summary",
        f"- Verified Seams promoted: {stats['verified_seam']} / {stats['total_tiles']} tiles (stale flagged: {stats['stale_verified_seams']}).",
        f"- Verified Compliant: {stats['verified_compliant']} | In Blind Audit: {stats['in_audit']} | Unchecked: {stats['unchecked']}.",
        f"- Brine Contested: {stats['brine_contested']} ({contested_note}) | State-Rubric Ambiguity Counter: {stats['state_rubric_ambiguity_count']}.",
        f"- Collusion-Flagged Quarantines: {stats['collusion_flagged']} (excluded from work orders pending outside auditor).",
        "",
        "## Priority Work Orders",
        *seam_lines,
        "",
        "## What We Cannot Say",
        "This digest reports only double-blind observations recorded on synthetic or coarse snapped public-asset IDs. "
        "It cannot rule out unreported defects on unchecked or single-walker tiles, rotating fresh-ID Sybil rings without external anchoring, "
        "or field repairs completed after the recorded epoch. Zero raw PII or biometrics are stored.",
        "",
        "- `certifies_zero_unknowns: false`",
    ]
    markdown = "\n".join(lines) + "\n"
    word_count = len(markdown.split())
    if word_count >= DIGEST_WORD_CAP:
        raise CartridgeError(
            f"Generated Work-Order Digest exceeded <{DIGEST_WORD_CAP}w cap: {word_count} words."
        )
    return {
        "cartridge_id": cartridge.cartridge_id,
        "export_pack_name": cartridge.export_pack_name,
        "word_count": word_count,
        "max_words": DIGEST_WORD_CAP,
        "raw_pii_stored": False,
        "biometrics_required": False,
        "certifies_zero_unknowns": False,
        "markdown": markdown,
    }
