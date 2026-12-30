"""Actual synthetic HTTP ACK, independent checkpoint faults and restores."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import uuid

from test_operational_receiver_prototype import OLD, NEXT, OTHER, ReceiverPrototype, batch, send
from operational_witness_fixture import CONTROL_BYTES, STAGING, WITNESS, WitnessError, WitnessedStore


@contextmanager
def directories():
    with tempfile.TemporaryDirectory() as root:
        directories = tuple(Path(root) / name for name in ("data", "control", "archive"))
        for path in directories:
            path.mkdir(mode=0o700)
        yield directories


def checkpoint(control):
    return json.loads((control / WITNESS).read_bytes())


@contextmanager
def rolled_back_pair():
    with directories() as (data, control, archive):
        database = data / "identity.sqlite"
        witness = control / WITNESS
        identifier = str(uuid.uuid4())
        original = batch(identifier, "voice_ready")
        changed = batch(identifier, "voice_unavailable")
        with WitnessedStore(data, control, initialize=True):
            pass
        shutil.copyfile(database, archive / "old-db")
        shutil.copyfile(witness, archive / "old-checkpoint")
        with WitnessedStore(data, control) as store, ReceiverPrototype(store, (OLD,)) as server:
            if send(server, identifier, original) != (204, [identifier], b""):
                raise AssertionError("initial ACK missing")
            if send(server, identifier, changed) != (409, [], b""):
                raise AssertionError("confirmed prefix did not reject conflict")
            # Test-only external pin, kept outside the two restored files.
            pin = witness.read_bytes()
        shutil.copyfile(database, archive / "confirmed-db")
        shutil.copyfile(witness, archive / "confirmed-checkpoint")
        shutil.copyfile(archive / "old-db", database)
        shutil.copyfile(archive / "old-checkpoint", witness)
        yield data, control, archive, identifier, changed, pin


class JointRollbackTests(unittest.TestCase):
    def test_matching_old_pair_accepts_conflict_after_confirmed_prefix_loss(self):
        with rolled_back_pair() as (data, control, _, identifier, changed, pin):
            with WitnessedStore(data, control) as store, ReceiverPrototype(store, (OLD,)) as server:
                self.assertEqual(store.count(), 0)
                self.assertEqual(checkpoint(control)[1], 0)
                self.assertEqual(send(server, identifier, changed), (204, [identifier], b""))
                self.assertEqual(checkpoint(control)[1], 1)
                self.assertNotEqual((control / WITNESS).read_bytes(), pin)

    def test_external_exact_pin_refuses_old_pair_before_listener(self):
        def open_pinned(data, control, pin):
            with WitnessedStore(data, control) as store:
                if (control / WITNESS).read_bytes() != pin:
                    raise WitnessError("external checkpoint mismatch")
                with ReceiverPrototype(store, (OLD,)) as server:
                    return send(server, identifier, changed)

        with rolled_back_pair() as (data, control, archive, identifier, changed, pin):
            with patch(__name__ + ".ReceiverPrototype") as listener:
                with self.assertRaisesRegex(WitnessError, "external checkpoint mismatch"):
                    open_pinned(data, control, pin)
                listener.assert_not_called()
            shutil.copyfile(archive / "confirmed-db", data / "identity.sqlite")
            shutil.copyfile(archive / "confirmed-checkpoint", control / WITNESS)
            self.assertEqual(open_pinned(data, control, pin), (409, [], b""))


class WitnessTests(unittest.TestCase):
    def test_new_ack_after_publish_and_duplicate_without_rewriting(self):
        with directories() as (data, control, _), WitnessedStore(data, control, initialize=True) as store:
            identifier = str(uuid.uuid4())
            body = batch(identifier, "voice_ready")
            publish = store._publish
            observed = []

            def check_publish(candidate):
                self.assertFalse(store.connection.in_transaction)
                self.assertEqual(store.count(), 1)
                publish(candidate)
                observed.append(checkpoint(control))

            with patch.object(store, "_publish", side_effect=check_publish) as writer:
                with ReceiverPrototype(store, (OLD,)) as server:
                    self.assertEqual(send(server, identifier, body), (204, [identifier], b""))
                    self.assertEqual(send(server, identifier, body), (204, [identifier], b""))
                self.assertEqual(writer.call_count, 1)
            raw = (control / WITNESS).read_bytes()
            self.assertLessEqual(len(raw), CONTROL_BYTES)
            self.assertNotIn(identifier.encode(), raw)
            self.assertNotIn(b"device-a", raw)
            self.assertNotIn(b"voice_ready", raw)
            self.assertEqual(observed[0][1:3], [1, 0])

    def test_publish_failure_latches_and_requires_exact_restore(self):
        with directories() as (data, control, archive):
            database = data / "identity.sqlite"
            with WitnessedStore(data, control, initialize=True):
                pass
            shutil.copyfile(database, archive / "previous")
            identifier = str(uuid.uuid4())
            body = batch(identifier, "voice_ready")
            with WitnessedStore(data, control) as store, ReceiverPrototype(store, (OLD,)) as server:
                with patch("operational_witness_fixture.os.replace", side_effect=OSError):
                    self.assertEqual(send(server, identifier, body), (503, [], b""))
                self.assertEqual(store.count(), 1)
                self.assertEqual(checkpoint(control)[1], 0)
                self.assertEqual(send(server, identifier, body), (503, [], b""))
            with self.assertRaises(WitnessError):
                WitnessedStore(data, control)
            # Synthetic operator recovery. Clearing staging alone is not proof.
            (control / STAGING).unlink()
            with self.assertRaises(WitnessError):
                WitnessedStore(data, control)
            shutil.copyfile(archive / "previous", database)
            with WitnessedStore(data, control) as store, ReceiverPrototype(store, (OLD,)) as server:
                self.assertEqual(send(server, identifier, body), (204, [identifier], b""))

    def test_uncertain_directory_sync_rechecks_and_never_rewinds_confirmed_database(self):
        with directories() as (data, control, archive):
            database = data / "identity.sqlite"
            with WitnessedStore(data, control, initialize=True):
                pass
            shutil.copyfile(database, archive / "previous")
            identifier = str(uuid.uuid4())
            body = batch(identifier, "voice_ready")
            with WitnessedStore(data, control) as store, ReceiverPrototype(store, (OLD,)) as server:
                real_sync = os.fsync

                def fail_directory(fd):
                    if fd == store.control:
                        raise OSError("synthetic directory sync failure")
                    real_sync(fd)

                with patch("operational_witness_fixture.os.fsync", side_effect=fail_directory):
                    self.assertEqual(send(server, identifier, body), (503, [], b""))
                self.assertEqual(checkpoint(control)[1], 1)
            # Rename survived this host run. Startup must sync both file and directory.
            with patch("operational_witness_fixture.os.fsync", wraps=os.fsync) as sync:
                with WitnessedStore(data, control) as store, ReceiverPrototype(store, (OLD,)) as server:
                    self.assertEqual(sync.call_count, 2)
                    self.assertEqual(send(server, identifier, body), (204, [identifier], b""))
            shutil.copyfile(archive / "previous", database)
            with self.assertRaises(WitnessError):
                WitnessedStore(data, control)

    def test_retirement_preserves_generation_clock_and_namespace_commitment(self):
        identifier = str(uuid.uuid4())
        body = batch(identifier, "voice_ready")
        final = []
        with directories() as (data, control, archive):
            with WitnessedStore(data, control, initialize=True):
                pass
            database = data / "identity.sqlite"
            shutil.copyfile(database, archive / "genesis-db")
            shutil.copyfile(control / WITNESS, archive / "genesis-control")
            for key in (OLD, OTHER):
                # Fork the synthetic history from one identical genesis.
                shutil.copyfile(archive / "genesis-db", database)
                shutil.copyfile(archive / "genesis-control", control / WITNESS)
                with WitnessedStore(data, control) as store:
                    with ReceiverPrototype(store, (OLD, NEXT, OTHER)) as server:
                        self.assertEqual(send(server, identifier, body, key=key), (204, [identifier], b""))
                        store.advance(2)
                        replay_key = NEXT if key is OLD else OTHER
                        self.assertEqual(send(server, identifier, body, key=replay_key), (204, [identifier], b""))
                        self.assertEqual(checkpoint(control)[1:3], [2, 2])
                        store.advance(5)
                    self.assertEqual(store.count(), 0)
                    final.append(checkpoint(control))
                if key is OLD:
                    shutil.copyfile(database, archive / "first-retired-db")
                else:
                    shutil.copyfile(database, archive / "second-retired-db")
                    shutil.copyfile(archive / "first-retired-db", database)
                    with self.assertRaises(WitnessError):
                        WitnessedStore(data, control)
                    shutil.copyfile(archive / "second-retired-db", database)
                with WitnessedStore(data, control) as store:
                    self.assertEqual(store.clock(), (5, 0))
                    self.assertEqual(checkpoint(control)[1:3], [3, 5])
                    store.advance(4)
                    self.assertEqual(checkpoint(control)[1:3], [4, 5])
                with WitnessedStore(data, control) as store:
                    self.assertEqual(store.clock(), (5, 1))
                    with ReceiverPrototype(store, (NEXT, OTHER)) as server:
                        self.assertEqual(send(server, identifier, body, key=replay_key), (503, [], b""))
        self.assertEqual(final[0][1:4], final[1][1:4])
        self.assertNotEqual(final[0][4], final[1][4])

    def test_different_device_changes_live_commitment_even_for_identical_bytes(self):
        identifier = str(uuid.uuid4())
        body = batch(identifier, "voice_ready")
        states = []
        for key in (OLD, OTHER):
            with directories() as (data, control, _), WitnessedStore(data, control, initialize=True) as store:
                with ReceiverPrototype(store, (OLD, OTHER)) as server:
                    self.assertEqual(send(server, identifier, body, key=key), (204, [identifier], b""))
                states.append(checkpoint(control)[3])
        self.assertNotEqual(*states)


class ExternalCheckpointSelectionTests(unittest.TestCase):
    def test_listener_requires_readable_exact_pin_even_at_same_generation(self):
        with directories() as (data, control, archive):
            fork_data, fork_control = archive / "fork-data", archive / "fork-control"
            database = "identity.sqlite"
            with WitnessedStore(data, control, initialize=True):
                pass
            shutil.copytree(data, fork_data)
            shutil.copytree(control, fork_control)
            identifier = str(uuid.uuid4())
            for db, witness, event in (
                (data, control, "voice_ready"),
                (fork_data, fork_control, "voice_unavailable"),
            ):
                with WitnessedStore(db, witness) as store:
                    self.assertEqual(store.accept(OLD.slot, identifier, batch(identifier, event)).value, "new")

            pin = archive / "operator-checkpoint"
            expected = (control / WITNESS).read_bytes()
            fork = (fork_control / WITNESS).read_bytes()
            self.assertEqual(checkpoint(control)[1:3], checkpoint(fork_control)[1:3])
            self.assertNotEqual(checkpoint(control)[4], checkpoint(fork_control)[4])

            def select(db, witness):
                try:
                    with pin.open("rb") as source:
                        observed = source.read(CONTROL_BYTES + 1)
                except OSError:
                    raise WitnessError("external checkpoint unavailable") from None
                with WitnessedStore(db, witness) as store:
                    if not observed or observed != (witness / WITNESS).read_bytes():
                        raise WitnessError("external checkpoint mismatch")
                    ReceiverPrototype(store, (OLD,))

            with patch(__name__ + ".ReceiverPrototype") as listener:
                for label, content in (("missing", None), ("empty", b""), ("unreadable", "directory"),
                                       ("mismatch", fork)):
                    with self.subTest(label=label):
                        if content == "directory":
                            pin.mkdir()
                        elif content is not None:
                            pin.write_bytes(content)
                        with self.assertRaises(WitnessError):
                            select(data, control)
                        listener.assert_not_called()
                        if content == "directory":
                            pin.rmdir()
                        elif content is not None:
                            self.assertEqual(pin.read_bytes(), content)
                            pin.unlink()
                        else:
                            self.assertFalse(pin.exists())
                        self.assertEqual((control / WITNESS).read_bytes(), expected)
                pin.write_bytes(expected)
                with self.assertRaises(WitnessError):
                    select(fork_data, fork_control)
                listener.assert_not_called()
                self.assertEqual(pin.read_bytes(), expected)
                self.assertEqual((fork_control / WITNESS).read_bytes(), fork)
                self.assertTrue((data / database).exists())
                select(data, control)
                listener.assert_called_once()


class ForwardRecoveryBoundaryTests(unittest.TestCase):
    def test_higher_generation_does_not_prove_trusted_prefix(self):
        # A deliberately divergent synthetic successor is built from genesis.
        # Its higher generation is not evidence that it extends the trusted branch.
        with rolled_back_pair() as (data, control, archive, identifier, changed, pin):
            first_generation = json.loads(pin)[1]
            with WitnessedStore(data, control) as store, ReceiverPrototype(store, (OLD,)) as server:
                self.assertEqual(send(server, identifier, changed), (204, [identifier], b""))
                extra = str(uuid.uuid4())
                self.assertEqual(send(server, extra, batch(extra, "voice_ready")), (204, [extra], b""))
                fork = (control / WITNESS).read_bytes()
                self.assertGreater(json.loads(fork)[1], first_generation)
            (control / WITNESS).write_bytes(pin)
            database = data / "identity.sqlite"
            preserved = database.read_bytes()
            with self.assertRaises(WitnessError):
                WitnessedStore(data, control)
            self.assertEqual(database.read_bytes(), preserved)
            self.assertEqual((control / WITNESS).read_bytes(), pin)
            # Counterexample to blanket numeric-ahead adoption: manually applying
            # the fork's witness in this disposable fixture would reopen it.
            (control / WITNESS).write_bytes(fork)
            with WitnessedStore(data, control) as store, ReceiverPrototype(store, (OLD,)) as server:
                self.assertEqual(send(server, identifier, changed), (204, [identifier], b""))
                self.assertEqual(send(server, identifier, batch(identifier, "voice_ready")), (409, [], b""))
