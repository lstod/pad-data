//! Toolchain spike: one export over the proved `hello::add_checked`, re-checking its `requires`.

#[global_allocator]
static HEAP: std::alloc::Heap = std::alloc::Heap;

/// `a + b`, or `u32::MAX` when the inputs break `add_checked`'s `requires`.
#[unsafe(no_mangle)]
pub extern "C" fn spike_add(a: u32, b: u32) -> u32 {
    if a > 255 || b > 255 || a + b >= 256 {
        return u32::MAX;
    }
    hello::add_checked(a as u8, b as u8) as u32
}
