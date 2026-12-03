"""Build a reviewed Pages bootstrap baseline from exact, known public bytes."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import PurePosixPath
import re
from urllib.error import HTTPError

from today_first_replacement import HEX, MAX_FILE, MAX_SITE, SITE_DIRS, require

SCHEMA = "PUBLIC_PAGES_BASELINE_V1"
SCOPED = "PUBLIC_PAGES_BASELINE_SCOPED_V1"
APPROVED_REPLACEMENTS = frozenset(
    name + ".html" for name in (
        "archive", "asia", "finance", "football", "hong-kong", "index",
        "japan", "manchester-united", "manga-anime", "stocks", "technology", "world",
    )
)
VOCAB_PATH = re.compile(r"data/vocab/\d{4}-\d{2}-\d{2}\.json\Z")
MAX_PATHS = 1500


def digest(raw):
    return sha256(raw).hexdigest()


def safe(name):
    pieces = name.split("/")
    return (name.isascii() and len(name) <= 240
            and all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) for part in pieces)
            and (pieces[0] in SITE_DIRS or len(pieces) == 1 and PurePosixPath(name).suffix == ".html"))


def safe_archive_path(name):
    pieces = name.split("/")
    return (name.isascii() and len(name) <= 240
            and all(re.fullmatch(r"[A-Za-z0-9_.-]+", part)
                    and part.lower() not in {".", "..", ".git", ".github"} for part in pieces))


def file_size(descriptor):
    require(isinstance(descriptor, dict) and set(descriptor) == {"sha256", "size"}
            and isinstance(descriptor["sha256"], str) and HEX.fullmatch(descriptor["sha256"])
            and type(descriptor["size"]) is int and 0 < descriptor["size"] <= MAX_FILE,
            "invalid public baseline file descriptor")
    return descriptor["size"]


def validate_scope(value, archive_raw, *, parse):
    policy = value["replacement"]
    require(isinstance(policy, dict) and set(policy) == {"siteSha256", "files"}
            and isinstance(policy["siteSha256"], str) and HEX.fullmatch(policy["siteSha256"])
            and isinstance(policy["files"], dict) and set(policy["files"]) == APPROVED_REPLACEMENTS,
            "scoped baseline requires exactly the approved page replacements")
    require(archive_raw and len(archive_raw) <= 256 * 1024
            and digest(archive_raw) == value["archiveInventorySha256"],
            "scoped baseline deployment archive inventory is unavailable or changed")
    archive = parse(archive_raw)
    require(isinstance(archive, dict) and archive.get("sourceCommit") == value["reviewCommit"]
            and isinstance(archive.get("archiveEntries"), list)
            and all(isinstance(name, str) and name.startswith("./") for name in archive["archiveEntries"]),
            "scoped baseline archive inventory source differs")
    files = [name[2:] for name in archive["archiveEntries"] if not name.endswith("/")]
    require(len(files) == len(set(files)) and set(files) == set(value["files"]),
            "scoped baseline inventory would remove or introduce paths")
    for name, descriptor in policy["files"].items():
        file_size(descriptor)
        require(name in value["files"] and descriptor["sha256"] != value["files"][name]["sha256"],
                "scoped replacement is absent or identical to the public page")


def reviewed(raw, *, sha_pin, commit, repo, receipt, required, parse, archive_raw=None):
    require(0 < len(raw) <= 256 * 1024 and HEX.fullmatch(sha_pin) and digest(raw) == sha_pin,
            "public baseline does not match the reviewed manifest pin")
    value = parse(raw)
    base_fields = {"schema", "repository", "reviewCommit", "files", "absent"}
    scoped_fields = {"archiveInventorySha256", "replacement"}
    require(isinstance(value, dict), "invalid public baseline manifest schema")
    scoped = value.get("schema") == SCOPED
    require(set(value) == (base_fields | scoped_fields if scoped else base_fields),
            "invalid public baseline manifest schema")
    require(value["schema"] in {SCHEMA, SCOPED} and value["repository"] == repo
            and value["reviewCommit"] == commit, "public baseline manifest repository or review commit differs")
    files, absent = value["files"], value["absent"]
    require(isinstance(files, dict) and isinstance(absent, list) and len(files) + len(absent) <= MAX_PATHS
            and set(required) <= files.keys() and receipt in absent and not files.keys() & set(absent),
            "public baseline inventory incomplete")
    paths = list(files) + absent
    path_check = safe_archive_path if scoped else safe
    require(all(isinstance(name, str) and path_check(name) for name in paths)
            and len({name.casefold() for name in paths}) == len(paths)
            and all(name == receipt or VOCAB_PATH.fullmatch(name) for name in absent),
            "unsafe or ambiguous public baseline inventory")
    total = sum(file_size(descriptor) for descriptor in files.values())
    require(total <= MAX_SITE, "public baseline exceeds size bound")
    if scoped:
        require(absent == [receipt], "scoped baseline must preserve every deployed path")
        validate_scope(value, archive_raw, parse=parse)
        require(sum(file_size(descriptor) for descriptor in staged_files(value).values()) <= MAX_SITE,
                "scoped replacement exceeds size bound")
    return value


def staged_files(plan):
    return {**plan["files"], **plan.get("replacement", {}).get("files", {})}


def apply_replacements(site, plan, source, site_sha256):
    policy = plan["replacement"]
    require(site_sha256 == policy["siteSha256"], "scoped Git source does not match the approved site pin")
    for name, descriptor in policy["files"].items():
        replacement = source.get(name, b"")
        current = (site / name).read_bytes()
        original = plan["files"][name]
        require(len(replacement) == descriptor["size"] and digest(replacement) == descriptor["sha256"]
                and len(current) == original["size"] and digest(current) == original["sha256"],
                f"scoped replacement or original bytes differ: {name}")
    for name in policy["files"]:
        (site / name).write_bytes(source[name])


def checked_public(plan, read, *, output=None, paths=None, absent=None):
    """Verify reviewed bytes before writing. Pre-deploy callers can verify without writing."""
    files = plan["files"] if paths is None else paths
    missing = plan["absent"] if absent is None else absent

    def check(name):
        expected = files[name]
        raw = read(name)
        require(len(raw) == expected["size"] and digest(raw) == expected["sha256"],
                f"public baseline bytes differ: {name}")
        if output is not None:
            target = output / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(raw)

    def confirm_absence(name):
        try:
            read(name)
        except HTTPError as error:
            if error.code == 404:
                return
            raise ValueError(f"public baseline absence unverified: {name}") from error
        raise ValueError(f"public baseline path appeared: {name}")

    with ThreadPoolExecutor(max_workers=6) as workers:
        for _ in workers.map(confirm_absence, missing):
            pass
        for _ in workers.map(check, sorted(files)):
            pass
