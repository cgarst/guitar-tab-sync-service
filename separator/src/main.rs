//! The program the service runs:
//!
//!     stems probe                          JSON: {"version", "devices"}
//!     stems separate --input FILE --out DIR --format mp3|flac --models DIR [--device auto|cpu] [--threads N]
//!
//! `separate` writes DIR/{vocals,drums,bass,guitar,piano,other}.<ext> and prints one progress line at a time. It exits
//! with 0 on success; otherwise the last line says why, and 3 means the model could not run (on a GPU, try the CPU).

use std::collections::HashMap;
use std::io::Write;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::atomic::AtomicBool;

use separator::audio::Format;
use separator::engine::Device;
use separator::{Error, Job};

const USAGE: &str = "usage: stems probe | stems separate --input FILE --out DIR --format mp3|flac --models DIR \
                     [--device auto|cpu] [--threads N]";

fn say(line: &str) {
    let mut out = std::io::stdout().lock();
    // A reader that has gone away is no reason to stop.
    let _ = writeln!(out, "{line}").and_then(|()| out.flush());
}

fn job(args: &[String]) -> Result<Job, String> {
    let mut options = HashMap::new();
    for pair in args.chunks(2) {
        let [name, value] = pair else { return Err(USAGE.into()) };
        if !["--input", "--out", "--format", "--models", "--device", "--threads"].contains(&name.as_str()) {
            return Err(format!("unknown option {name}"));
        }
        options.insert(name.as_str(), value.as_str());
    }
    let required = |name: &str| options.get(name).copied().ok_or_else(|| format!("{name} is required"));
    let format = required("--format")?;
    let device = match options.get("--device").copied().unwrap_or("auto") {
        "auto" => None,
        "cpu" => Some(Device::Cpu),
        other => return Err(format!("--device must be auto or cpu, not {other}")),
    };
    let threads = options.get("--threads").copied().unwrap_or("0");
    Ok(Job {
        input: PathBuf::from(required("--input")?),
        out: PathBuf::from(required("--out")?),
        format: Format::parse(format).ok_or_else(|| format!("--format must be mp3 or flac, not {format}"))?,
        models: PathBuf::from(required("--models")?),
        device,
        threads: threads.parse().map_err(|_| format!("--threads must be a number, not {threads}"))?,
    })
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match args.first().map(String::as_str) {
        Some("probe") if args.len() == 1 => {
            let devices: Vec<String> = Device::available().iter().map(|d| format!("\"{}\"", d.name())).collect();
            say(&format!("{{\"version\": \"{}\", \"devices\": [{}]}}", env!("CARGO_PKG_VERSION"), devices.join(", ")));
            ExitCode::SUCCESS
        }
        Some("separate") => {
            let result = job(&args[1..]).map_err(Error::Other).and_then(|job| separator::run(&job, &AtomicBool::new(false), &mut say));
            match result {
                Ok(()) => ExitCode::SUCCESS,
                Err(error) => {
                    // One line, as it is the last one that is read.
                    say(&error.to_string().split_whitespace().collect::<Vec<_>>().join(" "));
                    ExitCode::from(if matches!(error, Error::Engine(_)) { 3 } else { 1 })
                }
            }
        }
        _ => {
            say(USAGE);
            ExitCode::from(2)
        }
    }
}
