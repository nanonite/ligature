// Probe: the only generated lemma that Verus accepts copies the target's
// actual requires expression into the lemma. Nothing in --output-json or
// call_requires supplied that expression.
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
        0 < offset,
        offset <= out_len,
    ensures
        #[verifier::proof_note("ligature:Test.C001")]
        input_domain_Test_C001(offset, out_len),
{
}

}
