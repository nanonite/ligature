pub fn increment(x: u32) -> u32 {
    x + 1
}

#[kani::proof]
fn kani_increment_matches_postcondition_for_all_nonmax_inputs() {
    let x: u32 = kani::any();
    kani::assume(x < u32::MAX);
    assert_eq!(increment(x), x + 1);
}

#[kani::proof]
fn kani_increment_negative_control() {
    let x: u32 = kani::any();
    kani::assume(x < u32::MAX - 1);
    // Deliberately false: proves the capture records a real failure, not
    // merely that the tool launched.
    assert_eq!(increment(x), x + 2);
}
