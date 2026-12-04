//! Splits a song into six stems with the network of Demucs' htdemucs_6s on ONNX Runtime. The `stems` program (main.rs)
//! is what the service runs; ffi.rs is the same thing as a library, for Android.

use std::fmt;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};

pub mod audio;
pub mod chunks;
pub mod engine;
pub mod ffi;
pub mod model;
pub mod spec;
#[cfg(test)]
mod testing;

use audio::Format;
use engine::{Device, Engine};

/// Sample frames the model takes at once (7.8 seconds).
pub const SEGMENT: usize = 343_980;
pub const BINS: usize = 2048;
pub const FRAMES: usize = 336;
pub const SOURCES: usize = 6;
/// The model's sources, in its order.
pub const NAMES: [&str; SOURCES] = ["drums", "bass", "other", "vocals", "guitar", "piano"];

#[derive(Debug)]
pub enum Error {
    Cancelled,
    /// The network could not be run. On a GPU, the CPU may still manage.
    Engine(String),
    Other(String),
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::Cancelled => f.write_str("cancelled"),
            Error::Engine(why) => write!(f, "the separation model could not run: {why}"),
            Error::Other(why) => f.write_str(why),
        }
    }
}

impl std::error::Error for Error {}

impl From<std::io::Error> for Error {
    fn from(error: std::io::Error) -> Self {
        Error::Other(error.to_string())
    }
}

pub struct Job {
    pub input: PathBuf,
    pub out: PathBuf,
    pub format: Format,
    pub models: PathBuf,
    /// None picks the GPU when this build has one, else the CPU.
    pub device: Option<Device>,
    /// 0 leaves the choice to ONNX Runtime.
    pub threads: usize,
}

/// Disk a separation needs while it runs: the decoded song and six stems as raw floats, and the encoded stems.
fn disk_needed(seconds: f64, format: Format) -> u64 {
    let raw = seconds * (audio::RATE * chunks::FRAME) as f64 * (1 + SOURCES) as f64;
    raw as u64 + (seconds * (SOURCES as u64 * format.bytes_per_second()) as f64) as u64
}

fn check_disk(dir: &Path, needed: u64) -> Result<(), Error> {
    match fs4::available_space(dir) {
        Ok(free) if free < needed => Err(Error::Other(format!(
            "not enough free disk space: separating this song needs {:.1} GB and {:.1} GB is free",
            needed as f64 / 1e9,
            free as f64 / 1e9
        ))),
        _ => Ok(()),
    }
}

/// A folder that goes, with all in it, when this does.
struct Temporary(PathBuf);

impl Temporary {
    fn new(path: PathBuf) -> Result<Self, Error> {
        let _ = fs::remove_dir_all(&path); // what a killed run left
        fs::create_dir_all(&path)?;
        Ok(Self(path))
    }
}

impl Drop for Temporary {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// The model to run: STEMS_MODEL_FILE as it is (for tests), else the pinned one, downloaded into `models` if needed.
fn model_file(models: &Path, cancel: &AtomicBool, say: &mut dyn FnMut(&str)) -> Result<PathBuf, Error> {
    if let Some(path) = std::env::var_os("STEMS_MODEL_FILE").filter(|v| !v.is_empty()) {
        return Ok(path.into());
    }
    model::ensure(&model::MODEL, models, cancel, &mut |p| say(&format!("Downloading the separation model {p}%")))
}

/// Run a job with the real model. `say` is given one progress line at a time.
pub fn run(job: &Job, cancel: &AtomicBool, say: &mut dyn FnMut(&str)) -> Result<(), Error> {
    let device = job.device.unwrap_or_else(|| Device::available()[0]);
    run_with(job, cancel, say, &mut |say| {
        let model = model_file(&job.models, cancel, say)?;
        if device != Device::Cpu {
            say("Preparing the GPU");
        }
        // Compiled models are kept per model file, so a new model does not meet an old one's cache.
        let cache = job.models.join(format!("{}-cache", device.name())).join(&model::MODEL.sha256[..16]);
        let engine = engine::Ort::new(&model, device, job.threads, &cache).map_err(Error::Engine)?;
        Ok(Box::new(engine) as Box<dyn Engine>)
    })
}

type Load<'a> = dyn FnMut(&mut dyn FnMut(&str)) -> Result<Box<dyn Engine>, Error> + 'a;

/// `run` with the engine made by `load`, which is called once the input has been checked.
pub fn run_with(job: &Job, cancel: &AtomicBool, say: &mut dyn FnMut(&str), load: &mut Load) -> Result<(), Error> {
    if !job.input.is_file() {
        return Err(Error::Other(format!("there is no file {}", job.input.display())));
    }
    fs::create_dir_all(&job.out)?;
    if let Some(seconds) = audio::duration(&job.input)? {
        check_disk(&job.out, disk_needed(seconds, job.format))?;
    }
    let mut engine = load(say)?;
    let temporary = Temporary::new(job.out.join(".stems-tmp"))?;
    let mix = temporary.0.join("mix.f32");
    say("Decoding the audio");
    // Decoding finishes before separation starts, so no ffmpeg runs alongside a long separation.
    audio::decode(&job.input, &mix, cancel)?;
    say("Separating 0%");
    let mut shown = 0;
    let separated = chunks::separate(engine.as_mut(), &mix, &temporary.0, cancel, &mut |percent| {
        if percent != shown {
            shown = percent;
            say(&format!("Separating {percent}%"));
        }
    })?;
    drop(engine);
    fs::remove_file(&mix)?;
    let gain = chunks::shared_gain(separated.peak);
    say("Encoding the stems 0%");
    let written: Vec<(PathBuf, PathBuf)> = NAMES
        .iter()
        .map(|name| format!("{name}.{}", job.format.extension()))
        .map(|file| (temporary.0.join(&file), job.out.join(file)))
        .collect();
    // The six encoders run side by side: nothing else is left to do.
    std::thread::scope(|scope| {
        let (sender, finished) = std::sync::mpsc::channel();
        for (raw, (encoded, _)) in separated.files.iter().zip(&written) {
            let sender = sender.clone();
            scope.spawn(move || {
                let result = audio::encode(raw, encoded, job.format, gain, cancel).and_then(|()| Ok(fs::remove_file(raw)?));
                let _ = sender.send(result);
            });
        }
        drop(sender);
        let mut failure = None;
        for (i, result) in finished.iter().enumerate() {
            match result {
                Ok(()) => say(&format!("Encoding the stems {}%", (i + 1) * 100 / SOURCES)),
                Err(error) => failure = failure.or(Some(error)),
            }
        }
        failure.map_or(Ok(()), Err)
    })?;
    if cancel.load(Ordering::Relaxed) {
        return Err(Error::Cancelled);
    }
    // All six appear together, once all six are whole.
    for (from, to) in written {
        fs::rename(from, to)?;
    }
    Ok(())
}
