#[cfg(not(feature = "onnx"))]
#[test]
fn static_local_search_explains_the_build_limit() {
    let dir = tempfile::tempdir().unwrap();
    std::fs::create_dir(dir.path().join("md")).unwrap();
    std::fs::write(dir.path().join("docrag.toml"), "search = true\n[paths]\nmd_dir = 'md'\n").unwrap();
    let result = std::process::Command::new(env!("CARGO_BIN_EXE_docrag"))
        .current_dir(dir.path())
        .env_remove("DOCRAG_CONFIG")
        .env_remove("DOCRAG_EMBED_MODEL")
        .args(["search", "pitch"])
        .output()
        .unwrap();
    let error = String::from_utf8(result.stderr).unwrap();
    assert_eq!(result.status.code(), Some(1));
    assert!(error.contains("static build") && error.contains("default features"), "{error}");
    assert!(!error.to_lowercase().contains("unreachable"));
}
