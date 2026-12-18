#[path = "../../shared/src/coding.rs"]
mod coding;

use crate::coding::put_fixed32;

pub struct Block {
    crc: u32,
}

impl Block {
    pub fn masked_crc(&self) -> u32 {
        coding::mask(self.crc)
    }

    pub fn wrong_target_crc(&self) -> u32 {
        coding::wrong_target::mask(self.crc)
    }

    pub fn write_crc(&self, out: &mut Vec<u8>) {
        coding::put_fixed32(out, self.crc);
    }

    pub fn write_crc_imported(&self, out: &mut Vec<u8>) {
        put_fixed32(out, self.crc);
    }
}
