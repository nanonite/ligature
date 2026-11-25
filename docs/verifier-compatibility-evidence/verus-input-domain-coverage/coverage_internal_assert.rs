// Probe: a lemma whose ensures carries the note but whose body fails an
// internal assertion. The note still appears in obligation_proof_notes,
// failed_proof_notes stays empty, and only whole-run success/errors reveal
// the failure.
use vstd::prelude::*;

verus! {

pub fn target(offset: usize, out_len: usize) -> (r: usize)
    requires
        0 < offset,
        offset <= out_len,
{
    offset
}

pub open spec fn input_domain_Test_C001(offset: usize, out_len: usize) -> bool {
    0 < offset && offset <= out_len
}

proof fn domain_covered_Test_C001(offset: usize, out_len: usize)
    requires
        call_requires(target, (offset, out_len)),
    ensures
        #[verifier::proof_note("ligature:Test.C001")]
        input_domain_Test_C001(offset, out_len),
{
    assert(input_domain_Test_C001(offset, out_len)) by(compute);
}

}
