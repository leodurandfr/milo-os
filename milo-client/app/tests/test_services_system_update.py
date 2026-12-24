"""A satellite's system order (services/system_update.py).

What breaks when these fail: a speaker that writes a release it did not verify
(a piece that is not the signed one, a manifest no key of its own signed); one
that installs a system over a newer one, or calls an update a repair; one whose
trial is never committed, so the firmware takes it back at every deadline; or
one that came back from a failed trial and tells its server nothing, so the
order is waited on for an hour.
"""
import ast
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import services.system_update as su

SIGNED_TAG = "v0.2.0"
BASE = f"https://github.com/leodurandfr/milo-os/releases/download/{SIGNED_TAG}"
MANIFEST_URL = f"{BASE}/milo-release-{SIGNED_TAG}.manifest"
BOOT = b"the boot piece"
ROOT = b"the root piece"
BOOT_NAME = f"milo-system-boot-{SIGNED_TAG}.img.xz"
ROOT_NAME = f"milo-system-root-{SIGNED_TAG}.img.xz"


def _manifest(epoch: int) -> bytes:
    return (
        f"tag={SIGNED_TAG}\ncommit={'a' * 40}\nfrontend_sha256={'b' * 64}\nsystem_epoch={epoch}\n"
        f"boot_slot={BOOT_NAME}\nboot_slot_sha256={hashlib.sha256(BOOT).hexdigest()}\nboot_slot_size=512\n"
        f"root_slot={ROOT_NAME}\nroot_slot_sha256={hashlib.sha256(ROOT).hexdigest()}\nroot_slot_size=5000\n"
    ).encode()


class _Host:
    """GitHub's release host: the URLs it was given, 404 for the rest."""

    def __init__(self, files):
        self.files = files
        # The most bytes one read returns: what has arrived, not what was asked.
        self.piece = 1 << 20

    def session(self, *args, **kwargs):
        host = self

        class _Response:
            def __init__(self, url):
                self.body = host.files.get(url)
                self.status = 200 if self.body is not None else 404

            @property
            def content(self):
                body = self.body

                class _Content:
                    async def read(self, n):
                        return body[:min(n, host.piece)]

                    async def iter_chunked(self, size):
                        size = min(size, host.piece)
                        for start in range(0, len(body), size):
                            yield body[start:start + size]

                return _Content()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def get(self, url):
                return _Response(url)

        return _Session()


class Unit:
    """A satellite on slot A (p5) of an A/B card at `epoch`, its helper and its
    signature check stood in for."""

    def __init__(self, tmp_path, monkeypatch, *, epoch=2, root=5, verifies=True):
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.downloads = tmp_path / "system-update"
        etc = tmp_path / "etc"
        etc.mkdir()
        (etc / "system-epoch").write_text(f"{epoch}\n")
        (etc / "slot-id").write_text("slot-a\n")
        self.cmdline = tmp_path / "cmdline"
        self.on(root)
        self.boot_id = tmp_path / "boot_id"
        self.boot_id.write_text("boot-1\n")
        for name, value in {
            "STATE_DIR": self.state, "DOWNLOAD_DIR": self.downloads, "EPOCH_PATH": etc / "system-epoch",
            "SLOT_ID_PATH": etc / "slot-id", "CMDLINE_PATH": self.cmdline, "BOOT_ID_PATH": self.boot_id,
        }.items():
            monkeypatch.setattr(su, name, value)
        self.host = _Host({})
        monkeypatch.setattr(su.aiohttp, "ClientSession", self.host.session)
        self.helper = []
        self.helper_code = {}

        async def spawn(*argv, **kwargs):
            self.helper.append(argv[3:])
            verb = argv[3]
            code = self.helper_code.get(verb, 0)
            out = (b"6 slot-b\n" if verb == "install" else b"") if code == 0 else b"refused\n"

            async def communicate():
                return out, None
            return SimpleNamespace(returncode=code, communicate=communicate)

        monkeypatch.setattr(su.asyncio, "create_subprocess_exec", spawn)

        async def verify(manifest, signature, key, tag):
            if not verifies:
                raise su.UnverifiableRelease("the signature does not verify")
            from release_signature import parse_manifest
            return parse_manifest(manifest)

        monkeypatch.setattr(su, "verified_manifest", verify)
        self.identity = []
        self.service = su.SystemUpdateService(identity_writer=lambda v, p: self.identity.append((v, p)))

    def on(self, root):
        self.cmdline.write_text(f"console=tty1 root=PARTUUID=55607139-{root:02d} rootwait\n")

    def publish(self, epoch, boot=BOOT):
        self.host.files.update({
            MANIFEST_URL: _manifest(epoch), f"{MANIFEST_URL}.sig": b"sig",
            f"{BASE}/{BOOT_NAME}": boot, f"{BASE}/{ROOT_NAME}": ROOT,
        })

    @staticmethod
    def order(action="update"):
        return {"order_id": "order-1", "action": action, "tag": SIGNED_TAG, "manifest_url": MANIFEST_URL,
                "sizes": {BOOT_NAME: len(BOOT), ROOT_NAME: len(ROOT)}, "version": "v0.2.0",
                "payload": "payload-2"}

    async def run(self, order):
        self.service.start(order)
        await self.service._task

    def journal(self):
        path = self.state / su.JOURNAL_NAME
        return json.loads(path.read_text()) if path.exists() else None

    def last(self):
        path = self.state / su.LAST_NAME
        return json.loads(path.read_text()) if path.exists() else None


