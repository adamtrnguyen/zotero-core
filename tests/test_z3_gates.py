"""Z3 formal verification over the real pure decision functions in `domain/services/gates.py`.

NO SHADOW MODELS: every Z3 formula is constructed by exhaustive truth-table lifting
from executing the real production functions over their finite input domains. Every
proof checks:
  1. sat-assumption sanity (premises are satisfiable, never vacuously unsat),
  2. universal safety/monotonicity property (negation is unsat), and
  3. negative-control mutation (a deliberately broken variant yields sat + counterexample).
"""

from __future__ import annotations

import itertools

import z3

from zotero_core.domain.errors import Reason
from zotero_core.domain.read_mode import ReadMode
from zotero_core.domain.services.gates import (
    VerificationOutcome,
    attribute_liveness,
    classify_duplicate_candidate,
    partition_trash_batch,
    verification_verdict,
)

# ---------------------------------------------------------------------------
# 1. Post-write verification verdict: (ReadMode x exists x matched) -> Outcome
# ---------------------------------------------------------------------------

_READ_MODES = (ReadMode.LIVE, ReadMode.SNAPSHOT, ReadMode.NONE)
_OUTCOME_CODES = {
    VerificationOutcome.VERIFIED: 0,
    VerificationOutcome.UNVERIFIED: 1,
    VerificationOutcome.FAILED: 2,
}


def _lift_verification_verdict(fn, mode_var: z3.ArithRef, exists_var, matched_var) -> z3.ArithRef:
    """Truth-table lift `fn(read_mode, exists=..., matched=...)` into a Z3 integer expression."""
    expr: z3.ArithRef = z3.IntVal(-1)
    for idx, mode in enumerate(_READ_MODES):
        for exists, matched in itertools.product((False, True), repeat=2):
            out = _OUTCOME_CODES[fn(mode, exists=exists, matched=matched)]
            cond = z3.And(
                mode_var == idx,
                exists_var if exists else z3.Not(exists_var),
                matched_var if matched else z3.Not(matched_var),
            )
            expr = z3.If(cond, z3.IntVal(out), expr)
    return expr


def test_z3_verification_verdict_soundness_and_snapshot_safety():
    mode = z3.Int("read_mode")
    exists = z3.Bool("exists")
    matched = z3.Bool("matched")
    domain = z3.And(mode >= 0, mode < len(_READ_MODES))

    out = _lift_verification_verdict(verification_verdict, mode, exists, matched)

    # Sat-assumption sanity: domain is satisfiable and each outcome is reachable.
    for code in _OUTCOME_CODES.values():
        s = z3.Solver()
        s.add(domain, out == code)
        assert s.check() == z3.sat

    # Property 1 (CLAUDE.md hard rule): SNAPSHOT or NONE NEVER yields FAILED.
    s1 = z3.Solver()
    s1.add(domain, mode != 0)
    assert s1.check() == z3.sat
    s1.add(out == _OUTCOME_CODES[VerificationOutcome.FAILED])
    assert s1.check() == z3.unsat

    # Property 2: LIVE disagreement or missing row ALWAYS yields FAILED.
    s2 = z3.Solver()
    s2.add(domain, mode == 0, z3.Not(z3.And(exists, matched)))
    assert s2.check() == z3.sat
    s2.add(out != _OUTCOME_CODES[VerificationOutcome.FAILED])
    assert s2.check() == z3.unsat

    # Property 3: exists & matched ALWAYS yields VERIFIED regardless of ReadMode.
    s3 = z3.Solver()
    s3.add(domain, exists, matched)
    assert s3.check() == z3.sat
    s3.add(out != _OUTCOME_CODES[VerificationOutcome.VERIFIED])
    assert s3.check() == z3.unsat

    # Negative control: a buggy verdict that fails on SNAPSHOT must be caught by Z3.
    def _buggy_verdict(rm: ReadMode, *, exists: bool, matched: bool) -> VerificationOutcome:
        return VerificationOutcome.VERIFIED if (exists and matched) else VerificationOutcome.FAILED

    buggy_out = _lift_verification_verdict(_buggy_verdict, mode, exists, matched)
    neg = z3.Solver()
    neg.add(domain, mode == 1, buggy_out == _OUTCOME_CODES[VerificationOutcome.FAILED])
    assert neg.check() == z3.sat


