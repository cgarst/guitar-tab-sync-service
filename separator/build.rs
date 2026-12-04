//! ONNX Runtime asks the system's version at run time (`@available`), which needs a function from clang's own runtime
//! library. rustc does not link that one by itself.

use std::process::Command;

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("macos") {
        return;
    }
    let found = Command::new("xcrun").args(["clang", "-print-resource-dir"]).output().expect("could not run clang");
    let dir = String::from_utf8(found.stdout).expect("clang's resource folder is not UTF-8");
    println!("cargo:rustc-link-search=native={}/lib/darwin", dir.trim());
    println!("cargo:rustc-link-lib=static=clang_rt.osx");
}
