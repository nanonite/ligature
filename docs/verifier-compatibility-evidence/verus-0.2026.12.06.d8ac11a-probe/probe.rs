use vstd::prelude::*;

verus! {

fn add_comm_probe(a: u32, b: u32) -> (r: u32)
    requires
        a <= 100,
        b <= 100,
    ensures
        #![verifier::proof_note("ligature:Probe.C001")]
        r == a + b,
{
    a + b
}

} // verus!
