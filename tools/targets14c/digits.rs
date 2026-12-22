#![no_std]
// Caller supplies n readable bytes and a non-null address even for n=0.
#[no_mangle]
pub unsafe extern "C" fn rust_digits(p: *const u8, n: usize) -> u64 {
    let mut count = 0u64;
    for i in 0..n {
        count += ((*p.add(i)).wrapping_sub(48) < 10) as u64;
    }
    count
}
