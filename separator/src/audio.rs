//! ffmpeg: any song to raw audio (44.1 kHz stereo 32-bit floats), and raw stems to MP3 or FLAC. The program is `ffmpeg`
//! on PATH, or STEMS_FFMPEG.

use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use crate::Error;

pub const RATE: usize = 44_100;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Format {
    Mp3,
    Flac,
}

impl Format {
    pub fn parse(name: &str) -> Option<Self> {
        match name {
            "mp3" => Some(Format::Mp3),
            "flac" => Some(Format::Flac),
            _ => None,
        }
    }

    pub fn extension(self) -> &'static str {
        match self {
            Format::Mp3 => "mp3",
            Format::Flac => "flac",
        }
    }

    /// Roughly the most one second of a stem takes in this format.
    pub fn bytes_per_second(self) -> u64 {
        match self {
            Format::Mp3 => 40_000,
            Format::Flac => 200_000,
        }
    }
}

fn command() -> Command {
    let mut command = Command::new(std::env::var_os("STEMS_FFMPEG").unwrap_or_else(|| "ffmpeg".into()));
    command.args(["-hide_banner", "-nostdin"]).stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    command
}

fn missing(error: std::io::Error) -> Error {
    Error::Other(format!("could not run ffmpeg: {error}"))
}

/// The length ffmpeg reports for a file, in seconds; None when it does not say.
pub fn duration(input: &Path) -> Result<Option<f64>, Error> {
    let output = command().arg("-i").arg(input).output().map_err(missing)?;
    let report = String::from_utf8_lossy(&output.stderr);
    let Some(rest) = report.split("Duration: ").nth(1) else { return Ok(None) };
    let mut seconds = 0.0;
    for part in rest.split(',').next().unwrap_or("").trim().split(':') {
        let Ok(value) = part.parse::<f64>() else { return Ok(None) };
        seconds = seconds * 60.0 + value;
    }
    Ok(Some(seconds))
}

/// Run ffmpeg to the end, ending it early when cancelled.
fn run(mut command: Command, what: &str, cancel: &AtomicBool) -> Result<(), Error> {
    let mut child = command.spawn().map_err(missing)?;
    let mut stderr = child.stderr.take().expect("stderr is piped");
    let reader = std::thread::spawn(move || {
        let mut text = Vec::new();
        let _ = std::io::Read::read_to_end(&mut stderr, &mut text);
        String::from_utf8_lossy(&text).into_owned()
    });
    let status = loop {
        if cancel.load(Ordering::Relaxed) {
            let _ = child.kill();
            let _ = child.wait();
            return Err(Error::Cancelled);
        }
        if let Some(status) = child.try_wait()? {
            break status;
        }
        std::thread::sleep(Duration::from_millis(30));
    };
    let report = reader.join().unwrap_or_default();
    if status.success() {
        return Ok(());
    }
    let why = report.lines().rev().find(|l| !l.trim().is_empty()).unwrap_or("no reason given").trim();
    Err(Error::Other(format!("ffmpeg could not {what}: {why}")))
}

pub fn decode(input: &Path, raw: &Path, cancel: &AtomicBool) -> Result<(), Error> {
    let mut ffmpeg = command();
    ffmpeg.args(["-v", "error", "-i"]).arg(input);
    ffmpeg.args(["-map", "0:a:0", "-ac", "2", "-ar", "44100", "-f", "f32le", "-y"]).arg(raw);
    run(ffmpeg, "read the audio", cancel)
}

pub fn encode(raw: &Path, output: &Path, format: Format, gain: f32, cancel: &AtomicBool) -> Result<(), Error> {
    let mut ffmpeg = command();
    ffmpeg.args(["-v", "error", "-f", "f32le", "-ar", "44100", "-ac", "2", "-i"]).arg(raw);
    if gain < 1.0 {
        ffmpeg.arg("-af").arg(format!("volume={gain}:precision=float"));
    }
    match format {
        Format::Mp3 => ffmpeg.args(["-c:a", "libmp3lame", "-b:a", "256k"]),
        Format::Flac => ffmpeg.args(["-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24"]),
    };
    ffmpeg.arg("-y").arg(output);
    run(ffmpeg, "write a stem", cancel)
}
