"""Focused regression checks for structural story contracts and detached coverage."""
import base64
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import build_today_daily_from_desk as daily
from merge_live_into_desk import merge
from publication_coverage import bind_checkpoint, effective_live, validate_editorial
from scheduled_publication_contract import desk_checkpoint_errors
from test_scheduled_publication_v9 import fixture, story
from validate_daily_v3 import validate_story as validate_daily_story
from validate_editorial_v2 import validate_story as validate_editorial_story
from validate_publication_current import rich_story, validate_live
from validate_voice_currentness import publication_state
from today_first_live import (REPO, SCOPE, candidate_live, canonical, hash_bytes, verify_approval)
from today_first_replacement import public_state
from urllib.error import HTTPError


def papers():
    now = datetime.now(timezone.utc)
    live, desk = fixture()
    headline = deepcopy(live["items"][0])
    headline["sourceAggregation"] = "AI_GROUP_SOURCE_HEADLINE_V1"
    for field in ("dek", "summary", "body", "context", "why", "watchNext"):
        headline[field] = ""
    return now, live, desk, headline


def projection():
    now, live, desk, headline = papers()
    live["items"][0] = headline
    raw = json.dumps(live, ensure_ascii=False).encode()
    projected, merged = merge(live, desk, now=now)
    return now, live, raw, bind_checkpoint(raw, projected, merged)


