//! `ingest._figure_text`: the words a PDF prints inside each figure (pin numbers, part values, axis labels), read
//! from the PDF's text layer with pdfium, as the Python writer reads them with pypdfium2.
//!
//! Output is byte-identical to Python's because it is the same pdfium build, called the same way: the library is
//! the one inside the pypdfium2 wheel the Python writer pins (`uv.lock`), loaded at run time from beside the
//! `docrag` program (`libpdfium.so`, `pdfium.dll`, `libpdfium.dylib`) or from `DOCRAG_PDFIUM`. The static MUSL build
//! cannot load a shared library, so there the reading always fails and a PDF that keeps a figure is refused.

use serde_json::Value;
use std::collections::HashMap;
use std::path::{Path, PathBuf};

/// The library's file name beside the program.
#[cfg(windows)]
const LIBRARY: &str = "pdfium.dll";
#[cfg(target_os = "macos")]
const LIBRARY: &str = "libpdfium.dylib";
#[cfg(not(any(windows, target_os = "macos", target_env = "musl")))]
const LIBRARY: &str = "libpdfium.so";

/// One picture's location: its `self_ref`, page number and bounding box (l, t, r, b) with its origin.
struct Place<'a> {
    self_ref: &'a str,
    page_no: i64,
    bbox: [f64; 4],
    bottom_left: bool,
}

/// The first provenance of each picture that has one (`pic.prov[0]`).
fn places(doc: &Value) -> Vec<Place<'_>> {
    let mut out = Vec::new();
    for pic in doc["pictures"].as_array().into_iter().flatten() {
        let (Some(self_ref), Some(prov)) = (pic["self_ref"].as_str(), pic["prov"].get(0)) else { continue };
        let b = &prov["bbox"];
        let num = |k: &str| b[k].as_f64();
        let (Some(page_no), Some(l), Some(t), Some(r), Some(bottom)) =
            (prov["page_no"].as_i64(), num("l"), num("t"), num("r"), num("b"))
        else {
            continue;
        };
        // docling-core's default origin is TOPLEFT.
        let bottom_left = b["coord_origin"].as_str() == Some("BOTTOMLEFT");
        out.push(Place { self_ref, page_no, bbox: [l, t, r, bottom], bottom_left });
    }
    out
}

/// Python's `" · ".join(" ".join(ln.split()) for ln in text.splitlines() if ln.strip())`. Every line boundary
/// `str.splitlines` knows is also whitespace to `str.split`, and blank lines are skipped, so splitting at each
/// boundary character (taking `\r\n` as two) gives the same lines.
fn join_lines(text: &str) -> String {
    let boundary = |c: char| matches!(c, '\n' | '\r' | '\x0b' | '\x0c' | '\x1c' | '\x1d' | '\x1e' | '\u{85}' | '\u{2028}' | '\u{2029}');
    text.split(boundary).map(crate::export::words).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" · ")
}

/// pypdfium2's `decode(buffer, "utf-16-le", errors="ignore")`: an unpaired surrogate is dropped.
fn utf16_ignore(units: &[u16]) -> String {
    char::decode_utf16(units.iter().copied()).filter_map(Result::ok).collect()
}

/// Where the library is: `DOCRAG_PDFIUM`, else beside the running program.
#[cfg(not(target_env = "musl"))]
fn library_path() -> Result<PathBuf, String> {
    if let Some(p) = std::env::var_os("DOCRAG_PDFIUM").filter(|p| !p.is_empty()) {
        return Ok(PathBuf::from(p));
    }
    let exe = std::env::current_exe().map_err(|e| format!("Cannot find the docrag program's folder. {e}"))?;
    Ok(exe.with_file_name(LIBRARY))
}

/// Python's `Path(src).resolve()` as pypdfium2 hands it to `FPDF_LoadDocument`. On Windows Python drops the
/// `\\?\` prefix Rust's canonical paths carry.
fn resolved(src: &Path) -> std::io::Result<PathBuf> {
    let path = std::fs::canonicalize(src)?;
    #[cfg(windows)]
    {
        let s = path.to_string_lossy();
        if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
            return Ok(PathBuf::from(format!(r"\\{rest}")));
        }
        if let Some(rest) = s.strip_prefix(r"\\?\") {
            return Ok(PathBuf::from(rest));
        }
    }
    Ok(path)
}

