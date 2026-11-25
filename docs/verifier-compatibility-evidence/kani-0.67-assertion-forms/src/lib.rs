pub mod proofs {
    #[kani::proof]
    pub fn kani_assert_with_message() {
        let x: u8 = kani::any();
        kani::assert(x == x, "x equals itself");
    }

    #[kani::proof]
    pub fn assert_macro() {
        let x: u8 = kani::any();
        assert!(x == x, "x equals itself");
    }

    #[kani::proof]
    #[kani::unwind(5)]
    pub fn assertions_in_bounded_loop() {
        let xs: [u8; 3] = kani::any();
        let mut i = 0;
        while i < 3 {
            kani::assert(xs[i] == xs[i], "element reflexive");
            assert!(xs[i] == xs[i]);
            i += 1;
        }
    }

    #[kani::proof]
    pub fn assume_only() {
        let x: u8 = kani::any();
        kani::assume(x < 100);
    }

    #[kani::proof]
    pub fn cover_only() {
        let x: u8 = kani::any();
        kani::cover!(x == 3);
    }

    #[kani::proof]
    pub fn direct_bounds_only() {
        let xs: [u8; 3] = kani::any();
        let i: usize = kani::any();
        kani::assume(i < 3);
        let _ = xs[i];
    }

    fn read_at(xs: &[u8; 3], i: usize) -> u8 {
        xs[i]
    }

    #[kani::proof]
    pub fn safety_only() {
        let xs: [u8; 3] = kani::any();
        let i: usize = kani::any();
        kani::assume(i < 3);
        let _ = read_at(&xs, i);
    }
}
