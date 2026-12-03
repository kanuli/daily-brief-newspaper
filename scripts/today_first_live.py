"""Prepare an explicitly Core-authorized Live-only Pages artifact."""
import argparse
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import time
import urllib.error
import urllib.request

import build_static_news_fallback as renderer
import live_public_snapshot as public_snapshot
from desk_freshness_policy import HKT, PUBLIC_DESK_FRESHNESS_HOURS, current_daily_dates, routed_slugs
from merge_live_into_desk import DESK_LABELS, live_coverage_diagnostics
from pages_publication_receipt import FILES as RECEIPT_FILES, RECEIPT as PAGES_RECEIPT, build as build_receipt, tracked_vocabulary, vocab_stamp
from scheduled_publication_contract import CONTRACT, publisher_errors, stamp
from verified_draft_pending import locator_only_url
from today_first_replacement import plan as plan_replacement
from today_first_replacement import public_state as replacement_public_state, stage as stage_replacement

SCOPE = "AI_GROUP_CORE_LIVE_PAGES_RELEASE_V1"
PUBLIC_BASE_SCOPE = "AI_GROUP_CORE_LIVE_PAGES_SNAPSHOT_RELEASE_V1"
PUBLIC_BASE_MANIFEST = Path("config/newsroom-pages-public-baseline.json")
PUBLIC_BASE_ARCHIVE = Path("config/newsroom-pages-public-baseline-archive.json")
REPO = "kanuli/daily-brief-newspaper"
SITE = "https://kanuli.github.io/daily-brief-newspaper/"
CANDIDATE = "data/scheduled-live-candidate.json"
LIVE = "data/live.json"
MAX_DRAFT = 1_048_576
LIVE_OUTPUTS = {LIVE, "live.html", PAGES_RECEIPT}
REPLACEMENT_READBACK = (*RECEIPT_FILES, "data/stocks-latest.json", "stocks.html")
CLAIMS = {"scope", "repository", "actor", "decision", "candidateCommit", "siteBaseCommit",
          "draftSha256", "issuedAt", "expiresAt"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def hash_bytes(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def strict_json(raw):
    def pairs(rows):
        result = {}
        for key, val in rows:
            require(key not in result, "duplicate JSON key")
            result[key] = val
        return result
    return json.loads(raw, object_pairs_hook=pairs)


def verify_ed25519(public, message, signature, *, openssl):
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        pass
    else:
        try:
            Ed25519PublicKey.from_public_bytes(public).verify(signature, message)
        except InvalidSignature as exc:
            raise ValueError("invalid Core approval signature") from exc
        return
    # OpenSSL 3 verification for runners without the Python binding.
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        # RFC 8410 SubjectPublicKeyInfo for a provisioned existing Core key.
        key, msg, sig = [root / name for name in ("key.der", "claims", "sig")]
        key.write_bytes(bytes.fromhex("302a300506032b6570032100") + public)
        msg.write_bytes(message)
        sig.write_bytes(signature)
        p = subprocess.run([openssl, "pkeyutl", "-verify", "-pubin", "-keyform", "DER",
                            "-inkey", str(key), "-rawin", "-in", str(msg), "-sigfile", str(sig)],
                           timeout=10, capture_output=True)
        require(p.returncode == 0, "invalid Core approval signature")


def verify_approval(token, pin, raw, candidate, site_base, now, *, openssl="openssl", public_baseline=None, published_commit=None):
    require(bool(token and pin), "CORE_LIVE_APPROVAL_UNAVAILABLE")
    require(len(token) <= 4096 and len(pin) <= 88, "approval exceeds size bounds")
    envelope = strict_json(base64.b64decode(token, validate=True))
    require(isinstance(envelope, dict) and set(envelope) == {"claims", "signature"}, "invalid approval envelope")
    claims = envelope["claims"]
    expected = CLAIMS if public_baseline is None else CLAIMS | {"publicBaselineSha256"}
    if published_commit is not None:
        require(public_baseline is not None and re.fullmatch(r"[a-f0-9]{40}", published_commit),
                "invalid scoped publication commit")
        expected = expected | {"publishedCommit"}
    scope = SCOPE if public_baseline is None else PUBLIC_BASE_SCOPE
    require(isinstance(claims, dict) and set(claims) == expected, "unrecognized Core release claims")
    require((claims["scope"], claims["repository"], claims["actor"], claims["decision"]) ==
            (scope, REPO, "CANTONESE_EIC", "APPROVE_LIVE_PAGES"), "wrong approval authority or scope")
    if public_baseline is not None:
        require(claims["publicBaselineSha256"] == public_baseline, "approval does not bind the public baseline")
    require((claims["candidateCommit"], claims["siteBaseCommit"], claims["draftSha256"]) ==
            (candidate, site_base, hash_bytes(raw)), "approval does not bind the exact input and site base")
    if published_commit is not None:
        require(claims["publishedCommit"] == published_commit, "approval does not bind the published commit")
    issued, expires = stamp(claims["issuedAt"]), stamp(claims["expiresAt"])
    require(issued <= now < expires and expires - issued <= timedelta(minutes=30), "invalid or expired Core approval")
    public = base64.b64decode(pin, validate=True)
    signature = base64.b64decode(envelope["signature"], validate=True)
    require(len(public) == 32 and len(signature) == 64, "invalid Ed25519 public key or signature")
    verify_ed25519(public, canonical(claims), signature, openssl=openssl)
    return issued


def candidate_live(raw, *, now):
    require(0 < len(raw) <= MAX_DRAFT, "Live payload size outside bounds")
    live = strict_json(raw)
    require(isinstance(live, dict) and live.get("publicationContract") == CONTRACT, "scheduled Live contract required")
    require(live.get("date") == now.astimezone(HKT).date().isoformat(), "Live must use today's Hong Kong date")
    errors = publisher_errors(live, now=now)
    require(not errors, "Live candidate rejected: " + "; ".join(errors))
    require(now - stamp(live["lastUpdated"]) <= timedelta(minutes=90), "Live candidate exceeds freshness window")
    for item in live["items"]:
        limit = min(PUBLIC_DESK_FRESHNESS_HOURS[desk] for desk in item["deskSlugs"])
        require(now - stamp(item["publishedAt"]) <= timedelta(hours=limit), "original source no longer fresh")
        require(not locator_only_url(item["sourceUrl"]), "original publisher article required")
        labels = {label.casefold(): desk for desk, label in DESK_LABELS.items()}
        labels.update({desk: desk for desk in DESK_LABELS}, finance="market-economy")
        require(all(labels.get(item[k].strip().casefold(), item["desk"]) == item["desk"]
                    for k in ("section", "sectionLabel")), "editorial section contradicts the primary desk")
        if item["desk"] in {"football", "manchester-united", "manga-anime"}:
            copy_evidence = {k: item[k] for k in ("id", "title", "dek", "summary")}
            require(item["desk"] in routed_slugs(copy_evidence), "specialist route not established by the article")
    # This is publisher input, not a completed Rolling Desk checkpoint.
    require(not live.get("coverage") and isinstance(live.get("coverage", {}), dict),
            "candidate must not assert Rolling Desk coverage")
    return live


def diagnostics(live, *, daily, desk, stock, now):
    dates = current_daily_dates(now=now)
    try:
        stock_at = stamp(stock.get("generatedAt"))
        stock_recent = timedelta(0) <= now - stock_at <= timedelta(hours=24)
    except (TypeError, ValueError, AttributeError):
        stock_recent = False
    result = {"daily": "CURRENT_DATE" if daily.get("date") in dates else "STALE_OR_MISSING",
              "stock": "RECENT_TIMESTAMP" if stock_recent else "STALE_OR_MISSING",
              "desk": "NOT_VERIFIED", "coverage": None}
    if not isinstance(desk.get("desks"), dict):
        return result
    try:
        coverage = live_coverage_diagnostics(live, desk, now=now)
        result["coverage"] = coverage
        result["desk"] = "COMPLETE_PROJECTION" if coverage["status"] == "COMPLETE" else "STALE_OR_INCOMPLETE"
    except (SystemExit, ValueError, TypeError, AttributeError):
        result["desk"] = "INVALID_EXISTING_DESK"
    return result


def prepare(site, raw, *, token, pin, candidate, site_base, current_public, now, openssl="openssl",
            public_baseline=None, published_commit=None):
    live = candidate_live(raw, now=now)
    issued = verify_approval(token, pin, raw, candidate, site_base, now, openssl=openssl,
                             public_baseline=public_baseline, published_commit=published_commit)
    require(stamp(live["lastUpdated"]) <= issued, "Core approved before edition was produced")
    if current_public == raw:
        return {"decision": "ALREADY_PUBLIC", "draftSha256": hash_bytes(raw)}
    historical_errors = []
    try:
        old = strict_json(current_public)
        old_at = stamp(old.get("lastUpdated")) if isinstance(old, dict) and old.get("lastUpdated") else None
        if isinstance(old, dict) and isinstance(old.get("items"), list):
            historical_errors = [str(item.get("id", "")) for item in old["items"]
                                 if isinstance(item, dict) and not item.get("timeLabel")]
    except (ValueError, TypeError, AttributeError):
        old = {}
        old_at = None  # bad historical input is not reused as today's candidate
    require(old_at is None or stamp(live["lastUpdated"]) > old_at, "would replace a newer or same-edition Live")
    def material(items):
        return sorted(canonical({k: item.get(k) for k in ("id", "sourceUrl", "title", "body", "publishedAt")})
                      for item in items if isinstance(item, dict))
    if (isinstance(old, dict) and old.get("date") == live["date"] and not historical_errors
            and isinstance(old.get("items"), list) and material(old["items"]) == material(live["items"])):
        # Only a valid previously published Live can make a correction redundant.
        # An older malformed artifact is not a substitute for the independent candidate.
        try:
            previously_valid = old.get("publicationContract") == CONTRACT and not publisher_errors(old, now=now)
        except (KeyError, TypeError, ValueError):
            previously_valid = False
        if previously_valid:
            return {"decision": "NO_MATERIAL_CHANGE", "draftSha256": hash_bytes(raw)}
    def load(name):
        try:
            row = strict_json((site / name).read_bytes())
            return row if isinstance(row, dict) else {}
        except (OSError, ValueError):
            return {}
    checks = diagnostics(live, daily=load("data/latest.json"), desk=load("data/desk-latest.json"),
                         stock=load("data/stocks-latest.json"), now=now)
    checks["historicalLiveMissingTimeLabel"] = historical_errors
    root = renderer.ROOT
    renderer.ROOT = site
    try:
        renderer.build_live(live)
    finally:
        renderer.ROOT = root
    rendered = (site / "live.html").read_bytes()
    require(all(renderer.esc(item["title"]).encode() in rendered for item in live["items"]), "Live HTML missing article")
    (site / LIVE).write_bytes(raw)
    require((site / LIVE).read_bytes() == raw, "completed artifact changed approved Live bytes")
    return {"decision": "READY", "draftSha256": hash_bytes(raw), "liveHtmlSha256": hash_bytes(rendered),
            "previousPublicLiveSha256": hash_bytes(current_public), "diagnostics": checks}


def git(*args):
    return subprocess.check_output(["git", *args], timeout=40)


def public_bytes(name, *, byte_limit=None):
    limit = 16 * MAX_DRAFT if name == "data/desk-latest.json" else 4 * MAX_DRAFT
    if byte_limit is not None:
        require(type(byte_limit) is int and 0 < byte_limit <= public_snapshot.MAX_FILE,
                "invalid approved Pages file bound")
        limit = byte_limit
    request = urllib.request.Request(SITE + name, headers={"Cache-Control": "no-cache"})
    with urllib.request.urlopen(request, timeout=15) as response:
        require(response.geturl() == SITE + name, "unexpected Pages readback redirect")
        raw = response.read(limit + 1)
    require(len(raw) <= limit, "Pages readback exceeds bounds")
    return raw


def reviewed_public_reader(plan, *, files=None):
    """Read with the approved per-file bound, retaining the legacy limit elsewhere."""
    def read(name):
        expected = (plan["files"] if files is None else files).get(name)
        return public_bytes(name, byte_limit=expected["size"]) if expected else public_bytes(name)
    return read


def live_base_receipt(raw, commit):
    receipt = strict_json(raw)
    require(isinstance(receipt, dict) and receipt.get("schema") in {"PUBLICATION_BUILD_RECEIPT_V1", "PUBLICATION_BUILD_RECEIPT_V2"}
            and receipt.get("sourceCommit") == commit, "published Pages base does not match the approved commit")
    for key in ("runId", "runAttempt"):
        require(isinstance(receipt.get(key), str) and re.fullmatch(r"[1-9][0-9]*", receipt[key]),
                "invalid base Pages run identity")
    files = receipt.get("files")
    require(isinstance(files, dict) and set(RECEIPT_FILES) <= files.keys()
            and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in files.values()),
            "invalid base Pages content receipt")
    additional = files.keys() - set(RECEIPT_FILES)
    if receipt["schema"] == "PUBLICATION_BUILD_RECEIPT_V2":
        require(2 <= len(additional) <= 1500 and "data/vocab/latest.json" in additional,
                "invalid base Pages vocabulary inventory")
        for name in additional:
            vocab_stamp(name)
    else:
        require(not additional, "legacy base Pages receipt contains unexpected paths")
    require(isinstance(receipt.get("builderCommit",commit),str)
            and re.fullmatch(r"[0-9a-f]{40}",receipt.get("builderCommit",commit)),
            "invalid base Pages builder identity")
    return receipt


def extract_base(site, archive_path):
    # Pages publishes its built tar, not the source Git tree. Never restore a
    # tracked tree over the output of a build, including non-Live prerenders.
    with tarfile.open(archive_path, "r:") as archive:
        names = set()
        total = 0
        for entry in archive:
            if entry.name == "." and entry.isdir():
                continue
            name = entry.name[2:] if entry.name.startswith("./") else entry.name
            parts = name.split("/")
            require(not PureWindowsPath(name).drive and "\\" not in name and ":" not in name
                    and all(part.casefold() not in {"", ".", "..", ".git", ".github", ".env"}
                            and not part.casefold().startswith(".env.") for part in parts)
                    and (entry.isfile() or entry.isdir()) and name.casefold() not in names,
                    "unsafe Pages artifact entry")
            names.add(name.casefold())
            require(len(names) <= 20_000, "Pages base artifact exceeds file limit")
            dest = site.joinpath(*parts)
            if entry.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            total += entry.size
            require(total <= 1024 ** 3, "Pages base artifact exceeds size limit")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(entry) as source, dest.open("xb") as out:
                shutil.copyfileobj(source, out)


def validate_base(site, raw_receipt, commit, *, read_public):
    require((site / PAGES_RECEIPT).read_bytes() == raw_receipt, "artifact and public Pages receipts differ")
    receipt = live_base_receipt(raw_receipt, commit)
    for name, expected in receipt["files"].items():
        require(hash_bytes((site / name).read_bytes()) == expected
                and hash_bytes(read_public(name)) == expected, f"Pages base content mismatch: {name}")
    for name in ("data/stocks-latest.json", "stocks.html"):
        require((site / name).read_bytes() == read_public(name), f"Pages base content mismatch: {name}")
    return (site / LIVE).read_bytes()


def preserved_site_hash(site):
    manifest = {}
    for path in sorted(site.rglob("*")):
        name = path.relative_to(site).as_posix()
        require(not path.is_symlink(), "unexpected symlink in Pages site")
        if path.is_file() and name not in LIVE_OUTPUTS:
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            manifest[name] = digest.hexdigest()
    return hash_bytes(canonical(manifest))


def snapshot_plan(site_base):
    require(os.environ.get("LIVE_PUBLIC_BASE_ENABLED") == "true", "public Pages baseline rollout is disabled")
    pin = os.environ.get("LIVE_PUBLIC_BASE_SHA256", "")
    with PUBLIC_BASE_MANIFEST.open("rb") as src:
        raw = src.read(256 * 1024 + 1)
    archive_raw = None
    if PUBLIC_BASE_ARCHIVE.exists():
        with PUBLIC_BASE_ARCHIVE.open("rb") as src:
            archive_raw = src.read(256 * 1024 + 1)
    plan = public_snapshot.reviewed(raw, sha_pin=pin, commit=site_base, repo=REPO,
                                    receipt=PAGES_RECEIPT, required=REPLACEMENT_READBACK, parse=strict_json,
                                    archive_raw=archive_raw)
    require(plan["schema"] == public_snapshot.SCOPED, "public snapshot rollout requires the complete scoped schema")
    return pin, plan


def prior_scoped_receipt(site_base, pin, raw):
    row = live_base_receipt(raw, site_base)
    require(row["schema"] == "PUBLICATION_BUILD_RECEIPT_V2" and row.get("publicBaselineSha256") == pin
            and row.get("siteBaseCommit") == site_base
            and all(re.fullmatch(r"[a-f0-9]{40}", row.get(k, ""))
                    for k in ("publishedCommit", "builderCommit", "liveCandidateCommit")),
            "public receipt is not a prior scoped deployment")
    require(row.get("liveDraftSha256") == row["files"][LIVE], "prior live receipt hash mismatch")
    return row


def verify_scoped_origin(row):
    run_id, attempt = row["runId"], row["runAttempt"]
    endpoint = f"repos/{REPO}/actions/runs/{run_id}"
    def api(route):
        reply = subprocess.run(["gh", "api", route], capture_output=True, check=False, timeout=20)
        require(reply.returncode == 0 and 0 < len(reply.stdout) <= 1048576,
                "prior Pages run cannot be independently verified")
        return strict_json(reply.stdout)
    run = api(endpoint + f"/attempts/{attempt}")
    require(run.get("id") == int(run_id) and run.get("run_attempt") == int(attempt)
            and run.get("status") == "completed" and run.get("conclusion") == "success"
            and run.get("event") == "workflow_dispatch" and run.get("head_branch") == "main"
            and run.get("repository", {}).get("full_name") == REPO
            and run.get("path") == ".github/workflows/pages.yml"
            and run.get("head_sha") == row["builderCommit"], "prior Pages run identity or result differs")
    received = api(endpoint + "/artifacts?per_page=50")
    require(any(a.get("name") == "github-pages" and (a.get("size_in_bytes") or 0) > 0
                for a in received.get("artifacts", [])), "prior Pages artifact evidence missing")
    return hash_bytes(git("show", f"{row['publishedCommit']}:{LIVE}")) == row["liveDraftSha256"]


def snapshot_public_state(plan, site_base, pin, *, output=None, read=public_bytes, origin=verify_scoped_origin):
    """Use the approved bootstrap or the exact verified continuation of that scope."""
    try:
        raw = read(PAGES_RECEIPT)
    except urllib.error.HTTPError as failure:
        if failure.code != 404:
            raise
        reader = reviewed_public_reader(plan) if read is public_bytes else read
        public_snapshot.checked_public(plan, reader, output=output)
        return None
    row = prior_scoped_receipt(site_base, pin, raw)
    require(origin(row), "prior published Git Live differs")
    staged = public_snapshot.staged_files(plan)
    stable = {k: v for k, v in staged.items() if k not in LIVE_OUTPUTS}
    require(all(name in staged and (name in LIVE_OUTPUTS or item == staged[name]["sha256"])
                for name, item in row["files"].items()), "prior receipt diverges from reviewed non-Live bytes")
    reader = reviewed_public_reader(plan, files=stable) if read is public_bytes else read
    public_snapshot.checked_public(plan, reader, output=output, paths=stable,
                                    absent=[name for name in plan["absent"] if name != PAGES_RECEIPT])
    for name in (LIVE, "live.html"):
        current = read(name)
        require(hash_bytes(current) == row["files"][name], "prior public Live does not match V2")
        if output is not None:
            with (output / name).open("xb") as stream:
                stream.write(current)
    require(read(PAGES_RECEIPT) == raw, "prior public receipt moved")
    return hash_bytes(raw)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("base", "prepare", "check", "verify"))
    args = parser.parse_args()
    if args.operation == "verify":
        receipt = strict_json(Path(os.environ["RUNNER_TEMP"], "today-first-result.json").read_bytes())
        for attempt in range(8):
            try:
                if (hash_bytes(public_bytes(PAGES_RECEIPT)) == receipt["pagesReceiptSha256"]
                        and hash_bytes(public_bytes(LIVE)) == receipt["draftSha256"]
                        and hash_bytes(public_bytes("live.html")) == receipt["liveHtmlSha256"]):
                    if "publicBaselineSha256" in receipt:
                        baseline, plan = snapshot_plan(receipt["siteBaseCommit"])
                        require(baseline == receipt["publicBaselineSha256"], "verified baseline pin differs")
                        expected = {name: value for name, value in public_snapshot.staged_files(plan).items()
                                    if name not in LIVE_OUTPUTS}
                        missing = [name for name in plan["absent"] if name != PAGES_RECEIPT]
                        public_snapshot.checked_public(plan, reviewed_public_reader(plan, files=expected),
                                                        paths=expected, absent=missing)
                    print("TODAY_FIRST_PUBLIC_LIVE_MATCH", receipt["draftSha256"])
                    return
            except (OSError, ValueError):
                pass
            if attempt < 7:
                time.sleep(3)
        raise ValueError("public Live bytes or HTML did not match approval")
    candidate, site_base = os.environ["LIVE_CANDIDATE_COMMIT"], os.environ["LIVE_SITE_BASE_COMMIT"]
    require(all(re.fullmatch(r"[a-f0-9]{40}", v) for v in (candidate, site_base)), "exact commits required")
    runner = Path(os.environ["RUNNER_TEMP"])
    site = runner / "today-first-site"
    base_path = runner / "today-first-base-receipt.json"
    now = datetime.now(timezone.utc)
    base_mode = os.environ.get("LIVE_BASE_MODE", "existing")
    require(base_mode in {"existing", "replacement", "public-snapshot"}, "unknown Pages base mode")
    replacement = base_mode == "replacement"
    base_pin, snapshot = snapshot_plan(site_base) if base_mode == "public-snapshot" else (None, None)
    if replacement:
        require(os.environ.get("LIVE_REPLACEMENT_ENABLED") == "true"
                and os.environ.get("LIVE_REPLACEMENT_SOURCE") == site_base,
                "separately approved replacement baseline is not enabled")
    token, pin = os.environ.get("LIVE_CORE_APPROVAL"), os.environ.get("LIVE_CORE_PUBLIC_KEY")
    token_pin = os.environ.get("LIVE_APPROVAL_SHA256", "")
    if args.operation in {"prepare", "check"}:
        require(bool(token and re.fullmatch(r"[a-f0-9]{64}", token_pin))
                and hash_bytes(token.encode("ascii")) == token_pin, "protected Core approval digest mismatch")
    published = os.environ.get("LIVE_PUBLISHED_COMMIT") if snapshot is not None else None
    if snapshot is not None and args.operation in {"prepare", "check"}:
        require(bool(published and re.fullmatch(r"[a-f0-9]{40}", published)),
                "scoped Pages publication commit is required")
        require(published.encode("ascii") in git("rev-list", "--first-parent", "HEAD").splitlines(),
                "authorized publication commit is not on the workflow builder first-parent chain")
        require(git("rev-parse", f"{published}:{LIVE}") == git("rev-parse", f"HEAD:{LIVE}")
                == git("rev-parse", f"{candidate}:{CANDIDATE}"), "published Live blob changed")
        if args.operation == "check":
            git("fetch", "--no-tags", "origin", "refs/heads/main")
            require(published.encode("ascii") in git("rev-list", "--first-parent", "FETCH_HEAD").splitlines()
                    and git("rev-parse", f"FETCH_HEAD:{LIVE}") == git("rev-parse", f"{published}:{LIVE}"),
                    "main Live changed before scoped deployment")
    if args.operation == "base":
        require(base_mode == "existing", "Pages artifact recovery only applies to the existing base")
        try:
            raw_receipt = public_bytes(PAGES_RECEIPT)
        except OSError as exc:
            raise ValueError("PAGES_BASE_RECEIPT_UNAVAILABLE_HOLD") from exc
        base = live_base_receipt(raw_receipt, site_base)
        base_path.write_bytes(raw_receipt)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write(f"run_id={base['runId']}\nrun_attempt={base['runAttempt']}\n")
            out.write(f"builder_commit={base.get('builderCommit',site_base)}\n")
        return
    if args.operation == "check":
        raw = (site / LIVE).read_bytes()
        receipt = strict_json((runner / "today-first-result.json").read_bytes())
        candidate_live(raw, now=now)  # recheck HKT midnight and source freshness before deploy
        verify_approval(token, pin, raw, candidate, site_base, now, public_baseline=base_pin, published_commit=published)
        require(receipt.get("approvalTransaction", "") == os.environ.get("LIVE_TRANSACTION_ID", ""),
                "built Pages transaction marker changed")
        require(receipt["decision"] == "READY" and hash_bytes(raw) == receipt["draftSha256"]
                and hash_bytes((site / "live.html").read_bytes()) == receipt["liveHtmlSha256"],
                "built Live payload changed")
        require(hash_bytes(public_bytes(LIVE)) == receipt["previousPublicLiveSha256"],
                "public Live moved during preparation")
        if replacement:
            require(replacement_public_state(public_bytes, PAGES_RECEIPT, REPLACEMENT_READBACK, canonical=canonical)
                    == os.environ["LIVE_REPLACEMENT_PUBLIC_PIN"] == receipt["replacementPublicSha256"]
                    and os.environ["LIVE_REPLACEMENT_SITE_PIN"] == receipt["replacementBaselineSha256"],
                    "replacement base or pinned public snapshot moved before deployment")
        elif snapshot is not None:
            require(receipt["publicBaselineSha256"] == base_pin, "reviewed public baseline changed")
            prior = snapshot_public_state(snapshot, site_base, base_pin)
            require(prior == receipt["scopedPriorReceiptSha256"], "scoped public predecessor changed")
        else:
            require(public_bytes(PAGES_RECEIPT) == base_path.read_bytes(), "public Pages base moved before deployment")
        require(hash_bytes((site / PAGES_RECEIPT).read_bytes()) == receipt["pagesReceiptSha256"],
                "built Pages receipt changed")
        require(preserved_site_hash(site) == receipt["preservedSiteSha256"],
                "non-Live Pages artifact changed before deployment")
        return
    require(git("rev-parse", "refs/remotes/origin/prepublish-news").decode().strip() == candidate,
            "candidate branch moved")
    require(git("ls-tree", candidate, "--", CANDIDATE).startswith(b"100644 blob "), "candidate is not a regular file")
    require(0 < int(git("cat-file", "-s", f"{candidate}:{CANDIDATE}")) <= MAX_DRAFT, "candidate file outside bounds")
    raw = git("show", f"{candidate}:{CANDIDATE}")
    verify_approval(token, pin, raw, candidate, site_base, now, public_baseline=base_pin, published_commit=published)
    site.mkdir()
    if replacement:
        current_public = public_bytes(LIVE)
        manifest = stage_replacement(site, git, site_base, PAGES_RECEIPT,
                    site_pin=os.environ["LIVE_REPLACEMENT_SITE_PIN"],
                    read=lambda name: current_public if name == LIVE else public_bytes(name),
                    tracked_files=REPLACEMENT_READBACK, public_pin=os.environ["LIVE_REPLACEMENT_PUBLIC_PIN"],
                    canonical=canonical)
    elif snapshot is not None:
        scoped_prior = snapshot_public_state(snapshot, site_base, base_pin, output=site)
        if scoped_prior is None and "replacement" in snapshot:
            files, digest = plan_replacement(git, site_base, PAGES_RECEIPT, canonical=canonical)
            public_snapshot.apply_replacements(site, snapshot, files, digest)
        current_public = (site / LIVE).read_bytes()
    else:
        extract_base(site, runner / "today-first-base-artifact" / "artifact.tar")
        current_public = validate_base(site, base_path.read_bytes(), site_base, read_public=public_bytes)
    preserved = preserved_site_hash(site)
    receipt = prepare(site, raw, token=token, pin=pin,
                      candidate=candidate, site_base=site_base, current_public=current_public,
                      now=datetime.now(timezone.utc), public_baseline=base_pin, published_commit=published)
    if receipt["decision"] == "READY":
        vocab_inventory = None
        if snapshot is not None:
            vocab_inventory = tracked_vocabulary(Path.cwd(), site_base)
            preserved_vocab = {name for name in snapshot["files"] if name.startswith("data/vocab/")}
            require(set(vocab_inventory) == preserved_vocab, "scoped vocabulary inventory differs from the Git base")
        lineage = build_receipt(site, commit=site_base, run_id=os.environ["GITHUB_RUN_ID"],
                                attempt=os.environ["GITHUB_RUN_ATTEMPT"], vocab_inventory=vocab_inventory)
        builder = os.environ["GITHUB_SHA"]
        require(bool(re.fullmatch(r"[0-9a-f]{40}",builder)), "invalid workflow builder identity")
        lineage.update(builderCommit=builder, liveCandidateCommit=candidate, liveDraftSha256=receipt["draftSha256"],
                       preservedSiteSha256=preserved)
        if replacement:
            release = dict(replacementBaselineSha256=manifest,
                           replacementPublicSha256=os.environ["LIVE_REPLACEMENT_PUBLIC_PIN"])
            lineage.update(release)
            receipt.update(release)
        elif snapshot is not None:
            replaced = len(snapshot["replacement"]["files"])
            release = dict(publicBaselineSha256=base_pin, siteBaseCommit=site_base, publishedCommit=published,
                           preservedPublicPaths=len(snapshot["files"]) - 2 - replaced,
                           replacedNonLivePaths=replaced)
            lineage.update(release)
            receipt.update(release)
            receipt["scopedPriorReceiptSha256"] = scoped_prior
            transaction = os.environ.get("LIVE_TRANSACTION_ID", "")
            if transaction:
                require(bool(re.fullmatch(r"[A-F0-9]{48}", transaction)), "invalid scoped transaction")
                lineage["approvalTransaction"] = transaction
                receipt["approvalTransaction"] = transaction
        else:
            lineage["previousPagesReceiptSha256"] = hash_bytes(base_path.read_bytes())
        next_receipt = canonical(lineage)
        (site / PAGES_RECEIPT).write_bytes(next_receipt)
        receipt["pagesReceiptSha256"] = hash_bytes(next_receipt)
        require(preserved_site_hash(site) == preserved, "Live rendering modified the preserved site")
        receipt["preservedSiteSha256"] = preserved
    (runner / "today-first-result.json").write_text(json.dumps(receipt), encoding="utf-8")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write("decision=" + receipt["decision"] + "\n")
    print(json.dumps(receipt, sort_keys=True))


if __name__ == "__main__":
    main()