/// The words inside each picture of `doc` (converted from the PDF `src`), by picture `self_ref`; pictures with no
/// words are left out. An error only when pdfium cannot be loaded, and only if a picture has a location: a PDF
/// pdfium cannot open, a page it cannot load or a failed read gives no words, as in Python.
pub fn read(src: &Path, doc: &Value) -> Result<HashMap<String, String>, String> {
    let places = places(doc);
    let mut out = HashMap::new();
    if places.is_empty() {
        return Ok(out);
    }
    let pdfium = ffi::Pdfium::get()?;
    let _one_at_a_time = ffi::LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let Ok(path) = resolved(src) else { return Ok(out) };
    let Some(pdf) = pdfium.open(&path) else { return Ok(out) };
    let mut pages: HashMap<i64, ffi::TextPage> = HashMap::new();
    for place in places {
        if place.page_no < 1 {
            continue;
        }
        let page = match pages.entry(place.page_no) {
            std::collections::hash_map::Entry::Occupied(e) => e.into_mut(),
            std::collections::hash_map::Entry::Vacant(e) => {
                let Some(page) = i32::try_from(place.page_no - 1).ok().and_then(|i| pdf.text_page(i)) else { continue };
                e.insert(page)
            }
        };
        let [l, mut t, r, mut b] = place.bbox;
        if !place.bottom_left {
            // `BoundingBox.to_bottom_left_origin(page.get_height())`, the height a C float widened to double.
            let h = page.height();
            (t, b) = (h - t, h - b);
        }
        let text = utf16_ignore(&page.bounded(l, t, r, b));
        let words = join_lines(&text);
        if !words.is_empty() {
            out.insert(place.self_ref.to_owned(), words);
        }
    }
    Ok(out)
}

#[cfg(not(target_env = "musl"))]
mod ffi {
    //! The few pdfium calls pypdfium2 makes for `_figure_text`, through the library loaded at run time.
    use std::ffi::{c_char, c_double, c_float, c_int, c_uint, c_ushort, c_void};
    use std::path::Path;
    use std::sync::{Mutex, OnceLock};

    /// pdfium is not thread-safe: every call after loading holds this lock.
    pub static LOCK: Mutex<()> = Mutex::new(());

    /// `FPDF_LIBRARY_CONFIG` version 2, as pypdfium2 passes it.
    #[repr(C)]
    struct Config {
        version: c_int,
        user_font_paths: *const *const c_char,
        isolate: *mut c_void,
        v8_embedder_slot: c_uint,
    }

    type Handle = *mut c_void;

    pub struct Pdfium {
        load_document: unsafe extern "C" fn(*const c_char, *const c_char) -> Handle,
        close_document: unsafe extern "C" fn(Handle),
        page_count: unsafe extern "C" fn(Handle) -> c_int,
        load_page: unsafe extern "C" fn(Handle, c_int) -> Handle,
        close_page: unsafe extern "C" fn(Handle),
        page_height: unsafe extern "C" fn(Handle) -> c_float,
        load_text: unsafe extern "C" fn(Handle) -> Handle,
        close_text: unsafe extern "C" fn(Handle),
        bounded_text: unsafe extern "C" fn(Handle, c_double, c_double, c_double, c_double, *mut c_ushort, c_int) -> c_int,
    }

    // The function pointers are plain addresses in a library that is never unloaded; calls are serialized by LOCK.
    unsafe impl Send for Pdfium {}
    unsafe impl Sync for Pdfium {}

    static PDFIUM: OnceLock<Result<Pdfium, String>> = OnceLock::new();

    impl Pdfium {
        /// Load and initialize the library once per process (pypdfium2 does it on import and never unloads it).
        pub fn get() -> Result<&'static Pdfium, String> {
            PDFIUM.get_or_init(load).as_ref().map_err(Clone::clone)
        }

