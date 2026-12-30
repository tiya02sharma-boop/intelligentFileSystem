"""Automated test suite for Intelligent Auto-Categorization (all 10 required scenarios)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

import fitz  # PyMuPDF
from docx import Document

# Ensure nlp/ is on sys.path
NLP_DIR = str(Path(__file__).resolve().parent)
if NLP_DIR not in sys.path:
    sys.path.insert(0, NLP_DIR)

import app as nlp_app  # noqa: E402
from database import CategoryDatabase  # noqa: E402
from classifier import EmbeddingClassifier  # noqa: E402


def _make_pdf(path: Path, text: str) -> None:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    doc.save(str(path))
    doc.close()


def _make_docx(path: Path, paragraphs: list[str]) -> None:
    doc = Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    doc.save(str(path))


class TestAutoCategorization(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.auth_dir = Path(cls.tmpdir.name) / "authorized"
        cls.unauth_dir = Path(cls.tmpdir.name) / "unauthorized"
        cls.auth_dir.mkdir()
        cls.unauth_dir.mkdir()

        cls.db_path = str(Path(cls.tmpdir.name) / "test_categories.db")
        nlp_app.db = CategoryDatabase(db_path=cls.db_path)
        nlp_app.classifier = EmbeddingClassifier(nlp_app.db)
        nlp_app.classifier.get_model()
        nlp_app.AUTHORIZED_ROOTS.clear()
        nlp_app.AUTHORIZED_ROOTS.append(str(cls.auth_dir.resolve()))
        # Use slightly more permissive auto_threshold if needed? No, test with default 0.65 / 0.40!

    @classmethod
    def tearDownClass(cls) -> None:
        nlp_app.watcher.stop()
        cls.tmpdir.cleanup()

    def setUp(self) -> None:
        nlp_app.db.update_settings(
            {
                "privacy_mode": "smart",
                "personalization_enabled": False,
                "auto_threshold": 0.65,
                "margin_threshold": 0.10,
                "review_threshold": 0.40,
            }
        )

    def test_01_pdf_dsa_meaningless_name(self) -> None:
        p = self.auth_dir / "document123.pdf"
        _make_pdf(
            p,
            "Binary Search Trees, AVL Trees, and Graph Algorithms. "
            "Breadth-first search (BFS), depth-first search (DFS), Dijkstra shortest path algorithm, "
            "time complexity O(V + E), dynamic programming, linked lists, stacks, and queues.",
        )
        rec = nlp_app.categorize_single_file(str(p))
        self.assertEqual(rec["category"], "Academics")
        self.assertEqual(rec["subcategory"], "Data Structures and Algorithms")
        self.assertIn(rec["classification_status"], ("auto_categorized", "needs_review"))
        self.assertTrue(p.exists())  # Virtual categorization: original file untouched

    def test_02_docx_resume_meaningless_name(self) -> None:
        p = self.auth_dir / "abc.docx"
        _make_docx(
            p,
            [
                "CURRICULUM VITAE - Software Engineer",
                "Education: B.Tech in Computer Science and Engineering, 2022 - 2026.",
                "Work Experience: Software Engineering Intern at TechCorp. Built REST APIs and microservices.",
                "Technical Skills: Python, C++, SQL, Git. Achievements: Dean's List, Hackathon Winner.",
            ],
        )
        rec = nlp_app.categorize_single_file(str(p))
        self.assertEqual(rec["category"], "Career")
        self.assertEqual(rec["subcategory"], "Resumes")

    def test_03_pdf_machine_learning(self) -> None:
        p = self.auth_dir / "final_v2.pdf"
        _make_pdf(
            p,
            "Supervised and Unsupervised Machine Learning. "
            "Linear regression, logistic regression, decision trees, random forests, support vector machines (SVM), "
            "k-means clustering, PCA dimensionality reduction, cross-validation, and feature engineering in scikit-learn.",
        )
        rec = nlp_app.categorize_single_file(str(p))
        self.assertEqual(rec["category"], "Academics")
        self.assertEqual(rec["subcategory"], "Machine Learning")

    def test_04_sensitive_identifiers_flagged(self) -> None:
        p = self.auth_dir / "notes_private.txt"
        p.write_text(
            "Synthetic test identifiers:\n"
            "PAN: ABCDE1234F\n"
            "API_KEY: sk-test1234567890abcdefghijklmnop\n",
            encoding="utf-8",
        )
        rec = nlp_app.categorize_single_file(str(p))
        self.assertTrue(rec["sensitive_flag"])
        self.assertEqual(rec["classification_status"], "sensitive_pending")
        self.assertIn("PAN_NUMBER", rec["sensitive_types"])
        self.assertIn("API_KEY", rec["sensitive_types"])

    def test_05_empty_file(self) -> None:
        p = self.auth_dir / "empty_doc.txt"
        p.write_text("", encoding="utf-8")
        rec = nlp_app.categorize_single_file(str(p))
        self.assertIn(rec["classification_status"], ("uncategorized", "needs_review"))

    def test_06_corrupted_file(self) -> None:
        p = self.auth_dir / "broken.pdf"
        p.write_bytes(b"%PDF-1.4\nnot-a-valid-pdf-stream-corrupted-bytes\x00\xff")
        rec = nlp_app.categorize_single_file(str(p))
        self.assertEqual(rec["classification_status"], "error")
        self.assertTrue(rec["error_message"])

    def test_07_unauthorized_file_blocked(self) -> None:
        p = self.unauth_dir / "secret.txt"
        p.write_text("Machine learning neural networks and secret notes.", encoding="utf-8")
        rec = nlp_app.categorize_single_file(str(p), enforce_path_auth=True)
        self.assertEqual(rec["classification_status"], "error")
        self.assertIn("Unauthorized", rec["error_message"])

    def test_08_irrelevant_filename_content_wins(self) -> None:
        p = self.auth_dir / "vacation_beach_photo_99.txt"
        p.write_text(
            "Invoice Number: INV-2026-8841\n"
            "Tax Invoice for Cloud Hosting Services. Subtotal: $400.00, GST: $72.00, Total Amount Due: $472.00.\n"
            "Payment Terms: Net 30 days. Purchase Order #PO-991.",
            encoding="utf-8",
        )
        rec = nlp_app.categorize_single_file(str(p))
        self.assertEqual(rec["category"], "Finance")
        self.assertEqual(rec["subcategory"], "Invoices")

    def test_09_manual_correction_preserved(self) -> None:
        p = self.auth_dir / "manual_test.txt"
        p.write_text("Lecture notes on binary trees and graphs.", encoding="utf-8")
        rec = nlp_app.categorize_single_file(str(p))
        nlp_app.submit_feedback(
            nlp_app.FeedbackInput(file_id=rec["file_id"], category_id="projects-reports")
        )
        # Re-run scan without force -> manual override must be preserved
        rec2 = nlp_app.categorize_single_file(str(p))
        self.assertTrue(rec2["user_correction_flag"])
        self.assertEqual(rec2["classification_status"], "manual_override")
        self.assertEqual(rec2["category"], "Projects")
        self.assertEqual(rec2["subcategory"], "Project Reports")

    def test_10_unchanged_file_not_reprocessed(self) -> None:
        p = self.auth_dir / "unchanged.txt"
        p.write_text("C++ templates, std::vector, pointers, and #include <iostream>.", encoding="utf-8")
        rec1 = nlp_app.categorize_single_file(str(p))
        ts1 = rec1["last_classification_ts"]
        rec2 = nlp_app.categorize_single_file(str(p))
        ts2 = rec2["last_classification_ts"]
        self.assertEqual(ts1, ts2)

    def test_11_privacy_modes_restricted_and_metadata(self) -> None:
        p = self.auth_dir / "privacy_check.txt"
        p.write_text("Patient ID: 9912. Diagnosis: Acute bronchitis. Rx: Amoxicillin 500mg.", encoding="utf-8")

        nlp_app.db.update_settings({"privacy_mode": "restricted"})
        rec_r = nlp_app.categorize_single_file(str(p), force=True)
        self.assertEqual(rec_r["classification_status"], "restricted")

        nlp_app.db.update_settings({"privacy_mode": "metadata_only"})
        rec_m = nlp_app.categorize_single_file(str(p), force=True)
        self.assertEqual(rec_m["privacy_mode"], "metadata_only")
        self.assertFalse(rec_m["sensitive_flag"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
