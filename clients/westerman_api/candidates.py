"""Read-only Odoo candidate discovery for the Westerman POD pull pool.

Candidate discovery uses the Odoo platform QueryDeluxe query key
``pod_westerman_candidates``. The server owns the semi-fixed scope:

- outgoing, ``delivery_type = westman``
- states: waiting / assigned / done
- wms_status: sent / partial_ref_back / ref_back / pod
- create_date within the last 180 days (UTC)

Callers only pass ``has_pod`` and paging parameters via ``odoo_platform``.
"""

from __future__ import annotations


def _has_pod_flag(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "t", "yes"}


def fetch_candidates(full_cfg: dict, *, models=None, now=None):
    """Return eligible pool candidates and references already completed in Odoo.

    ``models`` and ``now`` remain accepted for backward-compatible callers but
    are unused: discovery is HTTP-only and the server applies the fixed scope.
    """
    source_cfg = dict(full_cfg.get("westerman_api") or {})
    # Candidate discovery is an external Odoo read and must be explicitly
    # enabled. A missing section or a missing flag is intentionally disabled.
    if source_cfg.get("enabled") is not True:
        return {
            "scanned_count": 0,
            "scan_truncated": False,
            "candidate_count": 0,
            "already_completed_count": 0,
            "candidates": [],
            "completed_references": [],
        }

    from odoo.platform import as_int, fetch_westerman_candidates

    rows = fetch_westerman_candidates(full_cfg, has_pod="")
    candidates = []
    completed_references = []
    for row in rows:
        reference = str(row.get("name") or "").strip()
        picking_id = as_int(row.get("id"))
        if not reference or not picking_id:
            continue
        if _has_pod_flag(row.get("has_pod_link")):
            completed_references.append(reference)
            continue
        candidates.append(
            {
                "shipment_reference": reference,
                "odoo_picking_id": picking_id,
                "tracking_number": str(row.get("carrier_tracking_ref") or "").strip() or None,
                "picking_state": str(row.get("state") or "").strip() or None,
                "wms_status": str(row.get("wms_status") or "").strip() or None,
            }
        )
    return {
        "scanned_count": len(rows),
        "scan_truncated": False,
        "candidate_count": len(candidates),
        "already_completed_count": len(completed_references),
        "candidates": candidates,
        "completed_references": completed_references,
    }