# ---------------------------------------------------------------------------
# 2. Duplicate tier classifier: (doi, isbn, uuid, title, surname, trashed)
# ---------------------------------------------------------------------------

_DUP_RANK = {"ok": 0, "warn": 1, "block": 2}


def _lift_duplicate_classifier(fn, bits: tuple[z3.BoolRef, ...]) -> z3.ArithRef:
    doi, isbn, uuid, title, surname, trashed = bits
    expr: z3.ArithRef = z3.IntVal(-1)
    for vals in itertools.product((False, True), repeat=6):
        d, i, u, t, s, tr = vals
        rank = _DUP_RANK[
            fn(
                doi_match=d,
                isbn_match=i,
                uuid_match=u,
                title_match=t,
                surname_match=s,
                trashed=tr,
            )
        ]
        cond = z3.And(*[var if val else z3.Not(var) for var, val in zip(bits, vals, strict=True)])
        expr = z3.If(cond, z3.IntVal(rank), expr)
    return expr


def test_z3_duplicate_classifier_invariants_and_monotonicity():
    bits = tuple(z3.Bool(n) for n in ("doi", "isbn", "uuid", "title", "surname", "trashed"))
    doi, isbn, uuid, title, surname, trashed = bits
    rank = _lift_duplicate_classifier(classify_duplicate_candidate, bits)

    # Sat-assumption sanity: all three verdicts (ok, warn, block) are reachable.
    for val in _DUP_RANK.values():
        s = z3.Solver()
        s.add(rank == val)
        assert s.check() == z3.sat

    # Property 1: Trashed items NEVER block or warn (always ok).
    s1 = z3.Solver()
    s1.add(trashed)
    assert s1.check() == z3.sat
    s1.add(rank != _DUP_RANK["ok"])
    assert s1.check() == z3.unsat

    # Property 2: Title-only (without surname and without hard ID) NEVER warns or blocks.
    s2 = z3.Solver()
    s2.add(z3.Not(doi), z3.Not(isbn), z3.Not(uuid), title, z3.Not(surname))
    assert s2.check() == z3.sat
    s2.add(rank != _DUP_RANK["ok"])
    assert s2.check() == z3.unsat

    # Property 3: Any hard ID match on a live item ALWAYS blocks.
    s3 = z3.Solver()
    s3.add(z3.Not(trashed), z3.Or(doi, isbn, uuid))
    assert s3.check() == z3.sat
    s3.add(rank != _DUP_RANK["block"])
    assert s3.check() == z3.unsat

    # Property 4: Monotonicity on live items — adding match evidence never lowers tier.
    bits2 = tuple(z3.Bool(n + "2") for n in ("doi", "isbn", "uuid", "title", "surname", "trashed"))
    rank2 = _lift_duplicate_classifier(classify_duplicate_candidate, bits2)
    s4 = z3.Solver()
    s4.add(
        z3.Not(trashed),
        z3.Not(bits2[5]),
        *[z3.Implies(a, b) for a, b in zip(bits[:5], bits2[:5], strict=True)],
    )
    assert s4.check() == z3.sat
    s4.add(rank2 < rank)
    assert s4.check() == z3.unsat

    # Negative control: letting title-only warn violates Property 2 -> sat counterexample.
    def _buggy_dup(*, doi_match, isbn_match, uuid_match, title_match, surname_match, trashed):
        if trashed:
            return "ok"
        if doi_match or isbn_match or uuid_match:
            return "block"
        if title_match:
            return "warn"
        return "ok"

    buggy_rank = _lift_duplicate_classifier(_buggy_dup, bits)
    neg = z3.Solver()
    neg.add(
        z3.Not(doi),
        z3.Not(isbn),
        z3.Not(uuid),
        title,
        z3.Not(surname),
        buggy_rank != _DUP_RANK["ok"],
    )
    assert neg.check() == z3.sat


# ---------------------------------------------------------------------------
# 3. Liveness attribution: (probe_up x transport_error) -> (code, app_down)
# ---------------------------------------------------------------------------