class EditorialContracts(unittest.TestCase):
    def test_valid_headline_and_conventional_story(self):
        _, live, _, headline = papers()
        for check in (validate_editorial_story, validate_daily_story, rich_story):
            check(headline, "headline")
            check(live["items"][0], "full")

    def test_conventional_dek_remains_mandatory(self):
        _, live, _, _ = papers()
        broken = dict(live["items"][0], dek="")
        for check in (validate_editorial_story, validate_daily_story, rich_story):
            with self.assertRaisesRegex((ValueError, SystemExit), "missing dek"):
                check(broken, "full")

    def test_headline_cannot_hide_narrative_or_replace_source(self):
        _, _, _, headline = papers()
        altered = [
            dict(headline, body="unapproved narrative"),
            dict(headline, sources=[{"name":"wrong", "url":headline["sourceUrl"]}]),
            dict(headline, timeLabel="invented clock"),
            dict(headline, sourceUrl="http://example.invalid/news"),
            dict(headline, publishedAt="2099-01-01T00:00:00Z"),
            dict(headline, sourceAggregation="made-up-marker"),
        ]
        for variant in altered:
            for check in (validate_editorial_story, validate_daily_story, rich_story):
                with self.assertRaises(ValueError):
                    check(variant, "headline")

    def test_bound_checkpoint_and_original_currentness(self):
        now, live, raw, desk = projection()
        projected = effective_live(raw, desk, now=now)
        self.assertEqual(projected["items"], live["items"])
        self.assertEqual(desk_checkpoint_errors(projected, desk, now=now), [])
        validate_live({"date":live["date"]}, projected, desk, now=now)
        with self.assertRaisesRegex(SystemExit, "independently current Daily"):
            validate_live({"date":"2000-01-01"}, projected, desk, now=now)

    def test_reject_forged_changed_and_stale_checkpoints(self):
        now, _, raw, desk = projection()
        for bad in [{}, {"publicationCheckpoint": []}, dict(desk, generatedAt="1999"),
                    dict(desk, date="1999-02-01")]:
            with self.assertRaisesRegex(ValueError, "MISMATCHED"):
                effective_live(raw, bad, now=now)
        with self.assertRaisesRegex(ValueError, "MISMATCHED"):
            effective_live(raw + b"\n", desk, now=now)
        with self.assertRaisesRegex(ValueError, "UNVERIFIED"):
            effective_live(raw, desk, now=now + timedelta(hours=36))
        desk["publicationCheckpoint"]["coverage"]["footballGateMet"] = False
        with self.assertRaisesRegex(ValueError, "UNVERIFIED"):
            effective_live(raw, desk, now=now)

    def test_daily_and_voice_consume_the_same_pair_read_only(self):
        now, live, raw, desk = projection()
        original_cwd = Path.cwd()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            live_path = data / "live.json"
            desk_path = data / "desk-latest.json"
            live_path.write_bytes(raw)
            desk_bytes = json.dumps(desk).encode()
            desk_path.write_bytes(desk_bytes)
            (data / "latest.json").write_text('{"date":"2000-01-01"}')
            try:
                os.chdir(root)
                self.assertTrue(publication_state()[0])
                with patch.object(daily, "DATA", data), \
                        patch.object(daily, "desk_checkpoint_errors", wraps=desk_checkpoint_errors) as gate:
                    # Fixture prose need not meet downstream production Daily selection.
                    try:
                        daily.build(now=now)
                    except SystemExit as failure:
                        self.assertNotIn("DAILY_SCHEDULED_LIVE_DESK_CHECKPOINT_HOLD", str(failure))
                    gate.assert_called_once()
                    self.assertEqual(gate.call_args.args[0]["coverage"]["status"], "COMPLETE")
                desk_path.write_text("{}")
                self.assertFalse(publication_state()[0])
                with patch.object(daily, "DATA", data):
                    with self.assertRaisesRegex(SystemExit, "DAILY_SCHEDULED_LIVE_DESK_CHECKPOINT_HOLD"):
                        daily.build(now=now)
                desk_path.write_bytes(desk_bytes)
                with patch("validate_editorial_v2.main", return_value=0):
                    self.assertEqual(validate_editorial(live_path, desk_path), 0)
                self.assertEqual(live_path.read_bytes(), raw)
                self.assertEqual(desk_path.read_bytes(), desk_bytes)
            finally:
                os.chdir(original_cwd)

    def test_live_only_requires_fresh_source_and_exact_core_approval(self):
        # Fixed same-day clock; nothing from these fixtures is a publication input.
        now = datetime(2026, 7, 19, 4, tzinfo=timezone.utc)
        when = now - timedelta(minutes=5)
        live, _ = fixture()
        article = story("world", 0, when)
        live.update(date="2026-07-19", lastUpdated=when.isoformat(), items=[article],
                    leadId=article["id"], newCount=1)
        raw = canonical(live)
        self.assertEqual(candidate_live(raw, now=now)["items"], [article])
        with self.assertRaisesRegex(ValueError, "freshness window"):
            candidate_live(raw, now=now + timedelta(minutes=100))

        stale_time = (now - timedelta(hours=25)).isoformat()
        carried = dict(article, publishedAt=stale_time)
        with self.assertRaises(ValueError):
            candidate_live(canonical(dict(live, items=[carried])), now=now)

        candidate, baseline = "1"*40, "2"*40
        claims = {"scope": SCOPE, "repository": REPO, "actor": "CANTONESE_EIC",
                  "decision": "APPROVE_LIVE_PAGES", "candidateCommit": candidate,
                  "siteBaseCommit": baseline, "draftSha256": hash_bytes(raw),
                  "issuedAt": when.isoformat(), "expiresAt": (now + timedelta(minutes=5)).isoformat()}
        with TemporaryDirectory() as folder:
            key, message = Path(folder) / "key.pem", Path(folder) / "message"
            message.write_bytes(canonical(claims))
            subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(key)],
                           check=True, capture_output=True)
            der = subprocess.check_output(["openssl", "pkey", "-in", str(key), "-pubout", "-outform", "DER"])
            signature = subprocess.check_output(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey",
                                                str(key), "-in", str(message)])
        pin = base64.b64encode(der[-32:]).decode()
        envelope = base64.b64encode(canonical({"claims": claims, "signature": base64.b64encode(signature).decode()})).decode()
        self.assertEqual(verify_approval(envelope, pin, raw, candidate, baseline, now), when)
        for draft, stage, site in ((raw + b" ", candidate, baseline), (raw, "3"*40, baseline),
                                   (raw, candidate, "3"*40)):
            with self.subTest(stage=stage, site=site), self.assertRaisesRegex(ValueError, "exact input"):
                verify_approval(envelope, pin, draft, stage, site, now)
        with self.assertRaisesRegex(ValueError, "expired"):
            verify_approval(envelope, pin, raw, candidate, baseline, now + timedelta(minutes=6))

    def test_replacement_baseline_requires_404_and_exact_public_bytes(self):
        receipt = "data/publication-build-receipt.json"
        served = "live.html"
        def read(name):
            if name == receipt:
                raise HTTPError(name, 404, "test only", {}, None)
            return b"served Live"
        pin = public_state(read, receipt, [served], canonical=canonical)
        self.assertEqual(pin, hash_bytes(canonical({served: hash_bytes(b"served Live")})))
        with self.assertRaisesRegex(ValueError, "normal base path"):
            public_state(lambda name: b"receipt present", receipt, [served], canonical=canonical)
        def changed(name):
            return read(name) if name == receipt else b"changed"
        self.assertNotEqual(pin, public_state(changed, receipt, [served], canonical=canonical))



if __name__ == "__main__":
    unittest.main()
