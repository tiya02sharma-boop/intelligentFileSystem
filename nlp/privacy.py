"""Privacy modes and local sensitive information screening (Regex + Microsoft Presidio)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Set

try:
    from presidio_analyzer import AnalyzerEngine, Pattern, PatternRecognizer
    HAS_PRESIDIO = True
except Exception:
    HAS_PRESIDIO = False


VALID_PRIVACY_MODES = ("restricted", "metadata_only", "smart")


def _luhn_valid(digits: str) -> bool:
    """Validate credit/debit card numbers using the Luhn checksum."""
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    reverse = digits[::-1]
    for i, ch in enumerate(reverse):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


# Verhoeff multiplication, permutation, and inverse tables for Aadhaar validation
_VERHOEFF_D = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
    [1, 2, 3, 4, 0, 6, 7, 8, 9, 5],
    [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
    [3, 4, 0, 1, 2, 8, 9, 5, 6, 7],
    [4, 0, 1, 2, 3, 9, 5, 6, 7, 8],
    [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2],
    [7, 6, 5, 9, 8, 2, 1, 0, 4, 3],
    [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
    [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
]
_VERHOEFF_P = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
    [1, 5, 7, 6, 2, 8, 3, 0, 9, 4],
    [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
    [8, 9, 1, 6, 0, 4, 3, 5, 2, 7],
    [9, 4, 5, 3, 1, 2, 6, 8, 7, 0],
    [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5],
    [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
]


def _verhoeff_valid(digits: str) -> bool:
    if len(digits) != 12 or not digits.isdigit() or digits[0] in ("0", "1"):
        return False
    c = 0
    for i, item in enumerate(reversed(digits)):
        c = _VERHOEFF_D[c][_VERHOEFF_P[i % 8][int(item)]]
    return c == 0


@dataclass
class SensitivityResult:
    is_sensitive: bool
    detected_types: List[str] = field(default_factory=list)
    screening_failed: bool = False
    error: str = ""


class SensitiveDataScreener:
    """Local-only sensitive data detector combining Regex validation and Microsoft Presidio."""

    def __init__(self) -> None:
        self._analyzer = None
        if HAS_PRESIDIO:
            try:
                self._analyzer = AnalyzerEngine()
                pan_rec = PatternRecognizer(
                    supported_entity="IN_PAN",
                    patterns=[Pattern("pan", r"\b[A-Z]{5}[0-9]{4}[A-Z]\b", 0.85)],
                )
                api_rec = PatternRecognizer(
                    supported_entity="API_KEY",
                    patterns=[
                        Pattern("openai", r"\bsk-[A-Za-z0-9]{20,}\b", 0.9),
                        Pattern("google", r"\bAIza[0-9A-Za-z\-_]{35}\b", 0.9),
                        Pattern("github", r"\bghp_[A-Za-z0-9]{36}\b", 0.9),
                        Pattern("aws", r"\bAKIA[0-9A-Z]{16}\b", 0.9),
                    ],
                )
                self._analyzer.registry.add_recognizer(pan_rec)
                self._analyzer.registry.add_recognizer(api_rec)
            except Exception:
                # SpaCy model may not be downloaded; custom regex + validation still runs cleanly.
                self._analyzer = None

    def screen(self, text: str) -> SensitivityResult:
        """Screen text locally. Never logs or returns raw sensitive values."""
        if not text or not text.strip():
            return SensitivityResult(is_sensitive=False)

        try:
            found: Set[str] = set()
            lowered = text.lower()
            sample = text[:100_000]  # Bounded for safety

            # 1. Aadhaar (12 digits with Verhoeff OR contextual keyword)
            for m in re.finditer(r"\b([2-9]\d{3})[\s-]?(\d{4})[\s-]?(\d{4})\b", sample):
                digits = m.group(1) + m.group(2) + m.group(3)
                has_ctx = any(k in lowered for k in ("aadhaar", "aadhar", "uidai"))
                if _verhoeff_valid(digits) or has_ctx:
                    found.add("AADHAAR_NUMBER")
                    break

            # 2. PAN Number (India)
            if re.search(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b", sample):
                found.add("PAN_NUMBER")

            # 3. Credit Card (Luhn-validated)
            for m in re.finditer(r"\b(?:\d[ -]*?){13,19}\b", sample):
                digits = re.sub(r"[^0-9]", "", m.group(0))
                if _luhn_valid(digits):
                    found.add("CREDIT_CARD")
                    break

            # 4. Bank Account Details (contextual + IFSC/IBAN/account number)
            has_ifsc = bool(re.search(r"\b[A-Z]{4}0[A-Z0-9]{6}\b", sample))
            has_iban = bool(re.search(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b", sample))
            has_bank_ctx = any(
                k in lowered
                for k in ("bank account", "account number", "acct no", "a/c no", "ifsc", "routing number", "swift code")
            )
            has_acct_digits = bool(re.search(r"\b\d{9,18}\b", sample))
            if has_ifsc or has_iban or (has_bank_ctx and has_acct_digits):
                found.add("BANK_ACCOUNT_DETAILS")

            # 5. Passwords / Credentials
            if re.search(
                r"(?i)\b(password|passwd|pwd|db_pass|secret_key|private_key)\s*[:=]\s*['\"]?[^\s'\"]{4,}",
                sample,
            ):
                found.add("PASSWORD_OR_SECRET")

            # 6. API Keys & Tokens
            api_patterns = [
                r"\bsk-[A-Za-z0-9]{20,}\b",
                r"\bAIza[0-9A-Za-z\-_]{35}\b",
                r"\bghp_[A-Za-z0-9]{36}\b",
                r"\bAKIA[0-9A-Z]{16}\b",
                r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b",
                r"(?i)\b(api_key|apikey|access_token|auth_token|secret_token)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{12,}",
            ]
            if any(re.search(p, sample) for p in api_patterns):
                found.add("API_KEY")

            # 7. Medical Information (requires at least 2 clinical indicators to avoid false positives)
            medical_terms = (
                "patient id",
                "diagnosis",
                "prescription",
                "rx:",
                "hemoglobin",
                "blood group",
                "icd-10",
                "pathology",
                "clinical report",
                "dosage",
                "medical history",
            )
            med_hits = sum(1 for t in medical_terms if t in lowered)
            if med_hits >= 2:
                found.add("MEDICAL_INFORMATION")

            # 8. Personal Identifiers (SSN / Passport / Presidio entities)
            if re.search(r"\b\d{3}-\d{2}-\d{4}\b", sample):
                found.add("SSN_OR_NATIONAL_ID")
            if any(k in lowered for k in ("passport no", "passport number")) and re.search(
                r"\b[A-Z0-9]{6,9}\b", sample
            ):
                found.add("PASSPORT_NUMBER")

            # 9. Microsoft Presidio Analyzer (if available with NLP engine)
            if self._analyzer is not None:
                results = self._analyzer.analyze(
                    text=sample[:25_000],
                    entities=[
                        "CREDIT_CARD",
                        "US_SSN",
                        "IBAN_CODE",
                        "IP_ADDRESS",
                        "MEDICAL_LICENSE",
                        "IN_PAN",
                        "API_KEY",
                    ],
                    language="en",
                    score_threshold=0.65,
                )
                for r in results:
                    if r.entity_type == "CREDIT_CARD":
                        # Verify Luhn to prevent false positives
                        raw = re.sub(r"[^0-9]", "", sample[r.start : r.end])
                        if _luhn_valid(raw):
                            found.add("CREDIT_CARD")
                    else:
                        found.add(r.entity_type)

            return SensitivityResult(is_sensitive=bool(found), detected_types=sorted(found))
        except Exception as exc:
            # Fail-closed: if screening fails, do NOT treat the file as safe.
            return SensitivityResult(
                is_sensitive=True,
                detected_types=["SCREENING_ERROR"],
                screening_failed=True,
                error=f"Sensitivity screening failed: {type(exc).__name__}",
            )
