// Probe: a Ligature-owned lemma file would be a module of the crate, not part
// of the target's own module. A private target (the pilot's
// `incremental_copy_slow`) cannot be named from a sibling module, so the
// generated lemma cannot bind to it without editing the target's module.
use vstd::prelude::*;

verus! {

mod implementation {
    use vstd::prelude::*;

    pub fn target(offset: usize, out_len: usize) -> (r: usize)
        requires
            0 < offset,
            offset <= out_len,
    {
        offset
    }
}

mod coverage {
    use vstd::prelude::*;

    proof fn domain_covered_Test_C001(offset: usize, out_len: usize)
        requires
            call_requires(super::implementation::target, (offset, out_len)),
    {
    }
}

}
