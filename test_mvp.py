# test_mvp.py
import asyncio
import json
import sys

from app.schemas import ExtractedCaseRecord, SuspectDetails
from app.services.masking import check_ncrp_file_constraints, mask_sensitive_ids, sanitize_for_ncrp
from app.services.validator import evaluate_ncrp_readiness


def run_offline_checks() -> None:
    # 1. Verify UTR preserved while PAN / Bank Account masked + NCRP special chars stripped
    sample = "Lost Rs 15000 on PhonePe! UTR 432198765432, PAN ABCDE1234F, ref #fraud@scam*!"
    masked, found = mask_sensitive_ids(sample)
    clean = sanitize_for_ncrp(masked)
    assert "432198765432" in clean, "UTR should be preserved"
    assert "[PAN_MASKED]" in clean and "pan" in found, "PAN should be masked"
    assert not any(c in clean for c in "#$@^*`'~|!"), "NCRP disallowed chars must be stripped"

    # 2. Verify NCRP file limits (5 MB ID / 10 MB evidence)
    assert len(check_ncrp_file_constraints("id.pdf", 6 * 1024 * 1024, "national_id")) == 2
    assert len(check_ncrp_file_constraints("txn.jpg", 2 * 1024 * 1024, "evidence")) == 0

    # 3. Verify soft golden-hour fast-pass (passes handoff even without National ID or suspect info)
    case = ExtractedCaseRecord(
        case_id="GH-TEST01",
        category="financial_fraud",
        incident_timestamp="2026-12-28T23:45:00+05:30",
        incident_details=(
            "I received a fake delivery call and sent money via PhonePe after scanning a QR code. "
            "Fifteen thousand rupees was debited immediately from my account and the caller blocked my number."
        ),
        bank_wallet_merchant="PhonePe",
        utr_number="432198765432",
        monetary_loss=15000.0,
        media_uris=["local://cases/GH-TEST01/txn.jpg"],
        suspect_details=SuspectDetails(mobile_no="9876543210"),
        confidence=0.91,
    )
    verdict = evaluate_ncrp_readiness(case, followup_count=0)
    assert verdict.route_to == "handoff", f"Expected fast handoff, got {verdict.route_to}"
    assert "complainant_id_uri" in verdict.missing_mandatory, "Missing ID should be flagged, not blocking"

    print("OFFLINE MVP CHECKS PASSED:")
    print(json.dumps(verdict.model_dump(), indent=2))


async def run_live_check() -> None:
    from app.services.pipeline import process_intake_turn

    res = await process_intake_turn(
        chat_id="mvp-test-1",
        text_message=(
            "Someone called claiming to be from courier support and tricked me into sending "
            "Rs 12500 on PhonePe today at 10 PM. UTR is 432198765432. Scammer number 9876543210."
        ),
    )
    print("LIVE PIPELINE RESULT:")
    print(json.dumps({"case": res["case"], "verdict": res["verdict"], "reply_text": res["reply_text"]}, indent=2))


if __name__ == "__main__":
    run_offline_checks()
    if "--live" in sys.argv:
        asyncio.run(run_live_check())