        pub fn open(&self, path: &Path) -> Option<Document<'_>> {
            let mut bytes = path_bytes(path);
            bytes.push(0);
            let handle = unsafe { (self.load_document)(bytes.as_ptr().cast(), std::ptr::null()) };
            if handle.is_null() {
                return None;
            }
            let doc = Document { lib: self, handle };
            // pypdfium2 refuses a document with no pages.
            (unsafe { (self.page_count)(handle) } >= 1).then_some(doc)
        }
    }

    #[cfg(unix)]
    fn path_bytes(path: &Path) -> Vec<u8> {
        use std::os::unix::ffi::OsStrExt;
        path.as_os_str().as_bytes().to_vec()
    }

    #[cfg(not(unix))]
    fn path_bytes(path: &Path) -> Vec<u8> {
        // Python encodes the path as UTF-8 (lone surrogates escaped), as pdfium expects.
        path.to_string_lossy().as_bytes().to_vec()
    }

    pub struct Document<'a> {
        lib: &'a Pdfium,
        handle: Handle,
    }

    impl Drop for Document<'_> {
        fn drop(&mut self) {
            unsafe { (self.lib.close_document)(self.handle) }
        }
    }

    impl<'a> Document<'a> {
        /// The page at `index` with its text page (`pdf[i].get_textpage()`), or None where pypdfium2 raises.
        pub fn text_page(&self, index: c_int) -> Option<TextPage<'a>> {
            let page = unsafe { (self.lib.load_page)(self.handle, index) };
            if page.is_null() {
                return None;
            }
            let text = unsafe { (self.lib.load_text)(page) };
            if text.is_null() {
                unsafe { (self.lib.close_page)(page) };
                return None;
            }
            Some(TextPage { lib: self.lib, page, text })
        }
    }

    /// A loaded page and its text page. Dropped before their document (declared after it by the caller).
    pub struct TextPage<'a> {
        lib: &'a Pdfium,
        page: Handle,
        text: Handle,
    }

    impl Drop for TextPage<'_> {
        fn drop(&mut self) {
            unsafe {
                (self.lib.close_text)(self.text);
                (self.lib.close_page)(self.page);
            }
        }
    }

    impl TextPage<'_> {
        pub fn height(&self) -> f64 {
            f64::from(unsafe { (self.lib.page_height)(self.page) })
        }

        /// `get_text_bounded(left, bottom, right, top)`: the UTF-16 units pdfium returns, all `n` of them.
        pub fn bounded(&self, left: f64, top: f64, right: f64, bottom: f64) -> Vec<u16> {
            let f = self.lib.bounded_text;
            let n = unsafe { f(self.text, left, top, right, bottom, std::ptr::null_mut(), 0) };
            if n <= 0 {
                return Vec::new();
            }
            let mut buf = vec![0u16; n as usize];
            unsafe { f(self.text, left, top, right, bottom, buf.as_mut_ptr(), n) };
            buf
        }
    }

    /// A symbol's address as the function pointer type `F` it has in pdfium's headers.
    unsafe fn cast<F: Copy>(address: *mut c_void) -> F {
        assert_eq!(std::mem::size_of::<F>(), std::mem::size_of::<*mut c_void>());
        unsafe { std::mem::transmute_copy(&address) }
    }

    fn load() -> Result<Pdfium, String> {
        let path = super::library_path()?;
        let lib = open_library(&path).map_err(|e| {
            format!("Cannot load pdfium from {} ({e}), which the Rust writer needs to read the text a PDF prints \
                     inside its figures. Keep the {} that comes with docrag beside the docrag program, or set \
                     DOCRAG_PDFIUM to it.", path.display(), super::LIBRARY)
        })?;
        let sym = |name: &str| -> Result<*mut c_void, String> {
            let p = symbol(lib, name);
            if p.is_null() {
                Err(format!("{} is not a pdfium library ({name} is missing). Use the {} that comes with docrag.",
                            path.display(), super::LIBRARY))
            } else {
                Ok(p)
            }
        };
        unsafe {
            let init: unsafe extern "C" fn(*const Config) = cast(sym("FPDF_InitLibraryWithConfig")?);
            let pdfium = Pdfium {
                load_document: cast(sym("FPDF_LoadDocument")?),
                close_document: cast(sym("FPDF_CloseDocument")?),
                page_count: cast(sym("FPDF_GetPageCount")?),
                load_page: cast(sym("FPDF_LoadPage")?),
                close_page: cast(sym("FPDF_ClosePage")?),
                page_height: cast(sym("FPDF_GetPageHeightF")?),
                load_text: cast(sym("FPDFText_LoadPage")?),
                close_text: cast(sym("FPDFText_ClosePage")?),
                bounded_text: cast(sym("FPDFText_GetBoundedText")?),
            };
            let config = Config { version: 2, user_font_paths: std::ptr::null(), isolate: std::ptr::null_mut(), v8_embedder_slot: 0 };
            let _one_at_a_time = LOCK.lock().unwrap_or_else(|e| e.into_inner());
            init(&config);
            Ok(pdfium)
        }
    }

    #[cfg(unix)]
    fn open_library(path: &Path) -> Result<*mut c_void, String> {
        let mut bytes = path_bytes(path);
        bytes.push(0);
        let handle = unsafe { libc::dlopen(bytes.as_ptr().cast(), libc::RTLD_NOW | libc::RTLD_LOCAL) };
        if handle.is_null() {
            let err = unsafe { libc::dlerror() };
            let detail = if err.is_null() {
                "unknown error".to_owned()
            } else {
                unsafe { std::ffi::CStr::from_ptr(err) }.to_string_lossy().into_owned()
            };
            return Err(detail);
        }
        Ok(handle)
    }

    #[cfg(unix)]
    fn symbol(lib: *mut c_void, name: &str) -> *mut c_void {
        let name = std::ffi::CString::new(name).expect("symbol names have no NUL");
        unsafe { libc::dlsym(lib, name.as_ptr()) }
    }

    #[cfg(windows)]
    fn open_library(path: &Path) -> Result<*mut c_void, String> {
        use std::os::windows::ffi::OsStrExt;
        use windows_sys::Win32::System::LibraryLoader::{LoadLibraryExW, LOAD_WITH_ALTERED_SEARCH_PATH};
        let wide: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
        let handle = unsafe { LoadLibraryExW(wide.as_ptr(), std::ptr::null_mut(), LOAD_WITH_ALTERED_SEARCH_PATH) };
        if handle.is_null() {
            return Err(std::io::Error::last_os_error().to_string());
        }
        Ok(handle)
    }

    #[cfg(windows)]
    fn symbol(lib: *mut c_void, name: &str) -> *mut c_void {
        use windows_sys::Win32::System::LibraryLoader::GetProcAddress;
        let name = std::ffi::CString::new(name).expect("symbol names have no NUL");
        match unsafe { GetProcAddress(lib, name.as_ptr().cast()) } {
            Some(f) => f as *mut c_void,
            None => std::ptr::null_mut(),
        }
    }
}

