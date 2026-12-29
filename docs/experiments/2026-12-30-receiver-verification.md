# Synthetic operational receiver verification

Host-only prototype, not deployment code. No production credentials, real
events, device connection, or live service are needed. Run:

`python3 -m unittest discover -s tests -p 'test_operational_receiver*.py' -v`

The synthetic fixtures use fixed dummy keys, a local ephemeral HTTP listener
and a temporary SQLite database. Tests cover authentication, replay, bounded
receipt retention, page exhaustion, process death before/after commit, real
SQLite lock contention, and refusal to open a database with a corrupted header.

Verified: full standalone public-branch suite 22 tests on macOS; the two new
storage-fault tests also passed on isolated ARMv7 Linux SQLite 3.40.1. With
rollback DELETE + EXTRA, a reader lock at commit produces 503 without ACK;
the transaction rolls back and exact retry commits once. The corrupted
synthetic header is not replaced. EXTRA must be set on each connection.

The optional dedicated Linux tmpfs and macOS disk-image probes have strict
guards; they are not part of default discovery. Prior isolated tests found
kernel ENOSPC can be handled without losing acknowledged receipts and
without double insertion on retry. Controlled remount is not power-loss
proof. Sampled main+journal peaks are not a production quota guarantee.

Next: explicit persistent receiver-only filesystem admission and startup
integrity policy, verified on a disposable Linux target. No firmware change.

Additional payload corruption case (single synthetic byte changed on disk):
SQLite's integrity_check returned ok, while the stored SHA-256 disagreed
with the actual body. Startup must validate both structural integrity and
application-level invariants. This is a demonstrated gap, not a fix.
Standalone public suite 23/23; the three storage-fault tests also passed
on isolated ARMv7 Linux.

The prototype now rejects mismatched live receipt digests, invalid receipt
invariants and duplicate identities at startup before binding. It checks a
single read snapshot. A blocked clock continues to deny authenticated
writes. Standalone suite 26/26, isolated ARMv7 storage faults 6/6.
No claim of tamper-proof storage: a writer who can recompute a digest or
restore an older DB can defeat unkeyed application-level checks.

Fixed fixture DDL is now pinned; an altered table, unexpected trigger,
or already-existing empty/tableless database cannot start or silently reset
the clock. Live receipt digest corruption also refuses 204 on replay and
prevents expiry from discarding the invalid body. Standalone suite 29/29,
ARMv7 storage fault 9/9 and nested fixture 10/10 (also 10/10 on Mac).
Production provisioning, deliberate migration, trusted restoration, mount
and filesystem race handling remain separate acceptance gates.

Detected runtime receipt corruption now latches all authenticated ingest
and clock advance for the lifetime of the synthetic store, including
unrelated device IDs. Invalid authentication remains 401. The independent
incident policy across restart and trusted recovery remain unimplemented.
