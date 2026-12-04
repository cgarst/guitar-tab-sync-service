//! The separator as a C library, for Android: `cargo rustc --release --lib --crate-type cdylib`.

use std::ffi::{CStr, CString, c_char, c_void};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};

use crate::audio::Format;
use crate::engine::Device;
use crate::{Error, Job};

static CANCEL: AtomicBool = AtomicBool::new(false);

pub type Progress = Option<unsafe extern "C" fn(line: *const c_char, user: *mut c_void)>;

/// 0 done, 1 failed, 2 cancelled, 3 the model could not run.
///
/// # Safety
/// The strings must be NUL-terminated, and `error` must have room for `error_len` bytes.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn stems_separate(
    input: *const c_char,
    out: *const c_char,
    format: *const c_char,
    models: *const c_char,
    threads: u32,
    progress: Progress,
    user: *mut c_void,
    error: *mut c_char,
    error_len: usize,
) -> i32 {
    let text = |p: *const c_char| -> Result<String, Error> {
        if p.is_null() {
            return Err(Error::Other("a required argument is missing".into()));
        }
        unsafe { CStr::from_ptr(p) }.to_str().map(str::to_owned).map_err(|e| Error::Other(e.to_string()))
    };
    CANCEL.store(false, Ordering::Relaxed);
    let result = std::panic::catch_unwind(|| -> Result<(), Error> {
        let name = text(format)?;
        let job = Job {
            input: PathBuf::from(text(input)?),
            out: PathBuf::from(text(out)?),
            format: Format::parse(&name).ok_or_else(|| Error::Other(format!("unknown format {name}")))?,
            models: PathBuf::from(text(models)?),
            device: Some(Device::Cpu),
            threads: threads as usize,
        };
        crate::run(&job, &CANCEL, &mut |line| {
            if let (Some(report), Ok(line)) = (progress, CString::new(line)) {
                unsafe { report(line.as_ptr(), user) }
            }
        })
    })
    .unwrap_or_else(|_| Err(Error::Other("the separator crashed".into())));
    let Err(failure) = result else { return 0 };
    if !error.is_null() && error_len > 0 {
        let message = failure.to_string();
        let n = message.len().min(error_len - 1);
        unsafe {
            std::ptr::copy_nonoverlapping(message.as_ptr(), error.cast::<u8>(), n);
            *error.add(n) = 0;
        }
    }
    match failure {
        Error::Cancelled => 2,
        Error::Engine(_) => 3,
        Error::Other(_) => 1,
    }
}

/// Ask the running separation to stop. Safe to call from another thread.
#[unsafe(no_mangle)]
pub extern "C" fn stems_cancel() {
    CANCEL.store(true, Ordering::Relaxed);
}
