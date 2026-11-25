// Probe: the reverse of the generic-requires axiom is NOT available.
// Assuming call_requires does not give the target's actual requires, so a
// lemma cannot learn `x == 0` from it in the pinned Verus.
use vstd::prelude::*;

verus! {

pub fn target(x: u8)
    requires
        x == 0,
{
}

proof fn reverse(x: u8)
    requires
        call_requires(target, (x,)),
    ensures
        x == 0,
{
}

}
