// Shared by both fixture crates through a #[path] module declaration. The
// extractor must not let the two owners collapse into one identity once it
// starts binding free-function operations (chainlink #259 gap 3).

pub fn mask(crc: u32) -> u32 {
    ((crc >> 15) | (crc << 17)).wrapping_add(0xa282_ead8)
}

pub fn put_fixed32(out: &mut Vec<u8>, value: u32) {
    out.extend_from_slice(&value.to_le_bytes());
}

/// Same basename as the real helper above. A call to this must never bind
/// to the `Codec.mask` concept operation.
pub mod wrong_target {
    pub fn mask(crc: u32) -> u32 {
        crc
    }
}