_LIVENESS_CODES = (
    Reason.ZOTERO_NOT_RUNNING,
    Reason.COOKJOHN_NOT_INSTALLED,
    Reason.LINKER_NOT_INSTALLED,
    Reason.NOT_THE_LINKER,
    Reason.COOKJOHN_REFUSED,
    Reason.LINKER_REFUSED,
)
_CODE_INDEX = {code: idx for idx, code in enumerate(_LIVENESS_CODES)}


def _lift_liveness(fn, probe_up: z3.BoolRef, err_var: z3.ArithRef):
    out_code: z3.ArithRef = z3.IntVal(-1)
    out_down: z3.BoolRef = z3.BoolVal(False)
    for up in (False, True):
        for idx, code in enumerate(_LIVENESS_CODES):
            res_code, res_down = fn(up, code)
            cond = z3.And(probe_up if up else z3.Not(probe_up), err_var == idx)
            out_code = z3.If(cond, z3.IntVal(_CODE_INDEX[res_code]), out_code)
            out_down = z3.If(cond, z3.BoolVal(res_down), out_down)
    return out_code, out_down


def test_z3_liveness_attribution_soundness():
    probe_up = z3.Bool("probe_up")
    err = z3.Int("err")
    domain = z3.And(err >= 0, err < len(_LIVENESS_CODES))

    out_code, out_down = _lift_liveness(attribute_liveness, probe_up, err)

    # Sat sanity: both app_down=True and app_down=False are reachable.
    for flag in (True, False):
        s = z3.Solver()
        s.add(domain, out_down == flag)
        assert s.check() == z3.sat

    # Property 1: When probe_up is True, transport error is NEVER rewritten and app_down is False.
    s1 = z3.Solver()
    s1.add(domain, probe_up)
    assert s1.check() == z3.sat
    s1.add(z3.Or(out_code != err, out_down))
    assert s1.check() == z3.unsat

    # Property 2: Protocol/plugin-level refusals (NOT_THE_LINKER, LINKER_NOT_INSTALLED,
    # COOKJOHN_REFUSED, LINKER_REFUSED) are NEVER misattributed to ZOTERO_NOT_RUNNING.
    non_conn = z3.Or(
        err == _CODE_INDEX[Reason.LINKER_NOT_INSTALLED],
        err == _CODE_INDEX[Reason.NOT_THE_LINKER],
        err == _CODE_INDEX[Reason.COOKJOHN_REFUSED],
        err == _CODE_INDEX[Reason.LINKER_REFUSED],
    )
    s2 = z3.Solver()
    s2.add(domain, non_conn)
    assert s2.check() == z3.sat
    s2.add(z3.Or(out_code != err, out_down))
    assert s2.check() == z3.unsat

    # Property 3: Connection failures with probe_up=False ALWAYS attribute to ZOTERO_NOT_RUNNING.
    conn_fail = z3.Or(
        err == _CODE_INDEX[Reason.ZOTERO_NOT_RUNNING],
        err == _CODE_INDEX[Reason.COOKJOHN_NOT_INSTALLED],
    )
    s3 = z3.Solver()
    s3.add(domain, z3.Not(probe_up), conn_fail)
    assert s3.check() == z3.sat
    s3.add(z3.Or(out_code != _CODE_INDEX[Reason.ZOTERO_NOT_RUNNING], z3.Not(out_down)))
    assert s3.check() == z3.unsat

    # Negative control: attributing every error when probe_up=False breaks Property 2.
    def _buggy_liveness(up: bool, code: str) -> tuple[str, bool]:
        return (Reason.ZOTERO_NOT_RUNNING, True) if not up else (code, False)

    b_code, b_down = _lift_liveness(_buggy_liveness, probe_up, err)
    neg = z3.Solver()
    neg.add(domain, non_conn, z3.Or(b_code != err, b_down))
    assert neg.check() == z3.sat


# ---------------------------------------------------------------------------
# 4. Batch trash partition: (want_trashed x force x trashed_flags[0..N-1])
# ---------------------------------------------------------------------------

