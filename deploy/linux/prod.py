"""Linux entry point for an independently prepared production event."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache, partial
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
from urllib.parse import urlsplit

from flask import Response, abort

APP_DIR = Path(__file__).resolve().parents[2] / "app"
sys.path.insert(0, str(APP_DIR))
import app as application
import contact_privacy as contact
import staff_admin

DATABASE_NAME = "prod.sqlite"
DEMO_STATE = Path("/var/lib/maison-demo")
KST = timezone(timedelta(hours=9))
ORIGINAL_START = datetime(2026, 12, 1, tzinfo=KST)
EARLY_OPENING_DAY = datetime(2026, 11, 27, tzinfo=KST).date()
COLLECTION_END = datetime(2027, 2, 1, tzinfo=KST)


class ProdError(ValueError):
    """Keep configuration, credential and customer values out of diagnostics."""


def canonical(path, *, new=False):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ProdError("Absolute canonical path required")
    if path.is_relative_to(DEMO_STATE) or DEMO_STATE.is_relative_to(path):
        raise ProdError("DEMO path refused")
    existing = path.parent if new else path
    if existing.resolve(strict=True) != existing:
        raise ProdError("Symbolic or noncanonical path refused")
    return path


def private(path, *, directory=False):
    path = canonical(path)
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    mode = 0o700 if directory else 0o600
    if (not kind(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != mode
            or (not directory and info.st_nlink != 1)):
        raise ProdError("Expected an owner-only private directory or a single private regular file")
    return path


def database_path(state_dir):
    return private(state_dir, directory=True) / "instance" / DATABASE_NAME


def separate_destination(path):
    # Also recognize service layouts in custom locations. Never open their databases.
    if path.is_relative_to(APP_DIR.parent):
        raise ProdError("Use a directory outside the application package")
    for parent in (path, *path.parents):
        if any((parent / name).exists() for name in (".git", "collection.sqlite", DATABASE_NAME,
                                                      "instance/" + DATABASE_NAME)):
            raise ProdError("Use a directory outside Git worktrees and existing service state")


def validate_origin(origin):
    url = urlsplit(origin)
    host = url.hostname or ""
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (origin != f"https://{host}" or not re.fullmatch(rf"{label}(?:\.{label})+", host)
            or host.rsplit(".", 1)[-1].isdigit() or len(host) > 253
            or any(part == "demo" or part.startswith("demo-") for part in host.split("."))):
        raise ProdError("A dedicated HTTPS production origin is required")


def load_prod_event(config):
    config = canonical(config)
    return parse_prod_event(config.read_bytes())


def parse_prod_event(raw):
    try:
        event = json.loads(raw.decode("utf-8"))
        if (not isinstance(event, dict) or event.get("environment") != "production"
                or not re.fullmatch(r"prod-[a-z0-9][a-z0-9-]{0,58}", event.get("id", ""))
                or event.get("draft") is not False):
            raise ProdError("Production event and confirmed catalogue required")
        validate_origin(event["public_origin"])
        fields = {"environment", "id", "draft", "public_origin", "cafe_name", "title", "description",
                  "reward", "starts_at", "ends_at", "reward_until", "access_until", "products"}
        if set(event) != fields or not all(isinstance(event[k], str) and event[k].strip()
                                           for k in ("cafe_name", "title", "description", "reward")):
            raise ProdError("Incomplete production event")
        for product in event["products"]:
            if (set(product) != {"id", "name", "short_name", "category", "description", "qr_product_id", "image"}
                    or product["qr_product_id"] != product["id"]
                    or (product["image"] is not None and not re.fullmatch(
                        rf"/product-photos/[0-9a-f]{{64}}/{re.escape(product['id'])}\.(?:png|jpg|jpeg)", product["image"]))
                    or not all(isinstance(product[k], str) and product[k].strip() for k in ("name", "short_name"))
                    or not isinstance(product["description"], str) or product["description"].isspace()):
                raise ProdError("Each product needs approved text, explicit QR mapping and image selection")
        dates = [datetime.fromisoformat(event[k].replace("Z", "+00:00")) for k in
                 ("starts_at", "ends_at", "reward_until", "access_until")]
        if (any(dt.utcoffset() is None for dt in dates)
                or dates[1:] != [COLLECTION_END, datetime(2027, 3, 1, tzinfo=KST), datetime(2027, 3, 31, tzinfo=KST)]):
            raise ProdError("Production event boundaries differ from the confirmed schedule")
        start = dates[0].astimezone(KST)
        if start.date() == EARLY_OPENING_DAY and start.microsecond == 0:
            application.validate_event(event, max_event_days=(COLLECTION_END.date() - EARLY_OPENING_DAY).days)
        elif start.date() == ORIGINAL_START.date():
            application.validate_event(event)
        else:
            raise ProdError("Production opening is outside the approved dates")
        return event
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ProdError("Invalid production event, catalogue or schedule") from None


def read_product_photo(directory, digest, filename):
    """Read bytes from a listed digest directory, without following symlinks or serving linked files."""
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root = os.open(directory, directory_flags)
    try:
        revision = os.open(digest, directory_flags, dir_fd=root)
        try:
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=revision)
        finally:
            os.close(revision)
    finally:
        os.close(root)
    with os.fdopen(fd, "rb") as photo:
        info = os.fstat(photo.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ProdError("Invalid private catalogue file")
        data = photo.read()
    signature = b"\x89PNG\r\n\x1a\n" if filename.endswith(".png") else b"\xff\xd8\xff"
    if not data.startswith(signature) or hashlib.sha256(data).hexdigest() != digest:
        raise ProdError("Product photo format or digest mismatch")
    return data


def verify_product_photos(config, event):
    for product in event["products"]:
        if product["image"] is not None:
            _, _, digest, filename = product["image"].split("/")
            read_product_photo(config.parent / "product-photos", digest, filename)


def install_product_photos(app, config, event):
    listed = {p["image"] for p in event["products"] if p["image"] is not None}

    @app.get("/product-photos/<digest>/<filename>")
    def product_photo(digest, filename):
        if f"/product-photos/{digest}/{filename}" not in listed:
            abort(404)
        try:
            data = read_product_photo(config.parent / "product-photos", digest, filename)
        except (OSError, ProdError):
            abort(404)
        return Response(data, mimetype="image/png" if filename.endswith(".png") else "image/jpeg")


def create_schema(db):
    # Only ever used for a new, unpublished DB or an in-memory reference.
    for source in ("schema.sql", "contact_schema.sql", "correction_schema.sql"):
        db.executescript((APP_DIR / source).read_text(encoding="utf-8"))
    db.execute("DROP TABLE recovery")


@lru_cache(maxsize=1)
def expected_schema():
    with closing(sqlite3.connect(":memory:")) as db:
        create_schema(db)
        return contact.schema_rows(db)


def inventory(db, event, key, recipient_id, instance_id):
    rows = [tuple(row) for row in db.execute("SELECT id,qr_key FROM products ORDER BY id")]
    if ([pid for pid, _ in rows] != sorted(p["id"] for p in event["products"])
            or len({qr for _, qr in rows}) != 10 or any(not isinstance(qr, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{32}", qr) for _, qr in rows)):
        raise ProdError("Product or QR inventory mismatch")
    payload = json.dumps([event, instance_id, recipient_id, rows], sort_keys=True, separators=(",", ":")).encode()
    return hmac.digest(key, b"maison/prod/inventory/v1\0" + payload, "sha256").hex()


def validate_rows(db, event, key_path, recipient, *, require_wal=True):
    meta = dict(db.execute("SELECT key,value FROM metadata"))
    if (meta.get("linux_prod_v1") != "1" or any(k.startswith("linux_demo_") for k in meta)
            or meta.get("event") != application.event_signature(event) or meta.get("admin_schema_v1") != "1"
            or meta.get("correction_schema_v1") != "1" or not re.fullmatch(r"[0-9a-f]{64}", meta.get("prod_instance_id", ""))
            or not isinstance(recipient, contact.ProductionEnrollment) or recipient.event_id != event["id"]
            or meta.get("contact_recipient_v1") != recipient.key_id or contact.schema_rows(db) != expected_schema()):
        raise ProdError("Production instance, event, schema or contact recipient mismatch")
    key = application.verify_profile_key(db, private(key_path))
    if key is None or not hmac.compare_digest(meta.get("prod_inventory_v1", ""),
                                               inventory(db, event, key, recipient.key_id, meta["prod_instance_id"])):
        raise ProdError("Production inventory or profile key mismatch")
    if require_wal and db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        raise ProdError("WAL mode required")
    if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ProdError("Database integrity check failed")
    return key


def check_files(database):
    private(database.parent, directory=True)
    private(database)
    private(application.default_profile_key_path(database))
    for suffix in ("-shm", "-wal", "-journal"):
        path = Path(str(database) + suffix)
        if path.exists() or path.is_symlink():
            private(path)


def check_roles(db, database):
    for path in (staff_admin.staff_key_path(database), staff_admin.manager_key_path(database)):
        private(path)
    staff_admin.validate_prod_credentials(db, database)


def validate_database(database, event, recipient, *, require_wal=True, credentials=False):
    database = Path(database)
    check_files(database)
    with closing(application.connect_db(database, mode="ro")) as db:
        db.execute("BEGIN")
        key = validate_rows(db, event, application.default_profile_key_path(database), recipient, require_wal=require_wal)
        if credentials:
            check_roles(db, database)
        return key


def require_origin(event, origin):
    validate_origin(origin)
    if origin != event["public_origin"]:
        raise ProdError("Origin differs from the production event")


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prepare(state_dir, config, origin, recipient):
    import fcntl
    event = load_prod_event(config)
    if datetime.fromtimestamp(application.timestamp(event["starts_at"]), KST).date() == EARLY_OPENING_DAY:
        raise ProdError("The early opening requires a transition of the existing instance")
    require_origin(event, origin)
    if not isinstance(recipient, contact.ProductionEnrollment) or event["id"] != recipient.event_id:
        raise ProdError("Wrong production contact recipient")
    verify_product_photos(Path(config), event)
    state = private(state_dir, directory=True)
    separate_destination(state)
    directory_fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if any(state.iterdir()):
            raise ProdError("Preparation requires a new empty production state directory")
        with tempfile.TemporaryDirectory(dir=state, prefix=".prepare-") as tmp:
            stage = Path(tmp) / "instance"
            stage.mkdir(mode=0o700)
            database = stage / DATABASE_NAME
            database.touch(mode=0o600, exist_ok=False)
            with closing(application.connect_db(database, mode="rw")) as db:
                create_schema(db)
                db.execute("BEGIN IMMEDIATE")
                with db:
                    key = application.bind_profile_key(db, application.default_profile_key_path(database))
                    instance_id = secrets.token_hex(32)
                    db.executemany("INSERT INTO products VALUES (?,?)",
                                   [(p["id"], secrets.token_urlsafe(24)) for p in event["products"]])
                    db.executemany("INSERT INTO metadata VALUES (?,?)", [
                        ("linux_prod_v1", "1"), ("prod_instance_id", instance_id),
                        ("event", application.event_signature(event)), ("admin_schema_v1", "1"),
                        ("contact_recipient_v1", recipient.key_id), ("correction_schema_v1", "1"),
                        ("prod_inventory_v1", inventory(db, event, key, recipient.key_id, instance_id)),
                    ])
                db.execute("PRAGMA journal_mode=WAL")
            validate_database(database, event, recipient)
            sync_dir(stage)
            if set(state.iterdir()) != {Path(tmp)}:
                raise ProdError("Production target is no longer empty")
            stage.rename(state / "instance")
            sync_dir(state)
    finally:
        os.close(directory_fd)
    return database_path(state)


def active_root(state_dir):
    state = private(state_dir, directory=True)
    if state != Path(os.environ.get("MAISON_PROD_LIVE_STATE", "/var/lib/maison-prod")):
        raise ProdError("Live operations require the configured active service root")
    return state


class PrivacyAccess:
    """Apply the approved schedule, durable local closure and instance-bound policy."""
    def __init__(self, state_dir, event, recipient, authority=None):
        from prod_local_lifecycle import local_ledger, synchronized_time
        state = active_root(state_dir) if authority is None else private(state_dir, directory=True)
        database = database_path(state)
        check_files(database)
        with closing(application.connect_db(database, mode="ro")) as db:
            # Verify the target before writing even a denial latch or checking local custody.
            db.execute("BEGIN")
            validate_rows(db, event, application.default_profile_key_path(database), recipient)
            instance = staff_admin.prod_instance(db)
            db_was_erased = db.execute("SELECT 1 FROM metadata WHERE key='prod_privacy_closed_v1'").fetchone()
        self.binding = (event["id"], instance, application.timestamp(event["access_until"]))
        self.authority = authority if authority is not None else local_ledger()
        self.clock = time.time if authority is not None else synchronized_time
        self.latch = state / ".privacy-closed"
        if db_was_erased:
            self.latch_closed()

    def latch_closed(self):
        # Separate from instance/ so replacing the DB cannot undo an observed cutoff.
        try:
            self.latch.mkdir(mode=0o700)
        except FileExistsError:
            self.verify_latch()
        sync_dir(self.latch.parent)

    def verify_latch(self):
        if any(private(self.latch, directory=True).iterdir()):
            raise ProdError("Unexpected material in production closure latch")

    def status(self):
        cutoff = self.binding[2]
        locally_closed = self.latch.is_symlink() or self.latch.exists()
        if locally_closed:
            self.verify_latch()
        status = self.authority.status(*self.binding)
        if status.instance_id != self.binding[1]:
            raise ProdError("Custody identity mismatch")
        if status.closed:
            if not locally_closed:
                self.latch_closed()
        elif locally_closed or self.clock() >= cutoff:
            self.latch_closed()
            self.authority.close(*self.binding)
            status = self.authority.status(*self.binding)
            if not status.closed or status.instance_id != self.binding[1]:
                raise ProdError("Irreversible closure not confirmed")
        return status

    def access(self):
        # The web and SSH handlers never use a cached affirmative decision.
        try:
            status = self.status()
            if status.closed:
                return "closed"
            if status.ready and self.clock() < self.binding[2]:
                return "open"
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            pass
        return "unavailable"


def run_purge(state_dir, event, recipient, access):
    import fcntl
    from prod_purge import purge
    live_root = active_root(state_dir)
    if not access.status().closed:
        raise ProdError("Privacy deadline has not been reached")
    fd = os.open(live_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # Backup holds a shared lock on this root throughout snapshot and encryption.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        access.verify_latch()
        if {p.name for p in live_root.iterdir()} != {"instance", ".privacy-closed"}:
            raise ProdError("Unexpected copy or staging file in the active state root")
        purge(live_root, event, recipient, access.authority)
        access.authority.record_purge(*access.binding)
    finally:
        os.close(fd)


def check(state_dir, config, origin, recipient, *, authority=None):
    event = load_prod_event(config)
    require_origin(event, origin)
    status = PrivacyAccess(state_dir, event, recipient, authority).status()
    if not status.ready and not status.closed:
        raise ProdError("Verified local retention policy and custody checks required")
    database = database_path(state_dir)
    validate_database(database, event, recipient, credentials=not status.closed)
    if not status.closed:
        verify_product_photos(Path(config), event)
    if status.closed:
        from prod_purge import CUSTOMER_TABLES, has_local_purge
        with closing(application.connect_db(database, mode="ro")) as db:
            db.execute("BEGIN")
            if (not status.purged or not status.backups_expired or not has_local_purge(db)
                    or any(db.execute("SELECT 1 FROM " + table + " LIMIT 1").fetchone()
                           for table in CUSTOMER_TABLES)):
                raise ProdError("Live erasure or complete backup expiry has not been verified")


def prod_app(state_dir, config, origin, recipient, *, authority=None):
    event = load_prod_event(config)
    require_origin(event, origin)
    access = PrivacyAccess(state_dir, event, recipient, authority)
    status = access.status()
    if status.closed:
        # Booting an older DB, even after a recorded purge, must erase it again first.
        run_purge(state_dir, event, recipient, access)
    elif not status.ready:
        raise ProdError("Verified local retention policy and custody checks required")
    app = application.create_app(config, database_path(state_dir), origin, production_event=event,
                                 production_enrollment=recipient, privacy_access=access.access,
                                 validate_existing=partial(validate_database, recipient=recipient,
                                                           credentials=not status.closed))
    install_product_photos(app, Path(config), event)
    from prod_stamp_art import install_stamp_art
    install_stamp_art(app, event)
    return app


@contextmanager
def catalogue_lock(database, *, serving=False):
    """Coordinate serving and catalogue changes on the stable per-instance key inode."""
    import fcntl
    with private(application.default_profile_key_path(database)).open("rb") as handle:
        mode = fcntl.LOCK_SH if serving else fcntl.LOCK_EX
        fcntl.flock(handle.fileno(), mode | fcntl.LOCK_NB)
        yield


def fixed_catalogue_fields(event):
    return {**event, "products": [
        {k: v for k, v in p.items() if k not in ("image", "description")} for p in event["products"]
    ]}


def update_catalog(state_dir, config, next_config, origin, recipient, *, authority=None):
    """While offline, authorize only a transition between two checked catalogue revisions."""
    old = load_prod_event(config)
    new = load_prod_event(next_config)
    require_origin(old, origin)
    if fixed_catalogue_fields(old) != fixed_catalogue_fields(new):
        raise ProdError("Only product photos and descriptions may change")
    rebind_event(state_dir, config, next_config, old, new, recipient, authority)


def update_start(state_dir, config, next_config, origin, recipient, instance_id, config_sha256, next_config_sha256,
                 *, authority=None):
    """Bind only the approved early opening, or undo it while there are still no customers."""
    if not re.fullmatch(r"[a-f0-9]{64}", instance_id):
        raise ProdError("Expected an independently identified instance")
    revisions = []
    for path, expected in ((config, config_sha256), (next_config, next_config_sha256)):
        raw = canonical(path).read_bytes()
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected):
            raise ProdError("Staged configuration differs from the recorded revision")
        revisions.append(parse_prod_event(raw))
    old, new = revisions
    require_origin(old, origin)
    if old == new or {**old, "starts_at": new["starts_at"]} != new:
        raise ProdError("Only the opening instant may change")
    starts = [datetime.fromisoformat(event["starts_at"].replace("Z", "+00:00")).astimezone(KST) for event in revisions]
    forward = starts[0] == ORIGINAL_START and starts[1].date() == EARLY_OPENING_DAY
    reverse = starts[0].date() == EARLY_OPENING_DAY and starts[1] == ORIGINAL_START
    if not (forward or reverse):
        raise ProdError("Expected the original and early opening revisions")

    def check_transition(db, access):
        if db.execute("SELECT 1 FROM customers LIMIT 1").fetchone():
            raise ProdError("Opening maintenance requires a pre-launch instance")
        if forward:
            now = access.clock()
            if (datetime.fromtimestamp(now, KST).date() != EARLY_OPENING_DAY
                    or not now <= starts[1].timestamp() <= now + 15 * 60):
                raise ProdError("Stage an upcoming opening using the current synchronized server time")

    rebind_event(state_dir, config, next_config, old, new, recipient, authority,
                 expected_instance=instance_id, before_update=check_transition)
    return {"source_config_sha256": config_sha256, "destination_config_sha256": next_config_sha256,
            "previous_starts_at": old["starts_at"], "effective_starts_at": new["starts_at"]}


def rebind_event(state_dir, config, next_config, old, new, recipient, authority, *,
                 expected_instance=None, before_update=None):
    import fcntl
    if Path(config).parent != Path(next_config).parent:
        raise ProdError("Stage both catalogue revisions beside the private photo directory")
    verify_product_photos(Path(next_config), new)
    state = active_root(state_dir) if authority is None else private(state_dir, directory=True)
    database = database_path(state)
    check_files(database)
    key_path = application.default_profile_key_path(database)
    # Exclude backup/erasure on the state root and a running server holding its per-instance lock.
    state_fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(state_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with catalogue_lock(database), closing(application.connect_db(database, mode="rw")) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            try:
                key = validate_rows(db, old, key_path, recipient)
                current = old
            except ProdError:
                # A retry after commit must validate the entire new inventory. Never repair a bad tag.
                key = validate_rows(db, new, key_path, recipient)
                current = new
            access = PrivacyAccess(state, current, recipient, authority)
            if access.access() != "open":
                raise ProdError("Catalogue maintenance requires an open production instance")
            instance = staff_admin.prod_instance(db)
            if expected_instance is not None and instance != expected_instance:
                raise ProdError("Opening approval names another database instance")
            if current is new:
                return
            if before_update is not None:
                before_update(db, access)
            tag = inventory(db, new, key, recipient.key_id, instance)
            db.execute("UPDATE metadata SET value=? WHERE key='prod_inventory_v1'", (tag,))
            validate_rows(db, new, key_path, recipient)
            if access.access() != "open":
                raise ProdError("Catalogue maintenance crossed the access deadline")
    finally:
        os.close(state_fd)


def export_qr(state_dir, config, origin, recipient, output):
    from qrcode import QRCode
    from qrcode.image.svg import SvgPathImage
    event = load_prod_event(config)
    require_origin(event, origin)
    database = database_path(state_dir)
    check_files(database)
    with closing(application.connect_db(database, mode="ro")) as db:
        db.execute("BEGIN")
        validate_rows(db, event, application.default_profile_key_path(database), recipient)
        check_roles(db, database)
        keys = dict(db.execute("SELECT id,qr_key FROM products"))
    output = canonical(output, new=True)
    private(output.parent, directory=True)
    separate_destination(output)
    if output.is_relative_to(state_dir) or Path(state_dir).is_relative_to(output):
        raise ProdError("Use a separate, private QR output directory")
    output.mkdir(mode=0o700)
    try:
        # Numbered filenames avoid collisions between customer-provided product IDs and the entry card.
        cards = [dict(kind="entry", file="entry.svg", url=origin + "/")]
        for number, p in enumerate(event["products"], 1):
            cards.append(dict(kind="product", product_id=p["id"], name=p["name"],
                              file=f"product-{number:02}.svg", url=origin + "/q/" + keys[p["id"]]))
        for card in cards:
            qr = QRCode(border=4)
            qr.add_data(card["url"])
            qr.make(fit=True)
            with open(output / card["file"], "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as f:
                qr.make_image(image_factory=SvgPathImage).save(f)
        with open(output / "manifest.json", "x", encoding="utf-8",
                  opener=lambda name, flags: os.open(name, flags, 0o600)) as f:
            json.dump(cards, f, ensure_ascii=False)
    except BaseException:
        shutil.rmtree(output)
        raise


class PrivateFormatter(logging.Formatter):
    def format(self, record):
        return f"{record.levelname} {record.name}"


def serve_app(app, port):
    from flask.logging import default_handler
    from waitress import serve
    handler = logging.StreamHandler()
    handler.setFormatter(PrivateFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    app.logger.removeHandler(default_handler)
    serve(app, host="127.0.0.1", port=port, threads=32, trusted_proxy="127.0.0.1",
          trusted_proxy_count=1, trusted_proxy_headers={"x-forwarded-for", "x-forwarded-proto"},
          clear_untrusted_proxy_headers=True, max_request_body_size=4096,
          channel_timeout=30, connection_limit=256, expose_tracebacks=False)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Linux PROD event operations")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "check", "serve", "qr-export", "purge", "update-catalog", "update-start"):
        command = commands.add_parser(name)
        command.add_argument("--state-dir", type=Path, required=True)
        command.add_argument("--config", type=Path, required=True)
        command.add_argument("--origin", required=True)
        command.add_argument("--recipient", type=Path, required=True)
        if name in ("update-catalog", "update-start"):
            command.add_argument("--next-config", type=Path, required=True)
        if name == "update-start":
            command.add_argument("--instance-id", required=True)
            command.add_argument("--config-sha256", required=True)
            command.add_argument("--next-config-sha256", required=True)
        if name == "purge":
            command.add_argument("--event-id", required=True)
        if name == "serve":
            command.add_argument("--port", type=int, default=8876)
            command.add_argument("--policy", type=Path)
            command.add_argument("--approved-policy-sha256")
        if name == "qr-export":
            command.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        event = load_prod_event(args.config)
        recipient = contact.ProductionEnrollment.read(canonical(args.recipient), event["id"],
                         getattr(args, "policy", None), approved_policy_sha256=getattr(args, "approved_policy_sha256", None))
        if args.command == "prepare":
            prepare(args.state_dir, args.config, args.origin, recipient)
        elif args.command == "purge":
            require_origin(event, args.origin)
            if args.event_id != event["id"]:
                raise ProdError("Wrong event for erasure")
            run_purge(args.state_dir, event, recipient, PrivacyAccess(args.state_dir, event, recipient))
        elif args.command == "update-catalog":
            update_catalog(args.state_dir, args.config, args.next_config, args.origin, recipient)
        elif args.command == "update-start":
            receipt = update_start(args.state_dir, args.config, args.next_config, args.origin, recipient,
                                   args.instance_id, args.config_sha256, args.next_config_sha256)
            print(json.dumps(receipt))
        elif args.command == "check":
            check(args.state_dir, args.config, args.origin, recipient)
        elif args.command == "qr-export":
            export_qr(args.state_dir, args.config, args.origin, recipient, args.out)
        else:
            with catalogue_lock(database_path(args.state_dir), serving=True):
                serve_app(prod_app(args.state_dir, args.config, args.origin, recipient), args.port)
    except (OSError, ValueError, sqlite3.Error, TypeError):
        parser.exit(1, "PROD operation failed. Check the isolated state, event, recipients and credentials.\n")
    print("PROD operation completed.")


if __name__ == "__main__":
    main()
