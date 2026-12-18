//! Termination of `docrag add` (as docrag 0.4's cli.py `stop_writer`): SIGTERM, SIGINT and, on Windows, Ctrl-C and
//! Ctrl-Break only set a flag. The writer stops at its next check: before a document, while docmill runs (docmill
//! is killed) and before a document's publication. A publication that has begun is finished first, so the journal
//! and the reported results agree, and the add then exits 1 with "Add interrupted. Published n of m files."

use std::io;
use std::sync::atomic::{AtomicBool, Ordering};

static STOPPING: AtomicBool = AtomicBool::new(false);

/// Whether a termination signal arrived.
pub fn stopping() -> bool {
    STOPPING.load(Ordering::SeqCst)
}

/// The error a writer step returns when it stops for a signal.
pub fn interrupted() -> super::Error {
    super::Error::Io(io::Error::new(io::ErrorKind::Interrupted, "Add interrupted."))
}

/// `Err(interrupted())` once a signal arrived: a check point outside publication.
pub fn check() -> super::Result<()> {
    if stopping() { Err(interrupted()) } else { Ok(()) }
}

/// Whether `e` is a stop for a signal.
pub fn is_interrupted(e: &super::Error) -> bool {
    matches!(e, super::Error::Io(io) if io.kind() == io::ErrorKind::Interrupted) && stopping()
}

#[cfg(unix)]
extern "C" fn on_signal(_: libc::c_int) {
    STOPPING.store(true, Ordering::SeqCst);
}

/// Route termination signals to the flag, for the rest of this process.
#[cfg(unix)]
pub fn install() {
    for sig in [libc::SIGTERM, libc::SIGINT] {
        // SAFETY: the handler only stores to an atomic, which is async-signal-safe; SA_RESTART keeps blocking
        // calls running.
        unsafe {
            let mut action: libc::sigaction = std::mem::zeroed();
            action.sa_sigaction = on_signal as extern "C" fn(libc::c_int) as usize;
            action.sa_flags = libc::SA_RESTART;
            libc::sigemptyset(&mut action.sa_mask);
            libc::sigaction(sig, &action, std::ptr::null_mut());
        }
    }
}

#[cfg(windows)]
unsafe extern "system" fn on_control(kind: u32) -> i32 {
    use windows_sys::Win32::System::Console::{CTRL_BREAK_EVENT, CTRL_C_EVENT};
    if kind == CTRL_C_EVENT || kind == CTRL_BREAK_EVENT {
        STOPPING.store(true, Ordering::SeqCst);
        return 1;
    }
    0
}

/// Route Ctrl-C and Ctrl-Break (what docrag sends a writer past its deadline) to the flag.
#[cfg(windows)]
pub fn install() {
    // SAFETY: the handler only stores to an atomic.
    unsafe {
        windows_sys::Win32::System::Console::SetConsoleCtrlHandler(Some(on_control), 1);
    }
}
