"""Evidence-file integrity for active product claims."""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


def test_active_claim_evidence_files_exist_contain_wording_and_pin_commit(make_harness):
    harness = make_harness()
    try:
        products = harness.service.registry.products()
        assert products
        forge_claims = 0
        for product in products:
            for claim in product.claims:
                evidence_path = REPO_ROOT / claim.evidence_file
                assert evidence_path.is_file(), (
                    f"{product.product_id}/{claim.claim_id} evidence file missing: "
                    f"{claim.evidence_file}"
                )
                evidence_text = evidence_path.read_text(encoding="utf-8")
                assert claim.wording in evidence_text, (
                    f"{product.product_id}/{claim.claim_id} wording not found in "
                    f"{claim.evidence_file}"
                )
                if product.product_id == "forge":
                    forge_claims += 1
                    assert FULL_SHA.fullmatch(claim.pinned_commit), (
                        f"{claim.claim_id} pinned_commit is not a 40-character SHA: "
                        f"{claim.pinned_commit!r}"
                    )
        assert forge_claims == 3
    finally:
        harness.service.close()
        harness.db.close()
