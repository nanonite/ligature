use vstd::prelude::*;
verus! {
pub fn target(x: u8)
    requires
        x == 0,
{
}

proof fn reverse(x: u8)
    requires
        target.requires((x,)),
    ensures
        x == 0,
{
}
}
