// Probe: can a generated lemma assume the target's own requires through
// call_requires, without copying the requires clause into the lemma?
//
// This is the shape suggested by plan.md / chainlink #250:
//
//   proof fn domain_covered_<obl>(<bindings>)
//       requires call_requires(<target>, (<bindings>))
//       ensures input_domain_<obl>(<bindings>)
//
// The target's actual requires is `0 < offset && offset <= out_len`.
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
}

}