@pytest.fixture
def unit(tmp_path, monkeypatch):
    return Unit(tmp_path, monkeypatch)


@pytest.mark.parametrize("action, epoch, flags", [
    ("update", 3, ()), ("repair", 2, ()), ("factory_reset", 2, ("--factory-reset",)),
])
@pytest.mark.asyncio
async def test_the_release_is_written_into_the_other_slot_and_tried(unit, action, epoch, flags):
    unit.publish(epoch)

    await unit.run(unit.order(action))

    pieces = (str(unit.downloads / BOOT_NAME), hashlib.sha256(BOOT).hexdigest(), "512",
              str(unit.downloads / ROOT_NAME), hashlib.sha256(ROOT).hexdigest(), "5000")
    assert unit.helper == [("install", *flags, *pieces), ("tryboot",)]
    journal = unit.journal()
    assert (journal["step"], journal["origin_root"], journal["target_root"]) == ("trial", 5, 6)
    assert journal["target_slot_id"] == "slot-b" and journal["tryboot_boot"] == "boot-1"
    assert list(unit.downloads.iterdir()) == [], "the pieces go once written"


@pytest.mark.parametrize("action, epoch, says", [
    ("update", 2, "not above"), ("repair", 3, "not this one's"), ("factory_reset", 1, "below"),
])
@pytest.mark.asyncio
async def test_an_order_the_release_does_not_fit_writes_nothing(unit, action, epoch, says):
    """An update that is not newer, a repair of another system, a reset to an
    older one: each is refused before a byte is downloaded."""
    unit.publish(epoch)

    await unit.run(unit.order(action))

    assert unit.helper == []
    assert unit.journal() is None
    assert unit.last()["outcome"] == "failed" and says in unit.last()["detail"]


@pytest.mark.asyncio
async def test_a_piece_that_is_not_the_signed_one_is_never_written(unit):
    unit.publish(3, boot=b"the boot piece, tampered")
    order = unit.order()
    order["sizes"][BOOT_NAME] = 64

    await unit.run(order)

    assert unit.helper == []
    assert "sha256" in unit.last()["detail"]
    assert list(unit.downloads.iterdir()) == []


@pytest.mark.asyncio
async def test_a_release_its_own_keys_do_not_verify_is_refused(tmp_path, monkeypatch):
    unit = Unit(tmp_path, monkeypatch, verifies=False)
    unit.publish(3)

    await unit.run(unit.order())

    assert unit.helper == []
    assert "does not verify" in unit.last()["detail"]


def test_an_order_from_another_host_than_the_release_host_is_refused(unit):
    order = unit.order()
    order["manifest_url"] = "http://192.168.1.10/milo-release-v0.2.0.manifest"
    with pytest.raises(su.Refused, match="not a release asset"):
        unit.service.start(order)


@pytest.mark.asyncio
async def test_a_manifest_that_arrives_in_pieces_is_read_whole(unit):
    """Half a manifest does not verify: the release was refused as unsigned."""
    unit.publish(3)
    unit.host.piece = 100

    await unit.run(unit.order())

    assert unit.last() is None
    assert unit.helper[-1] == ("tryboot",)


@pytest.mark.asyncio
async def test_a_reboot_that_kills_its_own_helper_keeps_the_trial_open(unit):
    """The reboot can end the helper before it exits. Read as a refusal, it
    closed the journal, and the new system could never commit."""
    unit.publish(3)
    unit.helper_code["tryboot"] = -15

    await unit.run(unit.order())

    assert unit.journal()["step"] == "trial"
    assert unit.last() is None