#[cfg(target_env = "musl")]
mod ffi {
    //! The static MUSL build cannot load a shared library, so it has no pdfium.
    use std::path::Path;
    use std::sync::Mutex;

    pub static LOCK: Mutex<()> = Mutex::new(());

    pub struct Pdfium;
    pub struct Document;
    pub struct TextPage;

    impl Pdfium {
        pub fn get() -> Result<&'static Pdfium, String> {
            Err("This static Linux build of docrag cannot read the text a PDF prints inside its figures (it cannot \
                 load pdfium), so it cannot add a PDF that keeps a figure. Use the linux-x86_64-glibc bundle, or add \
                 this PDF with writer = \"python\" in docrag.toml."
                .into())
        }

        pub fn open(&self, _: &Path) -> Option<Document> {
            None
        }
    }

    impl Document {
        pub fn text_page(&self, _: i32) -> Option<TextPage> {
            None
        }
    }

    impl TextPage {
        pub fn height(&self) -> f64 {
            0.0
        }

        pub fn bounded(&self, _: f64, _: f64, _: f64, _: f64) -> Vec<u16> {
            Vec::new()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn lines_and_words_join_as_python_does() {
        assert_eq!(join_lines("  VIN \r\n\r\n GND\tPIN 1 \u{2028}x\x1cy\x1fz\n \n"), "VIN · GND PIN 1 · x · y z");
        assert_eq!(join_lines(" \n\t"), "");
    }

    #[test]
    fn lone_surrogates_are_dropped() {
        assert_eq!(utf16_ignore(&[0xD800, 0x41, 0xDC00, 0xD83D, 0xDE00]), "A\u{1F600}");
    }

    #[test]
    fn pictures_without_a_location_need_no_pdfium() {
        let doc = json!({"pictures": [{"self_ref": "#/pictures/0", "prov": []}, {"self_ref": "#/pictures/1"}]});
        assert!(read(Path::new("missing.pdf"), &doc).unwrap().is_empty());
        let doc = json!({"pictures": [{"self_ref": "#/pictures/0", "prov": [{"page_no": 2,
            "bbox": {"l": 1, "t": 9.5, "r": 3, "b": 4}}]}]});
        let p = places(&doc);
        assert_eq!((p[0].page_no, p[0].bbox, p[0].bottom_left), (2, [1.0, 9.5, 3.0, 4.0], false));
    }
}
