use creusot_std::prelude::*;

#[requires(a@ < i64::MAX@)]
#[ensures(result@ == a@ + 2)]
pub fn wrong_increment(a: i64) -> i64 {
    a + 1
}