@pytest.mark.asyncio
async def test_a_write_the_helper_refuses_closes_the_order(unit):
    unit.publish(3)
    unit.helper_code["install"] = 1

    await unit.run(unit.order())

    assert unit.helper[-1][0] == "install"
    assert unit.journal() is None
    assert unit.last()["outcome"] == "failed"


@pytest.mark.asyncio
async def test_the_new_slot_commits_once_held_and_takes_the_releases_identity(unit):
    """The firmware then boots it for good, and the server sees the version
    it ordered, not the previous slot's app."""
    unit.publish(3)
    await unit.run(unit.order())
    unit.on(6)
    unit.boot_id.write_text("boot-2\n")

    unit.service.settle()
    assert unit.journal()["step"] == "trial", "a trial runs on; only the hold commits it"
    await unit.service.commit_if_on_trial()

    assert unit.helper[-1] == ("commit",)
    assert unit.identity == [("v0.2.0", "payload-2")]
    assert unit.journal() is None
    assert (unit.last()["order_id"], unit.last()["outcome"]) == ("order-1", "committed")


@pytest.mark.asyncio
async def test_a_commit_the_helper_refuses_leaves_the_trial_to_its_deadline(unit):
    unit.publish(3)
    await unit.run(unit.order())
    unit.on(6)
    unit.helper_code["commit"] = 1

    await unit.service.commit_if_on_trial()

    assert unit.journal()["step"] == "trial"
    assert unit.identity == []


@pytest.mark.parametrize("boot, says", [
    ("boot-1", "did not happen"), ("boot-3", "did not hold its trial"),
])
@pytest.mark.asyncio
async def test_the_slot_the_order_left_says_the_firmware_came_back(unit, boot, says):
    """What the server waits on: a rolled_back answer naming its order."""
    unit.publish(3)
    await unit.run(unit.order())
    unit.boot_id.write_text(f"{boot}\n")

    unit.service.settle()

    assert unit.journal() is None
    last = unit.last()
    assert (last["order_id"], last["outcome"]) == ("order-1", "rolled_back")
    assert says in last["detail"]


@pytest.mark.asyncio
async def test_the_slot_the_order_left_never_commits(unit):
    unit.publish(3)
    await unit.run(unit.order())

    await unit.service.commit_if_on_trial()

    assert ("commit",) not in unit.helper


def test_a_second_order_waits_for_the_first(unit):
    (unit.state / su.JOURNAL_NAME).write_text(json.dumps({"step": "trial"}))
    with pytest.raises(su.Refused, match="not closed"):
        unit.service.start(unit.order())


def test_a_card_with_one_system_is_refused(tmp_path, monkeypatch):
    unit = Unit(tmp_path, monkeypatch, root=2)
    with pytest.raises(su.Refused, match="one system"):
        unit.service.start(unit.order())


def test_the_signature_check_is_the_servers_own():
    """The satellite verifies a release with the code the server does: two
    copies that drift are a satellite that takes what the server refuses."""
    repo = Path(__file__).resolve().parents[3]
    server = (repo / "backend" / "core" / "updates" / "release_signature.py").read_text().splitlines()
    satellite = (repo / "milo-client" / "app" / "release_signature.py").read_text().splitlines()
    assert len(server) > 100
    assert satellite[1:] == server[1:]


def test_the_helper_is_the_servers_own():
    repo = Path(__file__).resolve().parents[3]
    server = repo / "rootfs" / "usr" / "local" / "bin" / "milo-system-update"
    satellite = repo / "milo-client" / "rootfs" / "usr" / "local" / "bin" / "milo-system-update"
    assert satellite.read_bytes() == server.read_bytes()
    assert su.HELPER == "/usr/local/bin/milo-system-update"
    constants = {
        node.targets[0].id: node.value.value for node in ast.parse(server.read_text()).body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant)
    }
    assert su.DOWNLOAD_DIR == Path(constants["SYSTEM_DOWNLOAD_DIR"]), "the pieces land where the helper reads them"


def test_an_order_waits_for_an_app_trial_to_hold(unit):
    """Written during an app trial, the new slot would carry the app whose
    trial no one judges any more."""
    from services.app_update import TRIAL_NAME

    assert su.APP_TRIAL_NAME == TRIAL_NAME
    (unit.state / TRIAL_NAME).write_text("payload\n")
    with pytest.raises(su.Refused, match="on trial"):
        unit.service.start(unit.order())
