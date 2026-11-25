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
        target.requires((x,)),
{
}
}
