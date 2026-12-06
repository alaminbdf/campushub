"""
3D Library Seat Catalog & Manifest Bridge
Maps all 318 reservable glTF nodes from university_library_exact.glb (seat_manifest.json)
to concise student-facing LibrarySeat.seat_code values and organized LibraryZone records.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

MANIFEST_PATH = (
    Path(__file__).resolve().parent
    / "static"
    / "library"
    / "models"
    / "seat_manifest.json"
)

# Clean human-facing zone names matching the 3D cutaway floorplan
ZONE_MAPPING: dict[str, str] = {
    "Carrel_Section_1": "Study Carrels (Blue)",
    "Carrel_Section_2": "Study Carrels (Blue)",
    "Carrel_Section_3": "Study Carrels (Blue)",
    "Table_A": "South Tables (A-D)",
    "Table_B": "South Tables (A-D)",
    "Table_C": "South Tables (A-D)",
    "Table_D": "South Tables (A-D)",
    "Table_E": "Center Tables (E-G)",
    "Table_F": "Center Tables (E-G)",
    "Table_G": "Center Tables (E-G)",
    "Table_H": "Main Spine Table (H)",
    "Table_I": "North Window Tables (I-J)",
    "Table_J": "North Window Tables (I-J)",
    "Table_K": "East Wing Tables (K-L)",
    "Table_L": "East Wing Tables (K-L)",
    "Pillar_1": "Pillar Magazine Desks",
    "Pillar_2": "Pillar Magazine Desks",
    "Pillar_3": "Pillar Magazine Desks",
}

ORDERED_ZONE_NAMES: list[str] = [
    "Study Carrels (Blue)",
    "South Tables (A-D)",
    "Center Tables (E-G)",
    "Main Spine Table (H)",
    "North Window Tables (I-J)",
    "East Wing Tables (K-L)",
    "Pillar Magazine Desks",
]


def glb_node_to_seat_code(seat_id: str) -> str:
    """
    Convert a glTF node name to a concise, student-friendly seat_code (<= 24 chars):
      Seat_Carrel_S1_N01 -> C1-N01
      Seat_A_N01         -> A-N01
      Seat_H_S33         -> H-S33
      Seat_K_W09         -> K-W09
      Seat_Pillar1_N     -> P1-N
    """
    if seat_id.startswith("Seat_Carrel_S"):
        # Seat_Carrel_S1_N01 -> C1-N01
        rest = seat_id[len("Seat_Carrel_S"):]
        sec, slot = rest.split("_", 1)
        return f"C{sec}-{slot}"
    if seat_id.startswith("Seat_Pillar"):
        # Seat_Pillar1_N -> P1-N
        rest = seat_id[len("Seat_Pillar"):]
        pnum, side = rest.split("_", 1)
        return f"P{pnum}-{side}"
    if seat_id.startswith("Seat_"):
        # Seat_A_N01 -> A-N01
        rest = seat_id[len("Seat_"):]
        tbl, slot = rest.split("_", 1)
        return f"{tbl}-{slot}"
    return seat_id[:24]


@lru_cache(maxsize=1)
def load_seat_manifest() -> dict[str, Any]:
    if not MANIFEST_PATH.exists():
        return {"seats": [], "totalReservableSeats": 0}
    with MANIFEST_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


@lru_cache(maxsize=1)
def seat_code_metadata_map() -> dict[str, dict[str, Any]]:
    """Lookup map: seat_code -> {glbNode, rawZone, zoneName, seatType, side, index, position, rotationY}."""
    manifest = load_seat_manifest()
    out: dict[str, dict[str, Any]] = {}
    for entry in manifest.get("seats", []):
        glb_node = entry["seatId"]
        code = glb_node_to_seat_code(glb_node)
        raw_zone = entry["zone"]
        out[code] = {
            "seatCode": code,
            "glbNode": glb_node,
            "rawZone": raw_zone,
            "zoneName": ZONE_MAPPING.get(raw_zone, raw_zone),
            "seatType": entry.get("seatType", "table_chair"),
            "side": entry.get("side", ""),
            "index": entry.get("index", 0),
            "position": entry.get("position", [0.0, 0.0, 0.0]),
            "rotationY": entry.get("rotationY", 0.0),
        }
    return out


def sync_3d_library_seats() -> tuple[int, int]:
    """
    Idempotently create/update the 7 library zones and 318 exact 3D seats in the database,
    and mark legacy placeholder seats (not present in the 3D manifest) inactive so they
    preserve historical foreign keys without cluttering the live 3D hall.
    Returns (zones_count, active_seats_count).
    """
    from apps.library.models import LibrarySeat, LibraryZone

    meta_map = seat_code_metadata_map()
    if not meta_map:
        return (0, 0)

    zone_objs: dict[str, LibraryZone] = {}
    for zname in ORDERED_ZONE_NAMES:
        z, _ = LibraryZone.objects.get_or_create(name=zname, defaults={"floor_no": 1})
        if z.floor_no != 1:
            z.floor_no = 1
            z.save(update_fields=["floor_no"])
        zone_objs[zname] = z

    valid_codes: set[str] = set()
    for code, info in meta_map.items():
        valid_codes.add(code)
        z = zone_objs[info["zoneName"]]
        has_power = info["seatType"] == "study_carrel" or (info["index"] % 2 == 1)
        seat, created = LibrarySeat.objects.get_or_create(
            seat_code=code,
            defaults={"zone": z, "has_power_outlet": has_power, "is_active": True},
        )
        if not created:
            updates = []
            if seat.zone_id != z.id:
                seat.zone = z
                updates.append("zone")
            if not seat.is_active:
                seat.is_active = True
                updates.append("is_active")
            if updates:
                seat.save(update_fields=updates)

    # Deactivate old demo placeholder seats (e.g. Q-201..B-104) while preserving FK history
    LibrarySeat.objects.exclude(seat_code__in=valid_codes).filter(is_active=True).update(
        is_active=False
    )
    # Remove empty legacy zones that have no remaining seats at all
    LibraryZone.objects.exclude(name__in=ORDERED_ZONE_NAMES).filter(seats__isnull=True).delete()

    return (len(zone_objs), len(valid_codes))
