// Probe: the only generic-requires axiom in the pinned Verus goes
//   user-declared requires ==> call_requires(target, args)
// This direction verifies.
use vstd::prelude::*;

verus! {

pub fn target(x: u8)
    requires
        x == 0,
{
}

proof fn forward(x: u8)
    requires
        x == 0,
    ensures
        call_requires(target, (x,)),
{
}

}
