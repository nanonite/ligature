use creusot_std::prelude::*;

#[requires(a@ < i64::MAX@)]
#[ensures(result@ == a@ + 1)]
pub fn increment(a: i64) -> i64 {
    a + 1
}