_BATCH_CODES = {
    None: 0,
    Reason.ALREADY_TRASHED: 1,
    Reason.NOT_TRASHED: 2,
    Reason.NOTHING_TO_DO: 3,
}


def _lift_trash_partition(fn, n: int, want: z3.BoolRef, force: z3.BoolRef, flags):
    code_expr: z3.ArithRef = z3.IntVal(-1)
    sent_mask: z3.ArithRef = z3.IntVal(0)
    noop_mask: z3.ArithRef = z3.IntVal(0)
    for w, f in itertools.product((False, True), repeat=2):
        for fs in itertools.product((False, True), repeat=n):
            code, send_idx, noop_idx = fn(want_trashed=w, force=f, trashed_flags=fs)
            s_mask = sum(1 << i for i in send_idx)
            n_mask = sum(1 << i for i in noop_idx)
            cond = z3.And(
                want if w else z3.Not(want),
                force if f else z3.Not(force),
                *[fl if v else z3.Not(fl) for fl, v in zip(flags, fs, strict=True)],
            )
            code_expr = z3.If(cond, z3.IntVal(_BATCH_CODES[code]), code_expr)
            sent_mask = z3.If(cond, z3.IntVal(s_mask), sent_mask)
            noop_mask = z3.If(cond, z3.IntVal(n_mask), noop_mask)
    return code_expr, sent_mask, noop_mask


def test_z3_batch_trash_partition_safety():
    n = 3
    want = z3.Bool("want_trashed")
    force = z3.Bool("force")
    flags = tuple(z3.Bool(f"t{i}") for i in range(n))

    code, sent_mask, noop_mask = _lift_trash_partition(partition_trash_batch, n, want, force, flags)

    # Sat sanity: proceed (0) and all three block codes (1, 2, 3) are reachable.
    for val in _BATCH_CODES.values():
        s = z3.Solver()
        s.add(code == val)
        assert s.check() == z3.sat

    # Property 1: Whenever allowed (code == 0), sent_mask is non-empty, disjoint from noop_mask,
    # covers all indices together with noop_mask, and no sent item is already in want_trashed.
    full_mask = (1 << n) - 1
    s1 = z3.Solver()
    s1.add(code == 0)
    assert s1.check() == z3.sat
    sent_bad = z3.Or(
        sent_mask == 0,
        sent_mask + noop_mask != full_mask,
        *[z3.And((sent_mask / (1 << i)) % 2 == 1, flags[i] == want) for i in range(n)],
    )
    s1.add(sent_bad)
    assert s1.check() == z3.unsat

    # Property 2: Without force, any item already in want_trashed blocks.
    any_noop = z3.Or(*[f == want for f in flags])
    expected_block = z3.If(
        want, _BATCH_CODES[Reason.ALREADY_TRASHED], _BATCH_CODES[Reason.NOT_TRASHED]
    )
    s2 = z3.Solver()
    s2.add(z3.Not(force), any_noop)
    assert s2.check() == z3.sat
    s2.add(code != expected_block)
    assert s2.check() == z3.unsat

    # Property 3: Even with force=True, all items already in target state blocks NOTHING_TO_DO.
    all_noop = z3.And(*[f == want for f in flags])
    s3 = z3.Solver()
    s3.add(force, all_noop)
    assert s3.check() == z3.sat
    s3.add(code != _BATCH_CODES[Reason.NOTHING_TO_DO])
    assert s3.check() == z3.unsat

    # Negative control: allowing an empty send batch with force=True violates Property 3.
    def _buggy_partition(*, want_trashed: bool, force: bool, trashed_flags: tuple[bool, ...]):
        noop_i = tuple(i for i, t in enumerate(trashed_flags) if t == want_trashed)
        send_i = tuple(i for i, t in enumerate(trashed_flags) if t != want_trashed)
        if noop_i and not force:
            return (Reason.ALREADY_TRASHED if want_trashed else Reason.NOT_TRASHED), (), noop_i
        return None, send_i, noop_i

    b_code, _, _ = _lift_trash_partition(_buggy_partition, n, want, force, flags)
    neg = z3.Solver()
    neg.add(force, all_noop, b_code != _BATCH_CODES[Reason.NOTHING_TO_DO])
    assert neg.check() == z3.sat
