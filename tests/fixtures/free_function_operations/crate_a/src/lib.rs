#[path = "../../shared/src/coding.rs"]
mod coding;

use crate::coding::put_fixed32;

pub struct Aead {
    tag: u32,
}

impl Aead {
    pub fn masked_tag(&self) -> u32 {
        coding::mask(self.tag)
    }

    pub fn wrong_target_tag(&self) -> u32 {
        coding::wrong_target::mask(self.tag)
    }

    pub fn write_tag(&self, out: &mut Vec<u8>) {
        coding::put_fixed32(out, self.tag);
    }

    pub fn write_tag_imported(&self, out: &mut Vec<u8>) {
        put_fixed32(out, self.tag);
    }
}
